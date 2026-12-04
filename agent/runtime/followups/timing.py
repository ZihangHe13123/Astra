"""Local calendar boundaries used by planning, delivery and the jobs page."""

from datetime import datetime, time, timedelta, tzinfo

from agent.runtime.jobs.calendar import local_timezone_name, zone

PLACES = {"personal": "个人对话", "weixin": "微信"}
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


def event_end(at: float, all_day: bool, tz: tzinfo) -> float:
    return day_bounds(at, tz)[1] if all_day else at


def before_event(plan_at: float, event_at: float, all_day: bool, tz: tzinfo) -> bool:
    if all_day:
        return plan_at < event_end(event_at, True, tz)
    return plan_at <= event_at - 600
