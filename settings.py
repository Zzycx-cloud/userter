"""User settings and statistics screens."""

from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import InlineKeyboardButton

from database import Database
from handlers.common import get_access, safe_edit
from utils.keyboards import back_main_keyboard
from utils.labels import role_label
from utils.time_utils import display_short, utcnow
from utils.validators import escape

router = Router(name="settings")


def _on_off(value: Any) -> str:
    return "✅ Yoqilgan" if int(value or 0) == 1 else "⛔️ O‘chirilgan"


async def render_settings(callback: CallbackQuery, db: Database, **data: Any) -> None:
    access = get_access(data)
    settings = await db.get_user_settings(access.telegram_id)
    group = await db.get_selected_group(access.telegram_id)
    lines = [
        "⚙️ <b>Sozlamalar</b>",
        "",
        f"👤 Profil: <b>{escape(access.display_name)}</b>",
        f"🆔 Telegram ID: <code>{access.telegram_id}</code>",
        f"🛡 Rol: <b>{role_label(access.role)}</b>",
        "",
        f"🔎 A’zolikni tekshirish: {_on_off(settings['check_membership'])}",
        "   Username/ID tekshiruvida guruh a’zoligini ham aniqlaydi.",
        "",
        f"📎 Hisobotni fayl sifatida: {_on_off(settings['report_as_file'])}",
        "   Katta hisobotlar .txt fayl orqali yuboriladi.",
        "",
        f"🎯 Guruh: {escape(group['title']) if group is not None else 'tanlanmagan'}",
        "",
        "Ma’lumotlar UTC+5 vaqtida ko‘rsatiladi.",
    ]
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=("🔎 A’zolik: o‘chirish" if int(settings["check_membership"]) == 1 else "🔎 A’zolik: yoqish"),
            callback_data="set:toggle:check_membership",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=("📎 Fayl: o‘chirish" if int(settings["report_as_file"]) == 1 else "📎 Fayl: yoqish"),
            callback_data="set:toggle:report_as_file",
        )
    )
    if group is not None:
        builder.row(InlineKeyboardButton(text="🎯 Guruhni o‘zgartirish", callback_data="grp:section"))
    builder.row(InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"))
    await safe_edit(callback, "\n".join(lines), builder.as_markup())


@router.callback_query(F.data == "nav:settings")
async def settings_screen(callback: CallbackQuery, db: Database, **data: Any) -> None:
    await render_settings(callback, db, **data)


@router.callback_query(F.data.startswith("set:toggle:"))
async def toggle_setting(callback: CallbackQuery, db: Database, **data: Any) -> None:
    access = get_access(data)
    key = str(callback.data).split(":")[2]
    if key not in {"check_membership", "report_as_file"}:
        await callback.answer("Noma’lum sozlama.", show_alert=True)
        return
    current = await db.get_user_settings(access.telegram_id)
    new_value = int(current[key]) != 1
    ok = await db.update_user_setting(access.telegram_id, key, new_value)
    if not ok:
        await callback.answer("Sozlamani saqlab bo‘lmadi.", show_alert=True)
        return
    await callback.answer("Saqlandi.")
    await render_settings(callback, db, **data)


async def render_user_stats(callback: CallbackQuery, db: Database, **data: Any) -> None:
    access = get_access(data)
    stats = await db.get_user_stats(access.telegram_id)
    group = await db.get_selected_group(access.telegram_id)
    collected = int(stats["members_collected"])
    lines = [
        "📊 <b>Statistika</b>",
        "",
        "👤 <b>Shaxsiy ko‘rsatkichlar</b>",
        f"• Operatsiyalar: <b>{stats['ops_total']}</b>",
        f"• Muvaffaqiyatli: {stats['ops_completed']}",
        f"• Bekor qilingan: {stats['ops_cancelled']}",
        f"• Xatolik bilan: {stats['ops_failed']}",
        f"• Jami tekshirilgan: <b>{stats['sum_total']}</b>",
        f"• Aniqlangan: <b>{stats['sum_resolved']}</b> "
        f"(username: {stats['sum_username']}, ID: {stats['sum_id']})",
        f"• Xatoliklar: {stats['sum_errors']}",
        f"• Guruhda topilgan a’zolar: <b>{collected}</b>",
        f"• Guruh: {escape(group['title']) if group is not None else 'tanlanmagan'}",
        "",
        f"🕒 Yangilangan: {display_short(utcnow())}",
    ]
    await safe_edit(callback, "\n".join(lines), back_main_keyboard("nav:main", "🏠 Asosiy menyu"))


@router.callback_query(F.data == "nav:stats")
async def stats_screen(callback: CallbackQuery, db: Database, **data: Any) -> None:
    await render_user_stats(callback, db, **data)
