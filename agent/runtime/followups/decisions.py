"""Validate a model's decisions individually, against the submitted messages and the live items."""

import json
import re
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, tzinfo

from agent.runtime.jobs.calendar import quiet_until
from agent.runtime.jobs.store import JobConnection

from .store import DAY, FollowupStore
from .timing import before_event, day_bounds, event_end, first_check


class Rejected(ValueError):
    """A public reason code, without model or message text."""


def _instant(value: object, tz: tzinfo, *, plan: bool = False) -> tuple[float, bool]:
    code = "bad_plan" if plan else "bad_time"
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}( \d{2}:\d{2})?", value):
        raise Rejected(code)
    if plan and len(value) == 10:
        raise Rejected(code)
    try:
        return datetime.fromisoformat(value).replace(tzinfo=tz).timestamp(), len(value) == 10
    except (ValueError, OverflowError, OSError):
        raise Rejected(code) from None


def _text(value: object) -> str:
    if not isinstance(value, str) or any(unicodedata.category(c) == "Cc" for c in value):
        raise Rejected("bad_text")
    what = " ".join(value.split())
    if not 1 <= len(what) <= 80:
        raise Rejected("bad_text")
    return what


def _event(value: object, now: float, tz: tzinfo) -> tuple[float, bool]:
    at, all_day = _instant(value, tz)
    if at < day_bounds(now, tz)[0] or (not all_day and at <= now):
        raise Rejected("past_event")
    if at > (datetime.fromtimestamp(now, tz) + timedelta(days=366)).timestamp():
        raise Rejected("too_far")
    return at, all_day


def _plan(value: dict, now: float, at: float, all_day: bool, tz: tzinfo, quiet: dict | None) -> tuple[dict, list[str]]:
    if not isinstance(value, dict) or value.get("how") not in ("push", "attach"):
        raise Rejected("bad_plan")
    plan_at, _ = _instant(value.get("at"), tz, plan=True)
    return _checked_plan(plan_at, value["how"], now, at, all_day, tz, quiet)


def _checked_plan(plan_at: float, how: str, now: float, at: float, all_day: bool,
                  tz: tzinfo, quiet: dict | None) -> tuple[dict, list[str]]:
    if not before_event(plan_at, at, all_day, tz):
        raise Rejected("bad_plan")

    earliest = now + 60
    adjustments = []
    if plan_at < earliest and event_end(at, all_day, tz) > now:
        adjustments.append("late_plan")
        plan_at = now + 120
        if not before_event(plan_at, at, all_day, tz):
            return {"plan_how": "attach", "plan_at": now}, adjustments
    # Unadjusted plans keep the existing strict lower bound.
    if plan_at <= earliest:
        raise Rejected("bad_plan")

    plan = {"plan_how": how, "plan_at": plan_at}
    end = quiet_until(quiet, plan_at) if how == "push" else None
    if end is not None:
        if before_event(end, at, all_day, tz):
            plan["plan_at"] = end
            adjustments.append("quiet_shift")
        else:
            plan["plan_how"] = "attach"
            adjustments.append("quiet_to_attach")
    return plan, adjustments


def _research_fields(op: dict, now: float, tz: tzinfo, quiet: dict | None, *, adding: bool) -> tuple[dict, list[str]]:
    fields: dict = {}
    adjustments = []
    for key, minimum, maximum in (("question", 1, 200), ("known", 0, 300)):
        if adding or key in op:
            value = op.get(key, "")
            if (not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum
                    or any(unicodedata.category(c) == "Cc" for c in value)):
                raise Rejected("bad_text")
            fields[key] = value.strip()
    for key in ("waiting", "urgent"):
        if adding or key in op:
            value = op.get(key, False)
            if not isinstance(value, bool):
                raise Rejected("bad_flag")
            fields[key] = value
    if adding or "window" in op:
        window = op.get("window")
        if not isinstance(window, dict):
            raise Rejected("bad_time")
        start, _ = _instant(window.get("from"), tz)
        end, day_only = _instant(window.get("to"), tz)
        if day_only:
            end = day_bounds(end, tz)[1] - 1
        if end <= now:
            raise Rejected("past_event")
        if start >= end:
            raise Rejected("bad_window")
        if start > now + 60 * DAY:
            raise Rejected("too_far")
        if start < now + 60:
            start = now + 120
            if start >= end:
                raise Rejected("late_window", "past_event")
            adjustments.append("late_window")
        if end > start + 14 * DAY:
            end = start + 14 * DAY
            adjustments.append("window_clamped")
        fields.update(window_from=start, window_to=end, event_at=end, all_day=False,
                      plan_how="check", plan_at=first_check(start, quiet, tz))
    return fields, adjustments


def _evidence(op: dict, rows: dict[int, dict], new_ids: set[int]) -> list[dict]:
    ids = op.get("evidence")
    if not isinstance(ids, list) or any(type(i) is not int or i not in rows for i in ids):
        raise Rejected("bad_evidence")
    if not new_ids.intersection(ids):
        raise Rejected("no_new_evidence")
    return [{"message_id": i, "at": rows[i]["at"], "place": rows[i]["place"], "text": rows[i]["text"][:300]}
            for i in dict.fromkeys(ids)]


