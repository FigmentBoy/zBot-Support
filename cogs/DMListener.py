import asyncio
import functools
import re
import smtplib
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.message import EmailMessage

import discord
from bson import ObjectId
from discord import app_commands
from discord.ext import tasks
from discord.ext.commands import Cog

from classes.embed import Embed, ErrorEmbed

email_regex = r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b'
key_regex = r'^[0-9A-F]{8}-[0-9A-F]{4}-4[0-9A-F]{3}-[89AB][0-9A-F]{3}-[0-9A-F]{12}$'

RECOVERY_COOLDOWN = timedelta(minutes=15)
CONTACT_COOLDOWN = timedelta(minutes=10)
MENU_COOLDOWN = timedelta(minutes=1)
REPLY_REMINDER = timedelta(hours=24)  # remind the owner about unanswered conversations

recovery_cooldowns = {}
contact_cooldowns = {}
menu_cooldowns = {}

# Emails get their own threads. On the shared default executor a stalled SMTP
# connection would hold threads that aiohttp also needs for DNS lookups, which
# slowly starves the bot's requests to Discord until it is restarted.
EMAIL_TIMEOUT = 30  # seconds, for connecting to and talking with Gmail
email_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="email")


def send_email(user, password, to, subject, body):
    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=EMAIL_TIMEOUT) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)


def user_footer(embed, user):
    embed.set_footer(f"{user} | {user.id}", user.display_avatar.url)
    return embed


def cooldown_left(cooldowns, user_id, cooldown):
    """Minutes left on a cooldown, or 0 if the user may proceed."""
    last = cooldowns.get(user_id)
    if last and datetime.now() - last < cooldown:
        return int((cooldown - (datetime.now() - last)).total_seconds() // 60) + 1
    return 0


async def respond(interaction, embed=None, content=None):
    """Reply privately, whether or not the interaction was already deferred."""
    kwargs = {"ephemeral": True}
    if embed is not None:
        kwargs["embed"] = embed
    if content is not None:
        kwargs["content"] = content
    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


async def update_message(interaction, **kwargs):
    """Edit the message the interaction came from, whether or not it was already deferred."""
    if interaction.response.is_done():
        await interaction.edit_original_response(**kwargs)
    else:
        await interaction.response.edit_message(**kwargs)


def add_input(modal, text, text_input):
    """Add a text input to a modal under a label (Discord's current modal layout,
    replacing the deprecated text-input-in-an-action-row layout)."""
    modal.add_item(discord.ui.Label(text=text, component=text_input))
    return text_input


def email_input(modal):
    return add_input(modal, "Purchase email (case-sensitive)", discord.ui.TextInput(
        placeholder="you@example.com",
        max_length=254,
    ))


def key_input(modal, label):
    return add_input(modal, label, discord.ui.TextInput(
        placeholder="XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX",
        # Discord enforces lengths on the raw text, so pasted keys with stray
        # whitespace would be rejected; the format is checked after stripping.
        max_length=100,
    ))


def validate(email=None, key=None):
    """Returns an error embed for the first invalid field, or None."""
    if email is not None and not re.fullmatch(email_regex, email):
        return ErrorEmbed("Invalid Email", f"`{email}` is not a valid email address.")
    if key is not None and not re.fullmatch(key_regex, key, re.IGNORECASE):
        return ErrorEmbed("Invalid Key", f"`{key}` is not a valid key.")
    return None


# ---------------------------------------------------------------- user forms


class KeyResetModal(discord.ui.Modal, title="Reset a key"):
    def __init__(self, cog):
        super().__init__()
        self.cog = cog
        self.email = email_input(self)
        self.key = key_input(self, "Key to reset")

    async def on_submit(self, interaction):
        email, key = self.email.value.strip(), self.key.value.strip()
        if error := validate(email, key):
            return await respond(interaction, error)
        await self.cog.key_reset(interaction, email, key)


class KeyRecoveryModal(discord.ui.Modal, title="Recover your keys"):
    def __init__(self, cog):
        super().__init__()
        self.cog = cog
        self.email = email_input(self)

    async def on_submit(self, interaction):
        email = self.email.value.strip()
        if error := validate(email):
            return await respond(interaction, error)
        await self.cog.key_recovery(interaction, email)


class RefundModal(discord.ui.Modal, title="Request a refund"):
    def __init__(self, cog):
        super().__init__()
        self.cog = cog
        self.email = email_input(self)
        self.key = key_input(self, "Key to refund")
        self.reason = add_input(self, "Why are you requesting a refund?", discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            max_length=1000,
        ))

    async def on_submit(self, interaction):
        email, key = self.email.value.strip(), self.key.value.strip()
        if error := validate(email, key):
            return await respond(interaction, error)
        await self.cog.refund_request(interaction, email, key, self.reason.value.strip())


