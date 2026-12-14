import asyncio
import functools
import re
import smtplib
import ssl
from datetime import datetime, timedelta
from email.message import EmailMessage

import discord
from bson import ObjectId
from discord.ext.commands import Cog

from classes.embed import Embed, ErrorEmbed

email_regex = r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b'
key_regex = r'^[0-9A-F]{8}-[0-9A-F]{4}-4[0-9A-F]{3}-[89AB][0-9A-F]{3}-[0-9A-F]{12}$'

RECOVERY_COOLDOWN = timedelta(minutes=15)
ANSWER_TIMEOUT = 300  # seconds to wait for each answer

MENU_EMOJIS = ["🔑", "📧", "💸", "💬", "❌"]

CONTACT_COOLDOWN = timedelta(minutes=10)
contact_cooldowns = {}

user_states = {}
recovery_cooldowns = {}


def send_email(user, password, to, subject, body):
    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)


def user_footer(embed, user):
    embed.set_footer(f"{user} | {user.id}", user.display_avatar.url)
    return embed


async def resolve_refund(interaction, refund_id, processed, note=None):
    client = interaction.client
    status = "processed" if processed else "not processed"

    doc = await client.db.refunds.find_one_and_update(
        {"_id": ObjectId(refund_id), "status": "pending"},
        {"$set": {"status": status, "resolved_at": datetime.now(), "note": note}},
    )
    if not doc:
        return await interaction.response.send_message("This refund request was already handled.", ephemeral=True)

    if processed:
        user_embed = Embed("Refund Processed", f"Your refund for key `{doc['product_key']}` has been processed. You should receive the funds back to your original payment method within 5 days.", colour=0x00FF00, timestamp=True)
    else:
        user_embed = ErrorEmbed("Refund Not Processed", f"Your refund for key `{doc['product_key']}` was not processed. This is usually because you purchased zBot over 30 days ago.", timestamp=True)
    if note:
        user_embed.add_field("Note", note, False)

    delivered = True
    try:
        user = await client.fetch_user(doc["user"])
        await user.send(embed=user_embed)
    except (discord.NotFound, discord.Forbidden):
        delivered = False

    embed = interaction.message.embeds[0]
    embed.colour = 0x00FF00 if processed else 0xFF0000
    embed.add_field(name="Status", value=status.title() + ("" if delivered else " (could not DM user)"), inline=False)
    if note:
        embed.add_field(name="Note", value=note, inline=False)

    await interaction.response.edit_message(embed=embed, view=None)


class RefundDenyModal(discord.ui.Modal, title="Refund not processed"):
    note = discord.ui.TextInput(label="Reason (sent to the user)", style=discord.TextStyle.paragraph, required=False, max_length=1000)

    def __init__(self, refund_id):
        super().__init__()
        self.refund_id = refund_id

    async def on_submit(self, interaction):
        await resolve_refund(interaction, self.refund_id, False, self.note.value or None)


class RefundButton(discord.ui.DynamicItem[discord.ui.Button], template=r"refund:(?P<action>done|deny):(?P<id>[0-9a-f]{24})"):
    def __init__(self, action, refund_id):
        super().__init__(
            discord.ui.Button(
                label="Processed" if action == "done" else "Not Processed",
                style=discord.ButtonStyle.success if action == "done" else discord.ButtonStyle.danger,
                custom_id=f"refund:{action}:{refund_id}",
            )
        )
        self.action = action
        self.refund_id = refund_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["id"])

    async def callback(self, interaction):
        if interaction.user.id != interaction.client.owner_id:
            return await interaction.response.send_message("Only the owner can handle refunds.", ephemeral=True)

        if self.action == "done":
            await resolve_refund(interaction, self.refund_id, True)
        else:
            await interaction.response.send_modal(RefundDenyModal(self.refund_id))


