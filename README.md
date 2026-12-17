# Telegram Group Member & Admin Collector (Account Userbot v6)

This version runs strictly as a **Telegram userbot** logged into your **user account** (`API_ID`, `API_HASH`, `SESSION_STRING`) — not a BotFather bot.

## Setup & Render Deployment

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Generate a `SESSION_STRING` once locally for your user account:
   ```bash
   python -c "from telethon.sync import TelegramClient; from telethon.sessions import StringSession; api_id=int(input('API_ID: ')); api_hash=input('API_HASH: '); c=TelegramClient(StringSession(), api_id, api_hash); c.start(); print('SESSION_STRING:', c.session.save()); c.disconnect()"
   ```
3. Configure Environment Variables on Render (or `.env` locally):
   - `API_ID`
   - `API_HASH`
   - `SESSION_STRING`
   - `ALLOWED_USER_IDS` (optional comma-separated user IDs; by default it listens to your own account messages such as **Saved Messages**)
   - `HOST=0.0.0.0` and `PORT=10000` (optional)
4. In Telegram, open **Saved Messages** (Izbrannoye) and send `/start` or a group invite link (`t.me/+...`), `@username`, or numeric chat ID (`-100...`).
