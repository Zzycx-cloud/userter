import asyncio
import os
import re
import sys
from typing import List, Optional, Set, Tuple
from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.errors import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    UserAlreadyParticipantError,
)
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetParticipantsRequest, JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest
from telethon.tl.types import (
    Channel,
    ChannelParticipantsAdmins,
    ChannelParticipantsSearch,
    Chat,
    ChatParticipantAdmin,
    ChatParticipantCreator,
    User,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_ID_RAW = os.getenv("API_ID", "").strip()
API_HASH = os.getenv("API_HASH", "").strip()
SESSION_STRING = os.getenv("SESSION_STRING", "").strip()
SESSION_NAME = os.getenv("SESSION_NAME", "userbot_session").strip() or "userbot_session"
ALLOWED_USER_IDS_RAW = os.getenv("ALLOWED_USER_IDS", "").strip()
HOST = os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0"
PORT_RAW = os.getenv("PORT", "10000").strip()

TELEGRAM_MAX_MESSAGE_LEN = 4000
processing_lock = asyncio.Lock()


def validate_config() -> Tuple[int, str]:
    if not API_ID_RAW.isdigit():
        raise ValueError("API_ID must be a valid integer in environment variables or .env")
    if not API_HASH:
        raise ValueError("API_HASH is missing in environment variables or .env")
    return int(API_ID_RAW), API_HASH


def parse_allowed_user_ids() -> Set[int]:
    allowed: Set[int] = set()
    if not ALLOWED_USER_IDS_RAW:
        return allowed
    for part in ALLOWED_USER_IDS_RAW.split(","):
        cleaned = part.strip()
        if cleaned.lstrip("-").isdigit():
            allowed.add(int(cleaned))
    return allowed


def parse_target_input(raw_input: str) -> Tuple[str, object]:
    """Parses an invite hash, public username/URL, or numeric chat ID."""
    value = raw_input.strip()
    if not value:
        raise ValueError("Target group input cannot be empty.")

    plus_match = re.search(
        r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/\+([A-Za-z0-9_-]+)",
        value,
    )
    if plus_match:
        return "invite", plus_match.group(1)

    joinchat_match = re.search(
        r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/joinchat/([A-Za-z0-9_-]+)",
        value,
    )
    if joinchat_match:
        return "invite", joinchat_match.group(1)

    if re.fullmatch(r"-?\d+", value):
        return "id", int(value)

    url_user_match = re.search(
        r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/([A-Za-z0-9_]{5,})",
        value,
    )
    if url_user_match:
        return "username", url_user_match.group(1)

    if value.startswith("@"):
        username = value[1:].strip()
        if not username:
            raise ValueError("Username after '@' cannot be empty.")
        return "username", username

    if re.fullmatch(r"[A-Za-z0-9_]{5,}", value):
        return "username", value

    raise ValueError(f"Unrecognized group link, username, or ID format: {raw_input}")


async def resolve_and_join_group(user_client: TelegramClient, raw_input: str):
    """Resolves the target group and joins it if the user account is not already a member."""
    kind, parsed = parse_target_input(raw_input)

    if kind == "invite":
        invite_hash = str(parsed)
        try:
            updates = await user_client(ImportChatInviteRequest(invite_hash))
            if hasattr(updates, "chats") and updates.chats:
                return updates.chats[0]
            return await user_client.get_entity(f"https://t.me/+{invite_hash}")
        except UserAlreadyParticipantError:
            try:
                return await user_client.get_entity(f"https://t.me/+{invite_hash}")
            except Exception as exc:
                raise RuntimeError(
                    "Already a member of this private group, but could not resolve entity directly. "
                    "Try passing the numeric chat ID (-100...) instead."
                ) from exc
        except (InviteHashInvalidError, InviteHashExpiredError) as exc:
            raise RuntimeError("Invite link is invalid or expired.") from exc
        except FloodWaitError as exc:
            raise RuntimeError(
                f"Flood wait triggered while joining group: wait {exc.seconds}s."
            ) from exc

    entity = await user_client.get_entity(parsed)

    if isinstance(entity, Channel):
        if getattr(entity, "left", False) or not getattr(entity, "broadcast", False):
            try:
                await user_client(JoinChannelRequest(entity))
            except UserAlreadyParticipantError:
                pass
            except FloodWaitError as exc:
                raise RuntimeError(
                    f"Flood wait triggered while joining channel/group: wait {exc.seconds}s."
                ) from exc
    elif isinstance(entity, Chat):
        if getattr(entity, "migrated_to", None):
            entity = await user_client.get_entity(entity.migrated_to)

    return entity


async def fetch_all_usernames(user_client: TelegramClient, entity) -> List[str]:
    """Fetches all member usernames from a group/channel with pagination and FloodWait handling."""
    usernames: List[str] = []
    seen_ids = set()

    if isinstance(entity, Channel):
        offset = 0
        limit = 200
        while True:
            try:
                result = await user_client(
                    GetParticipantsRequest(
                        channel=entity,
                        filter=ChannelParticipantsSearch(""),
                        offset=offset,
                        limit=limit,
                        hash=0,
                    )
                )
            except FloodWaitError as exc:
                print(f"[FloodWait] Sleeping for {exc.seconds} seconds while fetching members...")
                await asyncio.sleep(exc.seconds + 1)
                continue
            except ChatAdminRequiredError as exc:
                raise RuntimeError("Admin or required permissions needed to list participants.") from exc
            except ChannelPrivateError as exc:
                raise RuntimeError("Cannot access participants: group/channel is private or restricted.") from exc

            if not result.users:
                break

            new_in_batch = 0
            for user in result.users:
                if isinstance(user, User) and user.id not in seen_ids:
                    seen_ids.add(user.id)
                    new_in_batch += 1
                    if user.username:
                        usernames.append(f"@{user.username}")

            if new_in_batch == 0 or len(result.users) < limit:
                break

            offset += len(result.users)
    else:
        async for user in user_client.iter_participants(entity):
            if isinstance(user, User) and user.id not in seen_ids:
                seen_ids.add(user.id)
                if user.username:
                    usernames.append(f"@{user.username}")

    return usernames


async def fetch_admin_ids(user_client: TelegramClient, entity) -> List[int]:
    """Fetches numeric IDs of administrators in the target group/channel."""
    admin_ids: List[int] = []
    seen_ids = set()

    if isinstance(entity, Channel):
        offset = 0
        limit = 200
        while True:
            try:
                result = await user_client(
                    GetParticipantsRequest(
                        channel=entity,
                        filter=ChannelParticipantsAdmins(),
                        offset=offset,
                        limit=limit,
                        hash=0,
                    )
                )
            except FloodWaitError as exc:
                print(f"[FloodWait] Sleeping for {exc.seconds} seconds while fetching admins...")
                await asyncio.sleep(exc.seconds + 1)
                continue
            except ChannelPrivateError as exc:
                raise RuntimeError("Cannot access admins: group/channel is private or restricted.") from exc

            if not result.users:
                break

            new_in_batch = 0
            for user in result.users:
                if isinstance(user, User) and user.id not in seen_ids:
                    seen_ids.add(user.id)
                    admin_ids.append(user.id)
                    new_in_batch += 1

            if new_in_batch == 0 or len(result.users) < limit:
                break

            offset += len(result.users)
    else:
        full_chat = await user_client.get_participants(entity, aggressive=True)
        for participant in full_chat:
            p_obj = getattr(participant, "participant", None)
            if isinstance(p_obj, (ChatParticipantCreator, ChatParticipantAdmin)):
                uid = getattr(participant, "id", None)
                if isinstance(uid, int) and uid not in seen_ids:
                    seen_ids.add(uid)
                    admin_ids.append(uid)

    return admin_ids


def format_chunks_of_100(usernames: List[str], chunk_size: int = 100) -> str:
    """Formats usernames into numbered ranges of 100 (1-100, 101-200, ...)."""
    if not usernames:
        return "No member usernames found."

    sections: List[str] = []
    total = len(usernames)
    for start in range(0, total, chunk_size):
        chunk = usernames[start : start + chunk_size]
        range_start = start + 1
        range_end = start + len(chunk)
        header = f"{range_start}-{range_end}"
        body = "\n".join(chunk)
        sections.append(f"{header}\n{body}")

    return "\n\n".join(sections)


def format_admin_ids(admin_ids: List[int]) -> str:
    """Formats administrator numeric IDs cleanly, one per line."""
    lines = ["adminlar id"] + [str(uid) for uid in admin_ids]
    return "\n".join(lines)


async def collect_group_data(user_client: TelegramClient, raw_input: str) -> str:
    entity = await resolve_and_join_group(user_client, raw_input)
    usernames = await fetch_all_usernames(user_client, entity)
    admin_ids = await fetch_admin_ids(user_client, entity)

    members_output = format_chunks_of_100(usernames, chunk_size=100)
    admins_output = format_admin_ids(admin_ids)

    return f"{members_output}\n\n{admins_output}"


def split_message_safely(text: str, max_len: int = TELEGRAM_MAX_MESSAGE_LEN) -> List[str]:
    """Splits output cleanly on blank lines or newlines to respect Telegram's 4096-char limit."""
    if len(text) <= max_len:
        return [text]

    chunks: List[str] = []
    current = ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= max_len:
            current = candidate
        else:
            if current:
                chunks.append(current)
                current = ""
            if len(block) <= max_len:
                current = block
            else:
                for line in block.split("\n"):
                    line_candidate = f"{current}\n{line}" if current else line
                    if len(line_candidate) <= max_len:
                        current = line_candidate
                    else:
                        if current:
                            chunks.append(current)
                        current = line[:max_len]

    if current:
        chunks.append(current)
    return chunks


async def send_output_to_event(event: events.NewMessage.Event, output: str) -> None:
    for part in split_message_safely(output):
        await event.reply(part)


def build_user_client(api_id: int, api_hash: str) -> TelegramClient:
    session = StringSession(SESSION_STRING) if SESSION_STRING else SESSION_NAME
    return TelegramClient(session, api_id, api_hash)


def build_bot_client(api_id: int, api_hash: str) -> TelegramClient:
    bot_session_name = f"{SESSION_NAME}_bot"
    return TelegramClient(bot_session_name, api_id, api_hash)


async def start_health_server() -> Optional[asyncio.AbstractServer]:
    """Starts a minimal asyncio HTTP health server for Render Web Service compatibility."""
    try:
        port = int(PORT_RAW)
    except ValueError:
        port = 10000

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.read(1024)
            body = b"OK"
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )
            writer.write(response)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(handle_client, HOST, port)
    print(f"[HealthServer] Listening on http://{HOST}:{port}")
    return server


