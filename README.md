# Telegram Group Member & Admin Collector (Telethon Userbot)

This project provides:
1. A clean, error-free **English prompt** (`PROMPT.md`) for generating or extending this Telegram userbot.
2. A working **Telethon userbot** (`main.py`) that accepts a group invite link, `@username` / `t.me/username`, or numeric chat ID (`-100...`), joins if needed, outputs member `@username`s in batches of **100** (`1-100`, `101-200`, ...), and outputs **only** administrator numeric IDs.

## Setup

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in your `API_ID` and `API_HASH` from `https://my.telegram.org`:
   ```bash
   cp .env.example .env
   ```
3. Run the script and complete first-time phone/code login:
   ```bash
   python main.py
   ```
