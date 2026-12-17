import asyncio
import functools
import io
import re
import smtplib
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import discord
import stripe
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

# Stripe's library is blocking, so its calls get their own threads for the same reason.
stripe_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="stripe")
REFUND_WINDOW = timedelta(days=30)
REFUNDED_HWID = "-1"  # a key's hwid is set to this once it has been refunded


async def stripe_call(func, *args, **kwargs):
    return await asyncio.get_running_loop().run_in_executor(stripe_executor, functools.partial(func, *args, **kwargs))


async def check_refundable(key_doc):
    """Returns (error message for the user or None, PaymentIntent or None)."""
    if key_doc.get("hwid") == REFUNDED_HWID:
        return "This key has already been refunded.", None

    payment_id = key_doc.get("stripe_id") or ""
    if not payment_id.startswith("pi"):
        return "There is no online payment linked to this key, so it can't be refunded here. Use **Something else** to contact the developer.", None

    try:
        payment = await stripe_call(stripe.PaymentIntent.retrieve, payment_id)
    except stripe.error.StripeError as e:
        print(f"Could not retrieve payment {payment_id}: {e}")
        return "Your payment could not be checked right now. Please try again later.", None

    purchased = datetime.fromtimestamp(payment.created, timezone.utc)
    if discord.utils.utcnow() - purchased > REFUND_WINDOW:
        return f"Refunds are only available within 30 days of purchase. This key was purchased {discord.utils.format_dt(purchased, 'R')}.", None
    return None, payment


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


MAX_FILES = 2
MAX_FILE_SIZE = 10 * 1024 * 1024  # Discord's default upload limit for bots


def attachment_input(modal):
    """Optional file upload field for a modal."""
    upload = discord.ui.FileUpload(required=False, max_values=MAX_FILES)
    modal.add_item(discord.ui.Label(
        text="Attachments (optional)",
        description=f"Up to {MAX_FILES} images or files, {MAX_FILE_SIZE // (1024 * 1024)} MB each",
        component=upload,
    ))
    return upload


async def read_attachments(interaction, attachments):
    """Download uploaded files as (name, bytes) pairs, since their links expire.
    Returns None after telling the user, if a file is too big or can't be downloaded."""
    if too_big := [a.filename for a in attachments if a.size > MAX_FILE_SIZE]:
        await respond(interaction, content=f"Files can be at most {MAX_FILE_SIZE // (1024 * 1024)} MB: {', '.join(too_big)}")
        return None
    try:
        return [(a.filename, await a.read()) for a in attachments]
    except discord.HTTPException as e:
        print(f"Could not download attachments: {e}")
        await respond(interaction, content="Your files could not be uploaded. Please try again.")
        return None


def add_input(modal, text, text_input):
    """Add a text input to a modal under a label (Discord's current modal layout,
    replacing the deprecated text-input-in-an-action-row layout)."""
    modal.add_item(discord.ui.Label(text=text, component=text_input))
    return text_input


def email_input(modal):
    return add_input(modal, "Purchase email", discord.ui.TextInput(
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


def email_filter(email):
    """Mongo filter value matching the stored purchase email regardless of case."""
    return {"$regex": f"^{re.escape(email)}$", "$options": "i"}


def validate(email=None, key=None):
    """Returns an error embed for the first invalid field, or None."""
    if email is not None and not re.fullmatch(email_regex, email):
        return ErrorEmbed("Invalid Email", f"`{email}` is not a valid email address.")
    if key is not None and not re.fullmatch(key_regex, key, re.IGNORECASE):
        return ErrorEmbed("Invalid Key", f"`{key}` is not a valid key.")
    return None


# ---------------------------------------------------------------- user forms


class KeyUnlockModal(discord.ui.Modal, title="Unlock a key"):
    def __init__(self, cog):
        super().__init__()
        self.cog = cog
        self.email = email_input(self)
        self.key = key_input(self, "Key to unlock")

    async def on_submit(self, interaction):
        email, key = self.email.value.strip(), self.key.value.strip()
        if error := validate(email, key):
            return await respond(interaction, error)
        await self.cog.key_unlock(interaction, email, key)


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
            required=False,
        ))
        self.files = attachment_input(self)

    async def on_submit(self, interaction):
        message, attachments = self.message.value.strip(), self.files.values
        if not message and not attachments:
            return await respond(interaction, content="Write a message and/or attach a file.")
        await self.cog.contact_owner(interaction, message, attachments)


