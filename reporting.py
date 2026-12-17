"""Formatting helpers for reports shown in Telegram messages."""

from __future__ import annotations

from utils.validators import escape

MAX_CAPTION = 3800


def report_as_pre(report: str) -> str:
    """Escape a plain-text report and wrap it in a monospace block."""
    text = report.strip()
    if len(text) > MAX_CAPTION:
        text = text[: MAX_CAPTION - 20].rstrip() + "\n… (to‘liq matn faylda)"
    return f"<pre>{escape(text)}</pre>"


def report_as_file_caption(report: str) -> str:
    """Short caption for a report sent as a text document."""
    lines = report.strip().splitlines()
    head = "\n".join(lines[:6])
    if len(head) > 900:
        head = head[:900].rstrip() + "…"
    return f"<pre>{escape(head)}</pre>\n📎 To‘liq hisobot faylda."