class ContactModal(discord.ui.Modal, title="Something else"):
    def __init__(self, cog):
        super().__init__()
        self.cog = cog
        self.message = add_input(self, "What do you need help with?", discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            max_length=2000,
        ))

    async def on_submit(self, interaction):
        await self.cog.contact_owner(interaction, self.message.value.strip())


class SupportMenu(discord.ui.View):
    """Persistent menu: the fixed custom_ids keep the buttons working after restarts."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Reset a key", emoji="🔑", style=discord.ButtonStyle.primary, custom_id="menu:reset")
    async def reset(self, interaction, button):
        await interaction.response.send_modal(KeyResetModal(self.cog))

    @discord.ui.button(label="Recover keys", emoji="📧", style=discord.ButtonStyle.primary, custom_id="menu:recover")
    async def recover(self, interaction, button):
        if minutes := cooldown_left(recovery_cooldowns, interaction.user.id, RECOVERY_COOLDOWN):
            return await respond(interaction, ErrorEmbed("Slow Down", f"You can request another recovery email in {minutes} minute(s)."))
        await interaction.response.send_modal(KeyRecoveryModal(self.cog))

    @discord.ui.button(label="Request a refund", emoji="💸", style=discord.ButtonStyle.secondary, custom_id="menu:refund")
    async def refund(self, interaction, button):
        await interaction.response.send_modal(RefundModal(self.cog))

    @discord.ui.button(label="Something else", emoji="💬", style=discord.ButtonStyle.secondary, custom_id="menu:contact")
    async def contact(self, interaction, button):
        # The cooldown only applies to starting a new conversation; it's checked on submit.
        await interaction.response.send_modal(ContactModal(self.cog))


def menu_embed():
    return Embed(
        "Support Menu",
        "🔑 **Reset a key** that was purchased through the website\n"
        "📧 **Recover keys** by having them emailed to you\n"
        "💸 **Request a refund**\n"
        "💬 **Something else**: send a message to the developer",
    )


# --------------------------------------------------------------- owner tools


async def resolve_refund(interaction, refund_id, processed, note=None):
    client = interaction.client
    status = "processed" if processed else "not processed"

    # Acknowledge within Discord's 3 second window before any slow I/O.
    await interaction.response.defer()

    doc = await client.db.refunds.find_one_and_update(
        {"_id": ObjectId(refund_id), "status": "pending"},
        {"$set": {"status": status, "resolved_at": datetime.now(), "note": note}},
    )
    if not doc:
        return await respond(interaction, content="This refund request was already handled.")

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

    await update_message(interaction, embed=embed, view=None)


class RefundDenyModal(discord.ui.Modal, title="Refund not processed"):
    def __init__(self, refund_id):
        super().__init__()
        self.refund_id = refund_id
        self.note = add_input(self, "Reason (sent to the user)", discord.ui.TextInput(
            style=discord.TextStyle.paragraph, required=False, max_length=1000,
        ))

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


# ------------------------------------------------------------- conversations
# "Something else" opens a conversation between the user and the owner.
# Owner side: ONE message per conversation holding the whole transcript. It is
# edited when the owner acts, and reposted (old one deleted) when the user
# writes, so it jumps to the bottom of the inbox and notifies the owner.
# User side: each support reply arrives as its own DM with Reply / Close.
# History is kept in db.conversations.

TRANSCRIPT_LIMIT = 3900  # embed descriptions max out at 4096 characters


def conversation_view(conv_id):
    view = discord.ui.View(timeout=None)
    view.add_item(ConversationButton("reply", conv_id))
    view.add_item(ConversationButton("close", conv_id))
    return view


def conversation_embed(title, content, conv_id, sender, colour):
    embed = Embed(title, content, colour=colour, timestamp=True)
    embed.set_footer(f"{sender} | Conversation {conv_id}", sender.display_avatar.url)
    return embed


def needs_reminder(conv, now):
    """Open, last word is the user's, unanswered for REPLY_REMINDER, and not reminded in the last REPLY_REMINDER."""
    if conv["status"] != "open" or not conv["messages"]:
        return False
    last = conv["messages"][-1]
    if last["from"] != "user" or now - last["at"] < REPLY_REMINDER:
        return False
    reminded = conv.get("reminded_at")
    return not reminded or reminded < last["at"] or now - reminded >= REPLY_REMINDER


