# SupportBot
A DM-based support bot for zBot. Users DM the bot and pick from a menu:

- 🔑 **Key reset**: clears the HWID on a key (once per week) after verifying the purchase email.
- 📧 **Key recovery**: emails every key registered to an address to that address (via Gmail).
- 💸 **Refund request**: sends the request to the owner by DM, with **Processed** / **Not Processed** buttons. The user gets a DM with the outcome.
- 💬 **Something else**: forwards the user's message to the owner by DM, with a **Reply** button that DMs the user back through the bot.

The bot uses no privileged intents.

Heavily inspired by and based upon [ModMail](https://github.com/chamburr/modmail/)

## Setup (Python 3.8+)

```sh
python3.8 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

Create a `.env` file:

```env
support_token=<discord bot token>
mongodb_uri=<mongo connection string>
channel=<channel id for key reset / recovery logs>
OWNER=<discord user id that receives refund requests>
GMAIL_USER=<gmail address that sends recovery emails>
GMAIL_PW=<gmail app password>
```

`GMAIL_PW` must be a Google [app password](https://myaccount.google.com/apppasswords) (requires 2FA on the account), not the normal account password.

The owner must share a server with the bot and allow DMs from it, or refund requests can't be delivered.
