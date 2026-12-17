"""Resumable, per-user analysis of chat history visible to their Telegram account."""

from __future__ import annotations

import asyncio
import csv
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from database import Database
from services.group_service import GroupService, GroupUnavailableError
from userbot import AccountManager
from utils.logger import get_logger

REPORT_NAMES = ("usernames.txt", "ids.txt", "admins.txt", "full_report.txt", "report.csv")
REPORT_PAGE_SIZE = 100
DB_BATCH_SIZE = 100


def _write_text(path: Path, content: str, *, append: bool = False, newline: str | None = None) -> None:
    mode = "a" if append else "w"
    with path.open(mode, encoding="utf-8", newline=newline) as file:
        file.write(content)


class ChatAnalysisError(ValueError):
    """A chat history analysis cannot be started or resumed."""


@dataclass(slots=True)
class ChatAnalysisResult:
    operation_id: int
    status: str
    group_title: str
    files: dict[str, Path]
    counts: dict[str, int]


class ChatAnalyzer:
    def __init__(
        self,
        db: Database,
        manager: AccountManager,
        groups: GroupService,
        report_root: Path,
    ) -> None:
        self.db = db
        self.manager = manager
        self.groups = groups
        self.report_root = Path(report_root)
        self.logger = get_logger("chat_analysis")

    async def run(
        self,
        user_id: int,
        progress: Any = None,
        on_started: Any = None,
    ) -> ChatAnalysisResult:
        group, account = await self._owned_group_account(user_id)
        state, operation = await self.db.begin_operation(
            user_id=int(user_id),
            kind="chat_analysis",
            group_id=int(group["chat_id"]),
            group_title=str(group["title"]),
            input_hash=f"chat-history:{int(group['chat_id'])}",
            total=0,
            accounts_used=[f"#{account['id']}"],
            duplicate_window_seconds=0,
        )
        if state == "running":
            raise ChatAnalysisError(
                "Sizda boshqa operatsiya bajarilmoqda. Uni bekor qiling yoki yakunlanishini kuting."
            )
        operation_id = int(operation["id"])
        await self.db.create_chat_analysis_state(operation_id, 0)
        if on_started is not None:
            await on_started(operation_id)
        return await self._scan(
            user_id=int(user_id),
            operation_id=operation_id,
            group=group,
            account=account,
            progress=progress,
        )

    async def resume(
        self,
        user_id: int,
        operation_id: int,
        progress: Any = None,
    ) -> ChatAnalysisResult:
        state = await self.db.get_chat_analysis_state(operation_id, user_id)
        if state is None:
            raise ChatAnalysisError("Tahlil topilmadi yoki u sizga tegishli emas.")
        if str(state["status"]) not in {"cancelled", "failed"}:
            raise ChatAnalysisError("Faqat to‘xtagan yoki xato bilan tugagan tahlilni davom ettirish mumkin.")
        group, account = await self._owned_group_account(user_id)
        if int(group["chat_id"]) != int(state["group_id"]):
            raise ChatAnalysisError(
                "Tahlil qilingan guruh hozir tanlangan guruhdan farq qiladi. Avval o‘sha guruhni tanlang."
            )
        if not await self.db.resume_chat_analysis(operation_id, user_id):
            raise ChatAnalysisError("Tahlilni davom ettirib bo‘lmadi; boshqa operatsiya faol bo‘lishi mumkin.")
        operation = await self.db.get_operation(operation_id, user_id=user_id)
        if operation is None:
            raise ChatAnalysisError("Tahlil topilmadi.")
        return await self._scan(
            user_id=int(user_id),
            operation_id=int(operation_id),
            group=group,
            account=account,
            progress=progress,
            initial_cursor=int(state["cursor_message_id"]),
            initial_scanned=int(state["scanned_messages"]),
            initial_total=int(state["total_messages"]),
        )

    async def cancel(self, user_id: int, operation_id: int) -> bool:
        return await self.db.request_operation_cancel(operation_id, user_id)

    async def resumable(self, user_id: int) -> list[dict[str, Any]]:
        return [dict(row) for row in await self.db.list_resumable_chat_analyses(user_id)]

    async def _owned_group_account(self, user_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            group, accounts = await self.groups.get_group_context(int(user_id))
        except (GroupUnavailableError, LookupError) as exc:
            raise ChatAnalysisError(str(exc)) from exc
        if len(accounts) != 1:
            raise ChatAnalysisError(
                "Chat Analyzer faqat bitta shaxsiy session bilan ishlaydi. Eski ortiqcha session’larni o‘chiring."
            )
        account = dict(accounts[0])
        if int(account["user_id"]) != int(user_id) or account["permission_status"] != "active":
            raise ChatAnalysisError("Bu shaxsiy session sizga tegishli emas yoki foydalanish ruxsati faol emas.")
        if not self.manager.is_client_live(int(account["id"])):
            raise ChatAnalysisError("Shaxsiy Telegram akkauntingiz ulanmagan. Akkauntlar bo‘limidan ulang.")
        return group, account

    async def _scan(
        self,
        *,
        user_id: int,
        operation_id: int,
        group: dict[str, Any],
        account: dict[str, Any],
        progress: Any,
        initial_cursor: int = 0,
        initial_scanned: int = 0,
        initial_total: int = 0,
    ) -> ChatAnalysisResult:
        cursor = int(initial_cursor)
        scanned = int(initial_scanned)
        total_messages = int(initial_total)
        last_progress_at = 0.0
        last_progress_scanned = -DB_BATCH_SIZE

        async def update_total(total: int) -> None:
            nonlocal total_messages
            total_messages = max(total_messages, int(total))
            await self.db.set_chat_analysis_total(operation_id, total_messages)

        async def save_admins(admin_ids: list[int]) -> None:
            await self.db.set_chat_analysis_admins(operation_id, admin_ids)

        async def save_batch(
            members: list[dict[str, Any]],
            next_cursor: int,
            scanned_increment: int,
            unidentified_increment: int,
        ) -> None:
            nonlocal cursor, scanned, last_progress_at, last_progress_scanned
            aggregated: dict[int, dict[str, Any]] = {}
            for member in members:
                telegram_id = int(member["telegram_id"])
                message_id = int(member["message_id"])
                existing = aggregated.get(telegram_id)
                if existing is None:
                    aggregated[telegram_id] = {
                        "telegram_id": telegram_id,
                        "username": member.get("username"),
                        "display_name": member.get("display_name"),
                        "message_count": 1,
                        "first_message_id": message_id,
                        "last_message_id": message_id,
                    }
                else:
                    existing["message_count"] += 1
                    existing["first_message_id"] = min(existing["first_message_id"], message_id)
                    existing["last_message_id"] = max(existing["last_message_id"], message_id)
                    if not existing["username"] and member.get("username"):
                        existing["username"] = member["username"]
                    if existing["display_name"] == str(telegram_id) and member.get("display_name"):
                        existing["display_name"] = member["display_name"]
            cursor = int(next_cursor)
            scanned += max(0, int(scanned_increment))
            counts = await self.db.save_chat_analysis_batch(
                operation_id,
                members=list(aggregated.values()),
                cursor_message_id=cursor,
                scanned_increment=scanned_increment,
                unidentified_increment=unidentified_increment,
            )
            now = asyncio.get_running_loop().time()
            if (
                progress is not None
                and (scanned - last_progress_scanned >= DB_BATCH_SIZE * 10 or now - last_progress_at >= 5)
            ):
                percent = min(100, round(scanned * 100 / total_messages)) if total_messages else 0
                await progress(
                    f"🔎 Tahlil: {percent}% · {scanned:,}/{total_messages:,} xabar\n"
                    f"👤 Noyob insonlar: {counts['total']:,} · username: {counts['usernames']:,} · "
                    f"IDsiz username: {counts['ids']:,}\n"
                    f"Oxirgi tekshirilgan xabar ID: {cursor}"
                )
                last_progress_at = now
                last_progress_scanned = scanned

        async def should_cancel() -> bool:
            return await self.db.is_operation_cancel_requested(operation_id)

        try:
            await self.manager.scan_chat_history(
                int(account["id"]),
                group_chat_id=int(group["chat_id"]),
                cursor_message_id=cursor,
                on_total=update_total,
                on_admins=save_admins,
                on_batch=save_batch,
                should_cancel=should_cancel,
                batch_size=DB_BATCH_SIZE,
            )
            cancel_requested = await self.db.is_operation_cancel_requested(operation_id)
            status = "cancelled" if cancel_requested else "completed"
        except asyncio.CancelledError:
            await self._finish(operation_id, user_id, "cancelled", "Jarayon server tomonidan to‘xtatildi.")
            raise
        except Exception as exc:
            self.logger.warning("Chat analysis #%s stopped: %s", operation_id, type(exc).__name__)
            await self._finish(operation_id, user_id, "failed", f"Telegram so‘rovi xatosi ({type(exc).__name__}).")
            raise ChatAnalysisError(
                f"Tahlil to‘xtadi ({type(exc).__name__}). Qisman natija saqlandi; keyin davom ettirish mumkin."
            ) from exc

        counts = await self.db.get_chat_analysis_counts(operation_id, user_id)
        summary = (
            f"Guruh: {group['title']} ({group['chat_id']})\n"
            f"Holat: {status}\n"
            f"Ko‘rilgan xabarlar: {counts['scanned_messages']:,}/{counts['total_messages']:,}\n"
            f"Noyob inson mualliflari: {counts['total']:,}\n"
            f"Username bor: {counts['usernames']:,} · username yo‘q: {counts['ids']:,}\n"
            f"Admin IDlari: {await self.db.count_chat_analysis_admins(operation_id, user_id):,}\n"
            f"Profil aniqlanmagan xabarlar: {counts['unidentified_messages']:,}"
        )
        try:
            files = await self._write_reports(user_id, operation_id, group, counts, status, summary)
        except OSError as exc:
            await self._finish(operation_id, user_id, "failed", f"Hisobotlarni diskka yozib bo‘lmadi ({type(exc).__name__}).")
            raise ChatAnalysisError(
                "Ma’lumotlar bazasida qisman yoki to‘liq natija saqlandi, ammo hisobot fayllarini yozib bo‘lmadi."
            ) from exc

        await self.db.finish_operation(
            operation_id,
            status=status,
            resolved=counts["total"],
            username_count=counts["usernames"],
            id_count=counts["ids"],
            error_count=counts["unidentified_messages"],
            errors_breakdown={"unidentified_messages": counts["unidentified_messages"]},
            accounts_used=[f"#{account['id']}"],
            report_text=summary,
        )
        if progress is not None:
            percent = 100 if status == "completed" else (
                min(100, round(counts["scanned_messages"] * 100 / counts["total_messages"]))
                if counts["total_messages"]
                else 0
            )
            await progress(
                f"{'⏹ Tahlil bekor qilindi' if status == 'cancelled' else '✅ Tahlil yakunlandi'} · {percent}%\n"
                f"{summary}"
            )
        return ChatAnalysisResult(operation_id, status, str(group["title"]), files, counts)

    async def _finish(self, operation_id: int, user_id: int, status: str, message: str) -> None:
        counts = await self.db.get_chat_analysis_counts(operation_id, user_id)
        await self.db.finish_operation(
            operation_id,
            status=status,
            resolved=counts["total"],
            username_count=counts["usernames"],
            id_count=counts["ids"],
            error_count=counts["unidentified_messages"],
            errors_breakdown={"unidentified_messages": counts["unidentified_messages"]},
            accounts_used=[],
            report_text=message,
        )

    async def _write_reports(
        self,
        user_id: int,
        operation_id: int,
        group: dict[str, Any],
        counts: dict[str, int],
        status: str,
        summary: str,
    ) -> dict[str, Path]:
        directory = self.report_root / "reports" / str(int(user_id)) / f"analysis_{int(operation_id)}"
        directory.mkdir(parents=True, exist_ok=True)
        paths = {name: directory / name for name in REPORT_NAMES}
        for path in paths.values():
            path.write_text("", encoding="utf-8")

        await asyncio.to_thread(
            _write_text,
            paths["full_report.txt"],
            summary + f"\nStatus: {status}\n\nGuruh: {group['title']} ({group['chat_id']})\n\n",
        )
        await asyncio.to_thread(
            _write_text,
            paths["report.csv"],
            "telegram_id,username,display_name,message_count,is_admin\n",
        )

        for category, filename, formatter in (
            ("username", "usernames.txt", lambda row: f"@{row['username']}"),
            ("id", "ids.txt", lambda row: str(row["telegram_id"])),
        ):
            total = counts["usernames"] if category == "username" else counts["ids"]
            if total == 0:
                await asyncio.to_thread(_write_text, paths[filename], "Natija yo‘q.\n")
                continue
            for offset in range(0, total, REPORT_PAGE_SIZE):
                rows = await self.db.list_chat_analysis_members(
                    operation_id, user_id, category=category, limit=REPORT_PAGE_SIZE, offset=offset
                )
                start = offset + 1
                end = offset + len(rows)
                page_text = f"[{start}-{end}]\n" + "\n".join(formatter(row) for row in rows) + "\n\n"
                await asyncio.to_thread(_write_text, paths[filename], page_text, append=True)

        admin_total = await self.db.count_chat_analysis_admins(operation_id, user_id)
        if admin_total == 0:
            await asyncio.to_thread(_write_text, paths["admins.txt"], "Telegram admin IDlari aniqlanmadi.\n")
        else:
            for offset in range(0, admin_total, REPORT_PAGE_SIZE):
                ids = await self.db.list_chat_analysis_admin_ids(
                    operation_id, user_id, limit=REPORT_PAGE_SIZE, offset=offset
                )
                page_text = (
                    f"[{offset + 1}-{offset + len(ids)}]\n"
                    + "\n".join(str(telegram_id) for telegram_id in ids)
                    + "\n\n"
                )
                await asyncio.to_thread(_write_text, paths["admins.txt"], page_text, append=True)

        total = counts["total"]
        for offset in range(0, total, 500):
            rows = await self.db.list_chat_analysis_members(
                operation_id, user_id, category="all", limit=500, offset=offset
            )
            full_lines = []
            csv_buffer = io.StringIO(newline="")
            csv_writer = csv.writer(csv_buffer)
            for row in rows:
                telegram_id = int(row["telegram_id"])
                username = f"@{row['username']}" if row["username"] else "username yo‘q"
                is_admin = bool(row["is_admin"])
                full_lines.append(
                    f"ID: {telegram_id} | {username} | {row['display_name']} | "
                    f"xabarlar: {row['message_count']} | admin: {'ha' if is_admin else 'yo‘q'}"
                )
                csv_writer.writerow(
                    [telegram_id, row["username"] or "", row["display_name"], row["message_count"], int(is_admin)]
                )
            await asyncio.to_thread(
                _write_text,
                paths["full_report.txt"],
                "\n".join(full_lines) + ("\n" if full_lines else ""),
                append=True,
            )
            await asyncio.to_thread(
                _write_text,
                paths["report.csv"],
                csv_buffer.getvalue(),
                append=True,
                newline="",
            )
        return paths