def transcript_embed(conv, user, reminder=False):
    """The owner's single message for a conversation: full transcript plus status."""
    entries = []
    for message in conv["messages"]:
        who = user.name if message["from"] == "user" else "You"
        entries.append(f"**{who}** · {discord.utils.format_dt(message['at'], 'f')}\n{message['content']}")

    # Keep the newest messages that fit.
    body = ""
    for entry in reversed(entries):
        candidate = entry + ("\n\n" + body if body else "")
        if len(candidate) > TRANSCRIPT_LIMIT:
            body = "*… earlier messages omitted*\n\n" + body
            break
        body = candidate

    if conv["status"] != "open":
        colour, status = 0xFF0000, f"Closed by {'you' if conv.get('closed_by') == 'owner' else 'user'}"
    elif conv["messages"][-1]["from"] == "user":
        colour = 0xFFA500
        status = f"Awaiting your reply since {discord.utils.format_dt(conv['messages'][-1]['at'], 'R')}"
    else:
        colour, status = 0x1E90FF, "Waiting for user"

    title = "⏰ No reply in 24h: Support Conversation" if reminder else "Support Conversation"
    embed = Embed(title, body, colour=colour, timestamp=True)
    embed.add_field("User", f"{user.mention} ({user} | {user.id})", True)
    embed.add_field("Status", status, True)
    embed.set_footer(f"Conversation {conv['_id']}", user.display_avatar.url)
    return embed


async def add_message(client, conv, from_owner, content):
    entry = {"from": "owner" if from_owner else "user", "content": content, "at": datetime.now()}
    await client.db.conversations.update_one({"_id": conv["_id"]}, {"$push": {"messages": entry}})
    conv["messages"].append(entry)


async def close_conversation(client, conv, from_owner):
    closed = {"status": "closed", "closed_at": datetime.now(), "closed_by": "owner" if from_owner else "user"}
    await client.db.conversations.update_one({"_id": conv["_id"]}, {"$set": closed})
    conv.update(closed)


async def refresh_owner_message(client, conv, repost, reminder=False):
    """Edit the owner's message for this conversation in place, or repost it at the bottom."""
    user = await client.fetch_user(conv["user"])
    embed = transcript_embed(conv, user, reminder)
    view = conversation_view(str(conv["_id"])) if conv["status"] == "open" else None

    owner = await client.fetch_user(client.owner_id)
    channel = owner.dm_channel or await owner.create_dm()

    old_id = conv.get("owner_message_id")
    if old_id:
        old = channel.get_partial_message(old_id)
        try:
            if not repost:
                return await old.edit(embed=embed, view=view)
            await old.delete()
        except discord.NotFound:
            pass

    message = await channel.send(embed=embed, view=view)
    conv["owner_message_id"] = message.id
    await client.db.conversations.update_one({"_id": conv["_id"]}, {"$set": {"owner_message_id": message.id}})


async def mark_message(interaction, name, value, colour=None):
    """On a user's DM: record what happened on the pressed message and remove its buttons."""
    embed = interaction.message.embeds[0]
    if colour is not None:
        embed.colour = colour
    if len(embed.fields) < 25:
        embed.add_field(name=name, value=value[:1024], inline=False)
    await update_message(interaction, embed=embed, view=None)


async def owner_reply(interaction, conv, content):
    client = interaction.client
    conv_id = str(conv["_id"])
    try:
        user = await client.fetch_user(conv["user"])
        await user.send(
            embed=conversation_embed("Reply From Support", content, conv_id, interaction.user, 0x00FF00),
            view=conversation_view(conv_id),
        )
    except discord.HTTPException:
        return await respond(interaction, content="Could not DM the user, so the reply was not sent.")

    await add_message(client, conv, True, content)
    await client.db.conversations.update_one({"_id": conv["_id"]}, {"$set": {"owner_message_id": interaction.message.id}})
    await update_message(interaction, embed=transcript_embed(conv, user), view=conversation_view(conv_id))


async def user_reply(interaction, conv, content):
    await add_message(interaction.client, conv, False, content)
    await mark_message(interaction, "Your reply", content)
    try:
        await refresh_owner_message(interaction.client, conv, repost=True)
    except discord.HTTPException as e:
        print(f"Could not update owner message for conversation {conv['_id']}: {e}")


