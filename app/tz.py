"""Timezone helpers standardized on America/Sao_Paulo (BRT)."""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

APP_TIMEZONE_NAME = "America/Sao_Paulo"


def _load_app_tz() -> tzinfo:
    try:
        return ZoneInfo(APP_TIMEZONE_NAME)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        # Safe fixed-offset fallback (Brazil has not observed DST since 2019).
        return timezone(timedelta(hours=-3), name=APP_TIMEZONE_NAME)


APP_TZ: tzinfo = _load_app_tz()


def now_brt() -> datetime:
    """Return current timezone-aware datetime in America/Sao_Paulo."""
    return datetime.now(APP_TZ)


def to_brt(dt: datetime) -> datetime:
    """Convert an aware (or naive UTC) datetime to America/Sao_Paulo."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=APP_TZ)
    return dt.astimezone(APP_TZ)


def today_brt() -> date:
    """Return today's local date in America/Sao_Paulo."""
    return now_brt().date()


def current_month_brt() -> str:
    """Return current month string (YYYY-MM) in America/Sao_Paulo."""
    today = today_brt()
    return f"{today.year:04d}-{today.month:02d}"


def month_bounds(ym: str) -> tuple[str, str]:
    """Return inclusive ISO date bounds (YYYY-MM-01, YYYY-MM-DD) for a month."""
    year = int(ym[:4])
    month = int(ym[5:7])
    _, last_day = calendar.monthrange(year, month)
    return (f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}")
