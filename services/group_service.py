"""Group selection, validation and cached access context."""

from __future__ import annotations

import json
from typing import Any

from database import Database
from userbot import AccountManager, GroupAccessError, GroupInfo, GroupReferenceError
from utils.logger import get_logger
from utils.time_utils import to_iso
from utils.validators import parse_group_reference


class GroupRequiredError(Exception):
    """No group is selected for this user."""


class GroupUnavailableError(Exception):
    """The selected group exists in DB but no member account is currently live."""


class GroupService:
    def __init__(self, db: Database, manager: AccountManager) -> None:
        self.db = db
        self.manager = manager
        self.logger = get_logger("groups")

    async def select_group(
        self,
        user_id: int,
        raw_reference: str,
    ) -> GroupInfo:
        reference = parse_group_reference(raw_reference)
        if reference is None:
            raise GroupReferenceError(
                "Guruh manzili noto‘g‘ri. Masalan: -1001234567890 yoki https://t.me/groupname"
            )
        accounts = await self.db.list_accounts(owner_id=int(user_id))
        if len(accounts) > 1:
            raise GroupUnavailableError(
                "Sizda bir nechta eski session saqlangan. Tahlilni boshlashdan oldin bittasidan tashqari "
                "session’larni o‘chirib tashlang."
            )
        info = await self.manager.validate_group(reference, [int(row["id"]) for row in accounts])
        await self.db.set_selected_group(
            int(user_id),
            chat_id=info.chat_id,
            title=info.title,
            username=info.username,
            chat_type=info.chat_type,
            access_account_ids=info.access_account_ids,
            validated_at=to_iso(),
        )
        await self.db.add_log(
            "INFO",
            "groups",
            f"Guruh tanlandi: {info.title} ({info.chat_id}); akkauntlar: {info.access_account_ids}.",
            user_id,
        )
        return info

    async def get_selected_group(self, user_id: int) -> dict[str, Any] | None:
        row = await self.db.get_selected_group(int(user_id))
        return dict(row) if row is not None else None

    async def get_group_context(
        self,
        user_id: int,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Return selected group plus currently live member accounts."""
        row = await self.db.get_selected_group(int(user_id))
        if row is None:
            raise GroupRequiredError("Avval guruhni tanlang.")
        group = dict(row)
        try:
            access_ids = [int(item) for item in json.loads(group["access_account_ids"] or "[]")]
        except (TypeError, ValueError, json.JSONDecodeError):
            access_ids = []
        if not access_ids:
            raise GroupUnavailableError("Guruh uchun kirish akkauntlari yo‘q. Guruhni qayta tanlang.")
        accounts = await self.db.list_accounts(owner_id=int(user_id))
        if len(accounts) > 1:
            raise GroupUnavailableError(
                "Sizda bir nechta eski session saqlangan. Tahlilni boshlashdan oldin bittasidan tashqari "
                "session’larni o‘chirib tashlang."
            )
        by_id = {int(account["id"]): dict(account) for account in accounts}
        live: list[dict[str, Any]] = []
        for account_id in access_ids:
            account = by_id.get(account_id)
            if account is None:
                continue
            if account["permission_status"] != "active" or account["status"] != "active":
                continue
            if not self.manager.is_client_live(account_id):
                continue
            live.append(account)
        if not live:
            raise GroupUnavailableError(
                "Tanlangan guruhga kirish uchun faol akkaunt qolmadi. Akkaunt holatini tekshiring yoki guruhni qayta tanlang."
            )
        return group, live

    async def clear_group(self, user_id: int) -> None:
        await self.db.clear_selected_group(int(user_id))
        await self.db.add_log("INFO", "groups", "Guruh tanlovi tozalandi.", user_id)

    async def access_ids(self, group: dict[str, Any]) -> list[int]:
        try:
            return [int(item) for item in json.loads(group["access_account_ids"] or "[]")]
        except (TypeError, ValueError, json.JSONDecodeError):
            return []