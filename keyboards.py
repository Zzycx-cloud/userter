"""Inline keyboard builders. Every button has a registered callback handler."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder


def main_menu(is_admin: bool) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="👤 Akkaunt qo‘shish", callback_data="acc:add"),
        InlineKeyboardButton(text="📱 Akkauntlar ro‘yxati", callback_data="acc:list:0"),
    )
    builder.row(
        InlineKeyboardButton(text="🎯 Guruh tanlash", callback_data="nav:group"),
        InlineKeyboardButton(text="🔬 Chat Analyzer", callback_data="nav:analysis"),
    )
    builder.row(
        InlineKeyboardButton(text="📋 Username / ID orqali ishlash", callback_data="nav:lookup"),
    )
    builder.row(
        InlineKeyboardButton(text="📊 Statistika", callback_data="nav:stats"),
        InlineKeyboardButton(text="⚙️ Sozlamalar", callback_data="nav:settings"),
    )
    if is_admin:
        builder.row(InlineKeyboardButton(text="🛡 Admin panel", callback_data="adm:home"))
    return builder.as_markup()


def main_menu_only() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"))
    return builder.as_markup()


def cancel_keyboard(cancel_callback: str, text: str = "❌ Bekor qilish") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text=text, callback_data=cancel_callback))
    return builder.as_markup()


def prompt_keyboard(cancel_callback: str, back_callback: str | None = None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if back_callback:
        builder.row(
            InlineKeyboardButton(text="⬅️ Ortga", callback_data=back_callback),
            InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"),
        )
    else:
        builder.row(
            InlineKeyboardButton(text="❌ Bekor qilish", callback_data=cancel_callback),
            InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"),
        )
    return builder.as_markup()


def confirm_keyboard(yes_callback: str, no_callback: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="✅ Ha, davom etish", callback_data=yes_callback),
        InlineKeyboardButton(text="❌ Bekor qilish", callback_data=no_callback),
    )
    return builder.as_markup()


def back_main_keyboard(back_callback: str, back_text: str = "⬅️ Ortga") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=back_text, callback_data=back_callback),
        InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"),
    )
    return builder.as_markup()


def pagination_keyboard(
    page_template: str,
    page: int,
    total_pages: int,
    back_callback: str | None = None,
    back_text: str = "⬅️ Ortga",
) -> InlineKeyboardMarkup:
    """Build prev/next navigation. ``page_template`` is formatted with ``page=``."""
    builder = InlineKeyboardBuilder()
    nav_buttons: list[InlineKeyboardButton] = []
    if page > 0:
        nav_buttons.append(
            InlineKeyboardButton(text="⬅️ Oldingi", callback_data=page_template.format(page=page - 1))
        )
    if page + 1 < total_pages:
        nav_buttons.append(
            InlineKeyboardButton(text="Keyingi ➡️", callback_data=page_template.format(page=page + 1))
        )
    if nav_buttons:
        builder.row(*nav_buttons)
    if back_callback:
        builder.row(InlineKeyboardButton(text=back_text, callback_data=back_callback))
    return builder.as_markup()
