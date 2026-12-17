import asyncio
import os
import re
from typing import List, Tuple
from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    UserAlreadyParticipantError,
)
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

API_ID_RAW = os.getenv("API_ID", "").strip()
API_HASH = os.getenv("API_HASH", "").strip()
SESSION_NAME = os.getenv("SESSION_NAME", "userbot_session").strip() or "userbot_session"


def validate_config() -> Tuple[int, str]:
    if not API_ID_RAW.isdigit():
        raise ValueError("API_ID must be a valid integer in .env")
    if not API_HASH:
        raise ValueError("API_HASH is missing in .env")
    return int(API_ID_RAW), API_HASH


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


async def resolve_and_join_group(client: TelegramClient, raw_input: str):
    """Resolves the target group and joins it if the account is not already a member."""
    kind, parsed = parse_target_input(raw_input)

    if kind == "invite":
        invite_hash = str(parsed)
        try:
            updates = await client(ImportChatInviteRequest(invite_hash))
            if hasattr(updates, "chats") and updates.chats:
                return updates.chats[0]
            return await client.get_entity(f"https://t.me/+{invite_hash}")
        except UserAlreadyParticipantError:
            try:
                return await client.get_entity(f"https://t.me/+{invite_hash}")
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

    entity = await client.get_entity(parsed)

    if isinstance(entity, Channel):
        if getattr(entity, "left", False) or not getattr(entity, "broadcast", False):
            try:
                await client(JoinChannelRequest(entity))
            except UserAlreadyParticipantError:
                pass
            except FloodWaitError as exc:
                raise RuntimeError(
                    f"Flood wait triggered while joining channel/group: wait {exc.seconds}s."
                ) from exc
    elif isinstance(entity, Chat):
        if getattr(entity, "migrated_to", None):
            entity = await client.get_entity(entity.migrated_to)

    return entity


async def fetch_all_usernames(client: TelegramClient, entity) -> List[str]:
    """Fetches all member usernames from a group/channel with pagination and FloodWait handling."""
    usernames: List[str] = []
    seen_ids = set()

    if isinstance(entity, Channel):
        offset = 0
        limit = 200
        while True:
            try:
                result = await client(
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
        async for user in client.iter_participants(entity):
            if isinstance(user, User) and user.id not in seen_ids:
                seen_ids.add(user.id)
                if user.username:
                    usernames.append(f"@{user.username}")

    return usernames


async def fetch_admin_ids(client: TelegramClient, entity) -> List[int]:
    """Fetches numeric IDs of administrators in the target group/channel."""
    admin_ids: List[int] = []
    seen_ids = set()

    if isinstance(entity, Channel):
        offset = 0
        limit = 200
        while True:
            try:
                result = await client(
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
        full_chat = await client.get_participants(entity, aggressive=True)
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


async def collect_group_data(client: TelegramClient, raw_input: str) -> str:
    entity = await resolve_and_join_group(client, raw_input)
    usernames = await fetch_all_usernames(client, entity)
    admin_ids = await fetch_admin_ids(client, entity)

    members_output = format_chunks_of_100(usernames, chunk_size=100)
    admins_output = format_admin_ids(admin_ids)

    return f"{members_output}\n\n{admins_output}"


async def main() -> None:
    api_id, api_hash = validate_config()
    client = TelegramClient(SESSION_NAME, api_id, api_hash)

    await client.start()
    try:
        raw_input = input("Enter group invite link, @username, or chat ID (-100...): ").strip()
        output = await collect_group_data(client, raw_input)
        print("\n" + output)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
