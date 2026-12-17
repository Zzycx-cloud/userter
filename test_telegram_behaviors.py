from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from telethon import errors, types
from cryptography.fernet import Fernet

from accounts import AccountService
from config import Settings
from database import Database
from permissions import Access, PermissionService
from services.group_service import GroupService
from services.lookup_service import LookupService
from userbot import (
    AccountManager,
    IdentifierNotFound,
    LookupAttempt,
)
from utils.crypto import SessionCipher


class StatusDatabase:
    def __init__(self) -> None:
        self.statuses: list[tuple[int, str, dict[str, object]]] = []
        self.logs: list[tuple[object, ...]] = []

    async def set_account_status(self, account_id: int, status: str, **fields: object) -> None:
        self.statuses.append((account_id, status, fields))

    async def add_log(self, *args: object) -> None:
        self.logs.append(args)

    async def get_account(self, account_id: int) -> dict[str, object]:
        return {"id": account_id, "user_id": 9000, "permission_status": "active"}

    async def touch_user_activity(self, user_id: int) -> None:
        return None


class PeerFailureClient:
    def __init__(self) -> None:
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    async def disconnect(self) -> None:
        self.connected = False

    async def get_entity(self, value: str | int) -> types.User:
        if isinstance(value, int):
            raise errors.PeerIdInvalidError(None)
        return types.User(id=444, first_name="Known", username=value, bot=False, access_hash=123)

    async def get_permissions(self, entity: object, user: object) -> object:
        raise errors.PeerFloodError(None)


class ParallelLookupManager:
    def __init__(self, fail_on_account: int | None = None) -> None:
        self.fail_on_account = fail_on_account
        self.active = 0
        self.max_active = 0
        self.per_account_active: dict[int, int] = {}
        self.per_account_max: dict[int, int] = {}
        self.calls: dict[int, int] = {}
        self.failed_accounts: set[int] = set()
        self.two_workers_active = asyncio.Event()

    def is_client_live(self, account_id: int) -> bool:
        return account_id not in self.failed_accounts

    async def lookup_identifier(self, account_id: int, *, kind: str, value: object, **kwargs: object) -> LookupAttempt:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        count = self.per_account_active.get(account_id, 0) + 1
        self.per_account_active[account_id] = count
        self.per_account_max[account_id] = max(self.per_account_max.get(account_id, 0), count)
        self.calls[account_id] = self.calls.get(account_id, 0) + 1
        if self.active >= 2:
            self.two_workers_active.set()
        try:
            await asyncio.wait_for(self.two_workers_active.wait(), timeout=1)
            await asyncio.sleep(0.02)
            if account_id == self.fail_on_account:
                raise errors.PeerFloodError(None)
            username = str(value)
            return LookupAttempt(
                user_id=100000 + self.calls[account_id],
                username=username,
                first_name=username.title(),
                display_name=username.title(),
                in_group=True,
                membership_note=None,
                account_id=account_id,
            )
        finally:
            self.per_account_active[account_id] -= 1
            self.active -= 1

    async def handle_account_failure(self, account_id: int, exc: BaseException) -> str:
        self.failed_accounts.add(account_id)
        return "restricted"


class FakeLoginClient:
    def __init__(self) -> None:
        self.connected = False
        self.session = object()
        self.me = types.User(
            id=700000001,
            first_name="Test",
            username="test_account",
            bot=False,
            access_hash=12,
        )

    async def connect(self) -> None:
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    async def send_code_request(self, phone: str) -> SimpleNamespace:
        return SimpleNamespace(phone_code_hash="test-code-hash")

    async def sign_in(self, **kwargs: object) -> None:
        if "code" in kwargs:
            raise errors.SessionPasswordNeededError(None)
        if kwargs.get("password") != "correct-password":
            raise AssertionError("Unexpected password in mocked login flow")

    async def get_me(self) -> types.User:
        return self.me

    async def disconnect(self) -> None:
        self.connected = False