class ConversationReplyModal(discord.ui.Modal, title="Reply"):
    def __init__(self, conv_id, from_owner):
        super().__init__()
        self.conv_id = conv_id
        self.from_owner = from_owner
        self.reply = add_input(self, "Your reply", discord.ui.TextInput(
            style=discord.TextStyle.paragraph, max_length=2000,
        ))

    async def on_submit(self, interaction):
        # Acknowledge first: the work below (DB, fetching users, DMs) can take longer than 3 seconds.
        await interaction.response.defer()

        client = interaction.client
        conv = await client.db.conversations.find_one({"_id": ObjectId(self.conv_id)})
        if not conv:
            return await respond(interaction, content="This conversation no longer exists.")
        if not self.from_owner and interaction.user.id != conv["user"]:
            return await respond(interaction, content="This isn't your conversation.")
        if conv["status"] != "open":
            if self.from_owner:
                user = await client.fetch_user(conv["user"])
                await update_message(interaction, embed=transcript_embed(conv, user), view=None)
            else:
                await mark_message(interaction, "Closed", "This conversation has been closed.", 0xFF0000)
            return await respond(interaction, content="This conversation has been closed.")

        content = self.reply.value.strip()
        if self.from_owner:
            await owner_reply(interaction, conv, content)
        else:
            await user_reply(interaction, conv, content)


class ConversationButton(discord.ui.DynamicItem[discord.ui.Button], template=r"conv:(?P<action>reply|close):(?P<id>[0-9a-f]{24})"):
    def __init__(self, action, conv_id):
        super().__init__(
            discord.ui.Button(
                label="Reply" if action == "reply" else "Close",
                emoji="💬" if action == "reply" else "🔒",
                style=discord.ButtonStyle.primary if action == "reply" else discord.ButtonStyle.secondary,
                custom_id=f"conv:{action}:{conv_id}",
            )
        )
        self.action = action
        self.conv_id = conv_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["id"])

    async def callback(self, interaction):
        client = interaction.client
        from_owner = interaction.user.id == client.owner_id

        # A modal must be the first response, so open it before touching the
        # database; the conversation is checked when the modal is submitted.
        if self.action == "reply":
            return await interaction.response.send_modal(ConversationReplyModal(self.conv_id, from_owner))

        # Acknowledge within Discord's 3 second window before any slow I/O.
        await interaction.response.defer()

        conv = await client.db.conversations.find_one({"_id": ObjectId(self.conv_id)})
        if not conv:
            return await respond(interaction, content="This conversation no longer exists.")

        if not from_owner and interaction.user.id != conv["user"]:
            return await respond(interaction, content="This isn't your conversation.")

        if conv["status"] != "open":
            if from_owner:
                user = await client.fetch_user(conv["user"])
                return await update_message(interaction, embed=transcript_embed(conv, user), view=None)
            return await mark_message(interaction, "Closed", "This conversation has been closed.", 0xFF0000)

        await close_conversation(client, conv, from_owner)

        if from_owner:
            user = await client.fetch_user(conv["user"])
            notice = ErrorEmbed("Conversation Closed", "Support closed this conversation. DM me again if you need more help.", timestamp=True)
            notice.set_footer(text=f"Conversation {self.conv_id}")
            try:
                await user.send(embed=notice)
            except discord.HTTPException:
                pass
            await update_message(interaction, embed=transcript_embed(conv, user), view=None)
        else:
            await mark_message(interaction, "Closed", "You closed this conversation.", 0xFF0000)
            try:
                await refresh_owner_message(client, conv, repost=True)
            except discord.HTTPException as e:
                print(f"Could not update owner message for conversation {conv['_id']}: {e}")


# ----------------------------------------------------------------------- cog