class SupportMenu(discord.ui.View):
    """Persistent menu: the fixed custom_ids keep the buttons working after restarts."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Unlock a key", emoji="🔑", style=discord.ButtonStyle.primary, custom_id="menu:reset")
    async def unlock(self, interaction, button):
        await interaction.response.send_modal(KeyUnlockModal(self.cog))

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
        "🔑 **Unlock a key** that is linked to another device\n"
        "📧 **Recover keys** by having them emailed to you\n"
        "💸 **Request a refund** within 30 days of purchasing a key\n"
        "💬 **Something else**: send a message to the developer",
    )


# --------------------------------------------------------------- owner tools


async def resolve_refund(interaction, refund_id, processed, note=None):
    """Owner's decision on a refund request. Approving refunds the payment through Stripe."""
    client = interaction.client

    # Acknowledge within Discord's 3 second window before any slow I/O.
    await interaction.response.defer()

    # Claim the request so a double click can't refund twice.
    doc = await client.db.refunds.find_one_and_update(
        {"_id": ObjectId(refund_id), "status": "pending"},
        {"$set": {"status": "refunding" if processed else "not processed", "resolved_at": datetime.now(), "note": note}},
    )
    if not doc:
        return await respond(interaction, content="This refund request was already handled.")

    status = "not processed"
    if processed:
        if error := await refund_payment(client, doc):
            # Put the request back so it can be retried or denied.
            await client.db.refunds.update_one({"_id": doc["_id"]}, {"$set": {"status": "pending"}, "$unset": {"resolved_at": "", "note": ""}})
            return await respond(interaction, content=f"Refund failed, nothing was changed: {error}")
        status = "refunded"

    if processed:
        user_embed = Embed("Refund Processed", f"Your refund for key `{doc['product_key']}` has been processed. You should receive the funds back to your original payment method within 5-10 business days.", colour=0x00FF00, timestamp=True)
    else:
        user_embed = ErrorEmbed("Refund Not Processed", f"Your refund for key `{doc['product_key']}` was not processed.", timestamp=True)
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


async def refund_payment(client, doc):
    """Refunds the key's Stripe payment and disables the key. Returns an error message, or None on success."""
    key_doc = await client.db.keys.find_one({"product_key": doc["product_key"]})
    if not key_doc:
        return "the key no longer exists."
    if key_doc.get("hwid") == REFUNDED_HWID:
        return "the key has already been refunded."
    payment_id = key_doc.get("stripe_id") or ""
    if not payment_id.startswith("pi"):
        return "no Stripe payment is linked to the key."

    try:
        # The idempotency key makes Stripe refund at most once per request, even if this is retried.
        refund = await stripe_call(stripe.Refund.create, payment_intent=payment_id, idempotency_key=f"support-refund-{doc['_id']}")
    except stripe.error.StripeError as e:
        print(f"Stripe refund failed for {payment_id}: {e}")
        return e.user_message or str(e)

    await client.db.refunds.update_one({"_id": doc["_id"]}, {"$set": {"status": "refunded", "stripe_refund_id": refund.id}})
    await client.db.keys.update_one({"_id": key_doc["_id"]}, {"$set": {"hwid": REFUNDED_HWID}})
    await client.db.logs.insert_one({
        "timestamp": datetime.now(),
        "product_key": doc["product_key"],
        "email": key_doc.get("email"),
        "note": "Refund processed",
    })
    return None


class RefundDenyModal(discord.ui.Modal, title="Deny refund"):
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
                label="Refund" if action == "done" else "Deny",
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
    embed = Embed(title, content or None, colour=colour, timestamp=True)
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


def file_link(file):
    return f"[{file['name']}]({file['url']})" if file.get("url") else file["name"]


def to_discord_files(files):
    """Fresh discord.File objects (each can only be sent once) from (name, bytes) pairs."""
    return [discord.File(io.BytesIO(data), filename=name) for name, data in files]


def transcript_embed(conv, user, reminder=False):
    """The owner's single message for a conversation: full transcript plus status."""
    entries = []
    for message in conv["messages"]:
        who = user.name if message["from"] == "user" else "You"
        text = message["content"]
        if message.get("files"):
            text = (text + "\n" if text else "") + "📎 " + ", ".join(file_link(f) for f in message["files"])
        entries.append(f"**{who}** · {discord.utils.format_dt(message['at'], 'f')}\n{text}")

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


