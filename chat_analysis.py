"""Telegram callbacks for the per-user chat history analyzer."""

from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

from handlers.common import get_access, safe_edit
from services.chat_analyzer import ChatAnalysisError, ChatAnalyzer
from utils.keyboards import back_main_keyboard
from utils.logger import get_logger
from utils.time_utils import display_dt
from utils.validators import escape

router = Router(name="chat_analysis")
logger = get_logger("handlers.chat_analysis")


async def render_analysis_section(
    callback: CallbackQuery,
    analyzer: ChatAnalyzer,
    groups: Any,
    **data: Any,
) -> None:
    access = get_access(data)
    group = await groups.get_selected_group(access.telegram_id)
    builder = InlineKeyboardBuilder()
    if group is None:
        text = (
            "🔬 <b>Chat Analyzer</b>\n\n"
            "Avval «Guruh tanlash» bo‘limidan shaxsiy akkauntingiz kira oladigan guruhni tanlang."
        )
        builder.row(InlineKeyboardButton(text="🎯 Guruh tanlash", callback_data="nav:group"))
    else:
        text = (
            "🔬 <b>Chat Analyzer</b>\n\n"
            f"Guruh: <b>{escape(group['title'])}</b> (<code>{group['chat_id']}</code>)\n\n"
            "Tahlil faqat sizning shaxsiy akkauntingiz ko‘ra oladigan xabarlar ustida ishlaydi. "
            "Mualliflar Telegram qaytargan haqiqiy User profillari orqali ajratiladi; botlar chiqarib tashlanadi. "
            "Xabarlar sahifalab o‘qiladi, natijalar bazaga bosqichma-bosqich saqlanadi."
        )
        builder.row(InlineKeyboardButton(text="▶️ Tahlilni boshlash", callback_data="analysis:start"))
        builder.row(InlineKeyboardButton(text="⏯ To‘xtagan tahlillar", callback_data="analysis:resumable"))
        builder.row(InlineKeyboardButton(text="🎯 Boshqa guruh", callback_data="nav:group"))
    builder.row(InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"))
    await safe_edit(callback, text, builder.as_markup())


@router.callback_query(F.data == "nav:analysis")
async def analysis_section(
    callback: CallbackQuery,
    analyzer: ChatAnalyzer,
    groups: Any,
    **data: Any,
) -> None:
    await render_analysis_section(callback, analyzer, groups, **data)


@router.callback_query(F.data == "analysis:open")
async def analysis_open(
    callback: CallbackQuery,
    analyzer: ChatAnalyzer,
    groups: Any,
    **data: Any,
) -> None:
    await render_analysis_section(callback, analyzer, groups, **data)


async def _run_and_send(
    callback: CallbackQuery,
    analyzer: ChatAnalyzer,
    *,
    operation_id: int | None = None,
    **data: Any,
) -> None:
    access = get_access(data)
    builder = InlineKeyboardBuilder()
    if operation_id is not None:
        builder.row(
            InlineKeyboardButton(
                text="⏹ Tahlilni bekor qilish",
                callback_data=f"analysis:cancel:{operation_id}",
            )
        )
    await safe_edit(
        callback,
        "⏳ Chat tarixi tekshirilmoqda. Xabarlar sahifalab olinadi va natijalar saqlanadi.",
        builder.as_markup() if operation_id is not None else None,
    )

    async def started(started_operation_id: int) -> None:
        nonlocal operation_id
        operation_id = started_operation_id
        active_builder = InlineKeyboardBuilder()
        active_builder.row(
            InlineKeyboardButton(
                text="⏹ Tahlilni bekor qilish",
                callback_data=f"analysis:cancel:{operation_id}",
            )
        )
        await safe_edit(
            callback,
            "⏳ Chat tarixi tahlili boshlandi. Istalgan vaqtda bekor qilib, keyin davom ettirishingiz mumkin.",
            active_builder.as_markup(),
        )

    async def report_progress(text: str) -> None:
        try:
            active_builder = InlineKeyboardBuilder()
            if operation_id is not None:
                active_builder.row(
                    InlineKeyboardButton(
                        text="⏹ Tahlilni bekor qilish",
                        callback_data=f"analysis:cancel:{operation_id}",
                    )
                )
            await safe_edit(
                callback,
                escape(text),
                active_builder.as_markup() if operation_id is not None else None,
            )
        except Exception as exc:
            logger.debug("Analysis progress update failed: %s", type(exc).__name__)

    try:
        if operation_id is None:
            result = await analyzer.run(
                access.telegram_id,
                progress=report_progress,
                on_started=started,
            )
        else:
            result = await analyzer.resume(
                access.telegram_id,
                operation_id,
                progress=report_progress,
            )
    except ChatAnalysisError as exc:
        text = f"❌ {escape(exc)}"
        await safe_edit(
            callback,
            text,
            back_main_keyboard("analysis:resumable", "⏯ Davom ettirish"),
        )
        return
    except Exception as exc:
        logger.exception("Chat analysis failed for user id=%s", access.telegram_id)
        await safe_edit(
            callback,
            f"❌ Tahlilda ichki xatolik ({type(exc).__name__}).",
            back_main_keyboard("analysis:resumable", "⏯ Davom ettirish"),
        )
        return

    if callback.bot is not None:
        for filename, path in result.files.items():
            try:
                await callback.bot.send_document(
                    chat_id=access.telegram_id,
                    document=FSInputFile(path, filename=filename),
                    caption=f"Chat Analyzer · operatsiya #{result.operation_id} · {filename}",
                )
            except Exception as exc:
                logger.warning(
                    "Report delivery failed for operation #%s file=%s: %s",
                    result.operation_id,
                    filename,
                    type(exc).__name__,
                )

    status_text = "Bekor qilindi (qisman natijalar)." if result.status == "cancelled" else "Yakunlandi."
    summary = (
        f"✅ <b>Chat Analyzer {status_text}</b>\n\n"
        f"Guruh: {escape(result.group_title)}\n"
        f"Xabarlar: {result.counts['scanned_messages']:,}/{result.counts['total_messages']:,}\n"
        f"Noyob insonlar: {result.counts['total']:,}\n"
        f"Username: {result.counts['usernames']:,} · username yo‘q ID: {result.counts['ids']:,}\n"
        f"Admin IDlari: {await analyzer.db.count_chat_analysis_admins(result.operation_id, access.telegram_id):,}\n\n"
        "Fayllar: usernames.txt, ids.txt, admins.txt, full_report.txt, report.csv."
    )
    keyboard = InlineKeyboardBuilder()
    if result.status == "cancelled":
        keyboard.row(
            InlineKeyboardButton(
                text="⏯ Shu tahlilni davom ettirish",
                callback_data=f"analysis:resume:{result.operation_id}",
            )
        )
    keyboard.row(InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"))
    await safe_edit(callback, summary, keyboard.as_markup())


@router.callback_query(F.data == "analysis:start")
async def start_analysis(
    callback: CallbackQuery,
    analyzer: ChatAnalyzer,
    **data: Any,
) -> None:
    await callback.answer("Tahlil boshlandi.")
    await _run_and_send(callback, analyzer, **data)


@router.callback_query(F.data == "analysis:resumable")
async def list_resumable(
    callback: CallbackQuery,
    analyzer: ChatAnalyzer,
    **data: Any,
) -> None:
    access = get_access(data)
    operations = await analyzer.resumable(access.telegram_id)
    builder = InlineKeyboardBuilder()
    lines = ["⏯ <b>Davom ettiriladigan tahlillar</b>", ""]
    if not operations:
        lines.append("To‘xtagan tahlil topilmadi.")
    for operation in operations:
        scanned = int(operation["scanned_messages"])
        total = int(operation["total_messages"])
        lines.append(
            f"#{operation['id']} · {escape(operation['group_title'] or 'Guruh')} · "
            f"{scanned:,}/{total:,} xabar · {escape(operation['status'])} · "
            f"{display_dt(operation['started_at'])}"
        )
        builder.row(
            InlineKeyboardButton(
                text=f"⏯ #{operation['id']} davom ettirish",
                callback_data=f"analysis:resume:{operation['id']}",
            )
        )
    builder.row(InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"))
    await safe_edit(callback, "\n".join(lines), builder.as_markup())


@router.callback_query(F.data.startswith("analysis:resume:"))
async def resume_analysis(
    callback: CallbackQuery,
    analyzer: ChatAnalyzer,
    **data: Any,
) -> None:
    try:
        operation_id = int(str(callback.data).split(":")[2])
    except (IndexError, ValueError):
        await callback.answer("Noto‘g‘ri so‘rov.", show_alert=True)
        return
    await callback.answer("Tahlil davom ettirilmoqda.")
    await _run_and_send(callback, analyzer, operation_id=operation_id, **data)


@router.callback_query(F.data.startswith("analysis:cancel:"))
async def cancel_analysis(
    callback: CallbackQuery,
    analyzer: ChatAnalyzer,
    **data: Any,
) -> None:
    access = get_access(data)
    try:
        operation_id = int(str(callback.data).split(":")[2])
    except (IndexError, ValueError):
        await callback.answer("Noto‘g‘ri so‘rov.", show_alert=True)
        return
    cancelled = await analyzer.cancel(access.telegram_id, operation_id)
    await callback.answer(
        "Bekor qilish so‘rovi yuborildi." if cancelled else "Faol tahlil topilmadi.",
        show_alert=not cancelled,
    )
