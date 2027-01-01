"""Shared credit card billing cycle date resolution.

Handles Open Finance quirks where institutions omit `balanceCloseDate` or keep
`balanceDueDate` frozen on the last paid bill until the next statement closes.
"""

from __future__ import annotations

import calendar
import sqlite3
from collections.abc import Mapping
from datetime import date
from typing import Any

from app.tz import today_brt


def _parse_iso_date(raw: Any) -> date | None:
    if not raw:
        return None
    text = str(raw).strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _parse_day(raw: Any) -> int | None:
    if raw is None:
        return None
    try:
        day = int(raw)
    except (TypeError, ValueError):
        return None
    return day if 1 <= day <= 31 else None


def _clamp_day_date(year: int, month: int, day: int) -> date:
    """Return a valid date clamping day to the month's last day (e.g. 31 -> 28/29 in Feb)."""
    _, last_day = calendar.monthrange(year, month)
    return date(year, month, min(day, last_day))


def _advance_month(year: int, month: int) -> tuple[int, int]:
    if month == 12:
        return year + 1, 1
    return year, month + 1


def _next_occurrence(day: int, ref: date) -> date:
    """Return the next date >= ref occurring on `day` (with short-month clamping)."""
    candidate = _clamp_day_date(ref.year, ref.month, day)
    if candidate >= ref:
        return candidate
    ny, nm = _advance_month(ref.year, ref.month)
    return _clamp_day_date(ny, nm, day)


def _project_past_date(raw_d: date, ref: date) -> date:
    """Advance a stale date month by month preserving its day until >= ref."""
    year, month = raw_d.year, raw_d.month
    target_day = raw_d.day
    while True:
        candidate = _clamp_day_date(year, month, target_day)
        if candidate >= ref:
            return candidate
        year, month = _advance_month(year, month)


def resolve_card_cycle(
    account: Mapping[str, Any] | sqlite3.Row,
    today: date | None = None,
) -> dict[str, Any]:
    """Compute effective closing/due dates and provenance metadata for a credit card."""
    ref = today or today_brt()
    balance = float(account["balance"] or 0.0)
    custom_close_day = _parse_day(
        account["custom_close_day"] if "custom_close_day" in account.keys() else None
    )
    custom_due_day = _parse_day(
        account["custom_due_day"] if "custom_due_day" in account.keys() else None
    )
    raw_close_d = _parse_iso_date(account["balance_close_date"])
    raw_due_d = _parse_iso_date(account["balance_due_date"])

    # Due date resolution
    if custom_due_day is not None:
        effective_due: date | None = _next_occurrence(custom_due_day, ref)
        due_src = "manual"
        due_estimated = False
    elif raw_due_d is not None:
        if raw_due_d < ref and balance > 0:
            effective_due = _project_past_date(raw_due_d, ref)
            due_src = "projected"
            due_estimated = True
        else:
            effective_due = raw_due_d
            due_src = "open_finance"
            due_estimated = False
    else:
        effective_due = None
        due_src = "open_finance"
        due_estimated = False

    # Close date resolution
    if custom_close_day is not None:
        effective_close: date | None = _next_occurrence(custom_close_day, ref)
        close_src = "manual"
    elif raw_close_d is not None:
        if raw_close_d < ref and balance > 0:
            effective_close = _project_past_date(raw_close_d, ref)
            close_src = "projected"
        else:
            effective_close = raw_close_d
            close_src = "open_finance"
    else:
        effective_close = None
        close_src = "open_finance"

    if custom_close_day is not None or custom_due_day is not None:
        dates_source = "manual"
    elif due_src == "projected" or close_src == "projected":
        dates_source = "projected"
    else:
        dates_source = "open_finance"

    return {
        "effective_close_date": effective_close.isoformat() if effective_close else None,
        "effective_due_date": effective_due.isoformat() if effective_due else None,
        "custom_close_day": custom_close_day,
        "custom_due_day": custom_due_day,
        "raw_close_date": raw_close_d.isoformat() if raw_close_d else None,
        "raw_due_date": raw_due_d.isoformat() if raw_due_d else None,
        "dates_source": dates_source,
        "due_date_estimated": due_estimated,
    }
