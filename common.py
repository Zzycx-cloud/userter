"""Access middleware, main menu and shared rendering helpers."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, F, Router
from aiogram.types import CallbackQuery, Message, TelegramObject

from database import Database
from permissions import Access, PermissionService
from utils.keyboards import back_main_keyboard, main_menu
from utils.labels import account_status_label, role_label
from utils.logger import get_logger
from utils.validators import escape

router = Router(name="common")
logger = get_logger("handlers.common")


class AccessMiddleware(BaseMiddleware):
    """Resolves the sender's role and blocks everyone without explicit permission."""

    def __init__(self, permissions: PermissionService, db: Database) -> None:
        self.permissions = permissions
        self.db = db
        self.logger = get_logger("access")

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None or user.is_bot:
            return None

        access = await self.permissions.resolve_access(
            telegram_id=int(user.id),
            username=user.username,
            first_name=user.first_name,
        )
        if access is None:
            if isinstance(event, CallbackQuery):
                await event.answer(
                    "⛔ Sizga bu botdan foydalanishga ruxsat berilmagan. Super Admin bilan bog‘laning.",
                    show_alert=True,
                )
                return None
            if isinstance(event, Message):
                try:
                    await event.answer(
                        "⛔ <b>Ruxsat yo‘q</b>\n\n"
                        "Siz botdan foydalanish uchun ruxsatga ega emassiz.\n"
                        "Super Admin ruxsat bergandan keyin qayta /start yuboring."
                    )
                except Exception as exc:
                    self.logger.debug("Could not notify unauthorized user: %s", type(exc).__name__)
            return None

        data["access"] = access
        data["db"] = self.db
        data["permissions"] = self.permissions
        return await handler(event, data)


def get_access(data: dict[str, Any]) -> Access:
    access = data.get("access")
    if not isinstance(access, Access):  # pragma: no cover - middleware guarantees this
        raise RuntimeError("Access middleware is not configured.")
    return access


async def build_main_text(db: Database, access: Access) -> str:
    rows = await db.list_accounts(owner_id=access.telegram_id)
    accounts = len(rows)
    active = sum(1 for row in rows if row["status"] == "active")
    selected = await db.get_selected_group(access.telegram_id)
    if selected is not None:
        group_line = f"🎯 Guruh: <b>{escape(selected['title'])}</b> (<code>{selected['chat_id']}</code>)"
    else:
        group_line = "🎯 Guruh: tanlanmagan"
    return (
        "🤖 <b>Telegram UserBot Boshqaruv Tizimi</b>\n\n"
        f"👤 Siz: <b>{escape(access.display_name)}</b> (<code>{access.telegram_id}</code>)\n"
        f"🛡 Rol: <b>{role_label(access.role)}</b>\n\n"
        f"📱 Akkauntlar: <b>{accounts}</b> ta (faol: {active})\n"
        f"{group_line}\n\n"
        "Kerakli bo‘limni tanlang:"
    )


@router.message(F.text == "/start")
async def cmd_start(message: Message, db: Database, **data: Any) -> None:
    access = get_access(data)
    await db.clear_ui_state(access.telegram_id)
    text = await build_main_text(db, access)
    await message.answer(text, reply_markup=main_menu(access.is_admin))


@router.message(F.text == "/help")
async def cmd_help(message: Message, **data: Any) -> None:
    access = get_access(data)
    text = (
        "ℹ️ <b>Yordam</b>\n\n"
        "👤 <b>Akkaunt qo‘shish</b> — telefon raqam, tasdiqlash kodi va 2FA parol orqali akkaunt ulanadi.\n"
        "📱 <b>Akkauntlar ro‘yxati</b> — holatni tekshirish, qayta ulash, o‘chirish.\n"
        "🎯 <b>Guruh tanlash</b> — ID yoki havola orqali guruhni tekshirish (faqat a’zo bo‘lgan akkauntlar).\n"
        "🔬 <b>Chat Analyzer</b> — shaxsiy akkaunt ko‘ra oladigan guruh xabarlarini sahifalab tahlil qilish.\n"
        "📋 <b>Username / ID orqali ishlash</b> — ro‘yxatni tekshirish va batafsil hisobot.\n"
        "📊 <b>Statistika</b> — umumiy va shaxsiy ko‘rsatkichlar.\n"
        "⚙️ <b>Sozlamalar</b> — a’zolik tekshiruvi va hisobot parametrlari.\n\n"
        "Buyruqlar: /start, /help, /cancel, /menu"
    )
    if access.is_admin:
        text += "\n\n🛡 Adminlar uchun: admin panel orqali foydalanuvchilar, akkauntlar va loglar boshqariladi."
    await message.answer(text, reply_markup=back_main_keyboard("nav:main", "🏠 Asosiy menyu") if not access.is_admin else main_menu(True))


@router.message(F.text.in_({"/cancel", "/menu"}))
async def cmd_cancel(
    message: Message,
    db: Database,
    accounts: Any,
    lookup: Any,
    **data: Any,
) -> None:
    access = get_access(data)
    if message.text == "/cancel":
        await accounts.cancel_pending_for_user(access.telegram_id)
        operation = await db.find_running_operation(access.telegram_id)
        if operation is not None:
            await lookup.cancel(access.telegram_id, int(operation["id"]))
    await db.clear_ui_state(access.telegram_id)
    text = await build_main_text(db, access)
    await message.answer(text, reply_markup=main_menu(access.is_admin))


@router.callback_query(F.data == "nav:main")
async def nav_main(callback: CallbackQuery, db: Database, **data: Any) -> None:
    access = get_access(data)
    await db.clear_ui_state(access.telegram_id)
    text = await build_main_text(db, access)
    await safe_edit(callback, text, main_menu(access.is_admin))


@router.callback_query(F.data == "nav:noop")
async def nav_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data == "nav:group")
async def nav_group(callback: CallbackQuery) -> None:
    from handlers.groups import render_group_section

    await render_group_section(callback)


@router.callback_query(F.data == "nav:lookup")
async def nav_lookup(callback: CallbackQuery) -> None:
    from handlers.lookup import render_lookup_section

    await render_lookup_section(callback)


async def safe_edit(callback: CallbackQuery, text: str, reply_markup: Any | None = None) -> None:
    """Edit the current message; fall back to a new one when editing is impossible."""
    message = callback.message
    if message is None:
        if callback.bot is not None:
            await callback.bot.send_message(callback.from_user.id, text, reply_markup=reply_markup)
        return
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except Exception as exc:
        logger.debug("Message edit failed; sending replacement: %s", type(exc).__name__)
        try:
            if callback.bot is not None:
                await callback.bot.send_message(callback.from_user.id, text, reply_markup=reply_markup)
        except Exception as send_exc:
            logger.warning("Could not send replacement message: %s", type(send_exc).__name__)


async def safe_delete(message: Message | None) -> None:
    if message is None:
        return
    try:
        await message.delete()
    except Exception as exc:
        logger.debug("Could not delete message: %s", type(exc).__name__)


def account_line(row: Any) -> str:
    username = f" (@{row['username']})" if row["username"] else ""
    first_name = row["first_name"] or "Nomsiz"
    return (
        f"<b>#{row['id']}</b> {escape(first_name)}{escape(username)}\n"
        f"   holat: {account_status_label(row['status'])}"
    )
