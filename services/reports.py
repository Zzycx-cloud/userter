"""Report rendering for collector operations (chat summary and full text file)."""

from __future__ import annotations

from typing import Any

from utils.labels import ERROR_CODE_SHORT, error_code_label
from utils.time_utils import display_short, display_dt

STATUS_LABELS = {
    "running": "⏳ Davom etmoqda",
    "completed": "✅ Yakunlandi",
    "cancelled": "⏹ Bekor qilindi",
    "failed": "⚠️ Xatolik bilan tugadi",
}


def _line(label: str, value: Any) -> str:
    return f"• {label}: {value}"


def membership_counts(items: list[dict[str, Any]]) -> tuple[int, int, int]:
    """Return (in_group, not_in_group, unknown) among resolved items."""
    inside = sum(1 for item in items if item.get("status") == "resolved" and item.get("in_group") == 1)
    outside = sum(1 for item in items if item.get("status") == "resolved" and item.get("in_group") == 0)
    unknown = sum(1 for item in items if item.get("status") == "resolved" and item.get("in_group") is None)
    return inside, outside, unknown


def build_summary_report(
    *,
    group_title: str,
    group_id: int | None,
    total: int,
    resolved: int,
    username_count: int,
    id_count: int,
    error_count: int,
    errors_breakdown: dict[str, int],
    accounts_used: list[str],
    started_at: str | None,
    finished_at: str | None,
    status: str,
    items: list[dict[str, Any]] | None = None,
    note: str | None = None,
) -> str:
    inside, outside, unknown = membership_counts(items or [])
    accounts_text = ", ".join(accounts_used) if accounts_used else "—"

    lines: list[str] = [
        f"GURUH: {group_title}",
        f"JAMI: {total} ANIQLANGAN: {resolved} USERNAME: {username_count} ID: {id_count} XATOLIK: {error_count}",
        "",
        "📌 BATAfsil:",
        _line("Guruh ID", group_id if group_id is not None else "—"),
        _line("Jami yuborilgan ma’lumotlar", total),
        _line("Muvaffaqiyatli aniqlanganlar", resolved),
        _line("Username orqali aniqlanganlar", username_count),
        _line("ID orqali aniqlanganlar", id_count),
        _line("Xatoliklar", error_count),
    ]
    if items is not None:
        lines.append(_line("Guruh a’zosi sifatida topilganlar", inside))
        lines.append(_line("Guruh a’zosi bo‘lmaganlar", outside))
        if unknown:
            lines.append(_line("A’zoligi tekshirilmaganlar", unknown))

    ordered_codes = [
        "username_not_found",
        "id_not_found",
        "invalid",
        "duplicate",
        "not_user",
        "unavailable",
        "request_error",
        "cancelled",
    ]
    for code in ordered_codes:
        count = int(errors_breakdown.get(code, 0))
        if count:
            lines.append(_line(error_code_label(code), count))
    for code, count in errors_breakdown.items():
        if code not in ordered_codes and int(count):
            lines.append(_line(error_code_label(code), int(count)))

    lines.extend(
        [
            _line("Ishlatilgan akkauntlar", accounts_text),
            _line("Operatsiya boshlandi", display_dt(started_at)),
            _line("Operatsiya tugadi", display_dt(finished_at) if finished_at else "—"),
            _line("Holat", STATUS_LABELS.get(status, status)),
        ]
    )
    if note:
        lines.append(f"ℹ️ {note}")
    return "\n".join(lines)


def build_full_report(
    operation: dict[str, Any],
    items: list[dict[str, Any]],
    accounts_used: list[str],
) -> str:
    """Detailed text report for sending as a .txt document."""
    errors_breakdown: dict[str, int] = {}
    try:
        import json

        errors_breakdown = json.loads(operation.get("errors_json") or "{}")
    except (TypeError, ValueError):
        errors_breakdown = {}

    summary = build_summary_report(
        group_title=str(operation.get("group_title") or "—"),
        group_id=operation.get("group_id"),
        total=int(operation.get("total") or 0),
        resolved=int(operation.get("resolved") or 0),
        username_count=int(operation.get("username_count") or 0),
        id_count=int(operation.get("id_count") or 0),
        error_count=int(operation.get("error_count") or 0),
        errors_breakdown=errors_breakdown,
        accounts_used=accounts_used,
        started_at=operation.get("started_at"),
        finished_at=operation.get("finished_at"),
        status=str(operation.get("status") or ""),
        items=items,
    )

    sections: list[str] = [summary, "", "=" * 60, "NATIJALAR", "=" * 60]

    resolved_items = [item for item in items if item.get("status") == "resolved"]
    if resolved_items:
        for index, item in enumerate(resolved_items, start=1):
            membership = {1: "guruhda ✅", 0: "guruhda emas ❌", None: "a’zolik noma’lum"}.get(
                item.get("in_group"), "a’zolik noma’lum"
            )
            name = item.get("display_name") or "—"
            username = f"@{item['username']}" if item.get("username") else "username yo‘q"
            sections.append(
                f"{index}. {name} | {username} | ID: {item.get('telegram_id')} | "
                f"{membership} | manba: {ERROR_CODE_SHORT.get(str(item.get('error_code') or ''), item.get('error_code') or '—')} "
                f"| akkaunt: #{item.get('account_id')}"
            )
            if item.get("membership_note"):
                sections.append(f"   izoh: {item['membership_note']}")
    else:
        sections.append("Aniqlangan foydalanuvchilar yo‘q.")

    error_items = [item for item in items if item.get("status") != "resolved"]
    sections.extend(["", "=" * 60, "XATOLIKLAR", "=" * 60])
    if error_items:
        for index, item in enumerate(error_items, start=1):
            sections.append(
                f"{index}. {item.get('raw')} | {error_code_label(item.get('error_code'))} | "
                f"{item.get('error') or '—'}"
            )
    else:
        sections.append("Xatoliklar yo‘q.")

    return "\n".join(sections)
