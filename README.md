# Telegram Group Member & Admin Collector (Telethon Userbot v4)

This project provides:
1. A clean, error-free **English prompt** (`PROMPT.md`) for generating or extending this Telegram userbot.
2. A production-ready **Telethon userbot** (`main.py`) that listens for group links (`t.me/+...`, `joinchat/...`), `@username` / `t.me/username`, or numeric chat IDs (`-100...`) sent directly in Telegram (such as Saved Messages), joins the group if needed, outputs member `@username`s in chunks of **100** (`1-100`, `101-200`, ...), and outputs **only** administrator numeric IDs.

## Setup & Render Deployment

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Generate a `SESSION_STRING` once locally:
   ```bash
   python -c "from telethon.sync import TelegramClient; from telethon.sessions import StringSession; api_id=int(input('API_ID: ')); api_hash=input('API_HASH: '); c=TelegramClient(StringSession(), api_id, api_hash); c.start(); print('SESSION_STRING:', c.session.save()); c.disconnect()"
   ```
3. Configure Environment Variables on Render (or `.env` locally):
   - `API_ID`
   - `API_HASH`
   - `SESSION_STRING`
   - `ALLOWED_USER_IDS` (optional comma-separated user IDs; by default it listens to your own account messages such as **Saved Messages**)
   - `TARGET_GROUP` (optional one-shot group on startup)
   - `HOST=0.0.0.0` and `PORT=10000` (optional)
4. Send any group link, `@username`, or `-100...` ID to **Saved Messages** in Telegram to get the formatted result.
