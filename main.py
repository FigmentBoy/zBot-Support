import os
import sys

import discord
import stripe
from discord.ext import commands
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

load_dotenv()

# Used to check purchase dates and issue refunds. A restricted key needs
# PaymentIntents: Read and Refunds: Write.
stripe.api_key = os.environ["STRIPE_API_KEY"]
stripe.max_network_retries = 2

# pm2 captures stdout to a file; flush each line so logs appear immediately.
sys.stdout.reconfigure(line_buffering=True)

modules = [
    "cogs.DMListener",
]


class SupportBot(commands.Bot):
    def __init__(self):
        self.db = AsyncIOMotorClient(os.environ["mongodb_uri"]).get_database("users")
        self.channel = int(os.environ["channel"])  # log channel
        self.gmail_user = os.environ["GMAIL_USER"]
        self.gmail_pw = os.environ["GMAIL_PW"]

        # Default intents contain no privileged intents (no members, presences
        # or message_content). Message content in DMs is still delivered
        # without the message_content intent, which is all this bot needs.
        intents = discord.Intents.default()

        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            owner_id=int(os.environ["OWNER"]),
            help_command=None,
        )

    async def setup_hook(self):
        for module in modules:
            try:
                await self.load_extension(module)
            except Exception as e:
                print(f"Error loading module {module}:")
                print(e)
            else:
                print(f"Module {module} loaded successfully")

        # Register slash commands (/support) with Discord.
        synced = await self.tree.sync()
        print(f"Synced {len(synced)} slash command(s)")

    async def on_ready(self):
        print(f"Logged in as {self.user.name}!")


bot = SupportBot()

bot.run(os.environ["support_token"])
