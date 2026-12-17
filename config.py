"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet
from dotenv import load_dotenv

# The super admin is fixed by the system specification.
SUPER_ADMIN_ID = 7203210832

DEFAULT_ADMIN_IDS: tuple[int, ...] = (123456789, 1234689, 246789)
DEFAULT_USERS: tuple[tuple[str, str], ...] = (
    ("username", "qwertuio"),
    ("telegram_id", "1234678"),
    ("username", "qewrtyui"),
)

_BOT_TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{20,}$")
_API_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")


class ConfigError(ValueError):
    """Raised when required environment variables are missing or invalid."""


@dataclass(frozen=True, slots=True)
class Settings:
    bot_token: str
    api_id: int
    api_hash: str
    session_encryption_key: str
    database_path: Path
    backup_dir: Path
    port: int = 10000
    host: str = "0.0.0.0"
    log_level: str = "INFO"
    max_lookup_items: int = 500
    request_delay: float = 0.5
    reconnect_interval: int = 60
    duplicate_window: int = 600
    login_code_ttl: int = 600
    login_password_ttl: int = 300
    login_max_attempts: int = 3
    maintenance_interval: int = 60
    backup_interval: int = 21600
    log_retention_days: int = 90
    operation_retention_days: int = 365


def _read_int(name: str, default: int, minimum: int, maximum: int, errors: list[str]) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        errors.append(f"{name} butun son bo‘lishi kerak.")
        return default
    if value < minimum or value > maximum:
        errors.append(f"{name} {minimum}..{maximum} oralig‘ida bo‘lishi kerak.")
        return default
    return value


def _read_float(name: str, default: float, minimum: float, maximum: float, errors: list[str]) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        errors.append(f"{name} son bo‘lishi kerak.")
        return default
    if value < minimum or value > maximum:
        errors.append(f"{name} {minimum}..{maximum} oralig‘ida bo‘lishi kerak.")
        return default
    return value


def load_settings(env_file: str | os.PathLike[str] = ".env") -> Settings:
    """Load and validate settings. Raises ConfigError with an actionable message."""
    env_path = Path(env_file)
    if env_path.exists():
        load_dotenv(env_path, override=False)

    errors: list[str] = []

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not _BOT_TOKEN_RE.match(bot_token) or "REPLACE" in bot_token.upper():
        errors.append("BOT_TOKEN @BotFather orqali olingan haqiqiy token bilan to‘ldirilmagan.")

    api_id_raw = os.getenv("API_ID", "").strip()
    api_id = 0
    try:
        api_id = int(api_id_raw)
        if api_id <= 0:
            raise ValueError
    except ValueError:
        errors.append("API_ID musbat butun son bo‘lishi kerak (my.telegram.org).")

    api_hash = os.getenv("API_HASH", "").strip()
    if not _API_HASH_RE.match(api_hash):
        errors.append("API_HASH 32 belgili hex qiymat bo‘lishi kerak (my.telegram.org).")

    encryption_key = os.getenv("SESSION_ENCRYPTION_KEY", "").strip()
    if not encryption_key:
        errors.append(
            "SESSION_ENCRYPTION_KEY yo‘q. Yaratish: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
    else:
        try:
            Fernet(encryption_key.encode("ascii"))
        except Exception:
            errors.append("SESSION_ENCRYPTION_KEY noto‘g‘ri Fernet kaliti.")

    database_raw = os.getenv("DATABASE_PATH", "data/userbot.db").strip() or "data/userbot.db"
    database_path = Path(database_raw).expanduser()
    backup_raw = os.getenv("BACKUP_DIR", "").strip()
    backup_dir = Path(backup_raw).expanduser() if backup_raw else database_path.parent / "backups"

    port = _read_int("PORT", 10000, 1, 65535, errors)
    host = os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0"
    log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        errors.append("LOG_LEVEL: DEBUG, INFO, WARNING, ERROR yoki CRITICAL bo‘lishi kerak.")

    max_lookup_items = _read_int("MAX_LOOKUP_ITEMS", 500, 1, 2000, errors)
    request_delay = _read_float("REQUEST_DELAY_SECONDS", 0.5, 0.0, 10.0, errors)
    reconnect_interval = _read_int("RECONNECT_INTERVAL_SECONDS", 60, 15, 3600, errors)
    duplicate_window = _read_int("DUPLICATE_WINDOW_SECONDS", 600, 0, 86400, errors)
    login_code_ttl = _read_int("LOGIN_CODE_TTL_SECONDS", 600, 60, 3600, errors)
    login_password_ttl = _read_int("LOGIN_PASSWORD_TTL_SECONDS", 300, 60, 3600, errors)
    login_max_attempts = _read_int("LOGIN_MAX_ATTEMPTS", 3, 1, 10, errors)
    maintenance_interval = _read_int("MAINTENANCE_INTERVAL_SECONDS", 60, 15, 3600, errors)
    backup_interval = _read_int("BACKUP_INTERVAL_SECONDS", 21600, 300, 604800, errors)
    log_retention_days = _read_int("LOG_RETENTION_DAYS", 90, 1, 3650, errors)
    operation_retention_days = _read_int("OPERATION_RETENTION_DAYS", 365, 7, 3650, errors)
    if errors:
        raise ConfigError("\n".join(f"• {item}" for item in errors))

    return Settings(
        bot_token=bot_token,
        api_id=api_id,
        api_hash=api_hash,
        session_encryption_key=encryption_key,
        database_path=database_path,
        backup_dir=backup_dir,
        port=port,
        host=host,
        log_level=log_level,
        max_lookup_items=max_lookup_items,
        request_delay=request_delay,
        reconnect_interval=reconnect_interval,
        duplicate_window=duplicate_window,
        login_code_ttl=login_code_ttl,
        login_password_ttl=login_password_ttl,
        login_max_attempts=login_max_attempts,
        maintenance_interval=maintenance_interval,
        backup_interval=backup_interval,
        log_retention_days=log_retention_days,
        operation_retention_days=operation_retention_days,
    )