def register_bot_handlers(
    bot_client: TelegramClient,
    user_client: TelegramClient,
    allowed_user_ids: Set[int],
) -> None:
    """Handles /start and group links/IDs sent directly to the BotFather bot."""

    @bot_client.on(events.NewMessage(pattern=r"^/start(?:@\w+)?$"))
    async def on_start(event: events.NewMessage.Event) -> None:
        sender_id = event.sender_id
        if allowed_user_ids and sender_id not in allowed_user_ids:
            await event.reply("You are not authorized to use this bot.")
            return

        await event.reply(
            "Assalomu alaykum! Guruh havolasini (t.me/+... yoki t.me/username), "
            "@username ni yoki chat ID (-100...) ni yuboring.\n"
            "Men guruh a’zolarini 100 tadan (1-100, 101-200...) va adminlarning ID sini chiqarib beraman."
        )

    @bot_client.on(events.NewMessage(incoming=True))
    async def on_bot_message(event: events.NewMessage.Event) -> None:
        text = (event.raw_text or "").strip()
        if not text or text.startswith("/start"):
            return

        sender_id = event.sender_id
        if allowed_user_ids and sender_id not in allowed_user_ids:
            await event.reply("You are not authorized to use this bot.")
            return

        try:
            parse_target_input(text)
        except ValueError:
            await event.reply(
                "Noto‘g‘ri format. Guruh havolasi (t.me/+...), @username yoki -100... ID yuboring."
            )
            return

        async with processing_lock:
            status_msg = await event.reply("Guruh ma’lumotlari yig‘ilmoqda, kuting...")
            try:
                output = await collect_group_data(user_client, text)
                print("\n" + output)
                await send_output_to_event(event, output)
            except Exception as exc:
                await event.reply(f"Xatolik: {exc}")
            finally:
                try:
                    await status_msg.delete()
                except Exception:
                    pass


