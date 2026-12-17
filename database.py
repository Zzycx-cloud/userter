"""SQLite persistence layer with safe transactions, WAL and online backups."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from config import DEFAULT_ADMIN_IDS, DEFAULT_USERS, SUPER_ADMIN_ID
from utils.time_utils import to_iso, utcnow

SCHEMA_VERSION = 3

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER,
    username TEXT COLLATE NOCASE,
    role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_activity TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_people_telegram_id
    ON people(telegram_id) WHERE telegram_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_people_username
    ON people(username) WHERE username IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_people_role ON people(role);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    session_id TEXT NOT NULL UNIQUE,
    tg_user_id INTEGER NOT NULL UNIQUE,
    username TEXT,
    first_name TEXT,
    phone_last4 TEXT,
    session_enc TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'connecting'
        CHECK (status IN ('connecting', 'active', 'disconnected', 'flood_wait', 'restricted', 'error')),
    session_status TEXT NOT NULL DEFAULT 'connecting',
    connected_at TEXT,
    last_activity TEXT,
    manual_disconnect INTEGER NOT NULL DEFAULT 0 CHECK (manual_disconnect IN (0, 1)),
    permission_status TEXT NOT NULL DEFAULT 'active'
        CHECK (permission_status IN ('active', 'revoked')),
    last_error TEXT,
    flood_until TEXT,
    added_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_checked_at TEXT
);

CREATE TABLE IF NOT EXISTS pending_logins (
    login_id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    phone_enc TEXT NOT NULL,
    phone_last4 TEXT NOT NULL,
    phone_code_hash TEXT NOT NULL,
    temp_session_enc TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('awaiting_code', 'awaiting_password')),
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_logins_owner ON pending_logins(owner_id);

CREATE TABLE IF NOT EXISTS ui_state (
    user_id INTEGER PRIMARY KEY,
    state TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id INTEGER PRIMARY KEY,
    check_membership INTEGER NOT NULL DEFAULT 1 CHECK (check_membership IN (0, 1)),
    delete_inputs INTEGER NOT NULL DEFAULT 0 CHECK (delete_inputs IN (0, 1)),
    report_as_file INTEGER NOT NULL DEFAULT 0 CHECK (report_as_file IN (0, 1)),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS selected_groups (
    user_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    username TEXT,
    chat_type TEXT NOT NULL,
    access_account_ids TEXT NOT NULL DEFAULT '[]',
    validated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'lookup',
    group_id INTEGER,
    group_title TEXT,
    status TEXT NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'completed', 'cancelled', 'failed')),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
    input_hash TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    resolved INTEGER NOT NULL DEFAULT 0,
    username_count INTEGER NOT NULL DEFAULT 0,
    id_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    errors_json TEXT NOT NULL DEFAULT '{}',
    accounts_used TEXT NOT NULL DEFAULT '[]',
    report_text TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_operations_user_status ON operations(user_id, status);
CREATE INDEX IF NOT EXISTS idx_operations_hash ON operations(user_id, input_hash, status);
CREATE INDEX IF NOT EXISTS idx_operations_started ON operations(started_at);

CREATE TABLE IF NOT EXISTS operation_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id INTEGER NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    raw TEXT NOT NULL,
    normalized TEXT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    error_code TEXT,
    error TEXT,
    telegram_id INTEGER,
    username TEXT,
    display_name TEXT,
    in_group INTEGER,
    membership_note TEXT,
    account_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_operation_items_operation ON operation_items(operation_id);
CREATE INDEX IF NOT EXISTS idx_operation_items_group ON operation_items(telegram_id, in_group);

CREATE TABLE IF NOT EXISTS collected_members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_key TEXT NOT NULL,
    group_chat_id INTEGER,
    group_title TEXT,
    telegram_id INTEGER NOT NULL,
    username TEXT,
    display_name TEXT,
    in_group INTEGER,
    source_operation_id INTEGER,
    collected_by INTEGER,
    collected_at TEXT NOT NULL,
    UNIQUE(group_key, telegram_id)
);
CREATE INDEX IF NOT EXISTS idx_collected_members_group ON collected_members(group_key);

CREATE TABLE IF NOT EXISTS chat_analysis_state (
    operation_id INTEGER PRIMARY KEY REFERENCES operations(id) ON DELETE CASCADE,
    cursor_message_id INTEGER NOT NULL DEFAULT 0,
    scanned_messages INTEGER NOT NULL DEFAULT 0,
    total_messages INTEGER NOT NULL DEFAULT 0,
    unidentified_messages INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_analysis_members (
    operation_id INTEGER NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    telegram_id INTEGER NOT NULL,
    username TEXT,
    display_name TEXT NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 1,
    first_message_id INTEGER,
    last_message_id INTEGER,
    is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (operation_id, telegram_id)
);
CREATE INDEX IF NOT EXISTS idx_chat_analysis_members_page
    ON chat_analysis_members(operation_id, telegram_id);

CREATE TABLE IF NOT EXISTS chat_analysis_admins (
    operation_id INTEGER NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
    telegram_id INTEGER NOT NULL,
    PRIMARY KEY (operation_id, telegram_id)
);

CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL,
    category TEXT NOT NULL,
    actor_id INTEGER,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logs_level ON logs(level);
CREATE INDEX IF NOT EXISTS idx_logs_created ON logs(created_at);
"""

_LOG_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")
_LOG_PHONE_RE = re.compile(r"(?<![\w+])\+\d{8,15}(?!\w)")


class PersonalSessionLimitError(ValueError):
    """Raised when an owner already has one or more personal Telegram sessions."""


def _sanitize_log_message(message: str) -> str:
    text = _LOG_TOKEN_RE.sub("***TOKEN***", str(message))
    text = _LOG_PHONE_RE.sub("+***PHONE***", text)
    return text[:1000]