async def add_message(client, conv, from_owner, content, files=None):
    entry = {"from": "owner" if from_owner else "user", "content": content, "at": datetime.now()}
    if files:
        entry["files"] = files  # [{"name": ..., "url": jump link or None}]
    await client.db.conversations.update_one({"_id": conv["_id"]}, {"$push": {"messages": entry}})
    conv["messages"].append(entry)


async def close_conversation(client, conv, from_owner):
    closed = {"status": "closed", "closed_at": datetime.now(), "closed_by": "owner" if from_owner else "user"}
    await client.db.conversations.update_one({"_id": conv["_id"]}, {"$set": closed})
    conv.update(closed)


async def owner_dm(client):
    owner = await client.fetch_user(client.owner_id)
    return owner.dm_channel or await owner.create_dm()


async def refresh_owner_message(client, conv, repost, reminder=False):
    """Edit the owner's message for this conversation in place, or repost it at the bottom."""
    user = await client.fetch_user(conv["user"])
    embed = transcript_embed(conv, user, reminder)
    view = conversation_view(str(conv["_id"])) if conv["status"] == "open" else None

    channel = await owner_dm(client)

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


async def owner_reply(interaction, conv, content, files):
    client = interaction.client
    conv_id = str(conv["_id"])
    try:
        user = await client.fetch_user(conv["user"])
        await user.send(
            embed=conversation_embed("Reply From Support", content, conv_id, interaction.user, 0x00FF00),
            view=conversation_view(conv_id),
            files=to_discord_files(files),
        )
    except discord.HTTPException:
        return await respond(interaction, content="Could not DM the user, so the reply was not sent.")

    # The files are in the user's DMs, which the owner can't open, so only their names are kept.
    await add_message(client, conv, True, content, [{"name": name, "url": None} for name, _ in files])
    await client.db.conversations.update_one({"_id": conv["_id"]}, {"$set": {"owner_message_id": interaction.message.id}})
    await update_message(interaction, embed=transcript_embed(conv, user), view=conversation_view(conv_id))


async def send_user_files(client, user, conv_id, files):
    """Send a user's files to the owner in their own message, which is never deleted,
    so the transcript (reposted on every message) can link to them. Raises discord.HTTPException."""
    if not files:
        return []
    channel = await owner_dm(client)
    message = await channel.send(f"📎 From {user.mention} in conversation {conv_id}", files=to_discord_files(files))
    return [{"name": name, "url": message.jump_url} for name, _ in files]


