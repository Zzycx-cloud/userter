"""UTC storage helpers and display formatting for Uzbekistan time."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

UTC = timezone.utc
DISPLAY_TZ = timezone(timedelta(hours=5), name="UTC+5")


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_iso(value: datetime | None = None) -> str:
    current = value or utcnow()
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return current.astimezone(UTC).isoformat(timespec="seconds")


def from_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def iso_after(seconds: float) -> str:
    return to_iso(utcnow() + timedelta(seconds=seconds))


def iso_before(seconds: float) -> str:
    return to_iso(utcnow() - timedelta(seconds=seconds))


def display_dt(value: str | datetime | None, fallback: str = "—") -> str:
    if value is None:
        return fallback
    if isinstance(value, str):
        parsed = from_iso(value)
        if parsed is None:
            return fallback
    else:
        parsed = value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(DISPLAY_TZ).strftime("%d.%m.%Y %H:%M:%S") + " (UTC+5)"


def display_short(value: str | datetime | None, fallback: str = "—") -> str:
    if value is None:
        return fallback
    if isinstance(value, str):
        parsed = from_iso(value)
        if parsed is None:
            return fallback
    else:
        parsed = value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(DISPLAY_TZ).strftime("%d.%m.%Y %H:%M")