class DMListener(Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.db
        self.menu = SupportMenu(self)

    async def cog_load(self):
        self.reply_reminders.start()

    async def cog_unload(self):
        self.reply_reminders.cancel()

    @tasks.loop(minutes=15)
    async def reply_reminders(self):
        """Repost unanswered conversations at the bottom of the owner's DMs as a reminder."""
        now = datetime.now()
        try:
            async for conv in self.db.conversations.find({"status": "open"}):
                if not needs_reminder(conv, now):
                    continue
                try:
                    await refresh_owner_message(self.bot, conv, repost=True, reminder=True)
                except discord.HTTPException as e:
                    print(f"Could not send reminder for conversation {conv['_id']}: {e}")
                    continue
                await self.db.conversations.update_one({"_id": conv["_id"]}, {"$set": {"reminded_at": now}})
        except Exception as e:
            # Never let one bad run stop the loop.
            print(f"Reply reminder check failed: {e}")

    @reply_reminders.before_loop
    async def before_reply_reminders(self):
        await self.bot.wait_until_ready()

    async def log(self, title, description, user):
        try:
            c = await self.bot.fetch_channel(self.bot.channel)
            await c.send(embed=user_footer(Embed(title, description, timestamp=True), user))
        except discord.HTTPException as e:
            print(f"Could not send log message: {e}")

    async def dm_owner(self, embed, view):
        owner = await self.bot.fetch_user(self.bot.owner_id)
        await owner.send(embed=embed, view=view)

    async def key_reset(self, interaction, email, key):
        author = interaction.user
        await interaction.response.defer(ephemeral=True, thinking=True)

        if await self.db.keys.find_one_and_update(
            {
                "$or": [{"product_key": key, "email": email, "datetime": {"$lte": datetime.now() - timedelta(weeks=1)}},
                        {"product_key": key, "email": email, "datetime": {"$exists": False}}]
            }, {"$set": {"hwid": None, "datetime": datetime.now()}}):

            await self.db.logs.insert_one({
                "timestamp": datetime.now(),
                "product_key": key,
                "email": email,
                "note": "Key unlocked by user"
            })

            await respond(interaction, Embed("Key Reset Successfully", "Your key was successfully reset!", colour=0x00FF00))
            await self.log("Key Reset", key, author)
        else:
            await respond(interaction, ErrorEmbed("Key Reset Unsuccessful", "Key information incorrect!\nRemember that you can only reset a key once a week!"))

    async def key_recovery(self, interaction, email):
        author = interaction.user
        if minutes := cooldown_left(recovery_cooldowns, author.id, RECOVERY_COOLDOWN):
            return await respond(interaction, ErrorEmbed("Slow Down", f"You can request another recovery email in {minutes} minute(s)."))

        recovery_cooldowns[author.id] = datetime.now()
        await interaction.response.defer(ephemeral=True, thinking=True)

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
                    email_executor,
                    functools.partial(send_email, self.bot.gmail_user, self.bot.gmail_pw, email, "Your zBot key(s)", body),
                )
            except (smtplib.SMTPException, OSError) as e:
                print(f"Failed to send recovery email: {e}")
                recovery_cooldowns.pop(author.id, None)
                return await respond(interaction, ErrorEmbed("Email Failed", "The recovery email could not be sent. Please try again later."))

            await self.db.logs.insert_one({
                "timestamp": datetime.now(),
                "email": email,
                "note": f"Key recovery email sent ({len(keys)} key(s)) requested by {author.id}"
            })
            await self.log("Key Recovery", f"Recovery email sent for {len(keys)} key(s)", author)

        # Same response either way so the bot can't be used to check which emails have keys.
        await respond(interaction, Embed(
            "Recovery Requested",
            "If that email has any zBot keys, a recovery email has been sent to it. Remember to check your spam folder!",
            colour=0x00FF00,
        ))

    async def refund_request(self, interaction, email, key, reason):
        author = interaction.user
        await interaction.response.defer(ephemeral=True, thinking=True)

        if not await self.db.keys.find_one({"product_key": key, "email": email}):
            return await respond(interaction, ErrorEmbed("Refund Request Unsuccessful", "Key information incorrect!"))

        if await self.db.refunds.find_one({"product_key": key, "status": "pending"}):
            return await respond(interaction, ErrorEmbed("Refund Request Unsuccessful", "A refund for this key is already pending."))

        result = await self.db.refunds.insert_one({
            "user": author.id,
            "email": email,
            "product_key": key,
            "reason": reason,
            "status": "pending",
            "created_at": datetime.now(),
        })
        refund_id = str(result.inserted_id)

        embed = Embed("Refund Request", reason, colour=0xFFA500, timestamp=True)
        embed.add_field("Email", email, False)
        embed.add_field("Key", key, False)
        embed.add_field("User", f"{author.mention} ({author} | {author.id})", False)
        user_footer(embed, author)

        view = discord.ui.View(timeout=None)
        view.add_item(RefundButton("done", refund_id))
        view.add_item(RefundButton("deny", refund_id))

        try:
            await self.dm_owner(embed, view)
        except discord.HTTPException as e:
            print(f"Could not DM owner about refund {refund_id}: {e}")
            await self.db.refunds.delete_one({"_id": result.inserted_id})
            return await respond(interaction, ErrorEmbed("Refund Request Failed", "Your request could not be submitted. Please try again later."))

        await respond(interaction, Embed(
            "Refund Requested",
            "Your refund request has been submitted. You will receive a DM once it has been reviewed.",
            colour=0x00FF00,
        ))

    async def contact_owner(self, interaction, message):
        author = interaction.user
        await interaction.response.defer(ephemeral=True, thinking=True)

        # An open conversation already exists: add the message to it.
        if conv := await self.db.conversations.find_one({"user": author.id, "status": "open"}):
            await add_message(self.bot, conv, False, message)
            try:
                await refresh_owner_message(self.bot, conv, repost=True)
            except discord.HTTPException as e:
                print(f"Could not deliver message in conversation {conv['_id']}: {e}")
                return await respond(interaction, ErrorEmbed("Message Failed", "Your message could not be sent. Please try again later."))
            return await respond(interaction, Embed(
                "Message Sent",
                "Your message was added to your open conversation. You will receive a DM from me when you get a reply.",
                colour=0x00FF00,
            ))

        if minutes := cooldown_left(contact_cooldowns, author.id, CONTACT_COOLDOWN):
            return await respond(interaction, ErrorEmbed("Slow Down", f"You can start another conversation in {minutes} minute(s)."))

        conv = {
            "user": author.id,
            "status": "open",
            "created_at": datetime.now(),
            "messages": [{"from": "user", "content": message, "at": datetime.now()}],
        }
        await self.db.conversations.insert_one(conv)  # sets conv["_id"]

        try:
            await refresh_owner_message(self.bot, conv, repost=True)
        except discord.HTTPException as e:
            print(f"Could not DM owner a support message: {e}")
            await self.db.conversations.delete_one({"_id": conv["_id"]})
            return await respond(interaction, ErrorEmbed("Message Failed", "Your message could not be sent. Please try again later."))

        contact_cooldowns[author.id] = datetime.now()
        await respond(interaction, Embed(
            "Message Sent",
            "Your message has been sent. You will receive a DM from me when you get a reply, and you can reply back from there.",
            colour=0x00FF00,
        ))

    @app_commands.command(name="support", description="Open the zBot support menu")
    @app_commands.allowed_installs(guilds=True, users=False)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
    async def support(self, interaction):
        await interaction.response.send_message(embed=menu_embed(), view=self.menu, ephemeral=True)

    @Cog.listener()
    async def on_interaction(self, interaction):
        """Diagnostics: log how late each interaction arrives and whether it is acknowledged in time."""
        received = discord.utils.utcnow()
        arrival = (received - interaction.created_at).total_seconds()
        name = (interaction.data or {}).get("custom_id") or (interaction.data or {}).get("name") or interaction.type.name
        print(
            f"[interaction] {name} from {interaction.user.id}: arrived {arrival:.2f}s after it was created, "
            f"gateway latency {self.bot.latency * 1000:.0f}ms",
            flush=True,
        )

        # Discord requires an acknowledgement within 3 seconds of creation.
        await asyncio.sleep(max(0.0, 2.5 - arrival))
        elapsed = (discord.utils.utcnow() - interaction.created_at).total_seconds()
        if not interaction.response.is_done():
            print(f"[interaction] {name}: NOT acknowledged after {elapsed:.2f}s (will time out)", flush=True)
        elif elapsed > 4:
            # The check itself ran late: something is blocking the bot's event loop.
            print(f"[interaction] {name}: check ran {elapsed:.2f}s after creation, event loop is lagging", flush=True)

    @Cog.listener()
    async def on_message(self, message):
        # Any DM opens the menu. DM content is available without the
        # privileged message_content intent, but the menu doesn't need it.
        if message.author.bot or not isinstance(message.channel, discord.DMChannel):
            return

        # Don't spam a new menu for every message in a burst.
        if cooldown_left(menu_cooldowns, message.author.id, MENU_COOLDOWN):
            return
        menu_cooldowns[message.author.id] = datetime.now()

        await message.channel.send(embed=menu_embed(), view=self.menu)


async def setup(bot):
    cog = DMListener(bot)
    bot.add_view(cog.menu)
    bot.add_dynamic_items(RefundButton, ConversationButton)
    await bot.add_cog(cog)
