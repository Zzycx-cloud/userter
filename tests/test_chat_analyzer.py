from __future__ import annotations

import asyncio
import csv
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from telethon import types

from config import Settings
from database import Database
from services.chat_analyzer import ChatAnalysisError, ChatAnalyzer
from userbot import AccountManager
from utils.crypto import SessionCipher


class FakeGroups:
    def __init__(self, group: dict[str, object], account: dict[str, object]) -> None:
        self.group = group
        self.account = account

    async def get_group_context(self, user_id: int) -> tuple[dict[str, object], list[dict[str, object]]]:
        if int(self.account["user_id"]) != int(user_id):
            raise AssertionError("A caller must only receive their own account.")
        return self.group, [self.account]


class FakeMessage:
    def __init__(self, message_id: int, sender: types.User) -> None:
        self.id = message_id
        self.sender_id = sender.id
        self.sender = sender

    async def get_sender(self) -> types.User:
        return self.sender


class FakeTelegramClient:
    def __init__(self) -> None:
        self.users = {
            1: types.User(id=1, first_name="Admin", username="admin_user", bot=False),
            2: types.User(id=2, first_name="Bot", username="test_bot", bot=True),
            3: types.User(id=3, first_name="No Username", username=None, bot=False),
        }
        self.messages = [
            FakeMessage(3, self.users[1]),
            FakeMessage(2, self.users[2]),
            FakeMessage(1, self.users[3]),
        ]
        self.connected = True

    def is_connected(self) -> bool:
        return self.connected

    async def get_messages(self, entity: object, *, limit: int) -> SimpleNamespace:
        return SimpleNamespace(total=len(self.messages))

    async def iter_participants(self, entity: object, *, filter: object, limit: None):
        yield self.users[1]
        yield self.users[2]

    def iter_messages(self, entity: object, *, limit: None, max_id: int, wait_time: float):
        async def iterator():
            for message in self.messages:
                if max_id == 0 or message.id < max_id:
                    yield message

        return iterator()


class SyntheticHistoryManager:
    def __init__(self, *, stop_after_first_batch: bool = False) -> None:
        self.stop_after_first_batch = stop_after_first_batch
        self.calls = 0

    def is_client_live(self, account_id: int) -> bool:
        return account_id in {1, 2}

    async def scan_chat_history(
        self,
        account_id: int,
        *,
        group_chat_id: int,
        cursor_message_id: int,
        on_total,
        on_admins,
        on_batch,
        should_cancel,
        batch_size: int,
    ) -> None:
        self.calls += 1
        await on_total(1050)
        await on_admins(list(range(1001, 1206)))
        messages = [
            {
                "telegram_id": telegram_id,
                "username": f"user{telegram_id}" if telegram_id <= 900 else None,
                "display_name": f"User {telegram_id}",
                "message_id": 2000 - telegram_id,
            }
            for telegram_id in range(1, 1001)
        ]
        messages.extend(
            {
                "telegram_id": telegram_id,
                "username": f"user{telegram_id}" if telegram_id <= 900 else None,
                "display_name": f"User {telegram_id}",
                "message_id": 1000 - telegram_id,
            }
            for telegram_id in range(1, 51)
        )
        pending = [row for row in messages if int(row["message_id"]) < cursor_message_id or cursor_message_id == 0]
        for offset in range(0, len(pending), batch_size):
            chunk = pending[offset : offset + batch_size]
            cursor = int(chunk[-1]["message_id"])
            await on_batch(chunk, cursor, len(chunk), 0)
            if await should_cancel():
                return
            if self.stop_after_first_batch and self.calls == 1:
                raise ConnectionError("simulated transient interruption")
            await asyncio.sleep(0)


class ConcurrentHistoryManager(SyntheticHistoryManager):
    def __init__(self) -> None:
        super().__init__()
        self.active = 0
        self.max_active = 0

    async def scan_chat_history(self, account_id: int, **kwargs) -> None:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0.02)
            await super().scan_chat_history(account_id, **kwargs)
        finally:
            self.active -= 1