class FakeLoginManager:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.pending: dict[str, FakeLoginClient] = {}
        self.restored_sessions: list[str] = []
        self.adopted_account_ids: list[int] = []

    def make_login_client(self) -> FakeLoginClient:
        return FakeLoginClient()

    def make_client_from_session(self, session: str) -> FakeLoginClient:
        self.restored_sessions.append(session)
        return FakeLoginClient()

    def put_pending_client(self, login_id: str, client: FakeLoginClient) -> None:
        self.pending[login_id] = client

    def get_pending_client(self, login_id: str) -> FakeLoginClient | None:
        return self.pending.get(login_id)

    async def pop_pending_client(self, login_id: str, disconnect: bool = True) -> FakeLoginClient | None:
        client = self.pending.pop(login_id, None)
        if client is not None and disconnect:
            await client.disconnect()
        return client

    async def discard_client(self, client: FakeLoginClient) -> None:
        await client.disconnect()

    async def adopt_client(self, account_id: int, client: FakeLoginClient, me: types.User) -> None:
        self.adopted_account_ids.append(account_id)
        await self.db.set_account_status(
            account_id,
            "active",
            username=me.username,
            first_name=me.first_name,
            update_identity=True,
        )


class RestoreClient:
    def __init__(self, session: str, *args: object, **kwargs: object) -> None:
        self.session = session
        self.connected = False

    async def connect(self) -> None:
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    async def is_user_authorized(self) -> bool:
        return self.session == "valid-session"

    async def get_me(self) -> types.User:
        return types.User(
            id=700000011,
            first_name="Restored",
            username="restored_user",
            bot=False,
            access_hash=22,
        )

    async def disconnect(self) -> None:
        self.connected = False


class TelegramBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_floodwait_and_peerflood_set_distinct_safe_account_states(self) -> None:
        db = StatusDatabase()
        manager = AccountManager(db, None, SimpleNamespace(reconnect_interval=60))
        manager._clients[11] = PeerFailureClient()

        flood_status = await manager.handle_account_failure(11, errors.FloodWaitError(None, 23))
        peer_status = await manager.handle_account_failure(12, errors.PeerFloodError(None))

        self.assertEqual(flood_status, "flood_wait")
        self.assertEqual(peer_status, "restricted")
        self.assertEqual(db.statuses[0][1], "flood_wait")
        self.assertIsNotNone(db.statuses[0][2]["flood_until"])
        self.assertFalse(manager.is_client_live(11))
        self.assertEqual(db.statuses[1][1], "restricted")

    async def test_manual_reconnect_does_not_bypass_active_floodwait(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Database(Path(temp_dir) / "flood-wait.db")
            await db.initialize()
            await db.insert_person(telegram_id=9010, username=None, role="user")
            key = Fernet.generate_key().decode("ascii")
            cipher = SessionCipher(key)
            settings = Settings(
                bot_token="123456:placeholder",
                api_id=1,
                api_hash="0" * 32,
                session_encryption_key=key,
                database_path=db.path,
                backup_dir=Path(temp_dir) / "backups",
            )
            account_id = await db.create_account(
                owner_id=9010,
                tg_user_id=700000016,
                username="flood",
                first_name="Flood",
                phone_last4="0016",
                session_enc=cipher.encrypt("valid-session"),
            )
            await db.set_account_status(
                account_id,
                "flood_wait",
                flood_until="2099-01-01T00:00:00+00:00",
            )
            manager = AccountManager(db, cipher, settings)
            client_factory = Mock()
            with patch("userbot.StringSession", side_effect=lambda session: session), patch(
                "userbot.TelegramClient",
                client_factory,
            ):
                result = await manager.reconnect_account(account_id)
            self.assertEqual(result["status"], "flood_wait")
            client_factory.assert_not_called()

    async def test_peer_flood_from_membership_lookup_is_not_misreported_as_unknown(self) -> None:
        manager = AccountManager(StatusDatabase(), None, SimpleNamespace(reconnect_interval=60))
        manager._clients[1] = PeerFailureClient()
        manager._group_cache[(1, -100123)] = object()

        with self.assertRaises(errors.PeerFloodError):
            await manager.lookup_identifier(
                1,
                kind="username",
                value="knownuser",
                group_chat_id=-100123,
                group_username=None,
                check_membership=True,
            )

    async def test_unavailable_numeric_peer_maps_to_not_found(self) -> None:
        manager = AccountManager(StatusDatabase(), None, SimpleNamespace(reconnect_interval=60))
        with self.assertRaises(IdentifierNotFound):
            await manager._resolve_user_locked(PeerFailureClient(), "id", 987654321)

    async def test_restart_restores_each_account_independently_and_shutdown_disconnects(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Database(Path(temp_dir) / "accounts.db")
            await db.initialize()
            key = Fernet.generate_key().decode("ascii")
            cipher = SessionCipher(key)
            settings = Settings(
                bot_token="123456:placeholder",
                api_id=1,
                api_hash="0" * 32,
                session_encryption_key=key,
                database_path=db.path,
                backup_dir=Path(temp_dir) / "backups",
            )
            await db.insert_person(telegram_id=9003, username=None, role="user")
            await db.insert_person(telegram_id=9004, username=None, role="user")
            good_id = await db.create_account(
                owner_id=9003,
                tg_user_id=700000011,
                username="restored_user",
                first_name="Restored",
                phone_last4="0011",
                session_enc=cipher.encrypt("valid-session"),
                status="disconnected",
            )
            bad_id = await db.create_account(
                owner_id=9004,
                tg_user_id=700000012,
                username="expired_user",
                first_name="Expired",
                phone_last4="0012",
                session_enc=cipher.encrypt("revoked-session"),
                status="disconnected",
            )
            manager = AccountManager(db, cipher, settings)
            clients: list[RestoreClient] = []

            def client_factory(session: str, *args: object, **kwargs: object) -> RestoreClient:
                client = RestoreClient(session, *args, **kwargs)
                clients.append(client)
                return client

            with patch("userbot.StringSession", side_effect=lambda session: session), patch(
                "userbot.TelegramClient",
                side_effect=client_factory,
            ):
                await manager.initialize()
                self.assertEqual((await db.get_account(good_id))["status"], "active")
                self.assertEqual((await db.get_account(bad_id))["status"], "disconnected")
                self.assertTrue(manager.is_client_live(good_id))
                self.assertFalse(manager.is_client_live(bad_id))
                await manager.shutdown()

            self.assertFalse(clients[0].is_connected() or clients[1].is_connected())
            self.assertEqual((await db.get_account(good_id))["status"], "disconnected")

    async def test_revoking_permission_disconnects_session_and_prevents_reconnect(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Database(Path(temp_dir) / "revoked.db")
            await db.initialize()
            person_id = await db.insert_person(telegram_id=9005, username=None, role="user")
            key = Fernet.generate_key().decode("ascii")
            cipher = SessionCipher(key)
            settings = Settings(
                bot_token="123456:placeholder",
                api_id=1,
                api_hash="0" * 32,
                session_encryption_key=key,
                database_path=db.path,
                backup_dir=Path(temp_dir) / "backups",
            )
            account_id = await db.create_account(
                owner_id=9005,
                tg_user_id=700000013,
                username="revoked_user",
                first_name="Revoked",
                phone_last4="0013",
                session_enc=cipher.encrypt("valid-session"),
                status="disconnected",
            )
            manager = AccountManager(db, cipher, settings)
            client = RestoreClient("valid-session")
            with patch("userbot.StringSession", side_effect=lambda session: session), patch(
                "userbot.TelegramClient",
                return_value=client,
            ):
                await manager.initialize()
                self.assertTrue(manager.is_client_live(account_id))
                overview = await db.list_people_with_session_state(role="user")
                owner = next(
                    row
                    for row in overview
                    if row["telegram_id"] is not None and int(row["telegram_id"]) == 9005
                )
                self.assertEqual(owner["session_count"], 1)
                self.assertEqual(owner["active_session_count"], 1)
                self.assertEqual(owner["permission_status"], "active")
                self.assertIsNotNone(owner["last_activity"])
                permissions = PermissionService(db, session_manager=manager)
                result = await permissions.toggle_user_access(
                    person_id,
                    Access(7203210832, "super_admin"),
                )
                self.assertTrue(result.ok)
                row = await db.get_account(account_id)
                self.assertEqual(row["permission_status"], "revoked")
                self.assertEqual(row["status"], "disconnected")
                self.assertFalse(manager.is_client_live(account_id))

                await manager._refresh_once()
                self.assertFalse(manager.is_client_live(account_id))
                self.assertEqual((await db.get_account(account_id))["status"], "disconnected")
                await manager.shutdown()

    async def test_manual_disconnect_stays_off_until_owner_reconnects(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Database(Path(temp_dir) / "manual-disconnect.db")
            await db.initialize()
            await db.insert_person(telegram_id=9009, username=None, role="user")
            key = Fernet.generate_key().decode("ascii")
            cipher = SessionCipher(key)
            settings = Settings(
                bot_token="123456:placeholder",
                api_id=1,
                api_hash="0" * 32,
                session_encryption_key=key,
                database_path=db.path,
                backup_dir=Path(temp_dir) / "backups",
            )
            account_id = await db.create_account(
                owner_id=9009,
                tg_user_id=700000015,
                username="manual",
                first_name="Manual",
                phone_last4="0015",
                session_enc=cipher.encrypt("valid-session"),
                status="disconnected",
            )
            clients: list[RestoreClient] = []

            def client_factory(session: str, *args: object, **kwargs: object) -> RestoreClient:
                client = RestoreClient(session, *args, **kwargs)
                clients.append(client)
                return client

            manager = AccountManager(db, cipher, settings)
            with patch("userbot.StringSession", side_effect=lambda session: session), patch(
                "userbot.TelegramClient",
                side_effect=client_factory,
            ):
                await manager.initialize()
                await manager.disconnect_account(account_id, reason="owner requested", manual=True)
                await manager._refresh_once()
                self.assertFalse(manager.is_client_live(account_id))
                self.assertTrue((await db.get_account(account_id))["manual_disconnect"])

                await manager.reconnect_account(account_id)
                self.assertTrue(manager.is_client_live(account_id))
                self.assertFalse((await db.get_account(account_id))["manual_disconnect"])
                self.assertEqual(len(clients), 2)
                await manager.shutdown()

    async def test_account_owner_only_can_delete_or_reconnect_personal_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Database(Path(temp_dir) / "ownership.db")
            await db.initialize()
            await db.insert_person(telegram_id=9007, username=None, role="user")
            await db.insert_person(telegram_id=9008, username=None, role="user")
            key = Fernet.generate_key().decode("ascii")
            cipher = SessionCipher(key)
            settings = Settings(
                bot_token="123456:placeholder",
                api_id=1,
                api_hash="0" * 32,
                session_encryption_key=key,
                database_path=db.path,
                backup_dir=Path(temp_dir) / "backups",
            )
            account_id = await db.create_account(
                owner_id=9007,
                tg_user_id=700000014,
                username="owner",
                first_name="Owner",
                phone_last4="0014",
                session_enc=cipher.encrypt("session"),
            )
            service = AccountService(db, AccountManager(db, cipher, settings), cipher, settings)
            ok, _ = await service.delete_account(Access(9008, "user"), account_id)
            self.assertFalse(ok)
            self.assertIsNone(await service.check_account(Access(9008, "user"), account_id))
            self.assertIsNone(await service.reconnect_account(Access(9008, "user"), account_id))
            self.assertIsNotNone(await db.get_account(account_id))

    async def test_two_account_workers_run_concurrently_and_persist_every_result(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Database(Path(temp_dir) / "parallel.db")
            await db.initialize()
            manager = ParallelLookupManager()
            service = LookupService(
                db,
                manager,
                GroupService(db, manager),
                request_delay=0,
            )
            items, _ = service.parse_input("alpha bravo charlie delta")
            state, operation = await db.begin_operation(
                user_id=9001,
                kind="lookup",
                group_id=-100123,
                group_title="Unit test",
                input_hash="parallel-test",
                total=len(items),
                accounts_used=["#1", "#2"],
                duplicate_window_seconds=0,
            )
            self.assertEqual(state, "created")

            result = await service._process(
                operation_id=int(operation["id"]),
                user_id=9001,
                group={"chat_id": -100123, "title": "Unit test", "username": None},
                live_accounts=[
                    {"id": 1, "status": "active"},
                    {"id": 2, "status": "active"},
                ],
                items=items,
                progress=None,
                check_membership=True,
            )

            stored = await db.list_operation_items(int(operation["id"]))
            self.assertEqual(result.resolved, 4)
            self.assertEqual(len(stored), 4)
            self.assertEqual(manager.calls, {1: 2, 2: 2})
            self.assertEqual(manager.per_account_max, {1: 1, 2: 1})
            self.assertEqual(manager.max_active, 2)

    async def test_peerflood_stops_only_affected_worker_and_persists_other_results(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Database(Path(temp_dir) / "isolated.db")
            await db.initialize()
            manager = ParallelLookupManager(fail_on_account=1)
            service = LookupService(
                db,
                manager,
                GroupService(db, manager),
                request_delay=0,
            )
            items, _ = service.parse_input("alpha bravo charlie delta")
            _, operation = await db.begin_operation(
                user_id=9004,
                kind="lookup",
                group_id=-100124,
                group_title="Isolation test",
                input_hash="peerflood-isolation-test",
                total=len(items),
                accounts_used=["#1", "#2"],
                duplicate_window_seconds=0,
            )

            result = await service._process(
                operation_id=int(operation["id"]),
                user_id=9004,
                group={"chat_id": -100124, "title": "Isolation test", "username": None},
                live_accounts=[
                    {"id": 1, "status": "active"},
                    {"id": 2, "status": "active"},
                ],
                items=items,
                progress=None,
                check_membership=True,
            )

            stored = await db.list_operation_items(int(operation["id"]))
            self.assertEqual(result.resolved, 2)
            self.assertEqual(result.error_count, 2)
            self.assertEqual(len(stored), 4)
            self.assertEqual(manager.calls, {1: 1, 2: 2})
            self.assertEqual(manager.failed_accounts, {1})

    async def test_login_2fa_restores_encrypted_session_and_finalizes_account(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Database(Path(temp_dir) / "login.db")
            await db.initialize()
            await db.insert_person(telegram_id=9002, username=None, role="user")
            key = Fernet.generate_key().decode("ascii")
            cipher = SessionCipher(key)
            settings = Settings(
                bot_token="123456:placeholder",
                api_id=1,
                api_hash="0" * 32,
                session_encryption_key=key,
                database_path=db.path,
                backup_dir=Path(temp_dir) / "backups",
            )
            manager = FakeLoginManager(db)
            service = AccountService(db, manager, cipher, settings)

            with patch(
                "accounts.StringSession.save",
                side_effect=["login-session", "session-after-2fa", "final-session"],
            ):
                started = await service.start_login(9002, "+998901234567")
                self.assertEqual(started.step, "code_required")
                pending = await db.get_pending_login(started.login_id)
                self.assertEqual(cipher.decrypt(pending["phone_enc"]), "+998901234567")
                self.assertEqual(cipher.decrypt(pending["temp_session_enc"]), "login-session")

                code_result = await service.submit_code(9002, started.login_id, "12345")
                self.assertEqual(code_result.step, "password_required")
                pending = await db.get_pending_login(started.login_id)
                self.assertEqual(pending["stage"], "awaiting_password")
                self.assertEqual(cipher.decrypt(pending["temp_session_enc"]), "session-after-2fa")

                manager.pending.clear()
                password_result = await service.submit_password(
                    9002,
                    started.login_id,
                    "correct-password",
                )

            self.assertTrue(password_result.ok)
            self.assertEqual(manager.restored_sessions, ["session-after-2fa"])
            self.assertEqual(manager.adopted_account_ids, [password_result.account_id])
            account = await db.get_account(password_result.account_id)
            self.assertEqual(account["status"], "active")
            self.assertEqual(cipher.decrypt(account["session_enc"]), "final-session")
            self.assertIsNone(await db.get_pending_login(started.login_id))


if __name__ == "__main__":
    unittest.main()