class ReplyModal(discord.ui.Modal, title="Reply to user"):
    reply = discord.ui.TextInput(label="Reply", style=discord.TextStyle.paragraph, max_length=2000)

    def __init__(self, user_id):
        super().__init__()
        self.user_id = user_id

    async def on_submit(self, interaction):
        embed = Embed("Reply Received", self.reply.value, colour=0x00FF00, timestamp=True)
        embed.set_footer(text="You can DM me again for more help")

        try:
            user = await interaction.client.fetch_user(self.user_id)
            await user.send(embed=embed)
        except (discord.NotFound, discord.Forbidden):
            return await interaction.response.send_message("Could not DM that user.", ephemeral=True)

        # Keep the button so the owner can send follow-ups; record the reply on the message.
        original = interaction.message.embeds[0]
        if len(original.fields) >= 25:
            return await interaction.response.send_message("Reply sent.", ephemeral=True)
        replies = sum(1 for f in original.fields if f.name.startswith("Reply"))
        original.add_field(name=f"Reply {replies + 1}", value=self.reply.value[:1024], inline=False)
        await interaction.response.edit_message(embed=original)


class ReplyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"contact:reply:(?P<user>[0-9]+)"):
    def __init__(self, user_id):
        super().__init__(
            discord.ui.Button(
                label="Reply",
                style=discord.ButtonStyle.primary,
                custom_id=f"contact:reply:{user_id}",
            )
        )
        self.user_id = user_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["user"]))

    async def callback(self, interaction):
        if interaction.user.id != interaction.client.owner_id:
            return await interaction.response.send_message("Only the owner can reply.", ephemeral=True)

        await interaction.response.send_modal(ReplyModal(self.user_id))