def register_user_fallback_handler(
    user_client: TelegramClient,
    allowed_user_ids: Set[int],
) -> None:
    """Fallback listener on the user account (e.g. Saved Messages) when BOT_TOKEN is not set."""

    @user_client.on(events.NewMessage(incoming=True, outgoing=True))
    async def on_user_message(event: events.NewMessage.Event) -> None:
        text = (event.raw_text or "").strip()
        if not text:
            return

        if text.startswith("1-100") or text.startswith("No member usernames found.") or text.startswith("adminlar id"):
            return

        sender_id = event.sender_id
        if allowed_user_ids:
            if sender_id not in allowed_user_ids:
                return
        else:
            if not event.out:
                return

        try:
            parse_target_input(text)
        except ValueError:
            return

        async with processing_lock:
            status_msg = await event.reply("Guruh ma’lumotlari yig‘ilmoqda, kuting...")
            try:
                output = await collect_group_data(user_client, text)
                print("\n" + output)
                await send_output_to_event(event, output)
            except Exception as exc:
                await event.reply(f"Xatolik: {exc}")
            finally:
                try:
                    await status_msg.delete()
                except Exception:
                    pass


async def main() -> None:
    api_id, api_hash = validate_config()
    allowed_user_ids = parse_allowed_user_ids()

    if not SESSION_STRING and (not sys.stdin or not sys.stdin.isatty()):
        raise RuntimeError(
            "SESSION_STRING is required on headless/cloud servers where interactive phone/code login is unavailable."
        )

    health_server = await start_health_server()
    user_client = build_user_client(api_id, api_hash)
    bot_client: Optional[TelegramClient] = None

    try:
        await user_client.start()
        print("[Userbot] User session connected.")

        if BOT_TOKEN:
            bot_client = build_bot_client(api_id, api_hash)
            register_bot_handlers(bot_client, user_client, allowed_user_ids)
            await bot_client.start(bot_token=BOT_TOKEN)
            print("[Bot] BotFather bot started. Send /start or a group link/ID in the bot chat.")
            await bot_client.run_until_disconnected()
        else:
            register_user_fallback_handler(user_client, allowed_user_ids)
            print("[Userbot] BOT_TOKEN not set. Send a group link/ID in Saved Messages.")
            await user_client.run_until_disconnected()
    finally:
        if bot_client is not None:
            await bot_client.disconnect()
        await user_client.disconnect()
        if health_server is not None:
            health_server.close()
            await health_server.wait_closed()


if __name__ == "__main__":
    asyncio.run(main())