async def user_reply(interaction, conv, content, files):
    client = interaction.client
    try:
        stored = await send_user_files(client, interaction.user, conv["_id"], files)
    except discord.HTTPException as e:
        print(f"Could not send files for conversation {conv['_id']}: {e}")
        return await respond(interaction, content="Your files could not be sent, so your reply was not sent. Please try again.")

    await add_message(client, conv, False, content, stored)
    summary = content
    if files:
        summary = (summary + "\n" if summary else "") + "📎 " + ", ".join(name for name, _ in files)
    await mark_message(interaction, "Your reply", summary)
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
            style=discord.TextStyle.paragraph, max_length=2000, required=False,
        ))
        self.files = attachment_input(self)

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
        attachments = self.files.values
        if not content and not attachments:
            return await respond(interaction, content="Write a reply and/or attach a file.")
        if (files := await read_attachments(interaction, attachments)) is None:
            return

        if self.from_owner:
            await owner_reply(interaction, conv, content, files)
        else:
            await user_reply(interaction, conv, content, files)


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

    async def key_unlock(self, interaction, email, key):
        author = interaction.user
        await interaction.response.defer(ephemeral=True, thinking=True)

        if await self.db.keys.find_one_and_update(
            {
                "$or": [{"product_key": key, "email": email_filter(email), "datetime": {"$lte": datetime.now() - timedelta(weeks=1)}},
                        {"product_key": key, "email": email_filter(email), "datetime": {"$exists": False}}],
                # Unlocking clears the hwid, which would make a refunded key work again.
                "hwid": {"$ne": REFUNDED_HWID},
            }, {"$set": {"hwid": None, "datetime": datetime.now()}}):

            await self.db.logs.insert_one({
                "timestamp": datetime.now(),
                "product_key": key,
                "email": email,
                "note": "Key unlocked by user"
            })

            await respond(interaction, Embed("Key Unlocked Successfully", "Your key was successfully unlocked!", colour=0x00FF00))
            await self.log("Key Unlock", key, author)
        elif await self.db.keys.find_one({"product_key": key, "email": email_filter(email), "hwid": REFUNDED_HWID}):
            await respond(interaction, ErrorEmbed("Key Unlock Unsuccessful", "This key has been refunded, so it can't be unlocked."))
        else:
            await respond(interaction, ErrorEmbed("Key Unlock Unsuccessful", "Key information incorrect!\nRemember that you can only unlock a key once a week!"))

    async def key_recovery(self, interaction, email):
        author = interaction.user
        if minutes := cooldown_left(recovery_cooldowns, author.id, RECOVERY_COOLDOWN):
            return await respond(interaction, ErrorEmbed("Slow Down", f"You can request another recovery email in {minutes} minute(s)."))

        recovery_cooldowns[author.id] = datetime.now()
        await interaction.response.defer(ephemeral=True, thinking=True)

        # Refunded keys are still listed, but marked so the user knows they no longer work.
        keys = [
            doc["product_key"] + (" (Refunded/Revoked)" if doc.get("hwid") == REFUNDED_HWID else "")
            async for doc in self.db.keys.find({"email": email_filter(email)}, {"product_key": 1, "hwid": 1})
            if doc.get("product_key")
        ]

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

        key_doc = await self.db.keys.find_one({"product_key": key, "email": email_filter(email)})
        if not key_doc:
            return await respond(interaction, ErrorEmbed("Refund Request Unsuccessful", "Key information incorrect!"))

        if await self.db.refunds.find_one({"product_key": key, "status": {"$in": ["pending", "refunding"]}}):
            return await respond(interaction, ErrorEmbed("Refund Request Unsuccessful", "A refund for this key is already pending."))

        # Turn down requests that can't be refunded without bothering the owner.
        error, payment = await check_refundable(key_doc)
        if error:
            return await respond(interaction, ErrorEmbed("Refund Request Unsuccessful", error))
        purchased = datetime.fromtimestamp(payment.created, timezone.utc)

        result = await self.db.refunds.insert_one({
            "user": author.id,
            "email": email,
            "product_key": key,
            "reason": reason,
            "stripe_id": payment.id,
            "purchased_at": purchased,
            "status": "pending",
            "created_at": datetime.now(),
        })
        refund_id = str(result.inserted_id)

        embed = Embed("Refund Request", reason, colour=0xFFA500, timestamp=True)
        embed.add_field("Email", email, False)
        embed.add_field("Key", key, False)
        embed.add_field("Purchased", discord.utils.format_dt(purchased, "R"), True)
        embed.add_field("Amount", f"{payment.amount / 100:.2f} {payment.currency.upper()}", True)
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

    async def contact_owner(self, interaction, message, attachments):
        author = interaction.user
        await interaction.response.defer(ephemeral=True, thinking=True)
        if (files := await read_attachments(interaction, attachments)) is None:
            return

        # An open conversation already exists: add the message to it.
        if conv := await self.db.conversations.find_one({"user": author.id, "status": "open"}):
            try:
                stored = await send_user_files(self.bot, author, conv["_id"], files)
            except discord.HTTPException as e:
                print(f"Could not send files for conversation {conv['_id']}: {e}")
                return await respond(interaction, ErrorEmbed("Message Failed", "Your files could not be sent, so your message was not sent. Please try again later."))
            await add_message(self.bot, conv, False, message, stored)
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

        # Pick the id up front so the files message can name the conversation before it's saved.
        conv_id = ObjectId()
        try:
            stored = await send_user_files(self.bot, author, conv_id, files)
        except discord.HTTPException as e:
            print(f"Could not send files for a new conversation: {e}")
            return await respond(interaction, ErrorEmbed("Message Failed", "Your files could not be sent, so your message was not sent. Please try again later."))

        first = {"from": "user", "content": message, "at": datetime.now()}
        if stored:
            first["files"] = stored
        conv = {
            "_id": conv_id,
            "user": author.id,
            "status": "open",
            "created_at": datetime.now(),
            "messages": [first],
        }
        await self.db.conversations.insert_one(conv)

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
        await interaction.response.send_message(embed=menu_embed(), view=SupportMenu(self), ephemeral=True)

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

        await message.channel.send(embed=menu_embed(), view=SupportMenu(self))


async def setup(bot):
    cog = DMListener(bot)
    # Handles menu buttons on messages sent before a restart. Never send this
    # instance itself: sending a view ephemerally gives it a 15 minute timeout,
    # and once it times out every menu button stops working until a restart.
    bot.add_view(SupportMenu(cog))
    bot.add_dynamic_items(RefundButton, ConversationButton)
    await bot.add_cog(cog)
