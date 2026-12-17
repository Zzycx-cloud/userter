"""Account menu: list, status check, reconnect and deletion."""

from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery

from accounts import AccountService
from database import Database
from handlers.common import get_access, safe_edit
from permissions import PermissionService
from userbot import account_label
from utils.keyboards import back_main_keyboard, confirm_keyboard, pagination_keyboard, prompt_keyboard
from utils.labels import account_status_label
from utils.time_utils import display_dt

router = Router(name="accounts")

PAGE_SIZE = 5


async def render_accounts(
    callback: CallbackQuery,
    db: Database,
    page: int,
    owner_id: int,
) -> None:
    rows = await db.list_accounts(owner_id=int(owner_id))
    total = len(rows)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

    lines = ["📱 <b>Akkauntlar ro‘yxati</b>", ""]
    if not rows:
        lines.append("Hozircha akkaunt ulanmagan. «👤 Akkaunt qo‘shish» orqali ulang.")
    else:
        lines.append(f"Jami: <b>{total}</b> ta · sahifa {page + 1}/{pages}")
        if total > 1:
            lines.extend(
                [
                    "",
                    "⚠️ Eski ma’lumotlarda bir nechta session bor. Shaxsiy tahlil ishlashi uchun "
                    "egasi bittasidan tashqari session’larni o‘chirishi kerak.",
                ]
            )
        for row in chunk:
            lines.append("")
            lines.append(f"<b>#{row['id']}</b> {account_label(row)}")
            lines.append(f"   shaxsiy session: <code>{row['session_id']}</code>")
            lines.append(f"   holat: {account_status_label(row['status'])}")
            if row["last_error"]:
                lines.append(f"   izoh: {row['last_error'][:160]}")
            lines.append(f"   qo‘shilgan: {display_dt(row['added_at'])}")
            lines.append(f"   ulangan: {display_dt(row['connected_at'])}")
            lines.append(f"   oxirgi faollik: {display_dt(row['last_activity'])}")
            if row["last_checked_at"]:
                lines.append(f"   tekshirilgan: {display_dt(row['last_checked_at'])}")

    from aiogram.utils.keyboard import InlineKeyboardBuilder
    from aiogram.types import InlineKeyboardButton

    builder = InlineKeyboardBuilder()
    for row in chunk:
        builder.row(
            InlineKeyboardButton(text=f"🔄 #{row['id']} tekshirish", callback_data=f"acc:check:{row['id']}"),
            InlineKeyboardButton(text=f"♻️ #{row['id']} qayta ulash", callback_data=f"acc:re:{row['id']}"),
        )
        builder.row(
            InlineKeyboardButton(text=f"🗑 #{row['id']} o‘chirish", callback_data=f"acc:del:{row['id']}"),
            InlineKeyboardButton(text=f"⏏️ #{row['id']} uzish", callback_data=f"acc:disconnect:{row['id']}"),
        )
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️ Oldingi", callback_data=f"acc:list:{page - 1}"))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton(text="Keyingi ➡️", callback_data=f"acc:list:{page + 1}"))
        builder.row(*nav)
    builder.row(
        InlineKeyboardButton(text="👤 Akkaunt qo‘shish", callback_data="acc:add"),
        InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"),
    )
    await safe_edit(callback, "\n".join(lines), builder.as_markup())


@router.callback_query(F.data.startswith("acc:list:"))
async def list_accounts(callback: CallbackQuery, db: Database, **data: Any) -> None:
    access = get_access(data)
    try:
        page = int(str(callback.data).split(":")[2])
    except (IndexError, ValueError):
        page = 0
    await render_accounts(callback, db, page, access.telegram_id)


@router.callback_query(F.data == "acc:add")
async def add_account(callback: CallbackQuery, db: Database, ui_state: Any, **data: Any) -> None:
    access = get_access(data)
    await ui_state.set(access.telegram_id, "account_phone")
    await safe_edit(
        callback,
        "👤 <b>Akkaunt qo‘shish</b>\n\n"
        "Telefon raqamni xalqaro formatda yuboring:\n"
        "<code>+998901234567</code>\n\n"
        "So‘ng Telegram yuborgan tasdiqlash kodi so‘raladi. "
        "Raqam va kod hech qanday logga yozilmaydi.",
        prompt_keyboard("act:cancel"),
    )


