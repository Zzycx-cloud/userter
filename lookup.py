"""Collector section: instructions, progress, cancellation and report delivery."""

from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.types import BufferedInputFile, CallbackQuery

from handlers.common import get_access, safe_edit
from services.group_service import GroupService, GroupRequiredError, GroupUnavailableError
from services.lookup_service import LookupService
from utils.keyboards import back_main_keyboard, main_menu_only, prompt_keyboard
from utils.logger import get_logger
from utils.reporting import MAX_CAPTION
from utils.time_utils import display_dt
from utils.validators import escape

router = Router(name="lookup")
logger = get_logger("handlers.lookup")


async def render_lookup_section(callback: CallbackQuery, groups: GroupService, ui_state: Any, **data: Any) -> None:
    access = get_access(data)
    group = await groups.get_selected_group(access.telegram_id)
    lines = ["📋 <b>Username / ID orqali ishlash</b>", ""]
    if group is None:
        lines.extend(
            [
                "❗️ Avval guruh tanlanishi kerak.",
                "🎯 Guruh tanlash bo‘limiga o‘tib, guruh ID yoki havolasini yuboring.",
            ]
        )
        await ui_state.clear(access.telegram_id)
        await safe_edit(callback, "\n".join(lines), back_main_keyboard("nav:group", "🎯 Guruh tanlash"))
        return

    lines.extend(
        [
            f"🎯 Guruh: <b>{escape(group['title'])}</b> (<code>{group['chat_id']}</code>)",
            "",
            "Username va ID ro‘yxatini bitta xabar bilan yuboring. Ajratgich: bo‘sh joy, vergul yoki nuqta-vergul.",
            "",
            "<code>@qwertuio 1234678 @qewrtyui 123456789</code>",
            "",
            "Har bir yozuv alohida tekshiriladi: username mavjudligi, ID orqali aniqlanishi, "
            "format to‘g‘riligi, takrorlanish va guruhdagi a’zolik.",
            "",
            "⚠️ IDning o‘zi profil yoki a’zolikni har doim aniqlamaydi. Telegram faqat shu akkaunt "
            "uchun mavjud/aniqlanadigan profillarni qaytaradi; username bo‘lmagan ID topilmasligi mumkin.",
        ]
    )
    await ui_state.set(access.telegram_id, "lookup_input")
    await safe_edit(callback, "\n".join(lines), prompt_keyboard("lookup:cancel_prompt", "nav:group"))


@router.callback_query(F.data == "lookup:section")
async def lookup_section(callback: CallbackQuery, groups: GroupService, ui_state: Any, **data: Any) -> None:
    await render_lookup_section(callback, groups, ui_state, **data)


@router.callback_query(F.data == "lookup:cancel_prompt")
async def cancel_prompt(callback: CallbackQuery, ui_state: Any, **data: Any) -> None:
    access = get_access(data)
    await ui_state.clear(access.telegram_id)
    await safe_edit(
        callback,
        "❌ Kiritish bekor qilindi.",
        back_main_keyboard("nav:main", "🏠 Asosiy menyu"),
    )


@router.callback_query(F.data == "lookup:abort")
async def abort_running(callback: CallbackQuery, lookup: LookupService, **data: Any) -> None:
    access = get_access(data)
    running = await lookup.db.find_running_operation(access.telegram_id)
    if running is None:
        await callback.answer("Bajarilayotgan operatsiya yo‘q.", show_alert=True)
        return
    ok = await lookup.cancel(access.telegram_id, int(running["id"]))
    await callback.answer("Bekor qilish so‘rovi yuborildi." if ok else "Bekor qilib bo‘lmadi.", show_alert=True)


@router.callback_query(F.data.startswith("lookup:details:"))
async def details(callback: CallbackQuery, lookup: LookupService, ui_state: Any, **data: Any) -> None:
    access = get_access(data)
    try:
        operation_id = int(str(callback.data).split(":")[2])
    except (IndexError, ValueError):
        await callback.answer("Noto‘g‘ri so‘rov.", show_alert=True)
        return
    operation = await lookup.db.get_operation(operation_id, user_id=access.telegram_id)
    if operation is None:
        await callback.answer("Operatsiya topilmadi.", show_alert=True)
        return
    try:
        report = await lookup.build_detailed_report(operation_id, user_id=access.telegram_id)
    except Exception as exc:
        logger.warning("Report build failed for op=%s: %s", operation_id, type(exc).__name__)
        await callback.answer("Hisobotni tayyorlab bo‘lmadi.", show_alert=True)
        return

    header = (
        f"📄 <b>Operatsiya #{operation_id}</b>\n"
        f"Guruh: {escape(operation['group_title'] or '—')}\n"
        f"Holat: {operation['status']}\n"
        f"Boshlangan: {display_dt(operation['started_at'])}\n"
        f"Tugagan: {display_dt(operation['finished_at'])}\n\n"
    )
    keyboard = back_main_keyboard("nav:lookup", "📋 Ro‘yxat tekshiruvi")
    if len(report) <= MAX_CAPTION:
        text = header + f"<pre>{escape(report)}</pre>"
        await safe_edit(callback, text, keyboard)
        return
    if callback.message is None or callback.bot is None:
        return
    document = BufferedInputFile(report.encode("utf-8"), filename=f"hisobot_{operation_id}.txt")
    try:
        await callback.bot.send_document(
            chat_id=callback.from_user.id,
            document=document,
            caption=header,
        )
        await safe_edit(
            callback,
            header + "📎 To‘liq hisobot yuqorida fayl sifatida yuborildi.",
            keyboard,
        )
    except Exception as exc:
        logger.warning("Report file send failed for op=%s: %s", operation_id, type(exc).__name__)
        await callback.answer("Faylni yuborishda xatolik. Chatda qisqa hisobot ko‘rsatiladi.", show_alert=True)
        await safe_edit(callback, header + f"<pre>{escape(report[:MAX_CAPTION])}</pre>", keyboard)
