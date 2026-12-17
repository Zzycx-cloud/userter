"""Human-readable labels for roles, statuses and report error categories."""

from __future__ import annotations

ROLE_LABELS: dict[str, str] = {
    "super_admin": "Super Admin",
    "admin": "Admin",
    "user": "Foydalanuvchi",
}

ACCOUNT_STATUS_LABELS: dict[str, str] = {
    "connecting": "🔄 Ulanmoqda",
    "active": "✅ Faol",
    "disconnected": "⚪ Uzilgan",
    "flood_wait": "⏳ FloodWait",
    "restricted": "⛔ Cheklangan",
    "error": "⚠️ Xatolik",
}

ERROR_CODE_LABELS: dict[str, str] = {
    "duplicate": "Takrorlangan ma’lumot",
    "invalid": "Noto‘g‘ri format",
    "username_not_found": "Username mavjud emas / topilmadi",
    "id_not_found": "ID orqali aniqlanmadi",
    "not_user": "Foydalanuvchi emas (bot / kanal / o‘chirilgan)",
    "unavailable": "Akkauntlar mavjud emas",
    "cancelled": "Bekor qilindi",
    "request_error": "Telegram so‘rov xatosi",
}

ERROR_CODE_SHORT: dict[str, str] = {
    "duplicate": "TAKROR",
    "invalid": "NOTO‘G‘RI FORMAT",
    "username_not_found": "USERNAME YO‘Q",
    "id_not_found": "ID ANIQLANMADI",
    "not_user": "USER EMAS",
    "unavailable": "AKKAUNT YO‘Q",
    "cancelled": "BEKOR",
    "request_error": "XATO",
}


def account_status_label(status: str | None) -> str:
    if not status:
        return "❓ Noma’lum"
    return ACCOUNT_STATUS_LABELS.get(status, f"❓ {status}")


def role_label(role: str | None) -> str:
    if not role:
        return "—"
    return ROLE_LABELS.get(role, role)


def error_code_label(code: str | None) -> str:
    if not code:
        return "Boshqa xatolik"
    return ERROR_CODE_LABELS.get(code, code)