def _change(op: dict, item: dict, evidence: list[dict], now: float, tz: tzinfo, quiet: dict | None) -> tuple[dict, list[str]]:
    if item["state"] == "firing":
        raise Rejected("busy")
    values: dict[str, object] = {"what": _text(op.get("what", item["what"]))}
    if item["kind"] == "followup":
        fields, adjustments = _research_fields(op, now, tz, quiet, adding=False)
        if "window_from" in fields:
            fields["anchor_done"] = item["checks_done"]
        return {**values, **fields, "evidence": evidence}, adjustments
    at, all_day = (_event(op["event_at"], now, tz) if "event_at" in op
                   else (item["event_at"], bool(item["all_day"])))
    changed = (at, all_day) != (item["event_at"], bool(item["all_day"]))
    if changed:
        values.update(event_at=at, all_day=all_day)
    if "plan" not in op:
        if not changed:
            return values, []
        if all_day or item["all_day"]:
            # Midnight denotes a date, not an appointment. Preserve the local
            # reminder time when the date moves across a clock change.
            days = datetime.fromtimestamp(at, tz).date() - datetime.fromtimestamp(item["event_at"], tz).date()
            shifted = (datetime.fromtimestamp(item["plan_at"], tz) + days).timestamp()
        else:
            shifted = at - (item["event_at"] - item["plan_at"])
        plan, adjustments = _checked_plan(shifted, item["plan_how"], now, at, all_day, tz, quiet)
    else:
        proposed = op["plan"]
        if not changed:
            if not isinstance(proposed, dict):
                raise Rejected("bad_plan")
            plan_at, _ = _instant(proposed.get("at"), tz, plan=True)
            # A repeated past plan must not be moved forward by the late-plan adjustment.
            if plan_at // 60 == item["plan_at"] // 60 and proposed.get("how") == item["plan_how"]:
                return values, []
        plan, adjustments = _plan(proposed, now, at, all_day, tz, quiet)
    return {**values, **plan, "evidence": evidence,
            "state": "open", "mentioned_at": None, "mentioned_place": "", "job_id": ""}, adjustments


def apply_decisions(store: FollowupStore, db: JobConnection, reply: dict, *, rows: dict[int, dict],
                    new_ids: set[int], presented: set[str], now: float, tz: tzinfo, quiet: dict | None) -> dict:
    counts = {"added": 0, "updated": 0, "closed": 0}
    rejected: Counter[str] = Counter()
    live = {r["id"]: dict(r) for r in db.execute("SELECT * FROM followups WHERE state!='closed'")}
    for action in ("add", "update", "close"):
        for op in reply.get(action, []):
            try:
                evidence = _evidence(op if isinstance(op, dict) else {}, rows, new_ids)
                adjustments = []
                if action == "add":
                    if op.get("kind") not in ("event", "commitment", "followup"):
                        raise Rejected("bad_kind")
                    what = _text(op.get("what"))
                    if op["kind"] == "followup":
                        values, adjustments = _research_fields(op, now, tz, quiet, adding=True)
                    else:
                        at, all_day = _event(op.get("event_at"), now, tz)
                        plan, adjustments = _plan(op.get("plan", {}), now, at, all_day, tz, quiet)
                        values = {**plan, "event_at": at, "all_day": all_day}
                    # Evidence identifies a source, not the number or identity of its commitments.
                    values.update(kind=op["kind"], what=what)
                    fields = (("kind", "question", "window_from", "window_to") if op["kind"] == "followup"
                              else ("kind", "what", "event_at", "all_day"))
                    if any(all(i.get(key) == values[key] for key in fields) for i in live.values()):
                        raise Rejected("duplicate")
                    if counts["added"] >= 5:
                        raise Rejected("too_many")
                    if len(live) >= 30:
                        raise Rejected("too_many_open")
                    if op["kind"] == "followup" and sum(i["kind"] == "followup" for i in live.values()) >= 10:
                        raise Rejected("too_many_followups")
                    ident = store.add_item(db, {**values, "evidence": evidence}, now, adjust=adjustments)
                    live[ident] = values
                    counts["added"] += 1
                else:
                    ident = op.get("id")
                    if not isinstance(ident, str) or ident not in presented or ident not in live:
                        raise Rejected("unknown_item")
                    if action == "update":
                        fields, adjustments = _change(op, live[ident], evidence, now, tz, quiet)
                        store.update_item(db, ident, fields, now)
                        live[ident].update({**fields, "evidence": json.dumps(fields["evidence"])
                                            if "evidence" in fields else live[ident]["evidence"]})
                        if "window_from" in fields and live[ident]["checks_done"] >= 4:
                            store.close_item(db, ident, "expired", now)
                            del live[ident]
                        counts["updated"] += 1
                    else:
                        if op.get("reason") not in ("done", "cancelled", "dismissed"):
                            raise Rejected("bad_reason")
                        store.close_item(db, ident, op["reason"], now)
                        del live[ident]
                        counts["closed"] += 1
                rejected.update(adjustments)
            except Rejected as exc:
                rejected.update(exc.args)
    return {**counts, "rejected": dict(rejected)}
