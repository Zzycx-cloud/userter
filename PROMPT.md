Act as a senior Python developer specializing in Telegram automation and MTProto clients (Telethon).
Write a complete, production-ready, error-free Telegram userbot (account-based bot using a real Telegram user account via Telethon and StringSession, NOT a BotFather bot) that collects group members and admins when given a group invite link, public username, or numeric chat ID (e.g., -1001234567890).

Core Requirements:
1. Userbot Account & Commands:
   - Run as a Telegram userbot logged in with the user's real Telegram account (API_ID, API_HASH, SESSION_STRING).
   - Listen directly on the user account (including Saved Messages / "Me" or any allowed user/chat) for /start or a group invite link (t.me/+... or joinchat/...), public @username / t.me/username, or numeric chat ID (-100...).
   - When /start is sent in Saved Messages (or allowed chat), reply with clear instructions from the user account itself.

2. Member & Admin Extraction:
   - Join the target group if the user account is not already a member (handling invite links, already-joined errors, and FloodWait exceptions).
   - Fetch participants/members safely using proper pagination/rate-limit handling (FloodWaitError) and handle large groups gracefully.
   - Extract usernames (@username) for members who have a username and skip users without a username cleanly without breaking formatting.
   - Group member usernames into chunks of 100 per batch/message/section (e.g., 1-100, 101-200, etc.) so they can be easily copied or sent without hitting Telegram's message length limits.
   - Extract ONLY administrators and output ONLY their numeric IDs (one ID per line, clean and exact, with no extra profile clutter mixed into the admin ID list).
   - Send the formatted results back cleanly in Telegram (splitting long messages to respect Telegram's 4096-character limit) and print to console.

3. Code Quality & Reliability:
   - Use modern, non-deprecated async Python patterns and clear modular functions.
   - Include proper error handling for invalid links/IDs, private/restricted groups, missing permissions, network timeouts, and Telegram flood limits.
   - Support StringSession via environment variable (SESSION_STRING) for headless cloud deploys alongside optional local session file fallback.
   - Include a lightweight HTTP health-check server listening on HOST and PORT so cloud Web Services stay healthy without exiting prematurely.
   - Do NOT hardcode API_ID, API_HASH, or phone/session credentials; load them cleanly from environment variables (.env).

Ensure there are no syntax, import, or logic bugs.
