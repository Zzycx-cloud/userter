# Telegram Group Member & Admin Collector (Userbot + BotFather v5)

This version supports **both**:
1. Messaging your `@BotFather` bot directly (`BOT_TOKEN`) — pressing `/start` works and sending a group link (`t.me/+...`), `@username`, or chat ID (`-100...`) runs collection using the connected Telegram user account (`SESSION_STRING`).
2. Fallback via the user account's **Saved Messages** if `BOT_TOKEN` is left empty.

## Setup & Render Deployment

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Generate a `SESSION_STRING` once locally for the user account:
   ```bash
   python -c "from telethon.sync import TelegramClient; from telethon.sessions import StringSession; api_id=int(input('API_ID: ')); api_hash=input('API_HASH: '); c=TelegramClient(StringSession(), api_id, api_hash); c.start(); print('SESSION_STRING:', c.session.save()); c.disconnect()"
   ```
3. Set Environment Variables on Render (or `.env` locally):
   - `BOT_TOKEN`
   - `API_ID`
   - `API_HASH`
   - `SESSION_STRING`
   - `ALLOWED_USER_IDS` (optional comma-separated user IDs)
   - `HOST=0.0.0.0` and `PORT=10000` (optional)
4. Deploy and press `/start` in your bot chat.
