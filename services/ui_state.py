"""Persistent conversational state so restarts do not break in-progress dialogs."""

from __future__ import annotations

import json
from typing import Any

from database import Database


class UiStateService:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def get(self, user_id: int) -> tuple[str | None, dict[str, Any]]:
        row = await self.db.get_ui_state(int(user_id))
        if row is None:
            return None, {}
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        return str(row["state"]), payload

    async def set(self, user_id: int, state: str, **payload: Any) -> None:
        await self.db.set_ui_state(int(user_id), state, payload)

    async def clear(self, user_id: int) -> None:
        await self.db.clear_ui_state(int(user_id))