class ChatAnalyzerTests(unittest.IsolatedAsyncioTestCase):
    async def _setup_analyzer(
        self,
        directory: str,
        manager: object,
    ) -> tuple[Database, ChatAnalyzer]:
        db = Database(Path(directory) / "analyzer.db")
        await db.initialize()
        await db.insert_person(telegram_id=9100, username=None, role="user")
        account_id = await db.create_account(
            owner_id=9100,
            tg_user_id=700009100,
            username="private_session",
            first_name="Private",
            phone_last4="9100",
            session_enc="encrypted",
            status="active",
        )
        group = {"chat_id": -10012345, "title": "Authorized group", "username": None}
        account = {
            "id": account_id,
            "user_id": 9100,
            "permission_status": "active",
            "status": "active",
        }
        analyzer = ChatAnalyzer(
            db,
            manager,
            FakeGroups(group, account),
            Path(directory) / "persistent",
        )
        return db, analyzer

    async def test_real_telethon_adapter_pages_history_and_excludes_bots(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Database(Path(temp_dir) / "adapter.db")
            await db.initialize()
            await db.insert_person(telegram_id=9200, username=None, role="user")
            key = Fernet.generate_key().decode("ascii")
            settings = Settings(
                bot_token="123456:placeholder",
                api_id=1,
                api_hash="0" * 32,
                session_encryption_key=key,
                database_path=db.path,
                backup_dir=Path(temp_dir) / "backups",
            )
            account_id = await db.create_account(
                owner_id=9200,
                tg_user_id=700009200,
                username="adapter_user",
                first_name="Adapter",
                phone_last4="9200",
                session_enc="encrypted",
                status="active",
            )
            manager = AccountManager(db, SessionCipher(key), settings)
            client = FakeTelegramClient()
            manager._clients[account_id] = client
            group = types.Channel(
                id=12345,
                title="Authorized group",
                photo=types.ChatPhotoEmpty(),
                date=datetime.now(timezone.utc),
                megagroup=True,
                access_hash=100,
            )
            on_total = AsyncMock()
            on_admins = AsyncMock()
            batches: list[tuple[list[dict[str, object]], int, int, int]] = []

            async def on_batch(
                members: list[dict[str, object]],
                cursor: int,
                scanned: int,
                unidentified: int,
            ) -> None:
                batches.append((members, cursor, scanned, unidentified))

            with patch.object(
                manager,
                "_resolve_and_check_group_locked",
                new=AsyncMock(return_value=(group, "member")),
            ):
                await manager.scan_chat_history(
                    account_id,
                    group_chat_id=-10012345,
                    cursor_message_id=0,
                    on_total=on_total,
                    on_admins=on_admins,
                    on_batch=on_batch,
                    should_cancel=AsyncMock(return_value=False),
                    batch_size=2,
                )

            self.assertEqual(on_total.await_args.args, (3,))
            self.assertEqual(on_admins.await_args.args, ([1],))
            found = [member for batch, _, _, _ in batches for member in batch]
            self.assertEqual([member["telegram_id"] for member in found], [1, 3])
            self.assertEqual([batch[2] for batch in batches], [2, 1])
            self.assertNotIn(2, [member["telegram_id"] for member in found])

    async def test_1000_unique_authors_are_deduplicated_paged_and_exported(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = SyntheticHistoryManager()
            db, analyzer = await self._setup_analyzer(temp_dir, manager)
            progress_updates: list[str] = []

            async def collect_progress(message: str) -> None:
                progress_updates.append(message)

            result = await analyzer.run(9100, progress=collect_progress)

            self.assertEqual(result.status, "completed")
            self.assertEqual(result.counts["total"], 1000)
            self.assertEqual(result.counts["usernames"], 900)
            self.assertEqual(result.counts["ids"], 100)
            self.assertEqual(result.counts["messages"], 1050)
            for filename in ("usernames.txt", "ids.txt", "admins.txt", "full_report.txt", "report.csv"):
                self.assertTrue(result.files[filename].is_file())

            usernames = result.files["usernames.txt"].read_text(encoding="utf-8")
            self.assertEqual(usernames.count("\n@"), 900)
            for start in range(1, 901, 100):
                end = min(start + 99, 900)
                self.assertIn(f"[{start}-{end}]", usernames)
            id_report = result.files["ids.txt"].read_text(encoding="utf-8")
            self.assertIn("[1-100]", id_report)
            self.assertEqual(sum(1 for line in id_report.splitlines() if line.isdigit()), 100)
            admins = result.files["admins.txt"].read_text(encoding="utf-8")
            self.assertIn("1001", admins)
            self.assertIn("1205", admins)
            self.assertEqual(sum(1 for line in admins.splitlines() if line.isdigit()), 205)
            self.assertIn("[1-100]", admins)
            self.assertIn("[101-200]", admins)
            self.assertIn("[201-205]", admins)
            self.assertTrue(any("100%" in message for message in progress_updates))

            with result.files["report.csv"].open(encoding="utf-8", newline="") as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(len(rows), 1000)
            self.assertEqual(rows[0]["message_count"], "2")
            self.assertEqual(await db.count_chat_analysis_admins(result.operation_id, 9100), 205)
            self.assertEqual(
                await db.list_chat_analysis_members(result.operation_id, 9101, category="all"),
                [],
            )

    async def test_interrupted_history_resumes_from_checkpoint_without_duplicate_authors(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = SyntheticHistoryManager(stop_after_first_batch=True)
            db, analyzer = await self._setup_analyzer(temp_dir, manager)

            with self.assertRaisesRegex(ChatAnalysisError, "Qisman natija"):
                await analyzer.run(9100)
            [saved] = await analyzer.resumable(9100)
            self.assertEqual(saved["status"], "failed")
            self.assertEqual(saved["scanned_messages"], 100)
            self.assertEqual(saved["cursor_message_id"], 1900)

            result = await analyzer.resume(9100, int(saved["id"]))
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.counts["scanned_messages"], 1050)
            self.assertEqual(result.counts["total"], 1000)
            self.assertEqual(result.counts["messages"], 1050)

    async def test_cancelled_operation_is_persisted_and_can_resume(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = SyntheticHistoryManager()
            db, analyzer = await self._setup_analyzer(temp_dir, manager)
            operation_id: int | None = None

            async def cancel_when_started(started_id: int) -> None:
                nonlocal operation_id
                operation_id = started_id
                self.assertTrue(await db.request_operation_cancel(started_id, 9100))

            cancelled = await analyzer.run(9100, on_started=cancel_when_started)
            self.assertEqual(cancelled.status, "cancelled")
            self.assertEqual(cancelled.counts["scanned_messages"], 100)
            self.assertIsNotNone(operation_id)

            resumed = await analyzer.resume(9100, int(operation_id))
            self.assertEqual(resumed.status, "completed")
            self.assertEqual(resumed.counts["total"], 1000)
            self.assertEqual(resumed.counts["scanned_messages"], 1050)

    async def test_two_users_analyze_in_parallel_without_sharing_results(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            manager = ConcurrentHistoryManager()
            db, first_analyzer = await self._setup_analyzer(temp_dir, manager)
            await db.insert_person(telegram_id=9101, username=None, role="user")
            second_account_id = await db.create_account(
                owner_id=9101,
                tg_user_id=700009101,
                username="second_private_session",
                first_name="Second",
                phone_last4="9101",
                session_enc="second-encrypted",
                status="active",
            )
            group = {"chat_id": -10012345, "title": "Authorized group", "username": None}
            second_account = {
                "id": second_account_id,
                "user_id": 9101,
                "permission_status": "active",
                "status": "active",
            }
            second_analyzer = ChatAnalyzer(
                db,
                manager,
                FakeGroups(group, second_account),
                Path(temp_dir) / "persistent",
            )

            first_result, second_result = await asyncio.gather(
                first_analyzer.run(9100),
                second_analyzer.run(9101),
            )

            self.assertEqual(manager.max_active, 2)
            self.assertNotEqual(first_result.operation_id, second_result.operation_id)
            self.assertEqual(
                await db.list_chat_analysis_members(first_result.operation_id, 9101, category="all"),
                [],
            )
            self.assertEqual(
                await db.list_chat_analysis_members(second_result.operation_id, 9100, category="all"),
                [],
            )
            self.assertNotEqual(
                first_result.files["report.csv"].parent,
                second_result.files["report.csv"].parent,
            )


if __name__ == "__main__":
    unittest.main()