class Database:
    """A small repository over SQLite. Every public method uses its own connection."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[aiosqlite.Connection]:
        db = await aiosqlite.connect(str(self.path), timeout=30.0)
        db.row_factory = aiosqlite.Row
        try:
            await db.execute("PRAGMA foreign_keys = ON")
            await db.execute("PRAGMA busy_timeout = 10000")
            await db.execute("PRAGMA synchronous = NORMAL")
            yield db
        finally:
            await db.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                await db.rollback()
                raise
            else:
                await db.commit()

    async def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            async with self._connection() as db:
                await db.execute("PRAGMA journal_mode = WAL")
                check_row = await (await db.execute("PRAGMA quick_check")).fetchone()
                if check_row is None or str(check_row[0]).lower() != "ok":
                    detail = str(check_row[0]) if check_row is not None else "natija qaytmadi"
                    raise RuntimeError(f"SQLite bazasi buzilgan yoki to‘liq emas: {detail}")
                version_row = await (await db.execute("PRAGMA user_version")).fetchone()
                version = int(version_row[0]) if version_row else 0
                if version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Ma’lumotlar bazasi versiyasi ({version}) dasturdan yangiroq ({SCHEMA_VERSION})."
                    )
                if version == 0:
                    await db.executescript(SCHEMA_SQL)
                    await db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    await db.commit()
                elif version == 1:
                    await self._migrate_v1_to_v2(db)
                    await self._migrate_v2_to_v3(db)
                    await db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    await db.commit()
                elif version == 2:
                    await self._migrate_v2_to_v3(db)
                    await db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    await db.commit()
        except sqlite3.DatabaseError as exc:
            raise RuntimeError(f"SQLite bazasini ochib yoki tekshirib bo‘lmadi: {exc}") from exc
        await self._seed_defaults()

    async def _migrate_v1_to_v2(self, db: aiosqlite.Connection) -> None:
        """Add explicit per-user session identity and authorization metadata."""
        people_columns = {
            str(row["name"])
            for row in await (await db.execute("PRAGMA table_info(people)")).fetchall()
        }
        account_columns = {
            str(row["name"])
            for row in await (await db.execute("PRAGMA table_info(accounts)")).fetchall()
        }
        if "last_activity" not in people_columns:
            await db.execute("ALTER TABLE people ADD COLUMN last_activity TEXT")
        for name, declaration in (
            ("user_id", "INTEGER"),
            ("session_id", "TEXT"),
            ("session_status", "TEXT NOT NULL DEFAULT 'disconnected'"),
            ("connected_at", "TEXT"),
            ("last_activity", "TEXT"),
            ("manual_disconnect", "INTEGER NOT NULL DEFAULT 0"),
            ("permission_status", "TEXT NOT NULL DEFAULT 'active'"),
        ):
            if name not in account_columns:
                await db.execute(f"ALTER TABLE accounts ADD COLUMN {name} {declaration}")

        rows = await (await db.execute(
            "SELECT id, owner_id, status, added_at, updated_at FROM accounts"
        )).fetchall()
        for row in rows:
            owner_id = int(row["owner_id"])
            person = await (
                await db.execute("SELECT is_active FROM people WHERE telegram_id = ?", (owner_id,))
            ).fetchone()
            is_known_bootstrap_admin = owner_id == SUPER_ADMIN_ID
            permission_status = (
                "active"
                if (person is not None and int(person["is_active"]) == 1) or is_known_bootstrap_admin
                else "revoked"
            )
            connected_at = str(row["added_at"]) if row["status"] == "active" else None
            await db.execute(
                """
                UPDATE accounts
                SET user_id = ?, session_id = ?, session_status = ?, connected_at = ?,
                    last_activity = ?, permission_status = ?
                WHERE id = ?
                """,
                (
                    owner_id,
                    uuid.uuid4().hex,
                    str(row["status"]),
                    connected_at,
                    str(row["updated_at"]),
                    permission_status,
                    int(row["id"]),
                ),
            )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_session_id ON accounts(session_id)"
        )

    async def _migrate_v2_to_v3(self, db: aiosqlite.Connection) -> None:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS chat_analysis_state (
                operation_id INTEGER PRIMARY KEY REFERENCES operations(id) ON DELETE CASCADE,
                cursor_message_id INTEGER NOT NULL DEFAULT 0,
                scanned_messages INTEGER NOT NULL DEFAULT 0,
                total_messages INTEGER NOT NULL DEFAULT 0,
                unidentified_messages INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_analysis_members (
                operation_id INTEGER NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
                telegram_id INTEGER NOT NULL,
                username TEXT,
                display_name TEXT NOT NULL,
                message_count INTEGER NOT NULL DEFAULT 1,
                first_message_id INTEGER,
                last_message_id INTEGER,
                is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
                updated_at TEXT NOT NULL,
                PRIMARY KEY (operation_id, telegram_id)
            );
            CREATE INDEX IF NOT EXISTS idx_chat_analysis_members_page
                ON chat_analysis_members(operation_id, telegram_id);
            CREATE TABLE IF NOT EXISTS chat_analysis_admins (
                operation_id INTEGER NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
                telegram_id INTEGER NOT NULL,
                PRIMARY KEY (operation_id, telegram_id)
            );
            """
        )

    async def _seed_defaults(self) -> None:
        """Seed the initial people list exactly once (deleted defaults stay deleted)."""
        async with self.transaction() as db:
            row = await (await db.execute("SELECT value FROM app_meta WHERE key = 'defaults_seeded'")).fetchone()
            if row is not None:
                return
            now = to_iso()
            for admin_id in DEFAULT_ADMIN_IDS:
                await db.execute(
                    """
                    INSERT OR IGNORE INTO people
                        (telegram_id, username, role, is_active, created_by, created_at, updated_at)
                    VALUES (?, NULL, 'admin', 1, ?, ?, ?)
                    """,
                    (int(admin_id), SUPER_ADMIN_ID, now, now),
                )
            for kind, raw_value in DEFAULT_USERS:
                if kind == "username":
                    await db.execute(
                        """
                        INSERT OR IGNORE INTO people
                            (telegram_id, username, role, is_active, created_by, created_at, updated_at)
                        VALUES (NULL, ?, 'user', 1, ?, ?, ?)
                        """,
                        (raw_value.lower(), SUPER_ADMIN_ID, now, now),
                    )
                else:
                    await db.execute(
                        """
                        INSERT OR IGNORE INTO people
                            (telegram_id, username, role, is_active, created_by, created_at, updated_at)
                        VALUES (?, NULL, 'user', 1, ?, ?, ?)
                        """,
                        (int(raw_value), SUPER_ADMIN_ID, now, now),
                    )
            await db.execute(
                "INSERT INTO app_meta(key, value) VALUES ('defaults_seeded', ?)",
                (now,),
            )

    # ------------------------------------------------------------------ meta

    async def get_meta(self, key: str, default: str | None = None) -> str | None:
        async with self._connection() as db:
            row = await (await db.execute("SELECT value FROM app_meta WHERE key = ?", (key,))).fetchone()
            return row["value"] if row else default

    async def set_meta(self, key: str, value: str) -> None:
        async with self.transaction() as db:
            await db.execute(
                "INSERT INTO app_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    async def ping(self) -> bool:
        async with self._connection() as db:
            row = await (await db.execute("SELECT 1 AS ok")).fetchone()
            return bool(row and row["ok"] == 1)

    # ----------------------------------------------------------------- people

    async def get_person_by_telegram_id(self, telegram_id: int) -> aiosqlite.Row | None:
        async with self._connection() as db:
            return await (
                await db.execute("SELECT * FROM people WHERE telegram_id = ?", (int(telegram_id),))
            ).fetchone()

    async def user_has_active_permission(self, telegram_id: int) -> bool:
        tg_id = int(telegram_id)
        if tg_id == SUPER_ADMIN_ID:
            return True
        person = await self.get_person_by_telegram_id(tg_id)
        return person is not None and int(person["is_active"]) == 1

    async def get_person_by_username(self, username: str) -> aiosqlite.Row | None:
        async with self._connection() as db:
            return await (
                await db.execute(
                    "SELECT * FROM people WHERE username = ? COLLATE NOCASE",
                    (username.strip().lstrip("@").lower(),),
                )
            ).fetchone()

    async def get_person(self, person_id: int) -> aiosqlite.Row | None:
        async with self._connection() as db:
            return await (await db.execute("SELECT * FROM people WHERE id = ?", (int(person_id),))).fetchone()

    async def list_people(
        self,
        role: str | None = None,
        active: bool | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[aiosqlite.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        if active is not None:
            clauses.append("is_active = ?")
            params.append(1 if active else 0)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM people {where} ORDER BY role DESC, id ASC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset)])
        async with self._connection() as db:
            return list(await (await db.execute(sql, params)).fetchall())

    async def count_people(self, role: str | None = None, active: bool | None = None) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        if active is not None:
            clauses.append("is_active = ?")
            params.append(1 if active else 0)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._connection() as db:
            row = await (await db.execute(f"SELECT COUNT(*) AS c FROM people {where}", params)).fetchone()
            return int(row["c"]) if row else 0

    async def insert_person(
        self,
        *,
        telegram_id: int | None,
        username: str | None,
        role: str,
        is_active: bool = True,
        created_by: int | None = None,
    ) -> int:
        now = to_iso()
        async with self.transaction() as db:
            cur = await db.execute(
                """
                INSERT INTO people
                    (telegram_id, username, role, is_active, created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(telegram_id) if telegram_id is not None else None,
                    username.lower() if username else None,
                    role,
                    1 if is_active else 0,
                    created_by,
                    now,
                    now,
                ),
            )
            if telegram_id is not None:
                await db.execute(
                    "UPDATE accounts SET permission_status = ? WHERE user_id = ?",
                    ("active" if is_active else "revoked", int(telegram_id)),
                )
            return int(cur.lastrowid)

    async def update_person_fields(self, person_id: int, fields: dict[str, Any]) -> bool:
        allowed = {"telegram_id", "username", "role", "is_active"}
        updates: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "username" and isinstance(value, str):
                value = value.lower()
            if key == "is_active":
                value = 1 if value else 0
            updates.append(f"{key} = ?")
            params.append(value)
        if not updates:
            return False
        updates.append("updated_at = ?")
        params.append(to_iso())
        params.append(int(person_id))
        async with self.transaction() as db:
            previous = await (
                await db.execute("SELECT telegram_id FROM people WHERE id = ?", (int(person_id),))
            ).fetchone()
            cur = await db.execute(f"UPDATE people SET {', '.join(updates)} WHERE id = ?", params)
            if cur.rowcount and ({"telegram_id", "is_active"} & fields.keys()):
                current = await (
                    await db.execute("SELECT telegram_id, is_active FROM people WHERE id = ?", (int(person_id),))
                ).fetchone()
                old_tg_id = int(previous["telegram_id"]) if previous and previous["telegram_id"] is not None else None
                new_tg_id = int(current["telegram_id"]) if current and current["telegram_id"] is not None else None
                if old_tg_id is not None and old_tg_id != new_tg_id:
                    await db.execute(
                        "UPDATE accounts SET permission_status = 'revoked' WHERE user_id = ?",
                        (old_tg_id,),
                    )
                if new_tg_id is not None and current is not None:
                    await db.execute(
                        "UPDATE accounts SET permission_status = ? WHERE user_id = ?",
                        ("active" if int(current["is_active"]) == 1 else "revoked", new_tg_id),
                    )
            return cur.rowcount > 0

    async def set_person_active(self, person_id: int, active: bool) -> bool:
        return await self.update_person_fields(person_id, {"is_active": active})

    async def delete_person(self, person_id: int) -> bool:
        async with self.transaction() as db:
            row = await (
                await db.execute("SELECT telegram_id FROM people WHERE id = ?", (int(person_id),))
            ).fetchone()
            if row is not None and row["telegram_id"] is not None:
                await db.execute(
                    "UPDATE accounts SET permission_status = 'revoked' WHERE user_id = ?",
                    (int(row["telegram_id"]),),
                )
            cur = await db.execute("DELETE FROM people WHERE id = ?", (int(person_id),))
            return cur.rowcount > 0

    async def touch_user_activity(self, user_id: int) -> None:
        now = to_iso()
        async with self.transaction() as db:
            await db.execute(
                "UPDATE people SET last_activity = ? WHERE telegram_id = ?",
                (now, int(user_id)),
            )
            await db.execute(
                "UPDATE accounts SET last_activity = ? WHERE user_id = ?",
                (now, int(user_id)),
            )

    async def list_people_with_session_state(
        self,
        role: str | None = None,
        active: bool | None = None,
    ) -> list[aiosqlite.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if role is not None:
            clauses.append("p.role = ?")
            params.append(role)
        if active is not None:
            clauses.append("p.is_active = ?")
            params.append(1 if active else 0)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT p.id,
                   p.telegram_id,
                   p.username,
                   p.role,
                   p.is_active,
                   p.created_by,
                   p.created_at,
                   p.updated_at,
                   COALESCE(s.session_count, 0) AS session_count,
                   COALESCE(s.active_session_count, 0) AS active_session_count,
                   s.session_status,
                   s.connected_at,
                   COALESCE(p.last_activity, s.last_activity) AS last_activity,
                   CASE WHEN p.is_active = 1 THEN 'active' ELSE 'revoked' END AS permission_status
            FROM people AS p
            LEFT JOIN (
                SELECT user_id,
                       COUNT(*) AS session_count,
                       SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active_session_count,
                       GROUP_CONCAT(status, ', ') AS session_status,
                       MAX(connected_at) AS connected_at,
                       MAX(last_activity) AS last_activity
                FROM accounts
                GROUP BY user_id
            ) AS s ON s.user_id = p.telegram_id
            {where}
            ORDER BY p.role DESC, p.id ASC
        """
        async with self._connection() as db:
            return list(await (await db.execute(sql, params)).fetchall())

    # --------------------------------------------------------------- accounts

    async def create_account(
        self,
        *,
        owner_id: int,
        tg_user_id: int,
        username: str | None,
        first_name: str | None,
        phone_last4: str,
        session_enc: str,
        status: str = "connecting",
    ) -> int:
        now = to_iso()
        async with self.transaction() as db:
            owner_id = int(owner_id)
            existing = await (
                await db.execute(
                    "SELECT COUNT(*) AS c FROM accounts WHERE user_id = ? OR owner_id = ?",
                    (owner_id, owner_id),
                )
            ).fetchone()
            if existing is not None and int(existing["c"]) > 0:
                raise PersonalSessionLimitError(
                    "Har bir foydalanuvchiga faqat bitta shaxsiy Telegram session ruxsat etiladi."
                )
            person = await (
                await db.execute("SELECT is_active FROM people WHERE telegram_id = ?", (owner_id,))
            ).fetchone()
            is_known_bootstrap_admin = owner_id == SUPER_ADMIN_ID
            if (
                person is not None and int(person["is_active"]) != 1
            ) or (person is None and not is_known_bootstrap_admin):
                raise PermissionError("Foydalanuvchi ruxsati bekor qilingan.")
            cur = await db.execute(
                """
                INSERT INTO accounts
                    (owner_id, user_id, session_id, tg_user_id, username, first_name, phone_last4, session_enc,
                     status, session_status, connected_at, last_activity, permission_status,
                     last_error, flood_until, added_at, updated_at, last_checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 'active', NULL, NULL, ?, ?, NULL)
                """,
                (
                    owner_id,
                    owner_id,
                    uuid.uuid4().hex,
                    int(tg_user_id),
                    username.lower() if username else None,
                    first_name,
                    phone_last4,
                    session_enc,
                    status,
                    status,
                    now,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    async def get_account(self, account_id: int) -> aiosqlite.Row | None:
        async with self._connection() as db:
            return await (await db.execute("SELECT * FROM accounts WHERE id = ?", (int(account_id),))).fetchone()

    async def get_account_by_tg_user(self, tg_user_id: int) -> aiosqlite.Row | None:
        async with self._connection() as db:
            return await (
                await db.execute("SELECT * FROM accounts WHERE tg_user_id = ?", (int(tg_user_id),))
            ).fetchone()

    async def list_accounts(
        self,
        owner_id: int | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[aiosqlite.Row]:
        params: list[Any] = []
        sql = "SELECT * FROM accounts"
        if owner_id is not None:
            sql += " WHERE owner_id = ?"
            params.append(int(owner_id))
        sql += " ORDER BY id ASC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset)])
        async with self._connection() as db:
            return list(await (await db.execute(sql, params)).fetchall())

    async def count_accounts(self, owner_id: int | None = None) -> int:
        async with self._connection() as db:
            if owner_id is None:
                row = await (await db.execute("SELECT COUNT(*) AS c FROM accounts")).fetchone()
            else:
                row = await (
                    await db.execute("SELECT COUNT(*) AS c FROM accounts WHERE owner_id = ?", (int(owner_id),))
                ).fetchone()
            return int(row["c"]) if row else 0

    async def count_accounts_by_status(self) -> dict[str, int]:
        async with self._connection() as db:
            rows = await (
                await db.execute("SELECT status, COUNT(*) AS c FROM accounts GROUP BY status")
            ).fetchall()
            return {str(row["status"]): int(row["c"]) for row in rows}

    async def replace_account_session(
        self,
        account_id: int,
        *,
        session_enc: str,
        phone_last4: str,
        username: str | None,
        first_name: str | None,
    ) -> bool:
        now = to_iso()
        async with self.transaction() as db:
            row = await (
                await db.execute(
                    "SELECT owner_id, permission_status FROM accounts WHERE id = ?",
                    (int(account_id),),
                )
            ).fetchone()
            if row is None:
                return False
            owner_id = int(row["owner_id"])
            person = await (
                await db.execute("SELECT is_active FROM people WHERE telegram_id = ?", (owner_id,))
            ).fetchone()
            is_known_bootstrap_admin = owner_id == SUPER_ADMIN_ID
            if (
                row["permission_status"] != "active"
                or (person is not None and int(person["is_active"]) != 1)
                or (person is None and not is_known_bootstrap_admin)
            ):
                raise PermissionError("Foydalanuvchi ruxsati bekor qilingan.")
            cur = await db.execute(
                """
                UPDATE accounts
                SET session_enc = ?, phone_last4 = ?, username = ?, first_name = ?,
                    session_id = ?, status = 'connecting', session_status = 'connecting',
                    connected_at = NULL, last_activity = ?, manual_disconnect = 0,
                    last_error = NULL, flood_until = NULL,
                    updated_at = ?, last_checked_at = NULL
                WHERE id = ?
                """,
                (
                    session_enc,
                    phone_last4,
                    username.lower() if username else None,
                    first_name,
                    uuid.uuid4().hex,
                    now,
                    now,
                    int(account_id),
                ),
            )
            return cur.rowcount > 0

    async def set_account_status(
        self,
        account_id: int,
        status: str,
        *,
        last_error: str | None = None,
        flood_until: str | None = None,
        username: str | None = None,
        first_name: str | None = None,
        update_identity: bool = False,
        manual_disconnect: bool | None = None,
    ) -> bool:
        now = to_iso()
        sets = [
            "status = ?",
            "session_status = ?",
            "last_error = ?",
            "flood_until = ?",
            "updated_at = ?",
            "last_checked_at = ?",
            "last_activity = ?",
            "connected_at = CASE WHEN ? = 'active' AND status != 'active' THEN ? ELSE connected_at END",
            "manual_disconnect = CASE WHEN ? = 'active' THEN 0 ELSE manual_disconnect END",
        ]
        params: list[Any] = [
            status,
            status,
            last_error[:500] if last_error else None,
            flood_until,
            now,
            now,
            now,
            status,
            now,
            status,
        ]
        if update_identity:
            sets.extend(["username = ?", "first_name = ?"])
            params.extend([username.lower() if username else None, first_name])
        if manual_disconnect is not None:
            sets.append("manual_disconnect = ?")
            params.append(1 if manual_disconnect else 0)
        params.append(int(account_id))
        async with self.transaction() as db:
            cur = await db.execute(f"UPDATE accounts SET {', '.join(sets)} WHERE id = ?", params)
            return cur.rowcount > 0

    async def update_account_identity(self, account_id: int, username: str | None, first_name: str | None) -> bool:
        async with self.transaction() as db:
            cur = await db.execute(
                "UPDATE accounts SET username = ?, first_name = ?, updated_at = ? WHERE id = ?",
                (username.lower() if username else None, first_name, to_iso(), int(account_id)),
            )
            return cur.rowcount > 0

    async def delete_account(self, account_id: int) -> bool:
        async with self.transaction() as db:
            cur = await db.execute("DELETE FROM accounts WHERE id = ?", (int(account_id),))
            return cur.rowcount > 0

    # ---------------------------------------------------------- pending logins

    async def create_pending_login(
        self,
        *,
        login_id: str,
        owner_id: int,
        phone_enc: str,
        phone_last4: str,
        phone_code_hash: str,
        temp_session_enc: str,
        stage: str,
        expires_at: str,
    ) -> None:
        now = to_iso()
        async with self.transaction() as db:
            await db.execute(
                """
                INSERT INTO pending_logins
                    (login_id, owner_id, phone_enc, phone_last4, phone_code_hash, temp_session_enc,
                     stage, attempts, created_at, updated_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    login_id,
                    int(owner_id),
                    phone_enc,
                    phone_last4,
                    phone_code_hash,
                    temp_session_enc,
                    stage,
                    now,
                    now,
                    expires_at,
                ),
            )

    async def get_pending_login(self, login_id: str) -> aiosqlite.Row | None:
        async with self._connection() as db:
            return await (
                await db.execute("SELECT * FROM pending_logins WHERE login_id = ?", (login_id,))
            ).fetchone()

    async def list_pending_logins_for_owner(self, owner_id: int) -> list[aiosqlite.Row]:
        async with self._connection() as db:
            return list(
                await (
                    await db.execute(
                        "SELECT * FROM pending_logins WHERE owner_id = ? ORDER BY created_at DESC",
                        (int(owner_id),),
                    )
                ).fetchall()
            )

    async def update_pending_login(self, login_id: str, fields: dict[str, Any]) -> bool:
        allowed = {"stage", "temp_session_enc", "attempts", "expires_at", "phone_code_hash"}
        updates: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key in allowed:
                updates.append(f"{key} = ?")
                params.append(value)
        if not updates:
            return False
        updates.append("updated_at = ?")
        params.append(to_iso())
        params.append(login_id)
        async with self.transaction() as db:
            cur = await db.execute(
                f"UPDATE pending_logins SET {', '.join(updates)} WHERE login_id = ?", params
            )
            return cur.rowcount > 0

    async def delete_pending_login(self, login_id: str) -> bool:
        async with self.transaction() as db:
            cur = await db.execute("DELETE FROM pending_logins WHERE login_id = ?", (login_id,))
            return cur.rowcount > 0

    async def cleanup_expired_pending_logins(self, now_iso: str) -> list[dict[str, Any]]:
        async with self.transaction() as db:
            rows = await (
                await db.execute(
                    "SELECT * FROM pending_logins WHERE expires_at <= ? ORDER BY created_at ASC",
                    (now_iso,),
                )
            ).fetchall()
            expired = [dict(row) for row in rows]
            if expired:
                await db.execute("DELETE FROM pending_logins WHERE expires_at <= ?", (now_iso,))
            return expired

    # --------------------------------------------------------------- ui state

    async def get_ui_state(self, user_id: int) -> aiosqlite.Row | None:
        async with self._connection() as db:
            return await (
                await db.execute("SELECT * FROM ui_state WHERE user_id = ?", (int(user_id),))
            ).fetchone()

    async def set_ui_state(self, user_id: int, state: str, payload: dict[str, Any] | None = None) -> None:
        async with self.transaction() as db:
            await db.execute(
                """
                INSERT INTO ui_state(user_id, state, payload, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    state = excluded.state,
                    payload = excluded.payload,
                    updated_at = excluded.updated_at
                """,
                (
                    int(user_id),
                    state,
                    json.dumps(payload or {}, ensure_ascii=False),
                    to_iso(),
                ),
            )

    async def clear_ui_state(self, user_id: int) -> None:
        async with self.transaction() as db:
            await db.execute("DELETE FROM ui_state WHERE user_id = ?", (int(user_id),))

    # ---------------------------------------------------------- user settings

    async def get_user_settings(self, user_id: int) -> aiosqlite.Row:
        async with self.transaction() as db:
            await db.execute(
                "INSERT OR IGNORE INTO user_settings(user_id, updated_at) VALUES (?, ?)",
                (int(user_id), to_iso()),
            )
            row = await (
                await db.execute("SELECT * FROM user_settings WHERE user_id = ?", (int(user_id),))
            ).fetchone()
            if row is None:
                raise RuntimeError("Foydalanuvchi sozlamalarini olishning iloji bo‘lmadi.")
            return row

    async def update_user_setting(self, user_id: int, key: str, value: bool) -> bool:
        allowed = {"check_membership", "delete_inputs", "report_as_file"}
        if key not in allowed:
            return False
        async with self.transaction() as db:
            await db.execute(
                "INSERT OR IGNORE INTO user_settings(user_id, updated_at) VALUES (?, ?)",
                (int(user_id), to_iso()),
            )
            cur = await db.execute(
                f"UPDATE user_settings SET {key} = ?, updated_at = ? WHERE user_id = ?",
                (1 if value else 0, to_iso(), int(user_id)),
            )
            return cur.rowcount > 0

    # --------------------------------------------------------- selected groups

    async def set_selected_group(
        self,
        user_id: int,
        *,
        chat_id: int,
        title: str,
        username: str | None,
        chat_type: str,
        access_account_ids: Sequence[int],
        validated_at: str,
    ) -> None:
        async with self.transaction() as db:
            await db.execute(
                """
                INSERT INTO selected_groups
                    (user_id, chat_id, title, username, chat_type, access_account_ids, validated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    chat_id = excluded.chat_id,
                    title = excluded.title,
                    username = excluded.username,
                    chat_type = excluded.chat_type,
                    access_account_ids = excluded.access_account_ids,
                    validated_at = excluded.validated_at
                """,
                (
                    int(user_id),
                    int(chat_id),
                    title,
                    username.lower() if username else None,
                    chat_type,
                    json.dumps([int(item) for item in access_account_ids]),
                    validated_at,
                ),
            )

    async def get_selected_group(self, user_id: int) -> aiosqlite.Row | None:
        async with self._connection() as db:
            return await (
                await db.execute("SELECT * FROM selected_groups WHERE user_id = ?", (int(user_id),))
            ).fetchone()

    async def clear_selected_group(self, user_id: int) -> None:
        async with self.transaction() as db:
            await db.execute("DELETE FROM selected_groups WHERE user_id = ?", (int(user_id),))

    async def count_selected_groups(self) -> int:
        async with self._connection() as db:
            row = await (await db.execute("SELECT COUNT(*) AS c FROM selected_groups")).fetchone()
            return int(row["c"]) if row else 0

    # ------------------------------------------------------------- operations

    async def begin_operation(
        self,
        *,
        user_id: int,
        kind: str,
        group_id: int | None,
        group_title: str | None,
        input_hash: str,
        total: int,
        accounts_used: Sequence[str],
        duplicate_window_seconds: int,
    ) -> tuple[str, dict[str, Any]]:
        """Atomically reject a parallel run or return a recent identical completed report."""
        started_at = to_iso()
        since_iso = to_iso(utcnow() - timedelta(seconds=duplicate_window_seconds))
        async with self.transaction() as db:
            running = await (
                await db.execute(
                    "SELECT * FROM operations WHERE user_id = ? AND status = 'running' "
                    "ORDER BY id DESC LIMIT 1",
                    (int(user_id),),
                )
            ).fetchone()
            if running is not None:
                return "running", dict(running)
            if duplicate_window_seconds > 0:
                duplicate = await (
                    await db.execute(
                        """
                        SELECT * FROM operations
                        WHERE user_id = ? AND input_hash = ? AND status = 'completed'
                          AND finished_at IS NOT NULL AND finished_at >= ?
                        ORDER BY id DESC LIMIT 1
                        """,
                        (int(user_id), input_hash, since_iso),
                    )
                ).fetchone()
                if duplicate is not None:
                    return "duplicate", dict(duplicate)
            cur = await db.execute(
                """
                INSERT INTO operations
                    (user_id, kind, group_id, group_title, status, input_hash, total,
                     accounts_used, started_at)
                VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (
                    int(user_id),
                    kind,
                    int(group_id) if group_id is not None else None,
                    group_title,
                    input_hash,
                    int(total),
                    json.dumps(list(accounts_used), ensure_ascii=False),
                    started_at,
                ),
            )
            operation_id = int(cur.lastrowid)
            row = await (
                await db.execute("SELECT * FROM operations WHERE id = ?", (operation_id,))
            ).fetchone()
            return "created", dict(row)

    async def update_operation_progress(
        self,
        operation_id: int,
        *,
        resolved: int,
        username_count: int,
        id_count: int,
        error_count: int,
        accounts_used: Sequence[str],
    ) -> None:
        async with self.transaction() as db:
            await db.execute(
                """
                UPDATE operations
                SET resolved = ?, username_count = ?, id_count = ?, error_count = ?, accounts_used = ?
                WHERE id = ? AND status = 'running'
                """,
                (
                    int(resolved),
                    int(username_count),
                    int(id_count),
                    int(error_count),
                    json.dumps(list(accounts_used), ensure_ascii=False),
                    int(operation_id),
                ),
            )

    async def finish_operation(
        self,
        operation_id: int,
        *,
        status: str,
        resolved: int,
        username_count: int,
        id_count: int,
        error_count: int,
        errors_breakdown: dict[str, int],
        accounts_used: Sequence[str],
        report_text: str,
    ) -> None:
        async with self.transaction() as db:
            await db.execute(
                """
                UPDATE operations
                SET status = ?, resolved = ?, username_count = ?, id_count = ?, error_count = ?,
                    errors_json = ?, accounts_used = ?, report_text = ?, finished_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    int(resolved),
                    int(username_count),
                    int(id_count),
                    int(error_count),
                    json.dumps(errors_breakdown, ensure_ascii=False),
                    json.dumps(list(accounts_used), ensure_ascii=False),
                    report_text,
                    to_iso(),
                    int(operation_id),
                ),
            )

    async def get_operation(
        self,
        operation_id: int,
        user_id: int | None = None,
    ) -> aiosqlite.Row | None:
        async with self._connection() as db:
            if user_id is None:
                return await (
                    await db.execute("SELECT * FROM operations WHERE id = ?", (int(operation_id),))
                ).fetchone()
            return await (
                await db.execute(
                    "SELECT * FROM operations WHERE id = ? AND user_id = ?",
                    (int(operation_id), int(user_id)),
                )
            ).fetchone()

    async def find_running_operation(self, user_id: int) -> aiosqlite.Row | None:
        async with self._connection() as db:
            return await (
                await db.execute(
                    "SELECT * FROM operations WHERE user_id = ? AND status = 'running' ORDER BY id DESC LIMIT 1",
                    (int(user_id),),
                )
            ).fetchone()

    async def request_operation_cancel(self, operation_id: int, user_id: int) -> bool:
        async with self.transaction() as db:
            cur = await db.execute(
                "UPDATE operations SET cancel_requested = 1 "
                "WHERE id = ? AND user_id = ? AND status = 'running'",
                (int(operation_id), int(user_id)),
            )
            return cur.rowcount > 0

    async def is_operation_cancel_requested(self, operation_id: int) -> bool:
        async with self._connection() as db:
            row = await (
                await db.execute("SELECT cancel_requested FROM operations WHERE id = ?", (int(operation_id),))
            ).fetchone()
            return bool(row and int(row["cancel_requested"]) == 1)

    async def fail_running_operations(self, note: str) -> int:
        """Mark operations interrupted by a restart/shutdown as failed."""
        now = to_iso()
        async with self.transaction() as db:
            cur = await db.execute(
                """
                UPDATE operations
                SET status = 'failed', finished_at = ?,
                    report_text = COALESCE(report_text, '') || ?
                WHERE status = 'running'
                """,
                (now, f"\n{note}"),
            )
            return cur.rowcount

    async def cancel_running_operations_for_user(self, user_id: int) -> int:
        async with self.transaction() as db:
            cur = await db.execute(
                "UPDATE operations SET cancel_requested = 1 WHERE user_id = ? AND status = 'running'",
                (int(user_id),),
            )
            return cur.rowcount

    async def create_chat_analysis_state(self, operation_id: int, total_messages: int) -> None:
        async with self.transaction() as db:
            await db.execute(
                """
                INSERT OR IGNORE INTO chat_analysis_state
                    (operation_id, cursor_message_id, scanned_messages, total_messages,
                     unidentified_messages, updated_at)
                VALUES (?, 0, 0, ?, 0, ?)
                """,
                (int(operation_id), max(0, int(total_messages)), to_iso()),
            )

    async def set_chat_analysis_total(self, operation_id: int, total_messages: int) -> None:
        async with self.transaction() as db:
            await db.execute(
                """
                UPDATE chat_analysis_state
                SET total_messages = MAX(total_messages, ?), updated_at = ?
                WHERE operation_id = ?
                """,
                (max(0, int(total_messages)), to_iso(), int(operation_id)),
            )
            await db.execute(
                """
                UPDATE operations SET total = MAX(total, ?)
                WHERE id = ? AND status = 'running'
                """,
                (max(0, int(total_messages)), int(operation_id)),
            )

    async def set_chat_analysis_admins(self, operation_id: int, admin_ids: Sequence[int]) -> None:
        ids = sorted({int(item) for item in admin_ids if int(item) > 0})
        if not ids:
            return
        now = to_iso()
        async with self.transaction() as db:
            await db.executemany(
                "INSERT OR IGNORE INTO chat_analysis_admins (operation_id, telegram_id) VALUES (?, ?)",
                [(int(operation_id), telegram_id) for telegram_id in ids],
            )
            for start in range(0, len(ids), 400):
                chunk = ids[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(
                    f"""
                    UPDATE chat_analysis_members
                    SET is_admin = 1, updated_at = ?
                    WHERE operation_id = ? AND telegram_id IN ({placeholders})
                    """,
                    [now, int(operation_id), *chunk],
                )

    async def save_chat_analysis_batch(
        self,
        operation_id: int,
        *,
        members: Sequence[dict[str, Any]],
        cursor_message_id: int,
        scanned_increment: int,
        unidentified_increment: int,
    ) -> dict[str, int]:
        now = to_iso()
        rows = [
            (
                int(operation_id),
                int(member["telegram_id"]),
                str(member["username"]).lower() if member.get("username") else None,
                str(member.get("display_name") or member["telegram_id"])[:256],
                max(1, int(member.get("message_count") or 1)),
                int(member["first_message_id"]) if member.get("first_message_id") is not None else None,
                int(member["last_message_id"]) if member.get("last_message_id") is not None else None,
                1 if member.get("is_admin") else 0,
                now,
            )
            for member in members
        ]
        async with self.transaction() as db:
            if rows:
                await db.executemany(
                    """
                    INSERT INTO chat_analysis_members
                        (operation_id, telegram_id, username, display_name, message_count,
                         first_message_id, last_message_id, is_admin, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(operation_id, telegram_id) DO UPDATE SET
                        username = COALESCE(excluded.username, chat_analysis_members.username),
                        display_name = CASE
                            WHEN excluded.display_name != CAST(excluded.telegram_id AS TEXT)
                            THEN excluded.display_name ELSE chat_analysis_members.display_name END,
                        message_count = chat_analysis_members.message_count + excluded.message_count,
                        first_message_id = CASE
                            WHEN chat_analysis_members.first_message_id IS NULL THEN excluded.first_message_id
                            WHEN excluded.first_message_id IS NULL THEN chat_analysis_members.first_message_id
                            ELSE MIN(chat_analysis_members.first_message_id, excluded.first_message_id) END,
                        last_message_id = CASE
                            WHEN chat_analysis_members.last_message_id IS NULL THEN excluded.last_message_id
                            WHEN excluded.last_message_id IS NULL THEN chat_analysis_members.last_message_id
                            ELSE MAX(chat_analysis_members.last_message_id, excluded.last_message_id) END,
                        is_admin = MAX(chat_analysis_members.is_admin, excluded.is_admin),
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
                await db.execute(
                    """
                    UPDATE chat_analysis_members
                    SET is_admin = 1, updated_at = ?
                    WHERE operation_id = ?
                      AND EXISTS (
                          SELECT 1 FROM chat_analysis_admins AS a
                          WHERE a.operation_id = chat_analysis_members.operation_id
                            AND a.telegram_id = chat_analysis_members.telegram_id
                      )
                    """,
                    (now, int(operation_id)),
                )
            await db.execute(
                """
                UPDATE chat_analysis_state
                SET cursor_message_id = ?, scanned_messages = scanned_messages + ?,
                    unidentified_messages = unidentified_messages + ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (
                    int(cursor_message_id),
                    max(0, int(scanned_increment)),
                    max(0, int(unidentified_increment)),
                    now,
                    int(operation_id),
                ),
            )
            stats = await (
                await db.execute(
                    """
                    SELECT COUNT(*) AS total,
                           SUM(CASE WHEN username IS NOT NULL AND username != '' THEN 1 ELSE 0 END) AS usernames,
                           SUM(CASE WHEN username IS NULL OR username = '' THEN 1 ELSE 0 END) AS ids
                    FROM chat_analysis_members WHERE operation_id = ?
                    """,
                    (int(operation_id),),
                )
            ).fetchone()
            counts = {
                "total": int(stats["total"] or 0),
                "usernames": int(stats["usernames"] or 0),
                "ids": int(stats["ids"] or 0),
            }
            await db.execute(
                """
                UPDATE operations
                SET resolved = ?, username_count = ?, id_count = ?
                WHERE id = ? AND status = 'running'
                """,
                (counts["total"], counts["usernames"], counts["ids"], int(operation_id)),
            )
            return counts

    async def get_chat_analysis_state(
        self,
        operation_id: int,
        user_id: int,
    ) -> aiosqlite.Row | None:
        async with self._connection() as db:
            return await (
                await db.execute(
                    """
                    SELECT s.*, o.status, o.group_id, o.group_title, o.accounts_used
                    FROM chat_analysis_state AS s
                    JOIN operations AS o ON o.id = s.operation_id
                    WHERE s.operation_id = ? AND o.user_id = ? AND o.kind = 'chat_analysis'
                    """,
                    (int(operation_id), int(user_id)),
                )
            ).fetchone()

    async def resume_chat_analysis(self, operation_id: int, user_id: int) -> bool:
        async with self.transaction() as db:
            cur = await db.execute(
                """
                UPDATE operations
                SET status = 'running', cancel_requested = 0, finished_at = NULL
                WHERE id = ? AND user_id = ? AND kind = 'chat_analysis'
                  AND status IN ('failed', 'cancelled')
                  AND EXISTS (SELECT 1 FROM chat_analysis_state WHERE operation_id = operations.id)
                  AND EXISTS (
                      SELECT 1 FROM operations AS active
                      WHERE active.user_id = ? AND active.status = 'running' AND active.id != operations.id
                  ) = 0
                """,
                (int(operation_id), int(user_id), int(user_id)),
            )
            return cur.rowcount > 0

    async def list_resumable_chat_analyses(self, user_id: int, limit: int = 10) -> list[aiosqlite.Row]:
        async with self._connection() as db:
            return list(
                await (
                    await db.execute(
                        """
                        SELECT o.*, s.cursor_message_id, s.scanned_messages, s.total_messages
                        FROM operations AS o
                        JOIN chat_analysis_state AS s ON s.operation_id = o.id
                        WHERE o.user_id = ? AND o.kind = 'chat_analysis'
                          AND o.status IN ('cancelled', 'failed')
                        ORDER BY o.id DESC LIMIT ?
                        """,
                        (int(user_id), int(limit)),
                    )
                ).fetchall()
            )

    async def get_chat_analysis_counts(self, operation_id: int, user_id: int) -> dict[str, int]:
        async with self._connection() as db:
            row = await (
                await db.execute(
                    """
                    SELECT COUNT(*) AS total,
                           SUM(CASE WHEN m.username IS NOT NULL AND m.username != '' THEN 1 ELSE 0 END) AS usernames,
                           SUM(CASE WHEN m.username IS NULL OR m.username = '' THEN 1 ELSE 0 END) AS ids,
                           SUM(m.message_count) AS messages
                    FROM chat_analysis_members AS m
                    JOIN operations AS o ON o.id = m.operation_id
                    WHERE m.operation_id = ? AND o.user_id = ? AND o.kind = 'chat_analysis'
                    """,
                    (int(operation_id), int(user_id)),
                )
            ).fetchone()
            state = await (
                await db.execute(
                    """
                    SELECT s.scanned_messages, s.total_messages, s.unidentified_messages
                    FROM chat_analysis_state AS s
                    JOIN operations AS o ON o.id = s.operation_id
                    WHERE s.operation_id = ? AND o.user_id = ?
                    """,
                    (int(operation_id), int(user_id)),
                )
            ).fetchone()
            return {
                "total": int(row["total"] or 0) if row else 0,
                "usernames": int(row["usernames"] or 0) if row else 0,
                "ids": int(row["ids"] or 0) if row else 0,
                "messages": int(row["messages"] or 0) if row else 0,
                "scanned_messages": int(state["scanned_messages"] or 0) if state else 0,
                "total_messages": int(state["total_messages"] or 0) if state else 0,
                "unidentified_messages": int(state["unidentified_messages"] or 0) if state else 0,
            }

    async def list_chat_analysis_members(
        self,
        operation_id: int,
        user_id: int,
        *,
        category: str = "all",
        limit: int = 500,
        offset: int = 0,
    ) -> list[aiosqlite.Row]:
        condition = {
            "all": "1 = 1",
            "username": "m.username IS NOT NULL AND m.username != ''",
            "id": "(m.username IS NULL OR m.username = '')",
        }.get(category)
        if condition is None:
            raise ValueError(f"Unknown member category: {category}")
        async with self._connection() as db:
            return list(
                await (
                    await db.execute(
                        f"""
                        SELECT m.* FROM chat_analysis_members AS m
                        JOIN operations AS o ON o.id = m.operation_id
                        WHERE m.operation_id = ? AND o.user_id = ?
                          AND o.kind = 'chat_analysis' AND {condition}
                        ORDER BY m.telegram_id ASC LIMIT ? OFFSET ?
                        """,
                        (int(operation_id), int(user_id), int(limit), int(offset)),
                    )
                ).fetchall()
            )

    async def list_chat_analysis_admin_ids(
        self,
        operation_id: int,
        user_id: int,
        *,
        limit: int = 500,
        offset: int = 0,
    ) -> list[int]:
        async with self._connection() as db:
            rows = await (
                await db.execute(
                    """
                    SELECT a.telegram_id FROM chat_analysis_admins AS a
                    JOIN operations AS o ON o.id = a.operation_id
                    WHERE a.operation_id = ? AND o.user_id = ? AND o.kind = 'chat_analysis'
                    ORDER BY a.telegram_id ASC LIMIT ? OFFSET ?
                    """,
                    (int(operation_id), int(user_id), int(limit), int(offset)),
                )
            ).fetchall()
            return [int(row["telegram_id"]) for row in rows]

    async def count_chat_analysis_admins(self, operation_id: int, user_id: int) -> int:
        async with self._connection() as db:
            row = await (
                await db.execute(
                    """
                    SELECT COUNT(*) AS c FROM chat_analysis_admins AS a
                    JOIN operations AS o ON o.id = a.operation_id
                    WHERE a.operation_id = ? AND o.user_id = ? AND o.kind = 'chat_analysis'
                    """,
                    (int(operation_id), int(user_id)),
                )
            ).fetchone()
            return int(row["c"] or 0) if row else 0

    async def add_operation_items(self, operation_id: int, items: Sequence[dict[str, Any]]) -> None:
        if not items:
            return
        rows = []
        for item in items:
            in_group = item.get("in_group")
            rows.append(
                (
                    int(operation_id),
                    int(item.get("position", 0)),
                    str(item.get("raw", ""))[:200],
                    item.get("normalized"),
                    str(item.get("kind", "invalid")),
                    str(item.get("status", "error")),
                    item.get("error_code"),
                    item.get("error"),
                    int(item["telegram_id"]) if item.get("telegram_id") is not None else None,
                    item.get("username"),
                    item.get("display_name"),
                    None if in_group is None else (1 if in_group else 0),
                    item.get("membership_note"),
                    int(item["account_id"]) if item.get("account_id") is not None else None,
                )
            )
        async with self.transaction() as db:
            await db.executemany(
                """
                INSERT INTO operation_items
                    (operation_id, position, raw, normalized, kind, status, error_code, error,
                     telegram_id, username, display_name, in_group, membership_note, account_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    async def list_operation_items(self, operation_id: int) -> list[aiosqlite.Row]:
        async with self._connection() as db:
            return list(
                await (
                    await db.execute(
                        "SELECT * FROM operation_items WHERE operation_id = ? ORDER BY position ASC",
                        (int(operation_id),),
                    )
                ).fetchall()
            )

    async def get_known_members(self, group_key: str, telegram_ids: Sequence[int]) -> dict[int, aiosqlite.Row]:
        """Return previously stored group members so lookups are not repeated needlessly."""
        ids = [int(item) for item in telegram_ids]
        if not group_key or not ids:
            return {}
        result: dict[int, aiosqlite.Row] = {}
        async with self._connection() as db:
            for start in range(0, len(ids), 400):
                chunk = ids[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = await (
                    await db.execute(
                        f"SELECT * FROM collected_members WHERE group_key = ? AND telegram_id IN ({placeholders})",
                        [group_key, *chunk],
                    )
                ).fetchall()
                for row in rows:
                    result[int(row["telegram_id"])] = row
        return result

    async def remember_members(self, group_key: str, members: Sequence[dict[str, Any]]) -> int:
        """Persist resolved members (deduplicated by group + Telegram ID)."""
        rows: list[tuple[Any, ...]] = []
        now = to_iso()
        for member in members:
            telegram_id = member.get("telegram_id")
            if telegram_id is None:
                continue
            in_group = member.get("in_group")
            rows.append(
                (
                    group_key,
                    int(member["group_chat_id"]) if member.get("group_chat_id") is not None else None,
                    member.get("group_title"),
                    int(telegram_id),
                    member.get("username"),
                    member.get("display_name"),
                    None if in_group is None else (1 if in_group else 0),
                    int(member["operation_id"]) if member.get("operation_id") is not None else None,
                    int(member["collected_by"]) if member.get("collected_by") is not None else None,
                    now,
                )
            )
        if not rows:
            return 0
        async with self.transaction() as db:
            await db.executemany(
                """
                INSERT INTO collected_members
                    (group_key, group_chat_id, group_title, telegram_id, username, display_name,
                     in_group, source_operation_id, collected_by, collected_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_key, telegram_id) DO UPDATE SET
                    group_chat_id = COALESCE(excluded.group_chat_id, collected_members.group_chat_id),
                    group_title = COALESCE(excluded.group_title, collected_members.group_title),
                    username = COALESCE(excluded.username, collected_members.username),
                    display_name = COALESCE(excluded.display_name, collected_members.display_name),
                    in_group = COALESCE(excluded.in_group, collected_members.in_group),
                    source_operation_id = excluded.source_operation_id,
                    collected_at = excluded.collected_at
                """,
                rows,
            )
        return len(rows)

    async def count_collected_members(self, group_key: str | None = None) -> int:
        async with self._connection() as db:
            if group_key:
                row = await (
                    await db.execute(
                        "SELECT COUNT(*) AS c FROM collected_members WHERE group_key = ? AND in_group = 1",
                        (group_key,),
                    )
                ).fetchone()
            else:
                row = await (
                    await db.execute("SELECT COUNT(*) AS c FROM collected_members WHERE in_group = 1")
                ).fetchone()
            return int(row["c"]) if row else 0

    async def list_collected_members(self, group_key: str, limit: int = 100, offset: int = 0) -> list[aiosqlite.Row]:
        async with self._connection() as db:
            return list(
                await (
                    await db.execute(
                        "SELECT * FROM collected_members WHERE group_key = ? AND in_group = 1 "
                        "ORDER BY id ASC LIMIT ? OFFSET ?",
                        (group_key, int(limit), int(offset)),
                    )
                ).fetchall()
            )

    async def list_operations(self, user_id: int | None = None, limit: int = 10) -> list[aiosqlite.Row]:
        async with self._connection() as db:
            if user_id is None:
                rows = await (
                    await db.execute("SELECT * FROM operations ORDER BY id DESC LIMIT ?", (int(limit),))
                ).fetchall()
            else:
                rows = await (
                    await db.execute(
                        "SELECT * FROM operations WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                        (int(user_id), int(limit)),
                    )
                ).fetchall()
            return list(rows)

    # ------------------------------------------------------------------- logs

    async def add_log(
        self,
        level: str,
        category: str,
        message: str,
        actor_id: int | None = None,
    ) -> None:
        async with self.transaction() as db:
            await db.execute(
                "INSERT INTO logs(level, category, actor_id, message, created_at) VALUES (?, ?, ?, ?, ?)",
                (
                    level.upper()[:10],
                    category[:50],
                    int(actor_id) if actor_id is not None else None,
                    _sanitize_log_message(message),
                    to_iso(),
                ),
            )

    async def list_logs(self, level: str | None = None, limit: int = 50, offset: int = 0) -> list[aiosqlite.Row]:
        async with self._connection() as db:
            if level:
                rows = await (
                    await db.execute(
                        "SELECT * FROM logs WHERE level = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                        (level.upper(), int(limit), int(offset)),
                    )
                ).fetchall()
            else:
                rows = await (
                    await db.execute(
                        "SELECT * FROM logs ORDER BY id DESC LIMIT ? OFFSET ?",
                        (int(limit), int(offset)),
                    )
                ).fetchall()
            return list(rows)

    async def count_logs(self, level: str | None = None) -> int:
        async with self._connection() as db:
            if level:
                row = await (
                    await db.execute("SELECT COUNT(*) AS c FROM logs WHERE level = ?", (level.upper(),))
                ).fetchone()
            else:
                row = await (await db.execute("SELECT COUNT(*) AS c FROM logs")).fetchone()
            return int(row["c"]) if row else 0

    async def prune_logs(self, before_iso: str, keep_last: int = 10000) -> int:
        async with self.transaction() as db:
            cur1 = await db.execute("DELETE FROM logs WHERE created_at < ?", (before_iso,))
            cur2 = await db.execute(
                "DELETE FROM logs WHERE id NOT IN (SELECT id FROM logs ORDER BY id DESC LIMIT ?)",
                (int(keep_last),),
            )
            return int(cur1.rowcount or 0) + int(cur2.rowcount or 0)

    async def prune_operations(self, before_iso: str) -> int:
        async with self.transaction() as db:
            cur = await db.execute(
                "DELETE FROM operations WHERE status != 'running' "
                "AND COALESCE(finished_at, started_at) < ?",
                (before_iso,),
            )
            return int(cur.rowcount or 0)

    # ------------------------------------------------------------------ stats

    async def get_global_stats(self) -> dict[str, int]:
        since_24h = to_iso(utcnow() - timedelta(hours=24))
        async with self._connection() as db:
            async def scalar(sql: str, params: Sequence[Any] = ()) -> int:
                row = await (await db.execute(sql, params)).fetchone()
                return int(row[0]) if row and row[0] is not None else 0

            status_rows = await (
                await db.execute("SELECT status, COUNT(*) AS c FROM accounts GROUP BY status")
            ).fetchall()
            account_statuses = {str(row["status"]): int(row["c"]) for row in status_rows}

            return {
                "users_total": await scalar("SELECT COUNT(*) FROM people WHERE role = 'user'"),
                "users_active": await scalar("SELECT COUNT(*) FROM people WHERE role = 'user' AND is_active = 1"),
                "admins_total": 1 + await scalar("SELECT COUNT(*) FROM people WHERE role = 'admin'"),
                "admins_active": 1 + await scalar(
                    "SELECT COUNT(*) FROM people WHERE role = 'admin' AND is_active = 1"
                ),
                "accounts_total": await scalar("SELECT COUNT(*) FROM accounts"),
                "accounts_active": account_statuses.get("active", 0),
                "accounts_disconnected": account_statuses.get("disconnected", 0),
                "accounts_flood": account_statuses.get("flood_wait", 0),
                "accounts_restricted": account_statuses.get("restricted", 0),
                "accounts_error": account_statuses.get("error", 0),
                "accounts_connecting": account_statuses.get("connecting", 0),
                "groups_selected": await scalar("SELECT COUNT(*) FROM selected_groups"),
                "ops_total": await scalar("SELECT COUNT(*) FROM operations"),
                "ops_completed": await scalar("SELECT COUNT(*) FROM operations WHERE status = 'completed'"),
                "ops_failed": await scalar("SELECT COUNT(*) FROM operations WHERE status = 'failed'"),
                "ops_cancelled": await scalar("SELECT COUNT(*) FROM operations WHERE status = 'cancelled'"),
                "ops_running": await scalar("SELECT COUNT(*) FROM operations WHERE status = 'running'"),
                "ops_24h": await scalar("SELECT COUNT(*) FROM operations WHERE started_at >= ?", (since_24h,)),
                "sum_total": await scalar("SELECT COALESCE(SUM(total), 0) FROM operations"),
                "sum_resolved": await scalar("SELECT COALESCE(SUM(resolved), 0) FROM operations"),
                "sum_username": await scalar("SELECT COALESCE(SUM(username_count), 0) FROM operations"),
                "sum_id": await scalar("SELECT COALESCE(SUM(id_count), 0) FROM operations"),
                "sum_errors": await scalar("SELECT COALESCE(SUM(error_count), 0) FROM operations"),
                "members_collected": await scalar(
                    "SELECT COUNT(*) FROM operation_items WHERE telegram_id IS NOT NULL AND in_group = 1"
                ),
                "log_errors": await scalar("SELECT COUNT(*) FROM logs WHERE level = 'ERROR'"),
            }

    async def get_user_stats(self, user_id: int) -> dict[str, int]:
        uid = int(user_id)
        async with self._connection() as db:
            async def scalar(sql: str, params: Sequence[Any] = (uid,)) -> int:
                row = await (await db.execute(sql, params)).fetchone()
                return int(row[0]) if row and row[0] is not None else 0

            return {
                "ops_total": await scalar("SELECT COUNT(*) FROM operations WHERE user_id = ?"),
                "ops_completed": await scalar(
                    "SELECT COUNT(*) FROM operations WHERE user_id = ? AND status = 'completed'"
                ),
                "ops_failed": await scalar("SELECT COUNT(*) FROM operations WHERE user_id = ? AND status = 'failed'"),
                "ops_cancelled": await scalar(
                    "SELECT COUNT(*) FROM operations WHERE user_id = ? AND status = 'cancelled'"
                ),
                "sum_total": await scalar("SELECT COALESCE(SUM(total), 0) FROM operations WHERE user_id = ?"),
                "sum_resolved": await scalar("SELECT COALESCE(SUM(resolved), 0) FROM operations WHERE user_id = ?"),
                "sum_username": await scalar(
                    "SELECT COALESCE(SUM(username_count), 0) FROM operations WHERE user_id = ?"
                ),
                "sum_id": await scalar("SELECT COALESCE(SUM(id_count), 0) FROM operations WHERE user_id = ?"),
                "sum_errors": await scalar("SELECT COALESCE(SUM(error_count), 0) FROM operations WHERE user_id = ?"),
                "members_collected": await scalar(
                    "SELECT COUNT(*) FROM operation_items oi JOIN operations o ON o.id = oi.operation_id "
                    "WHERE o.user_id = ? AND oi.telegram_id IS NOT NULL AND oi.in_group = 1"
                ),
            }

    # ------------------------------------------------------ maintenance/backup

    async def checkpoint(self) -> None:
        async with self._connection() as db:
            await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    async def backup(self, backup_dir: str | os.PathLike[str], keep: int = 5) -> str | None:
        """Create a consistent online SQLite backup and rotate old copies."""
        if not self.path.exists():
            return None
        target_dir = Path(backup_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = utcnow().strftime("%Y%m%d_%H%M%S_%f")
        target = target_dir / f"userbot_{stamp}.db"
        temp = target_dir / f"userbot_{stamp}.db.tmp"
        source = await aiosqlite.connect(str(self.path), timeout=30.0)
        destination = await aiosqlite.connect(str(temp))
        try:
            await source.backup(destination)
            await destination.commit()
        finally:
            await destination.close()
            await source.close()
        os.replace(temp, target)

        backups = sorted(target_dir.glob("userbot_*.db"), key=lambda item: item.stat().st_mtime, reverse=True)
        for old in backups[max(1, keep) :]:
            try:
                old.unlink()
            except OSError:
                continue
        return str(target)

    async def restore_backup(self, backup_path: str | os.PathLike[str]) -> str | None:
        """Restore a verified backup. Stop the bot before invoking this method.

        The previous database is retained as a sibling rollback file when present.
        """
        source_path = Path(backup_path).expanduser().resolve()
        target_path = self.path.expanduser().resolve()
        if source_path == target_path:
            raise ValueError("Restore manzili joriy database fayli bilan bir xil bo‘lishi mumkin emas.")
        if not source_path.is_file():
            raise FileNotFoundError(f"Backup fayli topilmadi: {source_path}")

        target_path.parent.mkdir(parents=True, exist_ok=True)
        restore_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex}.restore")
        previous_path = target_path.with_name(f"{target_path.name}.before_restore.{uuid.uuid4().hex}.db")
        source: aiosqlite.Connection | None = None
        destination: aiosqlite.Connection | None = None
        moved_previous = False
        try:
            source = await aiosqlite.connect(str(source_path), timeout=30.0)
            destination = await aiosqlite.connect(str(restore_path), timeout=30.0)
            check_row = await (await source.execute("PRAGMA quick_check")).fetchone()
            if check_row is None or str(check_row[0]).lower() != "ok":
                detail = str(check_row[0]) if check_row is not None else "natija qaytmadi"
                raise RuntimeError(f"Backup bazasi buzilgan: {detail}")
            version_row = await (await source.execute("PRAGMA user_version")).fetchone()
            version = int(version_row[0]) if version_row else 0
            if version != SCHEMA_VERSION:
                raise RuntimeError(
                    f"Backup schema versiyasi {version}; kutilgani {SCHEMA_VERSION}."
                )
            await source.backup(destination)
            await destination.commit()
            await destination.close()
            destination = None
            await source.close()
            source = None

            if target_path.exists():
                try:
                    await self.checkpoint()
                except sqlite3.DatabaseError:
                    # A corrupt current database must not prevent restoring a valid backup.
                    pass
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{target_path}{suffix}")
                    if sidecar.exists():
                        sidecar.unlink()
                os.replace(target_path, previous_path)
                moved_previous = True
            os.replace(restore_path, target_path)
        except Exception:
            if moved_previous and previous_path.exists() and not target_path.exists():
                os.replace(previous_path, target_path)
            raise
        finally:
            if destination is not None:
                await destination.close()
            if source is not None:
                await source.close()
            if restore_path.exists():
                restore_path.unlink()
        return str(previous_path) if moved_previous else None
