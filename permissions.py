"""Role resolution and super-admin management of admins and ordinary users."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import Any, Protocol

from config import SUPER_ADMIN_ID
from database import Database
from utils.logger import get_logger
from utils.validators import PersonIdentifier, normalize_username, parse_person_identifier


@dataclass(frozen=True, slots=True)
class Access:
    telegram_id: int
    role: str  # "super_admin", "admin", "user"
    username: str | None = None
    first_name: str | None = None
    person_id: int | None = None

    @property
    def is_super_admin(self) -> bool:
        return self.role == "super_admin"

    @property
    def is_admin(self) -> bool:
        return self.role in {"super_admin", "admin"}

    @property
    def display_name(self) -> str:
        if self.first_name:
            return self.first_name
        if self.username:
            return f"@{self.username}"
        return str(self.telegram_id)


@dataclass(frozen=True, slots=True)
class ActionResult:
    ok: bool
    message: str
    person: dict[str, Any] | None = None


class SessionOwnerManager(Protocol):
    async def disconnect_owner(self, owner_id: int, *, reason: str) -> int: ...


class PermissionService:
    """Resolves who may use the bot and mutates the people list."""

    def __init__(
        self,
        db: Database,
        super_admin_id: int = SUPER_ADMIN_ID,
        session_manager: SessionOwnerManager | None = None,
    ) -> None:
        self.db = db
        self.super_admin_id = int(super_admin_id)
        self.session_manager = session_manager
        self.logger = get_logger("permissions")

    # ------------------------------------------------------------- resolution

    async def resolve_access(
        self,
        telegram_id: int,
        username: str | None = None,
        first_name: str | None = None,
    ) -> Access | None:
        tg_id = int(telegram_id)
        current_username = normalize_username(username) if username else None

        if tg_id == self.super_admin_id:
            await self.db.touch_user_activity(tg_id)
            return Access(
                telegram_id=tg_id,
                role="super_admin",
                username=current_username,
                first_name=first_name,
            )

        row = await self.db.get_person_by_telegram_id(tg_id)
        if row is not None:
            if int(row["is_active"]) != 1:
                return None
            updated = await self._sync_user_username(row, current_username)
            await self.db.touch_user_activity(tg_id)
            return self._to_access(updated, current_username, first_name)

        if current_username is None:
            return None

        row = await self.db.get_person_by_username(current_username)
        if row is None:
            return None
        stored_tg_id = row["telegram_id"]
        if stored_tg_id is None:
            try:
                await self.db.update_person_fields(int(row["id"]), {"telegram_id": tg_id})
            except sqlite3.IntegrityError:
                self.logger.warning("Identity binding conflict for person id=%s", row["id"])
                return None
            refreshed = await self.db.get_person(int(row["id"]))
            if refreshed is None:
                return None
            row = refreshed
        elif int(stored_tg_id) != tg_id:
            self.logger.warning("Username %s is bound to a different Telegram ID", current_username)
            return None

        if int(row["is_active"]) != 1:
            return None
        await self.db.touch_user_activity(tg_id)
        return self._to_access(row, current_username, first_name)

    async def _sync_user_username(self, row: Any, current_username: str | None) -> Any:
        """Keep ordinary-user usernames fresh. Admin rows are identified by ID only."""
        if row["role"] != "user" or not current_username:
            return row
        stored = row["username"]
        if stored == current_username:
            return row
        try:
            await self.db.update_person_fields(int(row["id"]), {"username": current_username})
            refreshed = await self.db.get_person(int(row["id"]))
            return refreshed or row
        except sqlite3.IntegrityError:
            # The new username is already attached to another people row; keep the old one.
            self.logger.warning("Username sync skipped for person id=%s (unique conflict)", row["id"])
            return row

    def _to_access(self, row: Any, current_username: str | None, first_name: str | None) -> Access:
        return Access(
            telegram_id=int(row["telegram_id"]),
            role=str(row["role"]),
            username=current_username,
            first_name=first_name,
            person_id=int(row["id"]),
        )

    # ---------------------------------------------------------------- queries

    async def get_person(self, person_id: int) -> dict[str, Any] | None:
        row = await self.db.get_person(person_id)
        return dict(row) if row is not None else None

    async def list_people(self, role: str | None = None, active: bool | None = None) -> list[dict[str, Any]]:
        rows = await self.db.list_people(role=role, active=active)
        return [dict(row) for row in rows]

    async def list_people_with_session_state(
        self,
        role: str | None = None,
        active: bool | None = None,
    ) -> list[dict[str, Any]]:
        rows = await self.db.list_people_with_session_state(role=role, active=active)
        return [dict(row) for row in rows]

    async def count_people(self, role: str | None = None, active: bool | None = None) -> int:
        return await self.db.count_people(role=role, active=active)

    async def find_by_identifier(self, raw_identifier: str) -> dict[str, Any] | None:
        ident = parse_person_identifier(raw_identifier)
        if ident is None:
            return None
        row = await self._find_identifier(ident)
        return dict(row) if row is not None else None

    async def _find_identifier(self, ident: PersonIdentifier) -> Any:
        if ident.kind == "telegram_id":
            return await self.db.get_person_by_telegram_id(int(ident.value))
        return await self.db.get_person_by_username(str(ident.value))

    # ------------------------------------------------------------- mutations

    async def add_admin(self, raw_identifier: str, actor: Access) -> ActionResult:
        if not actor.is_super_admin:
            return ActionResult(False, "Faqat Super Admin admin qo‘shishi mumkin.")
        ident = parse_person_identifier(raw_identifier)
        if ident is None:
            return ActionResult(False, "Noto‘g‘ri format. Admin faqat Telegram ID orqali qo‘shiladi.")
        if ident.kind != "telegram_id":
            return ActionResult(False, "Adminlar faqat Telegram ID orqali aniqlanadi. @username qabul qilinmaydi.")
        tg_id = int(ident.value)
        if tg_id == self.super_admin_id:
            return ActionResult(False, "Bu ID Super Admin hisoblanadi.")
        existing = await self.db.get_person_by_telegram_id(tg_id)
        if existing is not None:
            if existing["role"] == "admin":
                return ActionResult(False, "Bu ID allaqachon ADMINLAR ro‘yxatida.", dict(existing))
            return ActionResult(
                False,
                "Bu ID IGROKLAR ro‘yxatida mavjud. Avval uni o‘chiring, keyin admin sifatida qo‘shing.",
                dict(existing),
            )
        try:
            person_id = await self.db.insert_person(
                telegram_id=tg_id,
                username=None,
                role="admin",
                is_active=True,
                created_by=actor.telegram_id,
            )
        except sqlite3.IntegrityError:
            return ActionResult(False, "Bu ID yoki username boshqa yozuv bilan band.")
        person = await self.get_person(person_id)
        await self._audit("INFO", "permissions", f"Admin qo‘shildi: ID {tg_id}", actor.telegram_id)
        return ActionResult(True, f"✅ Admin qo‘shildi: {tg_id}", person)

    async def add_user(self, raw_identifier: str, actor: Access) -> ActionResult:
        if not actor.is_super_admin:
            return ActionResult(False, "Foydalanuvchiga ruxsatni faqat Super Admin bera oladi.")
        ident = parse_person_identifier(raw_identifier)
        if ident is None:
            return ActionResult(False, "Noto‘g‘ri format. Telegram ID yoki @username kiriting.")
        if ident.kind == "telegram_id" and int(ident.value) == self.super_admin_id:
            return ActionResult(False, "Bu ID Super Admin hisoblanadi.")
        existing = await self._find_identifier(ident)
        if existing is not None:
            if existing["role"] == "admin":
                return ActionResult(False, "Bu ID ADMINLAR ro‘yxatida; adminlar faqat ID orqali boshqariladi.")
            state = "faol" if int(existing["is_active"]) == 1 else "ruxsati o‘chirilgan"
            return ActionResult(
                False,
                f"Bu foydalanuvchi allaqachon IGROKLAR ro‘yxatida ({state}).",
                dict(existing),
            )
        try:
            person_id = await self.db.insert_person(
                telegram_id=int(ident.value) if ident.kind == "telegram_id" else None,
                username=str(ident.value) if ident.kind == "username" else None,
                role="user",
                is_active=True,
                created_by=actor.telegram_id,
            )
        except sqlite3.IntegrityError:
            return ActionResult(False, "Bu ID yoki username boshqa yozuv bilan band.")
        person = await self.get_person(person_id)
        label = f"@{ident.value}" if ident.kind == "username" else str(ident.value)
        await self._audit("INFO", "permissions", f"Foydalanuvchi qo‘shildi: {label}", actor.telegram_id)
        return ActionResult(True, f"✅ Foydalanuvchi qo‘shildi: {label}", person)

    async def grant_user_access(self, raw_identifier: str, actor: Access) -> ActionResult:
        """Activate an existing ordinary user or add a new one in one step."""
        if not actor.is_super_admin:
            return ActionResult(False, "Foydalanuvchiga ruxsatni faqat Super Admin bera oladi.")
        ident = parse_person_identifier(raw_identifier)
        if ident is None:
            return ActionResult(False, "Noto‘g‘ri format. Telegram ID yoki @username kiriting.")
        if ident.kind == "telegram_id" and int(ident.value) == self.super_admin_id:
            return ActionResult(False, "Super Admin allaqachon to‘liq ruxsatga ega.")
        existing = await self._find_identifier(ident)
        if existing is not None:
            if existing["role"] == "admin":
                return ActionResult(False, "Bu ID ADMINLAR ro‘yxatida va allaqachon ruxsatga ega.")
            if int(existing["is_active"]) == 1:
                return ActionResult(False, "Bu foydalanuvchining ruxsati allaqachon faol.", dict(existing))
            await self.db.set_person_active(int(existing["id"]), True)
            updated = await self.get_person(int(existing["id"]))
            label = self._person_label(updated or dict(existing))
            await self._audit("INFO", "permissions", f"Ruxsat tiklandi: {label}", actor.telegram_id)
            return ActionResult(True, f"✅ Ruxsat qayta tiklandi: {label}", updated)

        try:
            person_id = await self.db.insert_person(
                telegram_id=int(ident.value) if ident.kind == "telegram_id" else None,
                username=str(ident.value) if ident.kind == "username" else None,
                role="user",
                is_active=True,
                created_by=actor.telegram_id,
            )
        except sqlite3.IntegrityError:
            return ActionResult(False, "Bu ID yoki username boshqa yozuv bilan band.")
        person = await self.get_person(person_id)
        label = f"@{ident.value}" if ident.kind == "username" else str(ident.value)
        await self._audit("INFO", "permissions", f"Yangi foydalanuvchiga ruxsat berildi: {label}", actor.telegram_id)
        return ActionResult(True, f"✅ Ruxsat berildi: {label}", person)

    async def toggle_user_access(self, person_id: int, actor: Access) -> ActionResult:
        if not actor.is_super_admin:
            return ActionResult(False, "Foydalanuvchi ruxsatini faqat Super Admin o‘zgartira oladi.")
        row = await self.db.get_person(person_id)
        if row is None:
            return ActionResult(False, "Foydalanuvchi topilmadi.")
        if row["role"] != "user":
            return ActionResult(False, "Bu yozuv adminlar ro‘yxatiga tegishli.")
        new_state = int(row["is_active"]) != 1
        await self.db.set_person_active(person_id, new_state)
        if not new_state and row["telegram_id"] is not None:
            await self._revoke_runtime_access(int(row["telegram_id"]))
        updated = await self.get_person(person_id)
        label = self._person_label(updated or dict(row))
        action = "Ruxsat berildi" if new_state else "Ruxsat bekor qilindi"
        await self._audit("INFO", "permissions", f"{action}: {label}", actor.telegram_id)
        icon = "✅" if new_state else "⛔"
        return ActionResult(True, f"{icon} {action}: {label}", updated)

    async def delete_person(self, person_id: int, actor: Access) -> ActionResult:
        if not actor.is_admin:
            return ActionResult(False, "Ruxsat yo‘q.")
        row = await self.db.get_person(person_id)
        if row is None:
            return ActionResult(False, "Yozuv topilmadi.")
        if row["telegram_id"] is not None and int(row["telegram_id"]) == self.super_admin_id:
            return ActionResult(False, "Super Adminni o‘chirib bo‘lmaydi.")
        if row["role"] == "admin" and not actor.is_super_admin:
            return ActionResult(False, "Adminni faqat Super Admin o‘chirishi mumkin.")
        if row["role"] == "user" and not actor.is_super_admin:
            return ActionResult(False, "Foydalanuvchini faqat Super Admin o‘chirishi mumkin.")
        if actor.is_super_admin and int(row["id"]) == actor.person_id:
            return ActionResult(False, "O‘zingizni adminlar ro‘yxatidan o‘chira olmaysiz.")
        label = self._person_label(dict(row))
        await self.db.delete_person(person_id)
        if row["telegram_id"] is not None:
            await self._revoke_runtime_access(int(row["telegram_id"]))
        await self._audit("WARNING", "permissions", f"Ro‘yxatdan o‘chirildi ({row['role']}): {label}", actor.telegram_id)
        return ActionResult(True, f"🗑 O‘chirildi: {label}", None)

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _person_label(person: dict[str, Any]) -> str:
        parts: list[str] = []
        if person.get("username"):
            parts.append(f"@{person['username']}")
        if person.get("telegram_id") is not None:
            parts.append(str(person["telegram_id"]))
        return " / ".join(parts) if parts else f"#{person.get('id', '?')}"

    async def _audit(self, level: str, category: str, message: str, actor_id: int | None) -> None:
        await self.db.add_log(level, category, message, actor_id)
        self.logger.info(message)

    async def _revoke_runtime_access(self, telegram_id: int) -> None:
        await self.db.cancel_running_operations_for_user(telegram_id)
        await self.db.clear_ui_state(telegram_id)
        if self.session_manager is not None:
            await self.session_manager.disconnect_owner(
                telegram_id,
                reason="Botdan foydalanish ruxsati bekor qilindi.",
            )
