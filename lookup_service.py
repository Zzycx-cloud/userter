"""Bulk username/ID resolution inside a selected group with strict Telegram limits."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from database import Database
from services.group_service import GroupService
from services.reports import build_full_report, build_summary_report
from userbot import (
    AccountManager,
    AccountUnavailableError,
    IdentifierNotFound,
    IdentifierNotUser,
    is_account_limit_error,
)
from utils.labels import error_code_label
from utils.logger import get_logger
from utils.time_utils import to_iso, utcnow
from utils.validators import GroupReference, split_lookup_text

ProgressCallback = Callable[[str], Awaitable[None]]


class LookupError(Exception):
    """Base error surfaced to the user when an operation cannot start."""


class LookupValidationError(LookupError):
    """Input cannot be processed at all."""


@dataclass(slots=True)
class PendingItem:
    position: int
    raw: str
    kind: str
    normalized: str | None
    value: int | str | None
    error_code: str | None = None
    error: str | None = None


@dataclass(slots=True)
class LookupResult:
    operation_id: int
    status: str
    report_text: str
    total: int
    resolved: int
    username_count: int
    id_count: int
    error_count: int
    errors_breakdown: dict[str, int] = field(default_factory=dict)
    items: list[dict[str, Any]] = field(default_factory=list)
    accounts_used: list[str] = field(default_factory=list)
    summary: str = ""


class LookupService:
    def __init__(
        self,
        db: Database,
        manager: AccountManager,
        groups: GroupService,
        *,
        max_items: int = 500,
        request_delay: float = 0.5,
        duplicate_window: int = 600,
    ) -> None:
        self.db = db
        self.manager = manager
        self.groups = groups
        self.max_items = max_items
        self.request_delay = max(0.0, request_delay)
        self.duplicate_window = duplicate_window
        self.logger = get_logger("lookup")

    # ---------------------------------------------------------------- helpers

    def parse_input(self, text: str) -> tuple[list[PendingItem], dict[str, int]]:
        tokens = split_lookup_text(text)
        if not tokens:
            raise LookupValidationError("Ma’lumot yuborilmadi. Username yoki ID ro‘yxatini kiriting.")
        if len(tokens) > self.max_items:
            raise LookupValidationError(
                f"Bir operatsiyada ko‘pi bilan {self.max_items} ta ma’lumot qabul qilinadi. "
                f"Siz {len(tokens)} ta yubordingiz."
            )

        from utils.validators import parse_lookup_token

        items: list[PendingItem] = []
        seen: dict[str, PendingItem] = {}
        duplicates = 0
        for position, token in enumerate(tokens):
            kind, value, normalized, error = parse_lookup_token(token)
            if error is not None:
                items.append(
                    PendingItem(
                        position=position,
                        raw=token,
                        kind="invalid",
                        normalized=None,
                        value=None,
                        error_code="invalid",
                        error="Format noto‘g‘ri.",
                    )
                )
                continue
            assert normalized is not None
            if normalized in seen:
                original = seen[normalized]
                items.append(
                    PendingItem(
                        position=position,
                        raw=token,
                        kind=kind,
                        normalized=normalized,
                        value=value,
                        error_code="duplicate",
                        error=f"Takrorlangan (birinchi marta {original.raw} sifatida yuborilgan).",
                    )
                )
                duplicates += 1
                continue
            item = PendingItem(position=position, raw=token, kind=kind, normalized=normalized, value=value)
            seen[normalized] = item
            items.append(item)
        return items, {"duplicates": duplicates, "total": len(tokens)}

    @staticmethod
    def _input_hash(group_id: int | None, normalized_tokens: list[str]) -> str:
        payload = f"{group_id or 0}|" + ",".join(normalized_tokens)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    async def _check_account_budget(self, account: dict[str, Any]) -> str | None:
        """Return a skip reason when an account must not be used right now."""
        status = str(account.get("status") or "")
        if status == "flood_wait":
            return "FloodWait davom etmoqda."
        if status == "restricted":
            return "Akkaunt cheklangan."
        if not self.manager.is_client_live(int(account["id"])):
            return "Akkaunt ulanmagan."
        return None

    # ---------------------------------------------------------------- runner

    async def run(
        self,
        *,
        user_id: int,
        text: str,
        progress: ProgressCallback | None = None,
        check_membership: bool = True,
    ) -> LookupResult:
        group, live_accounts = await self._prepare_group(user_id)
        items, meta = self.parse_input(text)
        normalized_tokens = [item.normalized for item in items if item.normalized]
        input_hash = self._input_hash(int(group["chat_id"]), normalized_tokens)
        account_labels = [f"#{account['id']}" for account in live_accounts]

        state, row = await self.db.begin_operation(
            user_id=int(user_id),
            kind="lookup",
            group_id=int(group["chat_id"]),
            group_title=str(group["title"]),
            input_hash=input_hash,
            total=len(items),
            accounts_used=account_labels,
            duplicate_window_seconds=self.duplicate_window,
        )
        if state == "running":
            raise LookupError(
                "Sizda allaqachon bajarilayotgan operatsiya bor. U yakunlanishini kuting yoki bekor qiling."
            )
        if state == "duplicate":
            existing = await self._build_result_from_row(dict(row))
            if progress is not None:
                await progress("🔁 Bir xil ma’lumot yaqinda tekshirilgan — oldingi hisobot ko‘rsatilmoqda.")
            return existing

        operation_id = int(row["id"])
        await self.db.add_log(
            "INFO",
            "operations",
            f"Operatsiya boshlandi #{operation_id}: {len(items)} ta ma’lumot, guruh {group['title']}.",
            user_id,
        )
        try:
            result = await self._process(
                operation_id=operation_id,
                user_id=int(user_id),
                group=group,
                live_accounts=live_accounts,
                items=items,
                progress=progress,
                check_membership=check_membership,
            )
        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError):
                await self._finish_with_note(operation_id, "cancelled", "Operatsiya bekor qilindi (server).")
                raise
            self.logger.error("Operation #%s crashed: %s", operation_id, type(exc).__name__)
            await self._finish_with_note(operation_id, "failed", "Ichki xatolik tufayli tugallanmadi.")
            raise LookupError(f"Operatsiya ichki xatolik bilan to‘xtadi: {type(exc).__name__}") from exc
        return result

    async def _finish_with_note(self, operation_id: int, status: str, note: str) -> None:
        try:
            row = await self.db.get_operation(operation_id)
            if row is None:
                return
            await self.db.finish_operation(
                operation_id,
                status=status,
                resolved=int(row["resolved"]),
                username_count=int(row["username_count"]),
                id_count=int(row["id_count"]),
                error_count=int(row["error_count"]),
                errors_breakdown={},
                accounts_used=[],
                report_text=f"{note} (operatsiya #{operation_id})",
            )
        except Exception as exc:
            self.logger.warning("Cannot finalize operation #%s: %s", operation_id, type(exc).__name__)

    async def _prepare_group(self, user_id: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        try:
            group, accounts = await self.groups.get_group_context(int(user_id))
        except LookupError:
            raise
        except Exception as exc:
            raise LookupError(str(exc)) from exc
        usable: list[dict[str, Any]] = []
        for account in accounts:
            reason = await self._check_account_budget(account)
            if reason is None:
                usable.append(account)
        if not usable:
            raise LookupError(
                "Tanlangan guruhda ishlatish uchun mos faol akkaunt yo‘q. Akkauntlar holatini tekshiring."
            )
        return group, usable

    async def _process(
        self,
        *,
        operation_id: int,
        user_id: int,
        group: dict[str, Any],
        live_accounts: list[dict[str, Any]],
        items: list[PendingItem],
        progress: ProgressCallback | None,
        check_membership: bool,
    ) -> LookupResult:
        pending: list[PendingItem] = []
        inline_results: list[dict[str, Any]] = []
        for item in items:
            if item.error_code is not None:
                inline_results.append(self._item_row(item, status="error"))
            else:
                pending.append(item)

        # Account pool: each worker is bound to one account and processed sequentially.
        queues: list[list[PendingItem]] = [[] for _ in live_accounts]
        for index, item in enumerate(pending):
            queues[index % len(queues)].append(item)

        results: list[dict[str, Any]] = []
        results.extend(inline_results)
        results_lock = asyncio.Lock()

        cancel_event = asyncio.Event()
        total_work = len(pending)
        done_counter = {"done": 0}

        async def worker(account: dict[str, Any], queue: list[PendingItem]) -> None:
            account_id = int(account["id"])
            for item in queue:
                if cancel_event.is_set():
                    async with results_lock:
                        results.append(self._item_row(item, status="error", error_code="cancelled", error="Bekor qilindi."))
                    continue
                if await self.db.is_operation_cancel_requested(operation_id):
                    cancel_event.set()
                    async with results_lock:
                        results.append(self._item_row(item, status="error", error_code="cancelled", error="Bekor qilindi."))
                    continue
                if await self._check_account_budget(account) is not None:
                    async with results_lock:
                        results.append(
                            self._item_row(item, status="error", error_code="unavailable", error="Akkaunt endi mavjud emas.")
                        )
                    continue
                row = await self._resolve_one(account_id, group, item, user_id, check_membership)
                async with results_lock:
                    results.append(row)
                done_counter["done"] += 1
                if progress is not None and total_work and done_counter["done"] % 10 == 0:
                    try:
                        await progress(
                            f"⏳ Bajarilmoqda: {done_counter['done']}/{total_work} "
                            f"({round(done_counter['done'] * 100 / total_work)}%)"
                        )
                    except Exception as exc:
                        self.logger.debug("Progress update failed for operation #%s: %s", operation_id, type(exc).__name__)
                if self.request_delay:
                    await asyncio.sleep(self.request_delay)

        await asyncio.gather(*[worker(account, queue) for account, queue in zip(live_accounts, queues) if queue])

        results.sort(key=lambda row: int(row["position"]))
        await self.db.add_operation_items(operation_id, results)

        resolved_items = [row for row in results if row["status"] == "resolved"]
        errors = [row for row in results if row["status"] != "resolved"]
        username_count = sum(1 for row in resolved_items if row.get("kind") == "username")
        id_count = sum(1 for row in resolved_items if row.get("kind") == "id")

        errors_breakdown: dict[str, int] = {}
        for row in errors:
            code = str(row.get("error_code") or "request_error")
            errors_breakdown[code] = errors_breakdown.get(code, 0) + 1
        duplicate_count = errors_breakdown.get("duplicate", 0)

        status = "cancelled" if cancel_event.is_set() else "completed"
        accounts_used = [f"#{account['id']}" for account in live_accounts]
        finished_at = to_iso()
        report_text = build_summary_report(
            group_title=str(group["title"]),
            group_id=int(group["chat_id"]),
            total=len(items),
            resolved=len(resolved_items),
            username_count=username_count,
            id_count=id_count,
            error_count=len(errors),
            errors_breakdown=errors_breakdown,
            accounts_used=accounts_used,
            started_at=str((await self._started_at(operation_id)) or ""),
            finished_at=finished_at,
            status=status,
            items=results,
            note="Takrorlangan yozuvlar hisobga olinmadi." if duplicate_count else None,
        )

        await self.db.finish_operation(
            operation_id,
            status=status,
            resolved=len(resolved_items),
            username_count=username_count,
            id_count=id_count,
            error_count=len(errors),
            errors_breakdown=errors_breakdown,
            accounts_used=accounts_used,
            report_text=report_text,
        )

        group_key = f"g:{int(group['chat_id'])}"
        members_to_save = [
            {
                "telegram_id": row["telegram_id"],
                "username": row["username"],
                "display_name": row["display_name"],
                "in_group": row["in_group"],
                "group_chat_id": int(group["chat_id"]),
                "group_title": group["title"],
                "operation_id": operation_id,
                "collected_by": user_id,
            }
            for row in resolved_items
        ]
        try:
            await self.db.remember_members(group_key, members_to_save)
        except Exception as exc:
            self.logger.warning("Cannot persist collected members: %s", type(exc).__name__)
        await self.db.add_log(
            "INFO",
            "operations",
            f"Operatsiya tugadi #{operation_id}: {len(resolved_items)} aniqlandi, {len(errors)} xatolik.",
            user_id,
        )
        return LookupResult(
            operation_id=operation_id,
            status=status,
            report_text=report_text,
            total=len(items),
            resolved=len(resolved_items),
            username_count=username_count,
            id_count=id_count,
            error_count=len(errors),
            errors_breakdown=errors_breakdown,
            items=results,
            accounts_used=accounts_used,
        )

    async def _started_at(self, operation_id: int) -> str | None:
        row = await self.db.get_operation(operation_id)
        return str(row["started_at"]) if row is not None else None

    def _item_row(
        self,
        item: PendingItem,
        *,
        status: str,
        error_code: str | None = None,
        error: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "position": item.position,
            "raw": item.raw,
            "normalized": item.normalized,
            "kind": item.kind,
            "status": status,
            "error_code": error_code or item.error_code,
            "error": error or item.error,
            "telegram_id": None,
            "username": None,
            "display_name": None,
            "in_group": None,
            "membership_note": None,
            "account_id": None,
        }
        row.update(extra)
        return row

    async def _resolve_one(
        self,
        account_id: int,
        group: dict[str, Any],
        item: PendingItem,
        user_id: int,
        check_membership: bool,
    ) -> dict[str, Any]:
        try:
            attempt = await self.manager.lookup_identifier(
                account_id,
                kind=item.kind,
                value=item.value if item.value is not None else "",
                group_chat_id=int(group["chat_id"]),
                group_username=group.get("username"),
                check_membership=check_membership,
            )
            return self._item_row(
                item,
                status="resolved",
                telegram_id=attempt.user_id,
                username=attempt.username,
                display_name=attempt.display_name,
                in_group=attempt.in_group,
                membership_note=attempt.membership_note,
                account_id=attempt.account_id,
            )
        except IdentifierNotFound as exc:
            code = "username_not_found" if item.kind == "username" else "id_not_found"
            return self._item_row(item, status="error", error_code=code, error=str(exc), account_id=account_id)
        except IdentifierNotUser as exc:
            return self._item_row(item, status="error", error_code="not_user", error=str(exc), account_id=account_id)
        except AccountUnavailableError as exc:
            return self._item_row(item, status="error", error_code="unavailable", error=str(exc), account_id=account_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if is_account_limit_error(exc):
                new_status = await self.manager.handle_account_failure(account_id, exc)
                code = "unavailable" if new_status == "flood_wait" else "request_error"
                reason = f"Akkaunt cheklandi ({type(exc).__name__}). Operatsiya to‘xtatildi."
                await self.db.add_log("WARNING", "operations", f"Akkaunt #{account_id}: {reason}", user_id)
                return self._item_row(item, status="error", error_code=code, error=reason, account_id=account_id)
            self.logger.warning(
                "Lookup error account=%s kind=%s: %s", account_id, item.kind, type(exc).__name__
            )
            return self._item_row(
                item,
                status="error",
                error_code="request_error",
                error=f"Telegram so‘rov xatosi ({type(exc).__name__}).",
                account_id=account_id,
            )

    async def _build_result_from_row(self, row: dict[str, Any]) -> LookupResult:
        operation_id = int(row["id"])
        stored_items = await self.db.list_operation_items(operation_id)
        items = [dict(item) for item in stored_items]
        accounts_used = self._json_list(row.get("accounts_used"))
        try:
            import json

            breakdown = json.loads(row.get("errors_json") or "{}")
        except (TypeError, ValueError):
            breakdown = {}
        summary = str(row.get("report_text") or "")
        if not summary:
            summary = build_summary_report(
                group_title=str(row.get("group_title") or "—"),
                group_id=row.get("group_id"),
                total=int(row.get("total") or 0),
                resolved=int(row.get("resolved") or 0),
                username_count=int(row.get("username_count") or 0),
                id_count=int(row.get("id_count") or 0),
                error_count=int(row.get("error_count") or 0),
                errors_breakdown=breakdown,
                accounts_used=accounts_used,
                started_at=row.get("started_at"),
                finished_at=row.get("finished_at"),
                status=str(row.get("status") or ""),
                items=items,
            )
        return LookupResult(
            operation_id=operation_id,
            status=str(row.get("status") or "completed"),
            report_text=summary,
            total=int(row.get("total") or 0),
            resolved=int(row.get("resolved") or 0),
            username_count=int(row.get("username_count") or 0),
            id_count=int(row.get("id_count") or 0),
            error_count=int(row.get("error_count") or 0),
            errors_breakdown=breakdown,
            items=items,
            accounts_used=accounts_used,
            summary=summary,
        )

    @staticmethod
    def _json_list(raw: Any) -> list[str]:
        import json

        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return []
        return [str(item) for item in parsed] if isinstance(parsed, list) else []

    async def build_detailed_report(self, operation_id: int, user_id: int) -> str:
        row = await self.db.get_operation(int(operation_id), user_id=int(user_id))
        if row is None:
            raise LookupError("Operatsiya topilmadi.")
        items = [dict(item) for item in await self.db.list_operation_items(int(operation_id))]
        operation = dict(row)
        return build_full_report(operation, items, self._json_list(operation.get("accounts_used")))

    async def cancel(self, user_id: int, operation_id: int) -> bool:
        return await self.db.request_operation_cancel(int(operation_id), int(user_id))


def describe_errors(breakdown: dict[str, int]) -> str:
    if not breakdown:
        return "Xatoliklar yo‘q."
    return "\n".join(f"• {error_code_label(code)}: {count}" for code, count in breakdown.items())
