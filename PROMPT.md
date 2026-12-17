Act as a senior Python developer specializing in Telegram automation and MTProto clients (Telethon).
Write a complete, production-ready, error-free Telegram userbot (account-based bot, NOT a standard Bot API bot) that collects group members and admins when given a group invite link, public username, or numeric chat ID (e.g., -1001234567890), and accepts group links/IDs directly via Telegram messages (such as Saved Messages / "Me" or a designated trigger chat) as well as optional environment variables or CLI input.

Core Requirements:
1. Input Handling:
   - Accept a group invite link (t.me/+... or joinchat/...), public @username / t.me/username, or numeric chat ID (normalize -100... / negative IDs properly).
   - Listen for incoming Telegram messages containing a group link, @username, or numeric chat ID (by default from the user's own account / Saved Messages / authorized user IDs) and automatically run collection when received.
   - Also support TARGET_GROUP environment variable or interactive CLI input when provided.
   - If the user account is not already in the group, join it cleanly (handling invite links, already-joined errors, and FloodWait exceptions).

2. Member & Admin Extraction:
   - Fetch participants/members of the target group safely using proper pagination/rate-limit handling (FloodWaitError) and handle large groups gracefully.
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
   - Provide clear setup instructions (required packages in requirements.txt, how to generate SESSION_STRING, how to deploy on Render, how to run) and brief notes on Telegram's rate limits and terms of service.

Ensure there are no syntax, import, or logic bugs.
