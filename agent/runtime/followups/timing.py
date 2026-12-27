"""Local calendar boundaries used by planning, delivery and the jobs page."""

from datetime import date, datetime, time, timedelta, tzinfo

from agent.runtime.jobs.calendar import DEFAULT_QUIET_HOURS, local_timezone_name, quiet_until, zone
from agent.runtime.peer_link import PERSONAL_NAME

PLACES = {"personal": f"和 {PERSONAL_NAME} 的对话", "weixin": "微信"}
_WEEKDAYS = "一二三四五六日"


def local_zone() -> tzinfo:
    return zone(local_timezone_name())


def stamp(at: float, tz: tzinfo, *, date_only: bool = False) -> str:
    local = datetime.fromtimestamp(at, tz)
    return f"{local.strftime('%Y-%m-%d' if date_only else '%Y-%m-%d %H:%M')} 周{_WEEKDAYS[local.weekday()]}"


def day_bounds(at: float, tz: tzinfo) -> tuple[float, float]:
    day = datetime.fromtimestamp(at, tz).date()
    return (datetime.combine(day, time.min, tz).timestamp(),
            datetime.combine(day + timedelta(days=1), time.min, tz).timestamp())


def check_slot(day: date, quiet: dict | None, tz: tzinfo) -> float:
    end = time.fromisoformat((quiet or DEFAULT_QUIET_HOURS)["end"])
    minutes = (end.hour * 60 + end.minute - 30) % (24 * 60)
    return datetime.combine(day, time(minutes // 60, minutes % 60), tz).timestamp()


def first_check(window_from: float, quiet: dict | None, tz: tzinfo) -> float:
    end = quiet_until(quiet, window_from, str(tz))
    return max(window_from, end - 1800) if end is not None else window_from


def next_check(first: float, done: int, urgent: bool, window_to: float, quiet: dict | None, tz: tzinfo,
               *, anchor_done: int = 0) -> float | None:
    if not 1 <= done <= 3:
        return None
    since_anchor = done - anchor_done
    if since_anchor == 0:
        return first if first <= window_to else None
    delay = (1, 3, 7)[since_anchor - 1] * (0.5 if urgent else 1)
    target = first + delay * 86400
    day = datetime.fromtimestamp(target, tz).date()
    slot = check_slot(day, quiet, tz)
    if slot < target:
        slot = check_slot(day + timedelta(days=1), quiet, tz)
    return slot if slot <= window_to else None


def event_end(at: float, all_day: bool, tz: tzinfo) -> float:
    return day_bounds(at, tz)[1] if all_day else at


def before_event(plan_at: float, event_at: float, all_day: bool, tz: tzinfo) -> bool:
    if all_day:
        return plan_at < event_end(event_at, True, tz)
    return plan_at <= event_at - 600
