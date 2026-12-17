Act as a senior Python developer specializing in Telegram automation and MTProto clients (Telethon).
Write a complete, production-ready, error-free Telegram userbot + BotFather bot controller system that collects group members and admins when given a group invite link, public username, or numeric chat ID (e.g., -1001234567890).

Core Requirements:
1. Bot & Userbot Architecture:
   - Support both:
     a) A BotFather bot token (BOT_TOKEN) so users can press /start in Telegram and send a group link, @username, or numeric chat ID (-100...) directly to the bot.
     b) A Telethon userbot account (API_ID, API_HASH, SESSION_STRING) that joins the target group if needed and extracts member usernames and admin numeric IDs.
   - Also allow sending group links/IDs directly in the user account's Saved Messages as a fallback if BOT_TOKEN is not provided.

2. Member & Admin Extraction:
   - Fetch participants/members of the target group safely using proper pagination/rate-limit handling (FloodWaitError) and handle large groups gracefully.
   - Extract usernames (@username) for members who have a username and skip users without a username cleanly without breaking formatting.
   - Group member usernames into chunks of 100 per batch/message/section (e.g., 1-100, 101-200, etc.) so they can be easily copied or sent without hitting Telegram's message length limits.
   - Extract ONLY administrators and output ONLY their numeric IDs (one ID per line, clean and exact, with no extra profile clutter mixed into the admin ID list).
   - Send the formatted results back cleanly in Telegram (splitting long messages to respect Telegram's 4096-character limit).

3. Code Quality & Reliability:
   - Use modern, non-deprecated async Python patterns and clear modular functions.
   - Include proper error handling for invalid links/IDs, private/restricted groups, missing permissions, network timeouts, and Telegram flood limits.
   - Support StringSession via environment variable (SESSION_STRING) for headless cloud deploys alongside optional local session file fallback.
   - Include a lightweight HTTP health-check server listening on HOST and PORT so cloud Web Services stay healthy without exiting prematurely.
   - Do NOT hardcode API_ID, API_HASH, BOT_TOKEN, or session credentials; load them cleanly from environment variables (.env).

Ensure there are no syntax, import, or logic bugs.
