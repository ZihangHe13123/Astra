"""Runtime clock and compact relative-date helpers."""

import os
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def current_datetime(timezone_name: str | None = None):
    tz_name = (timezone_name or os.getenv("AGENT_TIMEZONE", "")).strip()
    try:
        return datetime.now(ZoneInfo(tz_name)) if tz_name else datetime.now().astimezone()
    except ZoneInfoNotFoundError:
        return datetime.now().astimezone()


def user_zone() -> ZoneInfo | None:
    """The configured ``AGENT_TIMEZONE``, or ``None`` for the system's local time."""
    name = os.getenv("AGENT_TIMEZONE", "").strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def weekday_label(value: date) -> str:
    """Locale-independent weekday for an already resolved local date."""
    return "周" + "一二三四五六日"[value.weekday()]


def message_times_need_date_anchor() -> bool:
    """Whether the user's configured day differs in zone from the local time each message already carries."""
    return user_zone() is not None and current_datetime().strftime("%z") != datetime.now().astimezone().strftime("%z")


def relative_date_metadata() -> dict[str, str]:
    now = current_datetime()
    raw_offset = now.strftime("%z")
    offset = (
        f"{raw_offset[:3]}:{raw_offset[3:]}"
        if len(raw_offset) == 5
        else (raw_offset or "local")
    )
    return {"date": now.strftime("%Y-%m-%d"), "utc_offset": offset}


def relative_date_anchor(metadata: object = None) -> str:
    fields = relative_date_metadata() if metadata is None else metadata
    if not isinstance(fields, dict):
        return ""
    date_value, offset = fields.get("date"), fields.get("utc_offset")
    if not isinstance(date_value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_value):
        return ""
    if not isinstance(offset, str) or not re.fullmatch(r"[+-]\d{2}:\d{2}|local", offset):
        return ""
    try:
        weekday = weekday_label(date.fromisoformat(date_value))
    except ValueError:
        return ""
    return (
        "[SYSTEM-SUPPLIED DATE ANCHOR]\n"
        f"Local date: {date_value}; UTC offset: {offset}. Weekday: {weekday}.\n"
        "Resolve relative dates silently. Call current_time for exact clock time "
        "or another timezone.\n"
        "[END DATE ANCHOR]"
    )
