"""Handle private text input for login, group selection and lookups."""

from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.types import BufferedInputFile, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from accounts import AccountService
from handlers.common import get_access, safe_delete
from permissions import PermissionService
from services.group_service import GroupService, GroupUnavailableError
from services.lookup_service import LookupError as LookupServiceError
from services.lookup_service import LookupService, LookupValidationError
from services.ui_state import UiStateService
from userbot import GroupAccessError, GroupReferenceError
from utils.keyboards import back_main_keyboard, cancel_keyboard
from utils.logger import get_logger
from utils.reporting import report_as_file_caption, report_as_pre
from utils.time_utils import display_dt
from utils.validators import escape

router = Router(name="text_input")
logger = get_logger("handlers.text_input")


def _details_keyboard(operation_id: int) -> Any:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📄 Batafsil hisobot", callback_data=f"lookup:details:{operation_id}"),
        InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="nav:main"),
    )
    return builder.as_markup()


@router.message(F.text)
async def handle_text(
    message: Message,
    ui_state: UiStateService,
    accounts: AccountService,
    groups: GroupService,
    lookup: LookupService,
    db: Any,
    permissions: PermissionService,
    **data: Any,
) -> None:
    access = get_access(data)
    text = (message.text or "").strip()
    if message.chat.type != "private" or not text or text.startswith("/"):
        return

    state, payload = await ui_state.get(access.telegram_id)
    if state is None:
        return

    if state in {"account_phone", "account_code", "account_password"}:
        await _handle_login_input(message, state, payload, access, ui_state, accounts, text)
        return
    if state == "group_reference":
        try:
            info = await groups.select_group(
                access.telegram_id,
                text,
            )
            await ui_state.clear(access.telegram_id)
            account_text = ", ".join(f"#{account_id}" for account_id in info.access_account_ids)
            await message.answer(
                f"✅ Guruh tanlandi: <b>{escape(info.title)}</b>\n"
                f"ID: <code>{info.chat_id}</code>\n"
                f"Kirish huquqiga ega akkauntlar: {escape(account_text)}",
                reply_markup=back_main_keyboard("nav:main", "🏠 Asosiy menyu"),
            )
        except (GroupAccessError, GroupUnavailableError) as exc:
            detail_lines = [
                f"• {escape(detail.label)}: {escape(detail.error or 'guruhga kira olmadi')}"
                for detail in exc.details
            ]
            suffix = "\n\n" + "\n".join(detail_lines) if detail_lines else ""
            await message.answer(
                f"❌ {escape(exc)}{suffix}\n\nBoshqa guruh ID yoki havolasini yuboring.",
                reply_markup=cancel_keyboard("nav:main"),
            )
        except GroupReferenceError as exc:
            await message.answer(
                f"❌ {escape(exc)}\n\nBoshqa guruh ID yoki havolasini yuboring.",
                reply_markup=cancel_keyboard("nav:main"),
            )
        except Exception as exc:
            logger.exception("Group selection failed for user id=%s", access.telegram_id)
            await message.answer(f"❌ Guruhni tekshirishda xatolik ({type(exc).__name__}).")
        finally:
            settings = await db.get_user_settings(access.telegram_id)
            if int(settings["delete_inputs"]) == 1:
                await safe_delete(message)
        return
    if state in {"admin_add_admin", "admin_add_user"}:
        await _handle_admin_input(message, state, text, access, ui_state, permissions)
        return
    if state == "lookup_input":
        await _handle_lookup_input(message, text, access, ui_state, lookup, db)


async def _handle_login_input(
    message: Message,
    state: str,
    payload: dict[str, Any],
    access: Any,
    ui_state: UiStateService,
    accounts: AccountService,
    text: str,
) -> None:
    try:
        if state == "account_phone":
            outcome = await accounts.start_login(access.telegram_id, text)
            if outcome.step == "code_required" and outcome.login_id:
                await ui_state.set(access.telegram_id, "account_code", login_id=outcome.login_id)
            elif not outcome.keep_state:
                await ui_state.clear(access.telegram_id)
        elif state == "account_code":
            login_id = str(payload.get("login_id") or "")
            outcome = await accounts.submit_code(access.telegram_id, login_id, text)
            if outcome.step == "password_required":
                await ui_state.set(access.telegram_id, "account_password", login_id=login_id)
            elif outcome.step == "success" or not outcome.keep_state:
                await ui_state.clear(access.telegram_id)
        else:
            login_id = str(payload.get("login_id") or "")
            outcome = await accounts.submit_password(access.telegram_id, login_id, text)
            if outcome.step == "success" or not outcome.keep_state:
                await ui_state.clear(access.telegram_id)
        await message.answer(outcome.message, reply_markup=back_main_keyboard("nav:main", "🏠 Asosiy menyu"))
    except Exception as exc:
        logger.exception("Account login flow failed for user id=%s", access.telegram_id)
        await message.answer(f"❌ Login jarayonida xatolik ({type(exc).__name__}).")
    finally:
        await safe_delete(message)


