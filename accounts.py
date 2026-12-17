"""Multi-account login orchestration: phone, code, 2FA, sessions and deletion."""

from __future__ import annotations

import re
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any

from telethon import errors, types
from telethon.sessions import StringSession

from config import Settings
from database import Database, PersonalSessionLimitError
from permissions import Access
from userbot import AccountManager, AccountUnavailableError, account_label
from utils.crypto import SessionCipher
from utils.logger import get_logger
from utils.time_utils import from_iso, iso_after, to_iso, utcnow
from utils.validators import mask_phone, normalize_phone, phone_last4, truncate

_CODE_RE = re.compile(r"^\d{4,8}$")


@dataclass(slots=True)
class LoginOutcome:
    ok: bool
    step: str  # code_required, password_required, success, error
    message: str
    login_id: str | None = None
    account_id: int | None = None
    keep_state: bool = False


class AccountService:
    """Coordinates interactive account login and safe account lifecycle operations."""

    def __init__(self, db: Database, manager: AccountManager, cipher: SessionCipher, settings: Settings) -> None:
        self.db = db
        self.manager = manager
        self.cipher = cipher
        self.settings = settings
        self.logger = get_logger("accounts")

    # ----------------------------------------------------------------- login

    async def start_login(self, owner_id: int, raw_phone: str) -> LoginOutcome:
        phone = normalize_phone(raw_phone)
        if phone is None:
            return LoginOutcome(
                False,
                "error",
                "Telefon raqam noto‘g‘ri. Masalan: +998901234567",
                keep_state=True,
            )
        await self.cancel_pending_for_user(owner_id)
        client = self.manager.make_login_client()
        try:
            await client.connect()
            sent_code = await client.send_code_request(phone)
            session_string = StringSession.save(client.session)
            login_id = uuid.uuid4().hex
            expires_at = iso_after(float(self.settings.login_code_ttl))
            await self.db.create_pending_login(
                login_id=login_id,
                owner_id=int(owner_id),
                phone_enc=self.cipher.encrypt(phone),
                phone_last4=phone_last4(phone),
                phone_code_hash=sent_code.phone_code_hash,
                temp_session_enc=self.cipher.encrypt(session_string),
                stage="awaiting_code",
                expires_at=expires_at,
            )
            self.manager.put_pending_client(login_id, client)
            await self.db.add_log(
                "INFO",
                "accounts",
                f"Login uchun kod so‘raldi (akkaunt egasi ID {owner_id}, raqam maskalandi).",
                owner_id,
            )
            return LoginOutcome(
                True,
                "code_required",
                f"✅ Telegramga kod yuborildi: {mask_phone(phone)}. Iltimos, kodni kiriting.",
                login_id=login_id,
                keep_state=True,
            )
        except errors.FloodWaitError as exc:
            await self.manager.discard_client(client)
            return LoginOutcome(
                False,
                "error",
                f"⏳ Telegram vaqtincha chekladi: {int(exc.seconds)} soniya kuting.",
                keep_state=True,
            )
        except errors.PhoneNumberInvalidError:
            await self.manager.discard_client(client)
            return LoginOutcome(False, "error", "Telefon raqam noto‘g‘ri.", keep_state=True)
        except errors.PhoneNumberBannedError:
            await self.manager.discard_client(client)
            return LoginOutcome(False, "error", "Bu telefon raqami Telegram tomonidan ban qilingan.", keep_state=False)
        except errors.PhoneNumberFloodError:
            await self.manager.discard_client(client)
            return LoginOutcome(
                False, "error", "Bu raqamga kod so‘rovlariga vaqtincha cheklov qo‘yilgan. Keyinroq urinib ko‘ring.",
                keep_state=True,
            )
        except errors.AuthKeyError as exc:
            await self.manager.discard_client(client)
            return LoginOutcome(
                False, "error", f"Telegram bilan bog‘lanishda xatolik ({type(exc).__name__}). Keyinroq urinib ko‘ring.",
                keep_state=True,
            )
        except (OSError, TimeoutError, ConnectionError):
            await self.manager.discard_client(client)
            return LoginOutcome(
                False, "error", "Telegram serverlariga ulanib bo‘lmadi. Tarmoqni tekshirib, qayta urinib ko‘ring.",
                keep_state=True,
            )
        except errors.RPCError as exc:
            await self.manager.discard_client(client)
            self.logger.warning("Login start RPC error for owner id=%s: %s", owner_id, type(exc).__name__)
            return LoginOutcome(
                False, "error", f"Telegram xatosi ({type(exc).__name__}). Keyinroq urinib ko‘ring.",
                keep_state=True,
            )
        except Exception as exc:
            await self.manager.discard_client(client)
            self.logger.error("Unexpected login start error for owner id=%s: %s", owner_id, type(exc).__name__)
            return LoginOutcome(False, "error", "Kutilmagan xatolik. Keyinroq urinib ko‘ring.", keep_state=True)

    async def submit_code(self, owner_id: int, login_id: str, raw_code: str) -> LoginOutcome:
        code = re.sub(r"\s+", "", raw_code or "")
        if not _CODE_RE.fullmatch(code):
            return LoginOutcome(
                False, "error", "Kod faqat raqamlardan iborat bo‘lishi kerak (masalan: 12345).", keep_state=True
            )
        row = await self._get_valid_pending(owner_id, login_id)
        if row is None:
            return LoginOutcome(
                False, "expired", "Login sessiyasi topilmadi yoki muddati tugagan. Akkauntni qaytadan ulang.",
                keep_state=False,
            )
        if row["stage"] != "awaiting_code":
            return LoginOutcome(
                False, "error", "Hozir tasdiqlash kodi emas. Amalni bekor qilib, qaytadan boshlang.", keep_state=False
            )
        attempts_left = self._attempts_left(row)
        if attempts_left <= 0:
            await self._drop_pending(str(row["login_id"]))
            return LoginOutcome(
                False, "expired", "Kod uchun urinishlar tugadi. Akkauntni qaytadan ulang.", keep_state=False
            )

        try:
            phone = self.cipher.decrypt(str(row["phone_enc"]))
            client = await self._load_pending_client(row)
            await client.sign_in(phone=phone, code=code, phone_code_hash=str(row["phone_code_hash"]))
        except errors.SessionPasswordNeededError:
            session_string = StringSession.save(client.session)
            expires_at = iso_after(float(self.settings.login_password_ttl))
            await self.db.update_pending_login(
                str(row["login_id"]),
                {
                    "stage": "awaiting_password",
                    "temp_session_enc": self.cipher.encrypt(session_string),
                    "attempts": 0,
                    "expires_at": expires_at,
                },
            )
            return LoginOutcome(
                True,
                "password_required",
                "🔐 Bu akkaundda ikki bosqichli kirish (2FA) yoqilgan. Parolni kiriting.",
                login_id=str(row["login_id"]),
                keep_state=True,
            )
        except (errors.PhoneCodeInvalidError, errors.PhoneCodeEmptyError):
            attempts = int(row["attempts"]) + 1
            remaining = max(0, self.settings.login_max_attempts - attempts)
            if remaining <= 0:
                await self._drop_pending(str(row["login_id"]))
                return LoginOutcome(
                    False, "expired", "Kod bir necha marta noto‘g‘ri kiritildi. Akkauntni qaytadan ulang.",
                    keep_state=False,
                )
            await self.db.update_pending_login(str(row["login_id"]), {"attempts": attempts})
            return LoginOutcome(
                False, "error", f"Kod noto‘g‘ri. Qolgan urinishlar: {remaining}.", keep_state=True
            )
        except errors.PhoneCodeExpiredError:
            await self._drop_pending(str(row["login_id"]))
            return LoginOutcome(
                False, "expired", "Kod muddati tugagan. Akkauntni qaytadan ulang.", keep_state=False
            )
        except errors.FloodWaitError as exc:
            return LoginOutcome(
                False, "error", f"⏳ Telegram FloodWait: {int(exc.seconds)} soniya kuting.", keep_state=True
            )
        except ValueError:
            await self._drop_pending(str(row["login_id"]))
            return LoginOutcome(
                False, "expired", "Login sessiyasini ochib bo‘lmadi. Akkauntni qaytadan ulang.", keep_state=False
            )
        except errors.RPCError as exc:
            self.logger.warning("Code submit RPC error for owner id=%s: %s", owner_id, type(exc).__name__)
            return LoginOutcome(
                False, "error", f"Telegram xatosi ({type(exc).__name__}). Kerak bo‘lsa qayta urinib ko‘ring.",
                keep_state=True,
            )
        except Exception as exc:
            self.logger.error("Unexpected code submit error for owner id=%s: %s", owner_id, type(exc).__name__)
            return LoginOutcome(False, "error", "Kod yuborishda kutilmagan xatolik.", keep_state=True)

        return await self._finalize_login(owner_id, str(row["login_id"]), row, client)

    async def submit_password(self, owner_id: int, login_id: str, password: str) -> LoginOutcome:
        if not password:
            return LoginOutcome(False, "error", "Parol bo‘sh bo‘lishi mumkin emas.", keep_state=True)
        if len(password) > 256:
            return LoginOutcome(False, "error", "Parol juda uzun.", keep_state=True)
        row = await self._get_valid_pending(owner_id, login_id)
        if row is None:
            return LoginOutcome(
                False, "expired", "Login sessiyasi topilmadi yoki muddati tugagan. Akkauntni qaytadan ulang.",
                keep_state=False,
            )
        if row["stage"] != "awaiting_password":
            return LoginOutcome(
                False, "error", "Hozir parol bosqichi emas. Amalni bekor qilib, qaytadan boshlang.", keep_state=False
            )
        attempts_left = self._attempts_left(row)
        if attempts_left <= 0:
            await self._drop_pending(str(row["login_id"]))
            return LoginOutcome(
                False, "expired", "2FA paroli uchun urinishlar tugadi. Akkauntni qaytadan ulang.", keep_state=False
            )

        try:
            client = await self._load_pending_client(row)
            await client.sign_in(password=password)
        except errors.PasswordHashInvalidError:
            attempts = int(row["attempts"]) + 1
            remaining = max(0, self.settings.login_max_attempts - attempts)
            if remaining <= 0:
                await self._drop_pending(str(row["login_id"]))
                return LoginOutcome(
                    False, "expired", "2FA paroli bir necha marta noto‘g‘ri kiritildi. Akkauntni qaytadan ulang.",
                    keep_state=False,
                )
            await self.db.update_pending_login(str(row["login_id"]), {"attempts": attempts})
            return LoginOutcome(
                False, "error", f"2FA paroli noto‘g‘ri. Qolgan urinishlar: {remaining}.", keep_state=True
            )
        except errors.FloodWaitError as exc:
            return LoginOutcome(
                False, "error", f"⏳ Telegram FloodWait: {int(exc.seconds)} soniya kuting.", keep_state=True
            )
        except ValueError:
            await self._drop_pending(str(row["login_id"]))
            return LoginOutcome(
                False, "expired", "Login sessiyasini ochib bo‘lmadi. Akkauntni qaytadan ulang.", keep_state=False
            )
        except errors.RPCError as exc:
            self.logger.warning("Password submit RPC error for owner id=%s: %s", owner_id, type(exc).__name__)
            return LoginOutcome(
                False, "error", f"Telegram xatosi ({type(exc).__name__}). Kerak bo‘lsa qayta urinib ko‘ring.",
                keep_state=True,
            )
        except Exception as exc:
            self.logger.error("Unexpected password submit error for owner id=%s: %s", owner_id, type(exc).__name__)
            return LoginOutcome(False, "error", "Parolni tekshirishda kutilmagan xatolik.", keep_state=True)

        return await self._finalize_login(owner_id, str(row["login_id"]), row, client)

    async def _finalize_login(
        self,
        owner_id: int,
        login_id: str,
        row: Any,
        client: Any,
    ) -> LoginOutcome:
        if not await self.db.user_has_active_permission(owner_id):
            await self._drop_pending(login_id)
            return LoginOutcome(False, "error", "Botdan foydalanish ruxsatingiz faol emas.", keep_state=False)
        try:
            me = await client.get_me()
        except errors.FloodWaitError as exc:
            return LoginOutcome(
                False, "error", f"⏳ Telegram FloodWait: {int(exc.seconds)} soniya kuting.",
                login_id=login_id, keep_state=True,
            )
        except errors.RPCError as exc:
            return LoginOutcome(
                False, "error", f"Telegram xatosi ({type(exc).__name__}).", login_id=login_id, keep_state=True
            )
        if not isinstance(me, types.User) or me.bot:
            await self._drop_pending(login_id)
            return LoginOutcome(
                False, "error", "Bu akkaunt bot hisoblanadi va userbot uchun ishlatilmaydi.", keep_state=False
            )

        session_string = StringSession.save(client.session)
        session_enc = self.cipher.encrypt(session_string)
        last4 = str(row["phone_last4"])
        existing = await self.db.get_account_by_tg_user(int(me.id))

        if existing is not None:
            existing_id = int(existing["id"])
            if int(existing["owner_id"]) != int(owner_id):
                await self._drop_pending(login_id)
                return LoginOutcome(
                    False,
                    "error",
                    "Bu Telegram akkaunt tizimda boshqa foydalanuvchi tomonidan allaqachon ulangan.",
                    keep_state=False,
                )
            try:
                await self.db.replace_account_session(
                    existing_id,
                    session_enc=session_enc,
                    phone_last4=last4,
                    username=me.username,
                    first_name=me.first_name,
                )
            except PermissionError:
                await self._drop_pending(login_id)
                return LoginOutcome(False, "error", "Botdan foydalanish ruxsatingiz faol emas.", keep_state=False)
            except sqlite3.IntegrityError:
                await self._drop_pending(login_id)
                return LoginOutcome(False, "error", "Akkaunt yozuvini yangilab bo‘lmadi.", keep_state=False)
            await self.db.delete_pending_login(login_id)
            await self.manager.pop_pending_client(login_id, disconnect=False)
            try:
                await self.manager.adopt_client(existing_id, client, me)
            except AccountUnavailableError:
                return LoginOutcome(
                    False,
                    "error",
                    "Botdan foydalanish ruxsatingiz bekor qilindi. Session ulanmagan.",
                    keep_state=False,
                )
            account = await self.db.get_account(existing_id)
            label = account_label(account) if account is not None else f"#{existing_id}"
            await self.db.add_log(
                "INFO", "accounts", f"Akkaunt qayta ulandi: {label}.", owner_id
            )
            return LoginOutcome(True, "success", f"✅ Akkaunt qayta ulandi: {label}", account_id=existing_id)

        owner_sessions = await self.db.list_accounts(owner_id=int(owner_id))
        if owner_sessions:
            await self._drop_pending(login_id)
            return LoginOutcome(
                False,
                "error",
                "Sizda shaxsiy akkaunt allaqachon ulangan. Boshqa akkaunt ulashdan oldin mavjud session’ni o‘chiring.",
                keep_state=False,
            )

        try:
            account_id = await self.db.create_account(
                owner_id=int(owner_id),
                tg_user_id=int(me.id),
                username=me.username,
                first_name=me.first_name,
                phone_last4=last4,
                session_enc=session_enc,
                status="connecting",
            )
        except sqlite3.IntegrityError:
            await self._drop_pending(login_id)
            return LoginOutcome(
                False, "error", "Bu Telegram akkaunt tizimga parallel ravishda qo‘shilgan.", keep_state=False
            )
        except PersonalSessionLimitError:
            await self._drop_pending(login_id)
            return LoginOutcome(
                False,
                "error",
                "Sizda shaxsiy akkaunt allaqachon ulangan. Boshqa akkaunt ulashdan oldin mavjud session’ni o‘chiring.",
                keep_state=False,
            )
        except PermissionError:
            await self._drop_pending(login_id)
            return LoginOutcome(False, "error", "Botdan foydalanish ruxsatingiz faol emas.", keep_state=False)
        await self.db.delete_pending_login(login_id)
        await self.manager.pop_pending_client(login_id, disconnect=False)
        try:
            await self.manager.adopt_client(account_id, client, me)
        except AccountUnavailableError:
            return LoginOutcome(
                False,
                "error",
                "Botdan foydalanish ruxsatingiz bekor qilindi. Session ulanmagan.",
                keep_state=False,
            )
        account = await self.db.get_account(account_id)
        label = account_label(account) if account is not None else f"#{account_id}"
        await self.db.add_log("INFO", "accounts", f"Yangi akkaunt ulandi: {label}.", owner_id)
        return LoginOutcome(True, "success", f"✅ Akkaunt ulandi: {label}", account_id=account_id)

    # -------------------------------------------------------------- lifecycle

    async def cancel_pending_for_user(self, owner_id: int, login_id: str | None = None) -> int:
        rows = await self.db.list_pending_logins_for_owner(int(owner_id))
        count = 0
        for row in rows:
            current_id = str(row["login_id"])
            if login_id is not None and current_id != login_id:
                continue
            await self._drop_pending(current_id)
            count += 1
        return count

    async def _drop_pending(self, login_id: str) -> None:
        await self.db.delete_pending_login(login_id)
        await self.manager.pop_pending_client(login_id, disconnect=True)

    async def _get_valid_pending(self, owner_id: int, login_id: str) -> Any:
        row = await self.db.get_pending_login(str(login_id))
        if row is None or int(row["owner_id"]) != int(owner_id):
            return None
        expires_at = from_iso(str(row["expires_at"]))
        if expires_at is None or expires_at <= utcnow():
            await self._drop_pending(str(row["login_id"]))
            return None
        return row

    async def _load_pending_client(self, row: Any) -> Any:
        login_id = str(row["login_id"])
        client = self.manager.get_pending_client(login_id)
        if client is not None and client.is_connected():
            return client
        if client is not None:
            await self.manager.pop_pending_client(login_id, disconnect=True)
        temp_session = self.cipher.decrypt(str(row["temp_session_enc"]))
        client = self.manager.make_client_from_session(temp_session)
        await client.connect()
        self.manager.put_pending_client(login_id, client)
        return client

    def _attempts_left(self, row: Any) -> int:
        attempts = int(row["attempts"])
        return max(0, self.settings.login_max_attempts - attempts)

    async def cleanup_expired(self) -> int:
        expired = await self.db.cleanup_expired_pending_logins(to_iso())
        for row in expired:
            await self.manager.pop_pending_client(str(row["login_id"]), disconnect=True)
        if expired:
            self.logger.info("Cleaned %s expired pending logins", len(expired))
        return len(expired)

    # --------------------------------------------------------------- account

    async def delete_account(self, actor: Access, account_id: int) -> tuple[bool, str]:
        row = await self.db.get_account(int(account_id))
        if row is None:
            return False, "Akkaunt topilmadi."
        if int(row["user_id"]) != int(actor.telegram_id):
            return False, "Faqat o‘zingizning shaxsiy akkauntingizni boshqarishingiz mumkin."
        await self.manager.delete_account(int(account_id))
        await self.db.add_log("WARNING", "accounts", f"Akkaunt o‘chirildi: #{account_id}.", actor.telegram_id)
        return True, f"🗑 Akkaunt #{account_id} o‘chirildi."

    async def check_account(self, actor: Access, account_id: int) -> Any:
        row = await self.db.get_account(int(account_id))
        if row is None or int(row["user_id"]) != int(actor.telegram_id):
            return None
        return await self.manager.check_account(int(account_id))

    async def reconnect_account(self, actor: Access, account_id: int) -> Any:
        row = await self.db.get_account(int(account_id))
        if row is None or int(row["user_id"]) != int(actor.telegram_id):
            return None
        result = await self.manager.reconnect_account(int(account_id))
        await self.db.add_log(
            "INFO", "accounts", f"Akkaunt qayta ulanishga urinish: #{account_id}.", actor.telegram_id
        )
        return result

    async def disconnect_account(self, actor: Access, account_id: int) -> Any:
        row = await self.db.get_account(int(account_id))
        if row is None or int(row["user_id"]) != int(actor.telegram_id):
            return None
        disconnected = await self.manager.disconnect_account(
            int(account_id),
            reason="Akkaunt egasi session’ni uzdi. Qayta ulanish mumkin.",
            manual=True,
        )
        if not disconnected:
            return None
        await self.db.add_log(
            "INFO", "accounts", f"Akkaunt session uzildi: #{account_id}.", actor.telegram_id
        )
        return await self.db.get_account(int(account_id))