@router.callback_query(F.data.startswith("acc:check:"))
async def check_account(callback: CallbackQuery, accounts: AccountService, **data: Any) -> None:
    access = get_access(data)
    account_id = int(str(callback.data).split(":")[2])
    await callback.answer("Tekshirilmoqda…")
    row = await accounts.db.get_account(account_id)
    if row is None:
        await safe_edit(callback, "❌ Akkaunt topilmadi.", back_main_keyboard("acc:list:0", "⬅️ Akkauntlar"))
        return
    if int(row["user_id"]) != access.telegram_id:
        await callback.answer("Bu akkaunt sizga tegishli emas.", show_alert=True)
        return
    result = await accounts.check_account(access, account_id)
    if result is None:
        await safe_edit(callback, "❌ Akkaunt topilmadi.", back_main_keyboard("acc:list:0", "⬅️ Akkauntlar"))
        return
    text = (
        f"🔍 <b>Akkaunt #{result['id']}</b>\n"
        f"Holat: {account_status_label(result['status'])}\n"
        f"Foydalanuvchi: {result['first_name'] or '—'}"
        f"{' (@' + result['username'] + ')' if result['username'] else ''}\n"
        f"Tekshirilgan: {display_dt(result['last_checked_at'])}"
    )
    if result["last_error"]:
        text += f"\nIzoh: {result['last_error'][:300]}"
    from utils.keyboards import back_main_keyboard as _bm

    await safe_edit(callback, text, _bm(f"acc:list:0", "⬅️ Akkauntlar"))


@router.callback_query(F.data.startswith("acc:re:"))
async def reconnect_account(callback: CallbackQuery, accounts: AccountService, **data: Any) -> None:
    access = get_access(data)
    account_id = int(str(callback.data).split(":")[2])
    row = await accounts.db.get_account(account_id)
    if row is None:
        await callback.answer("Akkaunt topilmadi.", show_alert=True)
        return
    if int(row["user_id"]) != access.telegram_id:
        await callback.answer("Bu akkaunt sizga tegishli emas.", show_alert=True)
        return
    await callback.answer("Qayta ulanilmoqda…")
    result = await accounts.reconnect_account(access, account_id)
    if result is None:
        await callback.answer("Akkaunt topilmadi.", show_alert=True)
        return
    text = (
        f"♻️ <b>Akkaunt #{result['id']}</b> qayta ulanish urinishi yakunlandi.\n"
        f"Holat: {account_status_label(result['status'])}"
    )
    if result["last_error"]:
        text += f"\nIzoh: {result['last_error'][:300]}"
    await safe_edit(callback, text, back_main_keyboard("acc:list:0", "⬅️ Akkauntlar"))


@router.callback_query(F.data.startswith("acc:disconnect:"))
async def disconnect_account(callback: CallbackQuery, accounts: AccountService, **data: Any) -> None:
    access = get_access(data)
    try:
        account_id = int(str(callback.data).split(":")[2])
    except (IndexError, ValueError):
        await callback.answer("Noto‘g‘ri so‘rov.", show_alert=True)
        return
    result = await accounts.disconnect_account(access, account_id)
    if result is None:
        await callback.answer("Faqat o‘zingizning akkauntingizni boshqarishingiz mumkin.", show_alert=True)
        return
    await callback.answer("Session uzildi.")
    await safe_edit(
        callback,
        f"⏏️ <b>#{account_id}</b> shaxsiy session uzildi. Shifrlangan session saqlandi; "
        "istalgan payt qayta ulashingiz mumkin.",
        back_main_keyboard("acc:list:0", "⬅️ Akkauntlar"),
    )


@router.callback_query(F.data.startswith("acc:del:"))
async def delete_account_confirm(callback: CallbackQuery, accounts: AccountService, **data: Any) -> None:
    access = get_access(data)
    account_id = int(str(callback.data).split(":")[2])
    row = await accounts.db.get_account(account_id)
    if row is None:
        await callback.answer("Akkaunt topilmadi.", show_alert=True)
        return
    if int(row["user_id"]) != access.telegram_id:
        await callback.answer("Bu akkaunt sizga tegishli emas.", show_alert=True)
        return
    await safe_edit(
        callback,
        f"🗑 <b>#{account_id}</b> akkauntni o‘chirishni tasdiqlaysizmi?\n\n"
        "Session fayli bazadan butunlay o‘chiriladi. Bu amalni qaytarib bo‘lmaydi.",
        confirm_keyboard(f"acc:delok:{account_id}", "acc:list:0"),
    )


@router.callback_query(F.data.startswith("acc:delok:"))
async def delete_account_apply(callback: CallbackQuery, accounts: AccountService, **data: Any) -> None:
    access = get_access(data)
    account_id = int(str(callback.data).split(":")[2])
    ok, message = await accounts.delete_account(access, account_id)
    await callback.answer("O‘chirildi." if ok else message, show_alert=not ok)
    await render_accounts(
        callback,
        accounts.db,
        0,
        access.telegram_id,
    )


@router.callback_query(F.data == "act:cancel")
async def cancel_account_action(callback: CallbackQuery, accounts: AccountService, ui_state: Any, **data: Any) -> None:
    access = get_access(data)
    removed = await accounts.cancel_pending_for_user(access.telegram_id)
    await ui_state.clear(access.telegram_id)
    text = "❌ Amal bekor qilindi."
    if removed:
        text += f"\n{removed} ta tugallanmagan login sessiyasi tozalandi."
    await safe_edit(callback, text, back_main_keyboard("nav:main", "🏠 Asosiy menyu"))