async def _handle_admin_input(
    message: Message,
    state: str,
    text: str,
    access: Any,
    ui_state: UiStateService,
    permissions: PermissionService,
) -> None:
    try:
        if state == "admin_add_admin":
            result = await permissions.add_admin(text, access)
        else:
            result = await permissions.grant_user_access(text, access)
        await message.answer(
            escape(result.message),
            reply_markup=back_main_keyboard("adm:home", "⬅️ Admin panel"),
        )
        if result.ok or not result.message.startswith("Noto‘g‘ri"):
            await ui_state.clear(access.telegram_id)
    except Exception as exc:
        logger.exception("Admin input failed for actor id=%s", access.telegram_id)
        await message.answer(f"❌ Amalni bajarishda xatolik ({type(exc).__name__}).")


async def _handle_lookup_input(
    message: Message,
    text: str,
    access: Any,
    ui_state: UiStateService,
    lookup: LookupService,
    db: Any,
) -> None:
    await ui_state.clear(access.telegram_id)
    progress_message = await message.answer(
        "⏳ Tekshiruv boshlandi. To‘xtatish uchun tugmani bosing.",
        reply_markup=cancel_keyboard("lookup:abort", "⏹ Bekor qilish"),
    )

    async def report_progress(update: str) -> None:
        try:
            await progress_message.edit_text(
                update,
                reply_markup=cancel_keyboard("lookup:abort", "⏹ Bekor qilish"),
            )
        except Exception as exc:
            logger.debug("Lookup progress message update failed: %s", type(exc).__name__)

    try:
        settings = await db.get_user_settings(access.telegram_id)
        result = await lookup.run(
            user_id=access.telegram_id,
            text=text,
            progress=report_progress,
            check_membership=bool(settings["check_membership"]),
        )
        operation = await db.get_operation(result.operation_id)
        started = display_dt(operation["started_at"]) if operation is not None else "—"
        header = (
            f"📄 <b>Operatsiya #{result.operation_id}</b>\n"
            f"Holat: {escape(result.status)}\n"
            f"Boshlangan: {started}\n\n"
        )
        keyboard = _details_keyboard(result.operation_id)
        if int(settings["report_as_file"]) == 1:
            document = BufferedInputFile(
                result.report_text.encode("utf-8"),
                filename=f"hisobot_{result.operation_id}.txt",
            )
            await message.answer_document(
                document=document,
                caption=report_as_file_caption(result.report_text),
            )
            await progress_message.edit_text(
                header + "📎 Hisobot fayl sifatida yuborildi.",
                reply_markup=keyboard,
            )
        else:
            await progress_message.edit_text(
                header + report_as_pre(result.report_text),
                reply_markup=keyboard,
            )
    except LookupValidationError as exc:
        await progress_message.edit_text(
            f"❌ {escape(exc)}",
            reply_markup=back_main_keyboard("nav:lookup", "📋 Qayta urinish"),
        )
    except LookupServiceError as exc:
        logger.info("Lookup rejected for user id=%s: %s", access.telegram_id, type(exc).__name__)
        await progress_message.edit_text(
            f"❌ {escape(exc)}",
            reply_markup=back_main_keyboard("nav:lookup", "📋 Qayta urinish"),
        )
    except Exception as exc:
        logger.exception("Lookup failed for user id=%s", access.telegram_id)
        await progress_message.edit_text(
            f"❌ Tekshiruvda xatolik ({type(exc).__name__}).",
            reply_markup=back_main_keyboard("nav:lookup", "📋 Qayta urinish"),
        )
    finally:
        settings = await db.get_user_settings(access.telegram_id)
        if int(settings["delete_inputs"]) == 1:
            await safe_delete(message)
