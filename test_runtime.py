from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp import ClientSession

from config import Settings
from database import Database
from main import _start_health_server
from services.group_service import GroupService, GroupUnavailableError
from userbot import AccountManager


class RetryDatabase:
    async def list_accounts(self) -> list[dict[str, object]]:
        return [
            {
                "id": 10,
                "status": "error",
                "flood_until": None,
                "permission_status": "active",
                "manual_disconnect": 0,
            }
        ]


class FailedReconnectManager(AccountManager):
    async def reconnect_account(self, account_id: int) -> dict[str, object]:
        return {"id": account_id, "status": "error"}


class RuntimeSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_endpoint_reports_database_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db = Database(Path(temp_dir) / "health.db")
            await db.initialize()
            settings = Settings(
                bot_token="123456:placeholder",
                api_id=1,
                api_hash="0" * 32,
                session_encryption_key="placeholder",
                database_path=db.path,
                backup_dir=Path(temp_dir) / "backups",
                host="127.0.0.1",
                port=0,
            )
            runner = await _start_health_server(settings, db)
            try:
                site = next(iter(runner.sites))
                address = site._server.sockets[0].getsockname()
                async with ClientSession() as session:
                    async with session.get(f"http://127.0.0.1:{address[1]}/health") as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(await response.text(), "ok")
            finally:
                await runner.cleanup()

    async def test_corrupt_database_fails_initialization_explicitly(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "broken.db"
            path.write_bytes(b"not a sqlite database")
            with self.assertRaisesRegex(RuntimeError, "SQLite bazasini|SQLite bazasi"):
                await Database(path).initialize()

    async def test_legacy_sessions_migrate_with_distinct_ids_and_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "legacy.db"
            connection = sqlite3.connect(path)
            try:
                connection.executescript(
                    """
                    CREATE TABLE app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE people (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        telegram_id INTEGER,
                        username TEXT,
                        role TEXT NOT NULL,
                        is_active INTEGER NOT NULL,
                        created_by INTEGER,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE accounts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        owner_id INTEGER NOT NULL,
                        tg_user_id INTEGER NOT NULL UNIQUE,
                        username TEXT,
                        first_name TEXT,
                        phone_last4 TEXT,
                        session_enc TEXT NOT NULL,
                        status TEXT NOT NULL,
                        last_error TEXT,
                        flood_until TEXT,
                        added_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        last_checked_at TEXT
                    );
                    INSERT INTO people (telegram_id, role, is_active, created_at, updated_at)
                    VALUES (9006, 'user', 1, '2026-01-01', '2026-01-01');
                    INSERT INTO accounts
                        (owner_id, tg_user_id, session_enc, status, added_at, updated_at)
                    VALUES
                        (9006, 700000101, 'encrypted-one', 'active', '2026-01-01', '2026-01-02'),
                        (9006, 700000102, 'encrypted-two', 'disconnected', '2026-01-01', '2026-01-02');
                    PRAGMA user_version = 1;
                    """
                )
                connection.commit()
            finally:
                connection.close()

            db = Database(path)
            await db.initialize()
            accounts = await db.list_accounts(owner_id=9006)
            self.assertEqual(len(accounts), 2)
            self.assertEqual({row["user_id"] for row in accounts}, {9006})
            self.assertEqual(len({row["session_id"] for row in accounts}), 2)
            self.assertEqual({row["session_status"] for row in accounts}, {"active", "disconnected"})
            self.assertEqual({row["permission_status"] for row in accounts}, {"active"})
            with self.assertRaises(GroupUnavailableError):
                await GroupService(db, SimpleNamespace()).select_group(9006, "-1001234567890")

    async def test_restore_replaces_a_corrupt_current_database(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "live.db"
            db = Database(path)
            await db.initialize()
            await db.add_log("INFO", "test", "known backup record")
            backup = await db.backup(Path(temp_dir) / "backups")
            self.assertIsNotNone(backup)
            path.write_bytes(b"corrupted current database")
            previous = await db.restore_backup(backup)
            self.assertIsNotNone(previous)
            self.assertTrue(await db.ping())
            self.assertEqual(await db.count_logs(), 1)

    async def test_failed_reconnect_is_backed_off_instead_of_counted_as_success(self) -> None:
        settings = SimpleNamespace(reconnect_interval=60)
        manager = FailedReconnectManager(RetryDatabase(), None, settings)
        await manager._refresh_once()
        self.assertEqual(manager._failures[10], 1)
        self.assertGreater(manager._next_retry[10], 0)


if __name__ == "__main__":
    unittest.main()
