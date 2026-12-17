"""Group selection flow: validate membership, show access details, clear selection."""

from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery

from database import Database
from handlers.common import get_access, safe_edit
from permissions import PermissionService
from services.group_service import GroupService, GroupUnavailableError
from userbot import GroupAccessError, GroupReferenceError
from utils.keyboards import back_main_keyboard, confirm_keyboard, prompt_keyboard
from utils.time_utils import display_dt
from utils.validators import escape

router = Router(name="groups")


async def render_group_section(callback: CallbackQuery, groups: GroupService, ui_state: Any, **data: Any) -> None:
    access = get_access(data)
    group = await groups.get_selected_group(access.telegram_id)
    lines = ["🎯 <b>Guruh tanlash</b>", ""]
    if group is not None:
        lines.extend(
            [
                "Hozirgi tanlov:",
                f"<b>{escape(group['title'])}</b>",
                f"ID: <code>{group['chat_id']}</code>",
                f"Username: {'@' + group['username'] if group['username'] else '—'}",
                f"Tekshirilgan: {display_dt(group['validated_at'])}",
                "",
                "Yangi guruh tanlash uchun ID yoki havola yuboring:",
            ]
        )
    else:
        lines.append("Guruh hali tanlanmagan. ID yoki havola yuboring:")
    lines.extend(
        [
            "",
            "<code>-1001234567890</code>",
            "<code>https://t.me/groupname</code>",
            "<code>@groupname</code>",
            "<code>https://t.me/+AbCdEf123456</code>",
            "",
            "⚠️ Faqat akkaunt a’zo bo‘lgan va kirish huquqiga ega guruhlar qabul qilinadi. "
            "Avtomatik qo‘shilish amalga oshirilmaydi.",
        ]
    )
    await ui_state.set(access.telegram_id, "group_reference")
    keyboard = back_main_keyboard("grp:clear_prompt", "🗑 Tanlovni tozalash") if group else back_main_keyboard(
        "nav:main", "🏠 Asosiy menyu"
    )
    if group:
        from aiogram.utils.keyboard import InlineKeyboardBuilder
        from aiogram.types import InlineKeyboardButton

        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(text="🔬 Chat Analyzer", callback_data="analysis:open"),
            InlineKeyboardButton(text="🗑 Tanlovni tozalash", callback_data="grp:clear_prompt"),
        )
        builder.row(InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"))
        keyboard = builder.as_markup()
    await safe_edit(callback, "\n".join(lines), keyboard)


@router.callback_query(F.data == "grp:section")
async def group_section(callback: CallbackQuery, groups: GroupService, ui_state: Any, **data: Any) -> None:
    await render_group_section(callback, groups, ui_state, **data)


@router.callback_query(F.data == "grp:clear_prompt")
async def clear_group_prompt(callback: CallbackQuery, ui_state: Any, **data: Any) -> None:
    access = get_access(data)
    await ui_state.set(access.telegram_id, "group_clear_confirm")
    await safe_edit(
        callback,
        "🗑 Guruh tanlovini tozalaysizmi? Keyingi tekshiruvlarda guruhni qaytadan tanlashingiz kerak bo‘ladi.",
        confirm_keyboard("grp:clear_confirm", "grp:clear_cancel"),
    )


@router.callback_query(F.data == "grp:clear_confirm")
async def clear_group_apply(callback: CallbackQuery, groups: GroupService, ui_state: Any, **data: Any) -> None:
    access = get_access(data)
    await groups.clear_group(access.telegram_id)
    await ui_state.clear(access.telegram_id)
    await safe_edit(callback, "✅ Guruh tanlovi tozalandi.", back_main_keyboard("nav:main", "🏠 Asosiy menyu"))


@router.callback_query(F.data == "grp:clear_cancel")
async def clear_group_cancel(callback: CallbackQuery, ui_state: Any, **data: Any) -> None:
    access = get_access(data)
    await ui_state.set(access.telegram_id, "group_reference")
    await safe_edit(
        callback,
        "Bekor qilindi. Yangi guruh yuborishingiz yoki asosiy menyuga qaytishingiz mumkin.",
        back_main_keyboard("nav:main", "🏠 Asosiy menyu"),
    )
