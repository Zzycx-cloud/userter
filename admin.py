"""Administrative screens and guarded people/statistics controls."""

from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

from database import Database
from handlers.common import get_access, safe_edit
from permissions import Access, PermissionService
from utils.keyboards import back_main_keyboard, confirm_keyboard
from utils.labels import role_label
from utils.time_utils import display_dt
from utils.validators import escape
from config import SUPER_ADMIN_ID

router = Router(name="admin")
PAGE_SIZE = 8


async def _guard(callback: CallbackQuery, data: dict[str, Any], *, super_only: bool = False) -> Access | None:
    access = get_access(data)
    if super_only and not access.is_super_admin:
        await callback.answer("Bu amal faqat Super Admin uchun.", show_alert=True)
        return None
    if not access.is_admin:
        await callback.answer("Ruxsat yo‘q.", show_alert=True)
        return None
    return access


def _person_label(person: dict[str, Any]) -> str:
    values = []
    if person.get("username"):
        values.append(f"@{person['username']}")
    if person.get("telegram_id") is not None:
        values.append(str(person["telegram_id"]))
    return " · ".join(values) or f"#{person['id']}"


def _pager(builder: InlineKeyboardBuilder, prefix: str, offset: int, total: int) -> None:
    buttons: list[InlineKeyboardButton] = []
    if offset > 0:
        buttons.append(InlineKeyboardButton(text="⬅️ Oldingi", callback_data=f"{prefix}:{max(0, offset - PAGE_SIZE)}"))
    if offset + PAGE_SIZE < total:
        buttons.append(InlineKeyboardButton(text="Keyingi ➡️", callback_data=f"{prefix}:{offset + PAGE_SIZE}"))
    if buttons:
        builder.row(*buttons)


