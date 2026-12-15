# SupportBot
A support bot for zBot. Users open the menu by DMing the bot or with `/support` (in the server or in DMs; only the user sees it), then pick a button and fill in a form:

- 🔑 **Key unlock**: clears the HWID on a key (once per week) after verifying the purchase email.
- 📧 **Key recovery**: emails every key registered to an address to that address (via Gmail).
- 💸 **Refund request**: checks the key's Stripe payment first and turns the request down straight away if the key was bought more than 30 days ago, has no Stripe payment, or was already refunded. Otherwise it DMs the request to the owner with the purchase date and amount, and **Refund** / **Deny** buttons. **Refund** refunds the payment in full through Stripe and disables the key (its `hwid` is set to `-1`); nothing is refunded until the owner presses it. The user gets a DM with the outcome.
- 💬 **Something else**: starts a conversation with the owner. The owner gets a single DM per conversation with the full transcript and **Reply** / **Close** buttons; it is reposted at the bottom (with a notification) whenever the user writes. The user gets each reply as its own DM, with the same buttons, so both sides can go back and forth until either closes it. If the user is left without a reply for 24 hours, the conversation is reposted to the owner as a ⏰ reminder (repeated every 24 hours until answered or closed). Conversations are stored in the `conversations` collection.

The bot uses no privileged intents. Invite it with the `bot` and `applications.commands` scopes so `/support` is available.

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
channel=<channel id for key unlock / recovery logs>
OWNER=<discord user id that receives refund requests>
GMAIL_USER=<gmail address that sends recovery emails>
GMAIL_PW=<gmail app password>
STRIPE_API_KEY=<stripe secret key, or a restricted key with PaymentIntents: Read and Refunds: Write>
```

`GMAIL_PW` must be a Google [app password](https://myaccount.google.com/apppasswords) (requires 2FA on the account), not the normal account password.

The owner must share a server with the bot and allow DMs from it, or refund requests can't be delivered.