class DMListener(Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db

    async def ask(self, channel, author, name, question, converter, process, step, steps, n=3):
        error = ""

        def check_msg(msg):
            return (
                isinstance(msg.channel, discord.DMChannel)
                and msg.author.id == author.id
                and msg.content
                and msg.channel.id == channel.id
            )

        for i in range(n):
            embed = Embed(
                name,
                (error + "\n" if error else "") + "\n" + question,
                colour=0x00FF00,
            )
            footer = f"Type cancel to end the {process} process | Step {step}/{steps}"
            if i:
                footer += f" | {n - i} attempt(s) left"
            embed.set_footer(text=footer)
            await channel.send(embed=embed)

            try:
                msg = await self.bot.wait_for("message", check=check_msg, timeout=ANSWER_TIMEOUT)
            except asyncio.TimeoutError:
                await channel.send(embed=ErrorEmbed("Cancelled", f"You took too long to answer and the {process} process has been cancelled."))
                return None

            if msg.content.lower().strip() == "cancel":
                await channel.send(embed=ErrorEmbed("Cancelled", f"You cancelled the {process} process."))
                return None

            content = msg.content.strip()
            if converter(content):
                return content
            error = f"{content} is not a proper {name}"

        await channel.send(embed=ErrorEmbed("Cancelled", f"You have exceeded maximum amount of wrong attempts and the {process} process has been cancelled."))
        return None

    async def ask_all(self, channel, author, questions, process):
        data = {}
        for step, (name, (question, converter)) in enumerate(questions.items(), start=1):
            answer = await self.ask(channel, author, name, question, converter, process, step, len(questions))
            if answer is None:
                return None
            data[name] = answer
        return data

    async def log(self, title, description, user):
        try:
            c = await self.bot.fetch_channel(self.bot.channel)
            await c.send(embed=user_footer(Embed(title, description, timestamp=True), user))
        except discord.HTTPException as e:
            print(f"Could not send log message: {e}")

    @Cog.listener()
    async def on_raw_reaction_add(self, payload):
        if payload.user_id == self.bot.user.id or payload.member:
            return

        if payload.emoji.name not in MENU_EMOJIS or payload.channel_id not in user_states:
            return

        state = user_states[payload.channel_id]
        if payload.message_id != state["menu_id"] or state["busy"]:
            return
        state["busy"] = True

        try:
            channel = await self.bot.fetch_channel(payload.channel_id)
            await channel.get_partial_message(payload.message_id).delete()

            author = state["message"].author
            if payload.emoji.name == "🔑":
                await self.key_reset(channel, author)
            elif payload.emoji.name == "📧":
                await self.key_recovery(channel, author)
            elif payload.emoji.name == "💸":
                await self.refund_request(channel, author)
            elif payload.emoji.name == "💬":
                await self.contact_owner(channel, author)
        finally:
            user_states.pop(payload.channel_id, None)

    async def key_reset(self, channel, author):
        data = await self.ask_all(channel, author, {
            "email": (
                "Type in the email (case-sensitive) that you purchased zBot with",
                lambda x: re.fullmatch(email_regex, x),
            ),
            "key": (
                "Enter the key you want to reset",
                lambda x: re.fullmatch(key_regex, x, re.IGNORECASE),
            ),
        }, "key reset")
        if data is None:
            return

        if await self.db.keys.find_one_and_update(
            {
                "$or": [{"product_key": data["key"], "email": data["email"], "datetime": {"$lte": datetime.now() - timedelta(weeks=1)}},
                        {"product_key": data["key"], "email": data["email"], "datetime": {"$exists": False}}]
            }, {"$set": {"hwid": None, "datetime": datetime.now()}}):

            await self.db.logs.insert_one({
                "timestamp": datetime.now(),
                "product_key": data["key"],
                "email": data["email"],
                "note": "Key unlocked by user"
            })

            await channel.send(embed=Embed("Key Reset Successfully", "Your key was successfully reset!", colour=0x00FF00))
            await self.log("Key Reset", data["key"], author)
        else:
            await channel.send(embed=Embed("Key Reset Unsuccessful", "Key information incorrect!\nRemember that you can only reset a key once a week!", colour=0xFF0000))

    async def key_recovery(self, channel, author):
        last = recovery_cooldowns.get(author.id)
        if last and datetime.now() - last < RECOVERY_COOLDOWN:
            minutes = int((RECOVERY_COOLDOWN - (datetime.now() - last)).total_seconds() // 60) + 1
            return await channel.send(embed=ErrorEmbed("Slow Down", f"You can request another recovery email in {minutes} minute(s)."))

        data = await self.ask_all(channel, author, {
            "email": (
                "Type in the email (case-sensitive) that you purchased zBot with",
                lambda x: re.fullmatch(email_regex, x),
            ),
        }, "key recovery")
        if data is None:
            return

        recovery_cooldowns[author.id] = datetime.now()
        email = data["email"]
        keys = [doc["product_key"] async for doc in self.db.keys.find({"email": email}, {"product_key": 1}) if doc.get("product_key")]

        if keys:
            body = (
                "Hello,\n\n"
                "A recovery of the zBot keys registered to this email was requested through Discord.\n\n"
                "Your key(s):\n" + "\n".join(f"  {key}" for key in keys) + "\n\n"
                "If you did not request this, you can ignore this email.\n"
            )
            try:
                await asyncio.get_running_loop().run_in_executor(
                    None,
                    functools.partial(send_email, self.bot.gmail_user, self.bot.gmail_pw, email, "Your zBot key(s)", body),
                )
            except (smtplib.SMTPException, OSError) as e:
                print(f"Failed to send recovery email: {e}")
                recovery_cooldowns.pop(author.id, None)
                return await channel.send(embed=ErrorEmbed("Email Failed", "The recovery email could not be sent. Please try again later."))

            await self.db.logs.insert_one({
                "timestamp": datetime.now(),
                "email": email,
                "note": f"Key recovery email sent ({len(keys)} key(s)) requested by {author.id}"
            })
            await self.log("Key Recovery", f"Recovery email sent for {len(keys)} key(s)", author)

        # Same response either way so the bot can't be used to check which emails have keys.
        await channel.send(embed=Embed(
            "Recovery Requested",
            "If that email has any zBot keys, a recovery email has been sent to it. Remember to check your spam folder!",
            colour=0x00FF00,
        ))

    async def refund_request(self, channel, author):
        data = await self.ask_all(channel, author, {
            "email": (
                "Type in the email (case-sensitive) that you purchased zBot with",
                lambda x: re.fullmatch(email_regex, x),
            ),
            "key": (
                "Enter the key you want refunded",
                lambda x: re.fullmatch(key_regex, x, re.IGNORECASE),
            ),
            "reason": (
                "Why are you requesting a refund?",
                lambda x: 0 < len(x) <= 1000,
            ),
        }, "refund request")
        if data is None:
            return

        if not await self.db.keys.find_one({"product_key": data["key"], "email": data["email"]}):
            return await channel.send(embed=ErrorEmbed("Refund Request Unsuccessful", "Key information incorrect!"))

        if await self.db.refunds.find_one({"product_key": data["key"], "status": "pending"}):
            return await channel.send(embed=ErrorEmbed("Refund Request Unsuccessful", "A refund for this key is already pending."))

        result = await self.db.refunds.insert_one({
            "user": author.id,
            "email": data["email"],
            "product_key": data["key"],
            "reason": data["reason"],
            "status": "pending",
            "created_at": datetime.now(),
        })
        refund_id = str(result.inserted_id)

        embed = Embed("Refund Request", data["reason"], colour=0xFFA500, timestamp=True)
        embed.add_field("Email", data["email"], False)
        embed.add_field("Key", data["key"], False)
        embed.add_field("User", f"{author.mention} ({author} | {author.id})", False)
        user_footer(embed, author)

        view = discord.ui.View(timeout=None)
        view.add_item(RefundButton("done", refund_id))
        view.add_item(RefundButton("deny", refund_id))

        try:
            owner = await self.bot.fetch_user(self.bot.owner_id)
            await owner.send(embed=embed, view=view)
        except discord.HTTPException as e:
            print(f"Could not DM owner about refund {refund_id}: {e}")
            await self.db.refunds.delete_one({"_id": result.inserted_id})
            return await channel.send(embed=ErrorEmbed("Refund Request Failed", "Your request could not be submitted. Please try again later."))

        await channel.send(embed=Embed(
            "Refund Requested",
            "Your refund request has been submitted. You will receive a DM once it has been reviewed.",
            colour=0x00FF00,
        ))

    async def contact_owner(self, channel, author):
        last = contact_cooldowns.get(author.id)
        if last and datetime.now() - last < CONTACT_COOLDOWN:
            minutes = int((CONTACT_COOLDOWN - (datetime.now() - last)).total_seconds() // 60) + 1
            return await channel.send(embed=ErrorEmbed("Slow Down", f"You can send another message in {minutes} minute(s)."))

        data = await self.ask_all(channel, author, {
            "message": (
                "What do you need help with? Describe it in a single message.",
                lambda x: 0 < len(x) <= 2000,
            ),
        }, "message")
        if data is None:
            return

        embed = Embed("Support Message", data["message"], colour=0x1E90FF, timestamp=True)
        embed.add_field("User", f"{author.mention} ({author} | {author.id})", False)
        user_footer(embed, author)

        view = discord.ui.View(timeout=None)
        view.add_item(ReplyButton(author.id))

        try:
            owner = await self.bot.fetch_user(self.bot.owner_id)
            await owner.send(embed=embed, view=view)
        except discord.HTTPException as e:
            print(f"Could not DM owner a support message: {e}")
            return await channel.send(embed=ErrorEmbed("Message Failed", "Your message could not be sent. Please try again later."))

        contact_cooldowns[author.id] = datetime.now()
        await channel.send(embed=Embed(
            "Message Sent",
            "Your message has been sent. You will receive a DM here when you get a reply.",
            colour=0x00FF00,
        ))

    @Cog.listener()
    async def on_message(self, message):
        if message.author.bot or not isinstance(message.channel, discord.DMChannel):
            return

        if message.channel.id in user_states:
            return

        embed = Embed(
            "Support Menu",
            "🔑 Reset a key (purchased through the website)\n"
            "📧 Recover your key(s) by email\n"
            "💸 Request a refund\n"
            "💬 Something else\n\n"
            "❌ Cancel this request",
        )
        msg = await message.channel.send(embed=embed)

        user_states[message.channel.id] = {
            "message": message,
            "menu_id": msg.id,
            "busy": False,
        }

        for emoji in MENU_EMOJIS:
            await msg.add_reaction(emoji)


async def setup(bot):
    bot.add_dynamic_items(RefundButton, ReplyButton)
    await bot.add_cog(DMListener(bot))