async def render_admin_home(callback: CallbackQuery, **data: Any) -> None:
    access = await _guard(callback, data)
    if access is None:
        return
    builder = InlineKeyboardBuilder()
    if access.is_super_admin:
        builder.row(
            InlineKeyboardButton(text="➕ Admin qo‘shish", callback_data="adm:addadmin"),
            InlineKeyboardButton(text="👮 Adminlar", callback_data="adm:admins:0"),
        )
    if access.is_super_admin:
        builder.row(
            InlineKeyboardButton(text="➕ Igrok qo‘shish", callback_data="adm:adduser"),
            InlineKeyboardButton(text="👥 Foydalanuvchilar", callback_data="adm:users:0"),
        )
    else:
        builder.row(InlineKeyboardButton(text="👥 Foydalanuvchilar", callback_data="adm:users:0"))
    builder.row(
        InlineKeyboardButton(text="📊 Umumiy statistika", callback_data="adm:stats"),
        InlineKeyboardButton(text="📱 Akkauntlar statistikasi", callback_data="adm:accountstats"),
    )
    builder.row(
        InlineKeyboardButton(text="🧾 Operatsiyalar tarixi", callback_data="adm:operations:0"),
        InlineKeyboardButton(text="⚠️ Xatoliklar logi", callback_data="adm:errors:0"),
    )
    builder.row(InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"))
    await safe_edit(
        callback,
        "🛡 <b>Admin panel</b>\n\n"
        "Admin va igrok ro‘yxatlari alohida yuritiladi. "
        "Admin qo‘shish/o‘chirish faqat Super Admin tomonidan bajariladi.",
        builder.as_markup(),
    )


@router.callback_query(F.data == "adm:home")
async def admin_home(callback: CallbackQuery, **data: Any) -> None:
    await render_admin_home(callback, **data)


@router.callback_query(F.data == "adm:addadmin")
async def prompt_add_admin(callback: CallbackQuery, ui_state: Any, **data: Any) -> None:
    access = await _guard(callback, data, super_only=True)
    if access is None:
        return
    await ui_state.set(access.telegram_id, "admin_add_admin")
    await safe_edit(
        callback,
        "➕ <b>Admin qo‘shish</b>\n\nTelegram ID ni yuboring. Username orqali admin qo‘shish mumkin emas.",
        back_main_keyboard("adm:home", "⬅️ Admin panel"),
    )


@router.callback_query(F.data == "adm:adduser")
async def prompt_add_user(callback: CallbackQuery, ui_state: Any, **data: Any) -> None:
    access = await _guard(callback, data, super_only=True)
    if access is None:
        return
    await ui_state.set(access.telegram_id, "admin_add_user")
    await safe_edit(
        callback,
        "➕ <b>Igrok qo‘shish</b>\n\nTelegram ID yoki @username yuboring. "
        "Ro‘yxatda o‘chirilgan bo‘lsa, ruxsati qayta faollashtiriladi.",
        back_main_keyboard("adm:home", "⬅️ Admin panel"),
    )


@router.callback_query(F.data.startswith("adm:admins:"))
async def list_admins(callback: CallbackQuery, permissions: PermissionService, **data: Any) -> None:
    access = await _guard(callback, data)
    if access is None:
        return
    try:
        offset = max(0, int(str(callback.data).split(":")[2]))
    except (IndexError, ValueError):
        offset = 0
    people = await permissions.list_people(role="admin")
    total = len(people) + 1
    offset = min((offset // PAGE_SIZE) * PAGE_SIZE, max(0, total - 1))
    lines = ["👮 <b>Adminlar ro‘yxati</b>", "", f"Jami: <b>{total}</b>", ""]
    if offset == 0:
        lines.append(f"🛡 Super Admin · <code>{SUPER_ADMIN_ID}</code> (himoyalangan)")
    page_start = max(0, offset - 1)
    page_size = PAGE_SIZE - 1 if offset == 0 else PAGE_SIZE
    page = people[page_start : page_start + page_size]
    for person in page:
        state = "faol" if int(person["is_active"]) == 1 else "o‘chirilgan"
        lines.append(f"• <code>{escape(_person_label(person))}</code> — {state}")
    builder = InlineKeyboardBuilder()
    if access.is_super_admin:
        for person in page:
            builder.row(
                InlineKeyboardButton(
                    text=f"🗑 Admin #{person['id']} ni o‘chirish",
                    callback_data=f"adm:remove:{person['id']}",
                )
            )
    _pager(builder, "adm:admins", offset, total)
    builder.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    await safe_edit(callback, "\n".join(lines), builder.as_markup())


@router.callback_query(F.data.startswith("adm:users:"))
async def list_users(callback: CallbackQuery, permissions: PermissionService, **data: Any) -> None:
    access = await _guard(callback, data)
    if access is None:
        return
    try:
        offset = max(0, int(str(callback.data).split(":")[2]))
    except (IndexError, ValueError):
        offset = 0
    people = await permissions.list_people_with_session_state(role="user")
    offset = min(offset, max(0, len(people) - 1))
    page = people[offset : offset + PAGE_SIZE]
    lines = ["👥 <b>Foydalanuvchilar / igroklar</b>", "", f"Jami: <b>{len(people)}</b>", ""]
    if not people:
        lines.append("Ro‘yxat bo‘sh.")
    for person in page:
        state = "✅ faol" if int(person["is_active"]) == 1 else "⛔ ruxsati o‘chirilgan"
        lines.append(f"• <code>{escape(_person_label(person))}</code> — {state}")
        if access.is_super_admin:
            session_count = int(person.get("session_count") or 0)
            active_sessions = int(person.get("active_session_count") or 0)
            session_state = person.get("session_status") or "session ulanmagan"
            last_activity = display_dt(person.get("last_activity"))
            lines.append(
                f"   session: {session_state} ({active_sessions}/{session_count} faol) · "
                f"oxirgi faollik: {last_activity}"
            )
    builder = InlineKeyboardBuilder()
    if access.is_super_admin:
        for person in page:
            builder.row(
                InlineKeyboardButton(
                    text=(
                        f"⛔ #{person['id']} ruxsatni bekor qilish"
                        if int(person["is_active"]) == 1
                        else f"✅ #{person['id']} ruxsatni tiklash"
                    ),
                    callback_data=f"adm:access:{person['id']}",
                )
            )
            builder.row(
                InlineKeyboardButton(
                    text=f"🗑 Igrok #{person['id']} ni o‘chirish",
                    callback_data=f"adm:remove:{person['id']}",
                )
            )
    _pager(builder, "adm:users", offset, len(people))
    builder.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    await safe_edit(callback, "\n".join(lines), builder.as_markup())


@router.callback_query(F.data.startswith("adm:access:"))
async def toggle_user_access(
    callback: CallbackQuery,
    permissions: PermissionService,
    **data: Any,
) -> None:
    access = await _guard(callback, data, super_only=True)
    if access is None:
        return
    try:
        person_id = int(str(callback.data).split(":")[2])
    except (IndexError, ValueError):
        await callback.answer("Noto‘g‘ri so‘rov.", show_alert=True)
        return
    result = await permissions.toggle_user_access(person_id, access)
    await callback.answer(result.message, show_alert=not result.ok)
    if result.ok:
        await safe_edit(
            callback,
            result.message,
            back_main_keyboard("adm:users:0", "⬅️ Foydalanuvchilar"),
        )


@router.callback_query(F.data.startswith("adm:remove:"))
async def prompt_remove_person(callback: CallbackQuery, permissions: PermissionService, **data: Any) -> None:
    access = await _guard(callback, data)
    if access is None:
        return
    try:
        person_id = int(str(callback.data).split(":")[2])
    except (IndexError, ValueError):
        await callback.answer("Noto‘g‘ri so‘rov.", show_alert=True)
        return
    person = await permissions.get_person(person_id)
    if person is None:
        await callback.answer("Foydalanuvchi topilmadi.", show_alert=True)
        return
    if person["role"] in {"admin", "user"} and not access.is_super_admin:
        await callback.answer("Foydalanuvchilar ro‘yxatini faqat Super Admin o‘zgartira oladi.", show_alert=True)
        return
    await safe_edit(
        callback,
        f"🗑 <b>{role_label(person['role'])}</b> ro‘yxatdan o‘chirilsinmi?\n"
        f"<code>{escape(_person_label(person))}</code>",
        confirm_keyboard(f"adm:delete:{person_id}", "adm:home"),
    )


@router.callback_query(F.data.startswith("adm:delete:"))
async def remove_person(callback: CallbackQuery, permissions: PermissionService, **data: Any) -> None:
    access = await _guard(callback, data)
    if access is None:
        return
    try:
        person_id = int(str(callback.data).split(":")[2])
    except (IndexError, ValueError):
        await callback.answer("Noto‘g‘ri so‘rov.", show_alert=True)
        return
    result = await permissions.delete_person(person_id, access)
    await callback.answer(result.message, show_alert=not result.ok)
    await safe_edit(callback, result.message, back_main_keyboard("adm:home", "⬅️ Admin panel"))


@router.callback_query(F.data == "adm:stats")
async def global_stats(callback: CallbackQuery, db: Database, **data: Any) -> None:
    if await _guard(callback, data) is None:
        return
    stats = await db.get_global_stats()
    text = (
        "📊 <b>Umumiy statistika</b>\n\n"
        f"👥 Foydalanuvchilar: {stats['users_total']} (faol: {stats['users_active']})\n"
        f"👮 Adminlar: {stats['admins_total']} (faol: {stats['admins_active']})\n"
        f"🎯 Tanlangan guruhlar: {stats['groups_selected']}\n"
        f"🧾 Operatsiyalar: {stats['ops_total']} (24 soat: {stats['ops_24h']})\n"
        f"✅ Tugallangan: {stats['ops_completed']} · ⏳ bajarilmoqda: {stats['ops_running']}\n"
        f"⚠️ Xatolik: {stats['ops_failed']} · ⏹ bekor qilingan: {stats['ops_cancelled']}\n"
        f"🔎 Tekshirilgan: {stats['sum_total']} · aniqlangan: {stats['sum_resolved']}\n"
        f"📛 Xatolik loglari: {stats['log_errors']}"
    )
    await safe_edit(callback, text, back_main_keyboard("adm:home", "⬅️ Admin panel"))


@router.callback_query(F.data == "adm:accountstats")
async def account_stats(callback: CallbackQuery, db: Database, **data: Any) -> None:
    if await _guard(callback, data) is None:
        return
    stats = await db.get_global_stats()
    text = (
        "📱 <b>Akkauntlar statistikasi</b>\n\n"
        f"Jami: <b>{stats['accounts_total']}</b>\n"
        f"✅ Faol: {stats['accounts_active']}\n"
        f"⚪ Uzilgan: {stats['accounts_disconnected']}\n"
        f"⏳ FloodWait: {stats['accounts_flood']}\n"
        f"⛔ Cheklangan: {stats['accounts_restricted']}\n"
        f"⚠️ Xatolik: {stats['accounts_error']}\n"
        f"🔄 Ulanmoqda: {stats['accounts_connecting']}"
    )
    await safe_edit(callback, text, back_main_keyboard("adm:home", "⬅️ Admin panel"))


@router.callback_query(F.data.startswith("adm:operations:"))
async def operation_history(callback: CallbackQuery, db: Database, **data: Any) -> None:
    if await _guard(callback, data) is None:
        return
    try:
        offset = max(0, int(str(callback.data).split(":")[2]))
    except (IndexError, ValueError):
        offset = 0
    rows = await db.list_operations(limit=PAGE_SIZE + offset)
    rows = rows[offset : offset + PAGE_SIZE]
    lines = ["🧾 <b>Operatsiyalar tarixi</b>", ""]
    if not rows:
        lines.append("Saqlangan operatsiyalar yo‘q.")
    for row in rows:
        lines.extend(
            [
                f"#{row['id']} · {escape(str(row['status']))} · user <code>{row['user_id']}</code>",
                f"   {row['resolved']}/{row['total']} · "
                f"{display_dt(row['started_at'])}",
            ]
        )
    builder = InlineKeyboardBuilder()
    for row in rows:
        if int(row["user_id"]) == access.telegram_id:
            builder.row(
                InlineKeyboardButton(
                    text=f"📄 Operatsiya #{row['id']} batafsil",
                    callback_data=f"lookup:details:{row['id']}",
                )
            )
    _pager(builder, "adm:operations", offset, (await db.get_global_stats())["ops_total"])
    builder.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    await safe_edit(callback, "\n".join(lines), builder.as_markup())


@router.callback_query(F.data.startswith("adm:errors:"))
async def error_log(callback: CallbackQuery, db: Database, **data: Any) -> None:
    if await _guard(callback, data) is None:
        return
    try:
        offset = max(0, int(str(callback.data).split(":")[2]))
    except (IndexError, ValueError):
        offset = 0
    total = await db.count_logs(level="ERROR")
    rows = await db.list_logs(level="ERROR", limit=PAGE_SIZE, offset=offset)
    lines = ["⚠️ <b>Xatoliklar logi</b>", "", f"Jami: {total}", ""]
    if not rows:
        lines.append("Xatolik loglari yo‘q.")
    for row in rows:
        actor = f" · user {row['actor_id']}" if row["actor_id"] is not None else ""
        lines.append(
            f"• {display_dt(row['created_at'])} · {escape(row['category'])}{actor}\n"
            f"  {escape(row['message'][:220])}"
        )
    builder = InlineKeyboardBuilder()
    _pager(builder, "adm:errors", offset, total)
    builder.row(InlineKeyboardButton(text="⬅️ Admin panel", callback_data="adm:home"))
    await safe_edit(callback, "\n".join(lines), builder.as_markup())

