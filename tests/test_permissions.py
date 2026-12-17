from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from config import DEFAULT_ADMIN_IDS, SUPER_ADMIN_ID
from database import Database
from permissions import Access, PermissionService
from services.group_service import GroupService
from userbot import GroupInfo
from utils.validators import parse_group_reference, parse_lookup_token


class FakeGroupManager:
    def __init__(self) -> None:
        self.validated_ids: list[int] | None = None

    async def validate_group(self, reference: object, account_ids: list[int]) -> GroupInfo:
        self.validated_ids = account_ids
        return GroupInfo(
            chat_id=-1001234567890,
            title="Test group",
            username=None,
            chat_type="supergroup",
            access_account_ids=account_ids,
        )

    def is_client_live(self, account_id: int) -> bool:
        return True


class PermissionAndDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp_dir.name) / "test.db")
        await self.db.initialize()
        self.permissions = PermissionService(self.db)
        self.super_admin = Access(SUPER_ADMIN_ID, "super_admin")
        self.admin = Access(DEFAULT_ADMIN_IDS[0], "admin")
        self.user = Access(9876543210, "user")

    async def asyncTearDown(self) -> None:
        self.temp_dir.cleanup()

    async def test_admins_and_players_are_separate_and_admin_mutation_is_super_only(self) -> None:
        admins = await self.permissions.list_people(role="admin")
        users = await self.permissions.list_people(role="user")
        self.assertEqual({row["telegram_id"] for row in admins}, set(DEFAULT_ADMIN_IDS))
        self.assertEqual(
            {row["username"] for row in users if row["username"]},
            {"qwertuio", "qewrtyui"},
        )
        self.assertEqual(sum(row["telegram_id"] == 1234678 for row in users), 1)

        rejected = await self.permissions.add_admin("9876543211", self.admin)
        self.assertFalse(rejected.ok)
        added = await self.permissions.add_admin("9876543211", self.super_admin)
        self.assertTrue(added.ok)
        person_id = int(added.person["id"])
        rejected_delete = await self.permissions.delete_person(person_id, self.admin)
        self.assertFalse(rejected_delete.ok)
        deleted = await self.permissions.delete_person(person_id, self.super_admin)
        self.assertTrue(deleted.ok)

    async def test_regular_admin_cannot_manage_user_access_or_add_admins(self) -> None:
        added = await self.permissions.grant_user_access("@newplayer", self.super_admin)
        self.assertTrue(added.ok)
        self.assertEqual(added.person["role"], "user")
        self.assertEqual(await self.db.count_people(role="user"), 4)

        result = await self.permissions.grant_user_access("9876543212", self.admin)
        self.assertFalse(result.ok)
        denied_remove = await self.permissions.delete_person(int(added.person["id"]), self.admin)
        self.assertFalse(denied_remove.ok)
        admin_result = await self.permissions.add_admin("9876543212", self.user)
        self.assertFalse(admin_result.ok)

    async def test_database_uses_wal_and_creates_readable_backup(self) -> None:
        connection = sqlite3.connect(self.db.path)
        try:
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            integrity = connection.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(str(mode).lower(), "wal")
        self.assertEqual(integrity, "ok")
        await self.db.add_log("INFO", "test", "before restore")
        backup = await self.db.backup(Path(self.temp_dir.name) / "backups")
        self.assertIsNotNone(backup)
        self.assertTrue(Path(backup).is_file())
        await self.db.add_log("INFO", "test", "after backup")
        self.assertEqual(await self.db.count_logs(), 2)
        previous = await self.db.restore_backup(backup)
        self.assertIsNotNone(previous)
        self.assertTrue(Path(previous).is_file())
        self.assertEqual(await self.db.count_logs(), 1)

    async def test_group_selection_and_context_only_use_the_owners_accounts(self) -> None:
        await self.db.insert_person(
            telegram_id=self.user.telegram_id,
            username=None,
            role="user",
        )
        own_account = await self.db.create_account(
            owner_id=self.user.telegram_id,
            tg_user_id=800000001,
            username="mine",
            first_name="Mine",
            phone_last4="0001",
            session_enc="encrypted",
            status="active",
        )
        await self.db.create_account(
            owner_id=self.admin.telegram_id,
            tg_user_id=800000002,
            username="other",
            first_name="Other",
            phone_last4="0002",
            session_enc="encrypted",
            status="active",
        )
        manager = FakeGroupManager()
        groups = GroupService(self.db, manager)

        await groups.select_group(self.user.telegram_id, "-1001234567890")
        self.assertEqual(manager.validated_ids, [own_account])
        _, context_accounts = await groups.get_group_context(self.user.telegram_id)
        self.assertEqual([row["id"] for row in context_accounts], [own_account])

    async def test_user_cannot_create_a_second_personal_session(self) -> None:
        await self.db.insert_person(
            telegram_id=self.user.telegram_id,
            username=None,
            role="user",
        )
        await self.db.create_account(
            owner_id=self.user.telegram_id,
            tg_user_id=800000003,
            username="first",
            first_name="First",
            phone_last4="0003",
            session_enc="encrypted",
        )
        with self.assertRaisesRegex(ValueError, "faqat bitta"):
            await self.db.create_account(
                owner_id=self.user.telegram_id,
                tg_user_id=800000004,
                username="second",
                first_name="Second",
                phone_last4="0004",
                session_enc="encrypted",
            )

    async def test_operation_details_are_scoped_to_the_owner(self) -> None:
        _, operation = await self.db.begin_operation(
            user_id=9001,
            kind="lookup",
            group_id=-100123,
            group_title="Private group",
            input_hash="owner-scope",
            total=1,
            accounts_used=["#1"],
            duplicate_window_seconds=0,
        )
        operation_id = int(operation["id"])
        self.assertIsNotNone(await self.db.get_operation(operation_id, user_id=9001))
        self.assertIsNone(await self.db.get_operation(operation_id, user_id=9002))


class TelegramInputTests(unittest.TestCase):
    def test_numeric_id_is_not_treated_as_a_username(self) -> None:
        kind, value, normalized, error = parse_lookup_token("1234678")
        self.assertEqual(kind, "id")
        self.assertEqual(value, 1234678)
        self.assertEqual(normalized, "i:1234678")
        self.assertIsNone(error)

    def test_group_invite_is_parsed_without_joining(self) -> None:
        reference = parse_group_reference("https://t.me/+AbCdEf123456")
        self.assertIsNotNone(reference)
        self.assertEqual(reference.kind, "invite")
        self.assertEqual(reference.value, "AbCdEf123456")


if __name__ == "__main__":
    unittest.main()
