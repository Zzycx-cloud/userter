"""Input parsing and validation shared by bot handlers and services."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
INVITE_HASH_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
MAX_TELEGRAM_ID = 9_999_999_999_999
_IDENTIFIER_SPLIT_RE = re.compile(r"[\s,;]+")
_PHONE_CLEAN_RE = re.compile(r"[\s\-()]")
_PHONE_RE = re.compile(r"^\+\d{8,15}$")
_TELEGRAM_HOSTS = {"t.me", "telegram.me", "telegram.dog", "www.t.me"}


@dataclass(frozen=True, slots=True)
class PersonIdentifier:
    kind: str  # "telegram_id" or "username"
    value: int | str
    normalized: str  # "i:<id>" or "u:<lowercase username>"


@dataclass(frozen=True, slots=True)
class GroupReference:
    kind: str  # "id", "username" or "invite"
    value: int | str
    raw: str


def normalize_username(raw: str | None) -> str | None:
    if not raw:
        return None
    value = raw.strip()
    if value.startswith("@"):
        value = value[1:]
    if not USERNAME_RE.fullmatch(value):
        return None
    return value.lower()


def parse_person_identifier(raw: str | None) -> PersonIdentifier | None:
    """Parse a Telegram user ID or @username used in admin panel forms."""
    if not raw:
        return None
    value = raw.strip()
    if not value:
        return None
    if value.startswith("@"):
        username = normalize_username(value)
        if username is None:
            return None
        return PersonIdentifier("username", username, f"u:{username}")
    if value.isdigit():
        numeric = int(value)
        if 1 <= numeric <= MAX_TELEGRAM_ID:
            return PersonIdentifier("telegram_id", numeric, f"i:{numeric}")
        return None
    username = normalize_username(value)
    if username is None:
        return None
    return PersonIdentifier("username", username, f"u:{username}")


def parse_lookup_token(raw: str) -> tuple[str, int | str | None, str | None, str | None]:
    """Return (kind, value, normalized_key, error_code) for one lookup token."""
    token = raw.strip()
    if not token:
        return "invalid", None, None, "invalid"
    if token.startswith("@"):
        username = normalize_username(token)
        if username is None:
            return "invalid", None, None, "invalid"
        return "username", username, f"u:{username}", None
    if token.isdigit():
        numeric = int(token)
        if 1 <= numeric <= MAX_TELEGRAM_ID:
            return "id", numeric, f"i:{numeric}", None
        return "invalid", None, None, "invalid"
    username = normalize_username(token)
    if username is not None:
        return "username", username, f"u:{username}", None
    return "invalid", None, None, "invalid"


def split_lookup_text(text: str) -> list[str]:
    if not text or not text.strip():
        return []
    return [part for part in _IDENTIFIER_SPLIT_RE.split(text.strip()) if part]


def parse_group_reference(raw: str | None) -> GroupReference | None:
    """Parse a numeric group ID, public link/@username or private invite link.

    This function only parses; it never joins a group.
    """
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None

    if re.fullmatch(r"-?\d+", text):
        try:
            numeric = int(text)
        except ValueError:
            return None
        if numeric < 0:
            return GroupReference("id", numeric, text)
        return None

    lowered = text.lower()
    if lowered.startswith("tg://"):
        parsed = urlparse(text)
        query = parse_qs(parsed.query)
        if parsed.netloc.lower() == "resolve":
            domain = (query.get("domain") or [""])[0]
            username = normalize_username(domain)
            if username:
                return GroupReference("username", username, text)
        if parsed.netloc.lower() == "join":
            invite = (query.get("invite") or [""])[0]
            if INVITE_HASH_RE.fullmatch(invite):
                return GroupReference("invite", invite, text)
        return None

    if lowered.startswith("@"):
        username = normalize_username(text)
        return GroupReference("username", username, text) if username else None

    if lowered.startswith("+"):
        invite = text[1:]
        if INVITE_HASH_RE.fullmatch(invite):
            return GroupReference("invite", invite, text)
        return None

    if lowered.startswith("joinchat/"):
        invite = text[len("joinchat/") :]
        if INVITE_HASH_RE.fullmatch(invite):
            return GroupReference("invite", invite, text)
        return None

    if lowered.startswith(("http://", "https://", "t.me/", "telegram.me/", "telegram.dog/")):
        candidate = text if "://" in text else f"https://{text}"
        parsed = urlparse(candidate)
        if parsed.netloc.lower() not in _TELEGRAM_HOSTS:
            return None
        path = parsed.path.strip("/")
        if not path:
            return None
        if path.startswith("+"):
            invite = path[1:].split("/")[0]
            if INVITE_HASH_RE.fullmatch(invite):
                return GroupReference("invite", invite, text)
            return None
        segments = [segment for segment in path.split("/") if segment]
        if not segments:
            return None
        if segments[0].lower() == "joinchat" and len(segments) >= 2:
            invite = segments[1]
            if INVITE_HASH_RE.fullmatch(invite):
                return GroupReference("invite", invite, text)
            return None
        if segments[0].lower() in {"s", "c", "addstickers", "proxy", "socks"}:
            return None
        username = normalize_username(segments[0])
        return GroupReference("username", username, text) if username else None

    username = normalize_username(text)
    return GroupReference("username", username, text) if username else None


def normalize_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = _PHONE_CLEAN_RE.sub("", raw.strip())
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    elif not cleaned.startswith("+"):
        cleaned = "+" + cleaned
    if not _PHONE_RE.fullmatch(cleaned):
        return None
    return cleaned


def phone_last4(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    return digits[-4:] if len(digits) >= 4 else digits


def mask_phone(phone: str) -> str:
    last4 = phone_last4(phone)
    return f"+***{last4}" if last4 else "+***"


def truncate(value: str, limit: int = 120) -> str:
    clean = " ".join(value.split())
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)] + "…"


def escape(value: object) -> str:
    return html.escape(str(value), quote=False)
