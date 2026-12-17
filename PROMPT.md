Act as a senior Python developer specializing in Telegram automation and MTProto clients (Telethon).
Write a complete, production-ready, error-free Telegram userbot (account-based bot, NOT a standard Bot API bot) that collects group members and admins when given a group invite link, public username, or numeric chat ID (e.g., -1001234567890).

Core Requirements:
1. Input Handling:
   - Accept a group invite link (t.me/+... or joinchat/...), public @username / t.me/username, or numeric chat ID (normalize -100... / negative IDs properly).
   - If the user account is not already in the group, join it cleanly (handling invite links, already-joined errors, and FloodWait exceptions).

2. Member & Admin Extraction:
   - Fetch participants/members of the target group safely using proper pagination/rate-limit handling (FloodWaitError) and handle large groups gracefully.
   - Extract usernames (@username) for members who have a username and skip users without a username cleanly without breaking formatting.
   - Group member usernames into chunks of 100 per batch/message/section (e.g., 1-100, 101-200, etc.) so they can be easily copied or sent without hitting Telegram's message length limits.
   - Extract ONLY administrators and output ONLY their numeric IDs (one ID per line, clean and exact, with no extra profile clutter mixed into the admin ID list).

3. Code Quality & Reliability:
   - Use modern, non-deprecated async Python patterns and clear modular functions.
   - Include proper error handling for invalid links/IDs, private/restricted groups, missing permissions, network timeouts, and Telegram flood limits.
   - Do NOT hardcode API_ID, API_HASH, or phone/session credentials; load them cleanly from environment variables (.env).
   - Provide clear setup instructions (required packages in requirements.txt, how to run, how to authenticate session) and brief notes on Telegram's rate limits and terms of service.

Ensure there are no syntax, import, or logic bugs.
