"""Telethon account manager: independent clients, reconnect, lookup and group checks."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from telethon import TelegramClient, errors, types
from telethon import utils as tl_utils
from telethon.sessions import StringSession
from telethon.tl.functions.messages import CheckChatInviteRequest, GetFullChatRequest
from telethon.tl.types import ChannelParticipantsAdmins

from config import Settings
from database import Database
from utils.crypto import SessionCipher
from utils.logger import get_logger
from utils.time_utils import from_iso, iso_after, utcnow
from utils.validators import GroupReference

ACCOUNT_LEVEL_ERRORS = (
    errors.UserDeactivatedBanError,
    errors.UserDeactivatedError,
    errors.AuthKeyUnregisteredError,
    errors.SessionRevokedError,
    errors.AuthKeyDuplicatedError,
    errors.SessionExpiredError,
    errors.AuthKeyError,
)


def is_account_limit_error(exc: BaseException) -> bool:
    """True for errors that must stop using the account (limits/restrictions)."""
    return isinstance(exc, (errors.FloodWaitError, errors.PeerFloodError) + ACCOUNT_LEVEL_ERRORS)


class UserbotError(Exception):
    """Base error for userbot operations."""


class GroupReferenceError(UserbotError):
    """The supplied group reference is invalid or cannot be resolved."""


class GroupAccessError(UserbotError):
    """No connected account can access the group as an active member."""

    def __init__(self, message: str, details: list["AccountGroupAccess"] | None = None) -> None:
        super().__init__(message)
        self.details = details or []


class AccountUnavailableError(UserbotError):
    """The specific account has no live connected client."""


class IdentifierNotFound(UserbotError):
    """Telegram could not resolve the username/ID."""


class IdentifierNotUser(UserbotError):
    """The identifier belongs to a bot, channel, group or deleted account."""


@dataclass(slots=True)
class AccountGroupAccess:
    account_id: int
    label: str
    ok: bool
    role: str | None = None
    error: str | None = None


@dataclass(slots=True)
class GroupInfo:
    chat_id: int
    title: str
    username: str | None
    chat_type: str
    access_account_ids: list[int]
    access_details: list[AccountGroupAccess] = field(default_factory=list)


@dataclass(slots=True)
class LookupAttempt:
    user_id: int
    username: str | None
    first_name: str | None
    display_name: str
    in_group: bool | None
    membership_note: str | None
    account_id: int


def account_label(row: Any) -> str:
    """A safe display label: never includes phone numbers or session data."""
    account_id = int(row["id"])
    first_name = (row["first_name"] or "").strip() if "first_name" in row.keys() else ""
    username = (row["username"] or "").strip() if "username" in row.keys() else ""
    base = first_name or "Akkaunt"
    if username:
        return f"#{account_id} {base} (@{username})"
    return f"#{account_id} {base}"


def _full_name(entity: types.User) -> str:
    parts = [part for part in (entity.first_name, entity.last_name) if part]
    if parts:
        return " ".join(parts)
    if entity.username:
        return f"@{entity.username}"
    return str(entity.id)


class AccountManager:
    """Owns all live Telethon clients. Each account is isolated behind its own lock."""

    def __init__(self, db: Database, cipher: SessionCipher, settings: Settings) -> None:
        self.db = db
        self.cipher = cipher
        self.settings = settings
        self.logger = get_logger("userbot")
        self._clients: dict[int, TelegramClient] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._pending_clients: dict[str, TelegramClient] = {}
        self._group_cache: dict[tuple[int, int], Any] = {}
        self._failures: dict[int, int] = {}
        self._next_retry: dict[int, float] = {}
        self._closing = False

    # ----------------------------------------------------------- lifecycle

    def _make_client(self, session_string: str) -> TelegramClient:
        return TelegramClient(
            StringSession(session_string),
            self.settings.api_id,
            self.settings.api_hash,
            device_model="Koda Collector",
            system_version="1.0",
            app_version="1.0",
            connection_retries=3,
            request_retries=3,
            retry_delay=2,
            timeout=20,
            auto_reconnect=True,
            receive_updates=False,
            flood_sleep_threshold=0,
            entity_cache_limit=500,
        )

    def make_login_client(self) -> TelegramClient:
        return self._make_client("")

    def make_client_from_session(self, session_string: str) -> TelegramClient:
        return self._make_client(session_string)

    def _lock(self, account_id: int) -> asyncio.Lock:
        lock = self._locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[account_id] = lock
        return lock

    async def _safe_disconnect(self, client: TelegramClient | None) -> None:
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception as exc:
            self.logger.debug("Telethon client disconnect failed: %s", type(exc).__name__)

    def _clear_group_cache(self, account_id: int) -> None:
        for key in [key for key in self._group_cache if key[0] == account_id]:
            self._group_cache.pop(key, None)

    async def initialize(self) -> None:
        rows = await self.db.list_accounts()
        if not rows:
            return
        semaphore = asyncio.Semaphore(5)

        async def worker(account_id: int) -> None:
            async with semaphore:
                try:
                    await self.connect_account(account_id)
                except Exception as exc:  # isolation between accounts
                    self.logger.error("Account id=%s init failed: %s", account_id, type(exc).__name__)

        await asyncio.gather(*(worker(int(row["id"])) for row in rows), return_exceptions=True)

    async def connect_account(self, account_id: int) -> bool:
        async with self._lock(account_id):
            return await self._connect_unlocked(account_id)

    async def _connect_unlocked(self, account_id: int, *, force: bool = False) -> bool:
        if self._closing:
            return False
        row = await self.db.get_account(account_id)
        if row is None:
            old = self._clients.pop(account_id, None)
            await self._safe_disconnect(old)
            return False

        old = self._clients.pop(account_id, None)
        await self._safe_disconnect(old)
        self._clear_group_cache(account_id)
        if row["permission_status"] != "active":
            await self.db.set_account_status(
                account_id,
                "disconnected",
                last_error="Foydalanuvchining botdan foydalanish ruxsati faol emas.",
            )
            return False
        if row["manual_disconnect"] and not force:
            return False
        flood_until = from_iso(row["flood_until"])
        if flood_until is not None and flood_until > utcnow():
            return False

        try:
            session_string = self.cipher.decrypt(row["session_enc"])
        except ValueError:
            await self.db.set_account_status(
                account_id, "error", last_error="Session shifrini ochib bo‘lmadi. Akkauntni qayta ulang."
            )
            self.logger.error("Account id=%s session decryption failed", account_id)
            return False

        client = self._make_client(session_string)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await self._safe_disconnect(client)
                await self.db.set_account_status(
                    account_id, "disconnected", last_error="Session yaroqsiz yoki bekor qilingan. Qayta ulang."
                )
                self.logger.warning("Account id=%s is not authorized", account_id)
                return False
            me = await client.get_me()
            if not isinstance(me, types.User) or me.bot:
                await self._safe_disconnect(client)
                await self.db.set_account_status(
                    account_id, "disconnected", last_error="Bu akkaunt bot hisoblanadi va userbot uchun yaroqsiz."
                )
                return False
            self._clients[account_id] = client
            await self.db.set_account_status(
                account_id,
                "active",
                last_error=None,
                flood_until=None,
                username=me.username,
                first_name=me.first_name,
                update_identity=True,
            )
            self._failures.pop(account_id, None)
            self._next_retry.pop(account_id, None)
            self.logger.info("Account id=%s connected as @%s", account_id, me.username or me.id)
            return True
        except errors.FloodWaitError as exc:
            await self._safe_disconnect(client)
            await self._mark_flood(account_id, int(exc.seconds), "ulanish")
            return False
        except ACCOUNT_LEVEL_ERRORS as exc:
            await self._safe_disconnect(client)
            status = "disconnected" if isinstance(
                exc, (errors.AuthKeyUnregisteredError, errors.SessionRevokedError, errors.SessionExpiredError)
            ) else "restricted"
            await self.db.set_account_status(account_id, status, last_error=f"Akkaunt holati: {type(exc).__name__}")
            self.logger.warning("Account id=%s authorization problem: %s", account_id, type(exc).__name__)
            return False
        except errors.RPCError as exc:
            await self._safe_disconnect(client)
            await self.db.set_account_status(account_id, "error", last_error=f"Telegram xatosi: {type(exc).__name__}")
            self.logger.warning("Account id=%s connect RPC error: %s", account_id, type(exc).__name__)
            return False
        except (OSError, asyncio.TimeoutError, ConnectionError):
            await self._safe_disconnect(client)
            await self.db.set_account_status(account_id, "error", last_error="Tarmoqqa ulanib bo‘lmadi.")
            self.logger.warning("Account id=%s network error during connect", account_id)
            return False
        except Exception as exc:
            await self._safe_disconnect(client)
            await self.db.set_account_status(account_id, "error", last_error="Kutilmagan ulanish xatosi.")
            self.logger.error("Account id=%s unexpected connect error: %s", account_id, type(exc).__name__)
            return False

    async def reconnect_account(self, account_id: int) -> Any:
        async with self._lock(account_id):
            await self._connect_unlocked(account_id, force=True)
        return await self.db.get_account(account_id)

    async def adopt_client(self, account_id: int, client: TelegramClient, me: types.User) -> None:
        """Use a freshly authorized login client as the live account client."""
        async with self._lock(account_id):
            row = await self.db.get_account(account_id)
            if row is None or row["permission_status"] != "active":
                await self._safe_disconnect(client)
                if row is not None:
                    await self.db.set_account_status(
                        account_id,
                        "disconnected",
                        last_error="Foydalanuvchining botdan foydalanish ruxsati faol emas.",
                    )
                raise AccountUnavailableError("Botdan foydalanish ruxsati faol emas.")
            old = self._clients.pop(account_id, None)
            if old is not None and old is not client:
                await self._safe_disconnect(old)
            self._clients[account_id] = client
            self._clear_group_cache(account_id)
            self._failures.pop(account_id, None)
            self._next_retry.pop(account_id, None)
            await self.db.set_account_status(
                account_id,
                "active",
                last_error=None,
                flood_until=None,
                username=me.username,
                first_name=me.first_name,
                update_identity=True,
            )
            self.logger.info("Account id=%s authorized as @%s", account_id, me.username or me.id)

    async def check_account(self, account_id: int) -> Any:
        async with self._lock(account_id):
            row = await self.db.get_account(account_id)
            if row is None:
                return None
            if row["permission_status"] != "active":
                client = self._clients.pop(account_id, None)
                await self._safe_disconnect(client)
                self._clear_group_cache(account_id)
                await self.db.set_account_status(
                    account_id,
                    "disconnected",
                    last_error="Foydalanuvchining botdan foydalanish ruxsati faol emas.",
                )
                return await self.db.get_account(account_id)
            if row["manual_disconnect"]:
                return row
            client = self._clients.get(account_id)
            if client is None or not client.is_connected():
                await self._connect_unlocked(account_id)
                return await self.db.get_account(account_id)
            try:
                authorized = await client.is_user_authorized()
                if not authorized:
                    self._clients.pop(account_id, None)
                    await self._safe_disconnect(client)
                    self._clear_group_cache(account_id)
                    await self.db.set_account_status(
                        account_id, "disconnected", last_error="Session yaroqsiz. Akkauntni qayta ulang."
                    )
                    return await self.db.get_account(account_id)
                me = await client.get_me()
                await self.db.set_account_status(
                    account_id,
                    "active",
                    last_error=None,
                    flood_until=None,
                    username=me.username,
                    first_name=me.first_name,
                    update_identity=True,
                )
                self._failures.pop(account_id, None)
                self._next_retry.pop(account_id, None)
            except errors.FloodWaitError as exc:
                await self._mark_flood(account_id, int(exc.seconds), "holat tekshiruvi")
            except ACCOUNT_LEVEL_ERRORS as exc:
                self._clients.pop(account_id, None)
                await self._safe_disconnect(client)
                self._clear_group_cache(account_id)
                status = "disconnected" if isinstance(
                    exc, (errors.AuthKeyUnregisteredError, errors.SessionRevokedError, errors.SessionExpiredError)
                ) else "restricted"
                await self.db.set_account_status(account_id, status, last_error=f"Akkaunt holati: {type(exc).__name__}")
            except errors.RPCError as exc:
                await self.db.set_account_status(account_id, "error", last_error=f"Telegram xatosi: {type(exc).__name__}")
            except (OSError, asyncio.TimeoutError, ConnectionError):
                self._clients.pop(account_id, None)
                await self._safe_disconnect(client)
                await self.db.set_account_status(account_id, "error", last_error="Tarmoq bilan aloqa yo‘q.")
            return await self.db.get_account(account_id)

    async def check_all_accounts(self) -> None:
        rows = await self.db.list_accounts()
        for row in rows:
            if self._closing:
                return
            try:
                await self.check_account(int(row["id"]))
            except Exception as exc:
                self.logger.error("Account id=%s check failed: %s", row["id"], type(exc).__name__)

    async def delete_account(self, account_id: int) -> bool:
        async with self._lock(account_id):
            client = self._clients.pop(account_id, None)
            await self._safe_disconnect(client)
            self._clear_group_cache(account_id)
            self._failures.pop(account_id, None)
            self._next_retry.pop(account_id, None)
            deleted = await self.db.delete_account(account_id)
            if deleted:
                self.logger.info("Account id=%s deleted", account_id)
            return deleted

    async def disconnect_account(
        self,
        account_id: int,
        *,
        reason: str,
        manual: bool = False,
    ) -> bool:
        async with self._lock(account_id):
            row = await self.db.get_account(account_id)
            if row is None:
                return False
            client = self._clients.pop(account_id, None)
            await self._safe_disconnect(client)
            self._clear_group_cache(account_id)
            self._failures.pop(account_id, None)
            self._next_retry.pop(account_id, None)
            await self.db.set_account_status(
                account_id,
                "disconnected",
                last_error=reason,
                flood_until=row["flood_until"],
                manual_disconnect=manual if manual else None,
            )
            return True

    async def disconnect_owner(self, owner_id: int, *, reason: str) -> int:
        disconnected = 0
        for row in await self.db.list_accounts(owner_id=int(owner_id)):
            if await self.disconnect_account(int(row["id"]), reason=reason):
                disconnected += 1
        for row in await self.db.list_pending_logins_for_owner(int(owner_id)):
            login_id = str(row["login_id"])
            await self.pop_pending_client(login_id, disconnect=True)
            await self.db.delete_pending_login(login_id)
        return disconnected

    async def shutdown(self) -> None:
        self._closing = True
        pending = list(self._pending_clients.values())
        self._pending_clients.clear()
        for client in pending:
            await self._safe_disconnect(client)

        for account_id, client in list(self._clients.items()):
            try:
                row = await self.db.get_account(account_id)
            except Exception as exc:
                row = None
                self.logger.warning(
                    "Account id=%s shutdown state lookup failed: %s",
                    account_id,
                    type(exc).__name__,
                )
            if row is not None and row["status"] == "active":
                try:
                    await self.db.set_account_status(
                        account_id, "disconnected", last_error="Bot to‘xtatildi; qayta ishga tushganda ulanadi."
                    )
                except Exception as exc:
                    self.logger.warning("Account id=%s shutdown status update failed: %s", account_id, type(exc).__name__)
            self._clients.pop(account_id, None)
            await self._safe_disconnect(client)
        self._group_cache.clear()

    # ------------------------------------------------------ pending logins

    async def discard_client(self, client: TelegramClient | None) -> None:
        await self._safe_disconnect(client)

    def put_pending_client(self, login_id: str, client: TelegramClient) -> None:
        old = self._pending_clients.pop(login_id, None)
        if old is not None and old is not client:
            asyncio.create_task(self._safe_disconnect(old))
        self._pending_clients[login_id] = client

    def get_pending_client(self, login_id: str) -> TelegramClient | None:
        return self._pending_clients.get(login_id)

    async def pop_pending_client(self, login_id: str, disconnect: bool = True) -> TelegramClient | None:
        client = self._pending_clients.pop(login_id, None)
        if client is not None and disconnect:
            await self._safe_disconnect(client)
        return client

    # -------------------------------------------------------- failure marks

    async def _mark_flood(self, account_id: int, seconds: int, context: str) -> None:
        wait_seconds = max(1, int(seconds))
        until = iso_after(wait_seconds)
        client = self._clients.pop(account_id, None)
        await self._safe_disconnect(client)
        self._clear_group_cache(account_id)
        await self.db.set_account_status(
            account_id,
            "flood_wait",
            last_error=f"FloodWait: {wait_seconds} soniya ({context}).",
            flood_until=until,
        )
        await self.db.add_log(
            "WARNING",
            "telegram",
            f"Akkaunt #{account_id}: FloodWait {wait_seconds}s ({context}). Boshqa akkauntlar ishlatiladi.",
            None,
        )
        self.logger.warning("Account id=%s FloodWait %ss (%s)", account_id, wait_seconds, context)

    async def handle_account_failure(self, account_id: int, exc: BaseException) -> str:
        """Apply account-level Telegram restrictions. Never bypasses limits."""
        if isinstance(exc, errors.FloodWaitError):
            async with self._lock(account_id):
                await self._mark_flood(account_id, int(exc.seconds), "so‘rov")
            return "flood_wait"

        if isinstance(exc, errors.PeerFloodError):
            async with self._lock(account_id):
                await self._restricted_locked(account_id, "PeerFlood: akkaunt vaqtincha cheklangan.")
            return "restricted"

        if isinstance(exc, ACCOUNT_LEVEL_ERRORS):
            async with self._lock(account_id):
                status = "disconnected" if isinstance(
                    exc, (errors.AuthKeyUnregisteredError, errors.SessionRevokedError, errors.SessionExpiredError)
                ) else "restricted"
                client = self._clients.pop(account_id, None)
                await self._safe_disconnect(client)
                self._clear_group_cache(account_id)
                await self.db.set_account_status(
                    account_id, status, last_error=f"Akkaunt cheklandi: {type(exc).__name__}"
                )
                await self.db.add_log(
                    "ERROR", "telegram", f"Akkaunt #{account_id} cheklandi: {type(exc).__name__}.", None
                )
            return "restricted"
        return "error"

    async def _restricted_locked(self, account_id: int, message: str) -> None:
        client = self._clients.pop(account_id, None)
        await self._safe_disconnect(client)
        self._clear_group_cache(account_id)
        await self.db.set_account_status(account_id, "restricted", last_error=message)
        await self.db.add_log("ERROR", "telegram", f"Akkaunt #{account_id}: {message}", None)
        self.logger.warning("Account id=%s restricted: %s", account_id, message)

    # ---------------------------------------------------------- availability

    async def get_available_clients(self, account_ids: list[int] | None = None) -> list[tuple[Any, TelegramClient]]:
        allowed = set(int(item) for item in account_ids) if account_ids is not None else None
        rows = await self.db.list_accounts()
        result: list[tuple[Any, TelegramClient]] = []
        for row in rows:
            account_id = int(row["id"])
            if allowed is not None and account_id not in allowed:
                continue
            if row["status"] != "active" or row["permission_status"] != "active":
                continue
            client = self._clients.get(account_id)
            if client is not None and client.is_connected():
                result.append((row, client))
        return result

    def is_client_live(self, account_id: int) -> bool:
        client = self._clients.get(int(account_id))
        return bool(client is not None and client.is_connected())

    # ------------------------------------------------------------- lookup

    async def lookup_identifier(
        self,
        account_id: int,
        *,
        kind: str,
        value: int | str,
        group_chat_id: int,
        group_username: str | None,
        check_membership: bool,
    ) -> LookupAttempt:
        """Resolve one identifier and optionally check membership using the same account."""
        account = await self.db.get_account(int(account_id))
        if account is None or account["permission_status"] != "active":
            raise AccountUnavailableError("Bu shaxsiy session uchun ruxsat faol emas.")
        await self.db.touch_user_activity(int(account["user_id"]))
        async with self._lock(account_id):
            account = await self.db.get_account(int(account_id))
            if account is None or account["permission_status"] != "active":
                raise AccountUnavailableError("Bu shaxsiy session uchun ruxsat faol emas.")
            client = self._clients.get(account_id)
            if client is None or not client.is_connected():
                raise AccountUnavailableError("Akkaunt ulanmagan.")
            entity = await self._resolve_user_locked(client, kind, value)
            in_group: bool | None = None
            membership_note: str | None = None
            if check_membership:
                try:
                    group_entity = await self._resolve_group_entity_locked(
                        account_id, client, group_chat_id, group_username
                    )
                    permissions = await client.get_permissions(group_entity, entity)
                    in_group = not (permissions.has_left or permissions.is_banned)
                    if not in_group:
                        membership_note = "Guruhning faol a’zosi emas."
                except errors.UserNotParticipantError:
                    in_group = False
                    membership_note = "Guruh a’zosi emas."
                except errors.FloodWaitError:
                    raise
                except errors.PeerFloodError:
                    raise
                except ACCOUNT_LEVEL_ERRORS:
                    raise
                except (errors.ChannelPrivateError, errors.ChannelInvalidError, GroupReferenceError, ValueError):
                    in_group = None
                    membership_note = "Guruhga kirish yo‘q yoki guruh topilmadi."
                except errors.RPCError as exc:
                    in_group = None
                    membership_note = f"A’zolikni tekshirib bo‘lmadi ({type(exc).__name__})."
            return LookupAttempt(
                user_id=int(entity.id),
                username=entity.username,
                first_name=entity.first_name,
                display_name=_full_name(entity),
                in_group=in_group,
                membership_note=membership_note,
                account_id=account_id,
            )

    async def scan_chat_history(
        self,
        account_id: int,
        *,
        group_chat_id: int,
        cursor_message_id: int,
        on_total: Callable[[int], Awaitable[None]],
        on_admins: Callable[[list[int]], Awaitable[None]],
        on_batch: Callable[[list[dict[str, Any]], int, int, int], Awaitable[None]],
        should_cancel: Callable[[], Awaitable[bool]],
        batch_size: int = 100,
    ) -> None:
        """Page visible chat history using exactly one authorized user's session."""
        try:
            async with self._lock(account_id):
                account = await self.db.get_account(int(account_id))
                if account is None or account["permission_status"] != "active":
                    raise AccountUnavailableError("Bu shaxsiy session uchun ruxsat faol emas.")
                client = self._clients.get(int(account_id))
                if client is None or not client.is_connected():
                    raise AccountUnavailableError("Shaxsiy Telegram session ulanmagan.")
                await self.db.touch_user_activity(int(account["user_id"]))

                entity, _ = await self._resolve_and_check_group_locked(
                    int(account_id), client, int(group_chat_id), None
                )
                if isinstance(entity, types.Channel) and not getattr(entity, "megagroup", False):
                    raise GroupReferenceError("Chat Analyzer faqat guruh va superguruhlarni tahlil qiladi.")
                total_messages = await client.get_messages(entity, limit=1)
                await on_total(max(0, int(getattr(total_messages, "total", 0) or 0)))

                if isinstance(entity, types.Channel):
                    admin_batch: list[int] = []
                    async for participant in client.iter_participants(
                        entity,
                        filter=ChannelParticipantsAdmins(),
                        limit=None,
                    ):
                        if (
                            isinstance(participant, types.User)
                            and not participant.bot
                            and not participant.deleted
                        ):
                            admin_batch.append(int(participant.id))
                            if len(admin_batch) >= batch_size:
                                await on_admins(admin_batch)
                                admin_batch = []
                    if admin_batch:
                        await on_admins(admin_batch)
                elif isinstance(entity, types.Chat):
                    full_chat = await client(GetFullChatRequest(int(entity.id)))
                    full = getattr(full_chat, "full_chat", None)
                    participants = getattr(full, "participants", None)
                    users = {
                        int(user.id): user
                        for user in getattr(full_chat, "users", [])
                        if isinstance(user, types.User)
                    }
                    admin_batch = []
                    for participant in getattr(participants, "participants", []):
                        if isinstance(
                            participant,
                            (types.ChatParticipantAdmin, types.ChatParticipantCreator),
                        ):
                            user_id = int(participant.user_id)
                            user = users.get(user_id)
                            if user is not None and not user.bot and not user.deleted:
                                admin_batch.append(user_id)
                    if admin_batch:
                        await on_admins(admin_batch)

                batch: list[dict[str, Any]] = []
                sender_cache: dict[int, types.User | None] = {}
                scanned = 0
                unidentified = 0
                cursor = int(cursor_message_id)
                wait_time = max(1.0, float(self.settings.request_delay))
                async for message in client.iter_messages(
                    entity,
                    limit=None,
                    max_id=cursor if cursor > 0 else 0,
                    wait_time=wait_time,
                ):
                    message_id = int(getattr(message, "id", 0) or 0)
                    if message_id <= 0:
                        continue
                    cursor = message_id
                    scanned += 1
                    sender_id = getattr(message, "sender_id", None)
                    if sender_id is not None:
                        sender_id = int(sender_id)
                        if sender_id not in sender_cache:
                            sender: Any = getattr(message, "sender", None)
                            if not isinstance(sender, types.User):
                                try:
                                    sender = await message.get_sender()
                                except (errors.FloodWaitError, errors.PeerFloodError, *ACCOUNT_LEVEL_ERRORS):
                                    raise
                                except errors.RPCError:
                                    sender = None
                                except (OSError, asyncio.TimeoutError, ConnectionError):
                                    sender = None
                            sender_cache[sender_id] = (
                                sender
                                if isinstance(sender, types.User)
                                and int(sender.id) == sender_id
                                and not sender.bot
                                and not sender.deleted
                                else None
                            )
                        sender = sender_cache[sender_id]
                        if sender is None:
                            unidentified += 1
                        else:
                            name_parts = [
                                part for part in (sender.first_name, sender.last_name) if part
                            ]
                            display_name = " ".join(name_parts) or (
                                f"@{sender.username}" if sender.username else str(sender.id)
                            )
                            batch.append(
                                {
                                    "telegram_id": int(sender.id),
                                    "username": sender.username,
                                    "display_name": display_name,
                                    "message_id": message_id,
                                }
                            )

                    if scanned % batch_size == 0:
                        await on_batch(batch, cursor, batch_size, unidentified)
                        batch = []
                        sender_cache.clear()
                        unidentified = 0
                        if await should_cancel():
                            return

                if batch or scanned % batch_size or unidentified:
                    await on_batch(
                        batch,
                        cursor,
                        scanned % batch_size,
                        unidentified,
                    )
        except (errors.FloodWaitError, errors.PeerFloodError, *ACCOUNT_LEVEL_ERRORS) as exc:
            await self.handle_account_failure(int(account_id), exc)
            raise

    async def _resolve_user_locked(self, client: TelegramClient, kind: str, value: int | str) -> types.User:
        try:
            if kind == "username":
                entity = await client.get_entity(str(value))
            elif kind == "id":
                entity = await client.get_entity(int(value))
            else:
                raise IdentifierNotFound("Noto‘g‘ri identifikator turi.")
        except (errors.UserIdInvalidError, errors.PeerIdInvalidError):
            if kind == "id":
                raise IdentifierNotFound("ID ushbu akkaunt orqali aniqlanmadi.") from None
            raise IdentifierNotFound("Foydalanuvchi topilmadi.") from None
        except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError):
            raise IdentifierNotFound("Topilmadi.") from None
        except ValueError:
            if kind == "id":
                raise IdentifierNotFound("ID bo‘yicha aniqlanmadi.") from None
            raise IdentifierNotFound("Username topilmadi.") from None
        if not isinstance(entity, types.User) or getattr(entity, "deleted", False):
            raise IdentifierNotFound("Foydalanuvchi topilmadi.")
        if getattr(entity, "bot", False):
            raise IdentifierNotUser("Bu identifikator bot akkauntga tegishli.")
        return entity

    # -------------------------------------------------------------- groups

    @staticmethod
    def _is_group_entity(entity: Any) -> bool:
        return isinstance(entity, (types.Channel, types.Chat)) and not isinstance(entity, types.User)

    async def _resolve_group_entity_locked(
        self,
        account_id: int,
        client: TelegramClient,
        chat_id: int,
        username: str | None,
    ) -> Any:
        cache_key = (account_id, int(chat_id))
        cached = self._group_cache.get(cache_key)
        if cached is not None:
            return cached

        # Expected cache misses fall through to the next Telegram resolution strategy.
        if username:
            try:
                entity = await client.get_entity(username)
                if self._is_group_entity(entity):
                    self._group_cache[cache_key] = entity
                    return entity
            except errors.FloodWaitError:
                raise
            except (
                errors.UsernameNotOccupiedError,
                errors.UsernameInvalidError,
                errors.ChannelPrivateError,
                errors.ChannelInvalidError,
                ValueError,
            ):
                pass

        try:
            entity = await client.get_entity(int(chat_id))
            if self._is_group_entity(entity):
                self._group_cache[cache_key] = entity
                return entity
        except errors.FloodWaitError:
            raise
        except (errors.ChannelPrivateError, errors.ChannelInvalidError, ValueError):
            pass

        try:
            async for dialog in client.iter_dialogs():
                entity = dialog.entity
                if not self._is_group_entity(entity):
                    continue
                try:
                    if int(tl_utils.get_peer_id(entity)) == int(chat_id):
                        self._group_cache[cache_key] = entity
                        return entity
                except (TypeError, ValueError):
                    continue
        except errors.FloodWaitError:
            raise
        except (errors.ChannelPrivateError, errors.ChannelInvalidError, ValueError):
            pass

        raise GroupReferenceError("Guruh topilmadi yoki akkaunt unga kira olmaydi.")

    async def _resolve_group_reference_locked(
        self, account_id: int, client: TelegramClient, reference: GroupReference
    ) -> Any:
        if reference.kind == "invite":
            try:
                invite = await client(CheckChatInviteRequest(str(reference.value)))
            except (errors.InviteHashExpiredError, errors.InviteHashInvalidError):
                raise GroupReferenceError("Taklif havolasi yaroqsiz yoki muddati tugagan.") from None
            if isinstance(invite, types.ChatInviteAlready):
                entity = invite.chat
                if not self._is_group_entity(entity):
                    raise GroupReferenceError("Havola guruh yoki kanalga tegishli emas.")
                self._group_cache[(account_id, int(tl_utils.get_peer_id(entity)))] = entity
                return entity
            # ChatInvite / ChatInvitePeek means this account is not a member. Never auto-join.
            raise GroupAccessError(
                "Akkaunt bu shaxsiy havola orqali guruhga a’zo emas. Avtomatik qo‘shilish o‘chirilgan."
            )

        if reference.kind == "username":
            try:
                entity = await client.get_entity(str(reference.value))
            except errors.FloodWaitError:
                raise
            except (ValueError, errors.UsernameNotOccupiedError, errors.UsernameInvalidError):
                raise GroupReferenceError("Guruh topilmadi yoki akkaunt unga kira olmaydi.") from None
            if not self._is_group_entity(entity):
                raise GroupReferenceError("Bu manzil foydalanuvchi yoki botga tegishli, guruhga emas.")
            self._group_cache[(account_id, int(tl_utils.get_peer_id(entity)))] = entity
            return entity

        if reference.kind == "id":
            return await self._resolve_group_entity_locked(account_id, client, int(reference.value), None)

        raise GroupReferenceError("Guruh manzili noto‘g‘ri.")

    async def _resolve_and_check_group_locked(
        self, account_id: int, client: TelegramClient, reference: GroupReference
    ) -> tuple[Any, str]:
        entity = await self._resolve_group_reference_locked(account_id, client, reference)
        try:
            permissions = await client.get_permissions(entity, "me")
        except errors.UserNotParticipantError:
            raise GroupAccessError("Akkaunt guruh a’zosi emas.") from None
        if permissions.has_left:
            raise GroupAccessError("Akkaunt guruhdan chiqib ketgan.")
        if permissions.is_banned:
            raise GroupAccessError("Akkaunt guruhda cheklangan (ban).")
        role = "creator" if permissions.is_creator else "admin" if permissions.is_admin else "member"
        return entity, role

    async def validate_group(
        self,
        reference: GroupReference,
        account_ids: list[int] | None = None,
    ) -> GroupInfo:
        allowed_ids = set(int(item) for item in account_ids) if account_ids is not None else None
        rows = await self.db.list_accounts()
        details: list[AccountGroupAccess] = []
        chosen_entity: Any = None
        accessible_ids: list[int] = []

        for row in rows:
            account_id = int(row["id"])
            if allowed_ids is not None and account_id not in allowed_ids:
                continue
            label = account_label(row)
            client = self._clients.get(account_id)
            if (
                row["permission_status"] != "active"
                or row["status"] != "active"
                or client is None
                or not client.is_connected()
            ):
                details.append(AccountGroupAccess(account_id, label, False, error="Akkaunt faol emas."))
                continue
            try:
                await self.db.touch_user_activity(int(row["user_id"]))
                async with self._lock(account_id):
                    live_client = self._clients.get(account_id)
                    if live_client is None or not live_client.is_connected():
                        raise AccountUnavailableError("Akkaunt ulanmagan.")
                    entity, role = await self._resolve_and_check_group_locked(account_id, live_client, reference)
                accessible_ids.append(account_id)
                details.append(AccountGroupAccess(account_id, label, True, role=role))
                if chosen_entity is None:
                    chosen_entity = entity
            except errors.FloodWaitError as exc:
                await self.handle_account_failure(account_id, exc)
                details.append(AccountGroupAccess(account_id, label, False, error="FloodWait — vaqtincha to‘xtatildi."))
            except errors.PeerFloodError as exc:
                await self.handle_account_failure(account_id, exc)
                details.append(AccountGroupAccess(account_id, label, False, error="PeerFlood — cheklandi."))
            except ACCOUNT_LEVEL_ERRORS as exc:
                await self.handle_account_failure(account_id, exc)
                details.append(AccountGroupAccess(account_id, label, False, error="Akkaunt cheklandi."))
            except GroupAccessError as exc:
                details.append(AccountGroupAccess(account_id, label, False, error=str(exc)))
            except GroupReferenceError as exc:
                details.append(AccountGroupAccess(account_id, label, False, error=str(exc)))
            except AccountUnavailableError as exc:
                details.append(AccountGroupAccess(account_id, label, False, error=str(exc)))
            except (errors.ChannelPrivateError, errors.ChannelInvalidError):
                details.append(AccountGroupAccess(account_id, label, False, error="Guruhga kirish yo‘q."))
            except errors.RPCError as exc:
                details.append(
                    AccountGroupAccess(account_id, label, False, error=f"Telegram xatosi ({type(exc).__name__}).")
                )
            except (OSError, asyncio.TimeoutError, ConnectionError):
                details.append(AccountGroupAccess(account_id, label, False, error="Tarmoq xatosi."))
            except Exception as exc:
                self.logger.error("Group validation error account id=%s: %s", account_id, type(exc).__name__)
                details.append(AccountGroupAccess(account_id, label, False, error="Kutilmagan xatolik."))

        if chosen_entity is None or not accessible_ids:
            raise GroupAccessError(
                "Hech bir faol akkaunt bu guruhga a’zo sifatida kira olmadi. Avtomatik qo‘shilish amalga oshirilmaydi.",
                details,
            )

        if isinstance(chosen_entity, types.Channel):
            chat_type = "supergroup" if getattr(chosen_entity, "megagroup", False) else "channel"
        else:
            chat_type = "group"

        return GroupInfo(
            chat_id=int(tl_utils.get_peer_id(chosen_entity)),
            title=(getattr(chosen_entity, "title", None) or "Nomsiz guruh").strip(),
            username=getattr(chosen_entity, "username", None),
            chat_type=chat_type,
            access_account_ids=accessible_ids,
            access_details=details,
        )

    # -------------------------------------------------------- reconnect loop

    async def refresh_loop(self, stop_event: asyncio.Event) -> None:
        interval = float(self.settings.reconnect_interval)
        while not stop_event.is_set():
            try:
                await self._refresh_once()
            except Exception as exc:
                self.logger.error("Account refresh loop error: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _refresh_once(self) -> None:
        if self._closing:
            return
        now_mono = time.monotonic()
        rows = await self.db.list_accounts()
        for row in rows:
            if self._closing:
                return
            account_id = int(row["id"])
            if row["permission_status"] != "active":
                if account_id in self._clients or row["status"] == "active":
                    await self.disconnect_account(
                        account_id,
                        reason="Foydalanuvchining botdan foydalanish ruxsati bekor qilingan.",
                    )
                continue
            if row["manual_disconnect"]:
                continue
            status = str(row["status"])
            client = self._clients.get(account_id)
            if status == "active" and client is not None and client.is_connected():
                continue
            if status == "restricted":
                continue
            if status == "flood_wait":
                flood_until = from_iso(row["flood_until"])
                if flood_until is not None and flood_until > utcnow():
                    continue
            next_retry = self._next_retry.get(account_id, 0.0)
            if now_mono < next_retry:
                continue
            result = await self.reconnect_account(account_id)
            ok = (
                result is not None
                and result["status"] == "active"
                and self.is_client_live(account_id)
            )
            if ok:
                self._failures.pop(account_id, None)
                self._next_retry.pop(account_id, None)
            else:
                failures = self._failures.get(account_id, 0) + 1
                self._failures[account_id] = failures
                delay = min(900.0, 15.0 * (2 ** min(failures - 1, 6)))
                self._next_retry[account_id] = time.monotonic() + delay
