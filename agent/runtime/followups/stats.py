"""Read aggregate trial data without opening a writable jobs store."""

import json
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from statistics import median

from .store import DAY


def _median(values, unit=1):
    sample = list(values)
    return median(sample) / unit if sample else None


def _engagement(events: list[dict]) -> dict:
    mentions = {(e["item_id"], e["at"], e["event"] if e["event"] != "check_done" else "reported"): "none"
                for e in events if e["event"] in ("mentioned", "attached") or
                (e["event"] == "check_done" and e["detail"].get("outcome") == "reported")}
    for e in events:
        if e["event"] != "engaged":
            continue
        detail = e["detail"]
        if 0 <= detail["after_s"] <= 7200:
            key = (e["item_id"], e["at"] - detail["after_s"], detail["of"])
            if key in mentions:
                mentions[key] = detail["place"]
    counts = Counter(mentions.values())
    return {place: counts[place] for place in ("personal", "weixin", "none")}


def _read(home: Path, start: float, now: float) -> tuple[list, list, int, list]:
    path = home / "jobs" / "jobs.sqlite3"
    if not path.is_file():
        return [], [], 0, []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version < 6:
            return [], [], 0, []
        tokens = "prompt_tokens,completion_tokens" if version >= 7 else "0 AS prompt_tokens,0 AS completion_tokens"
        passes = [dict(r) for r in db.execute(f"""SELECT started_at,finished_at,outcome,messages,updated,closed,
            rejected,{tokens} FROM followup_passes WHERE started_at BETWEEN ? AND ?""", (start, now))]
        events = [{**dict(r), "detail": json.loads(r["detail"] or "{}")} for r in db.execute("""
            SELECT e.item_id,i.kind,e.at,e.event,e.reason,e.detail FROM followup_events e JOIN followups i ON i.id=e.item_id
            WHERE e.at BETWEEN ? AND ? ORDER BY e.at,e.id""", (start, now))]
        total = 0
        for row in db.execute("""SELECT usage FROM runs WHERE finished_at BETWEEN ? AND ? AND
                json_extract(spec,'$.kind')='followup' AND json_extract(spec,'$.check')=1""", (start, now)):
            usage = json.loads(row[0] or "{}")
            total += (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)
        # Count the first report of each item only if that first report fell inside this reporting period.
        first = [r[0] - 1 for r in db.execute("""SELECT min(json_extract(detail,'$.n')) FROM followup_events
            WHERE event='check_done' AND CASE WHEN json_valid(detail) THEN json_extract(detail,'$.outcome') END='reported'
            GROUP BY item_id HAVING min(at) BETWEEN ? AND ?""", (start, now)) if r[0] is not None]
        return passes, events, total, first


def _assistance(home: Path, start: float, now: float) -> dict:
    path = home / "jobs" / "jobs.sqlite3"
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] < 11:
            return {}
        stages = [{"stage": stage, "outcome": outcome, "model": model, "count": count,
                   "requests": requests, "tokens": tokens} for stage, outcome, model, count, requests, tokens in
                  db.execute("""SELECT stage,outcome,model,count(*),sum(requests),sum(tokens)
                    FROM assistance_events WHERE at BETWEEN ? AND ? GROUP BY stage,outcome,model""", (start, now))]
        exclude_manual = (""" AND NOT EXISTS (SELECT 1 FROM assistance_suggestions s
                            WHERE s.run_id=p.run_id AND s.feedback='adopted')"""
                          if db.execute("PRAGMA user_version").fetchone()[0] >= 12 else "")
        published, viewed = db.execute("""SELECT count(*),count(read_at) FROM personal_receipts p
            JOIN runs r ON r.id=p.run_id WHERE json_extract(r.spec,'$.assistance')=1
            AND p.written BETWEEN ? AND ?""" + exclude_manual,
                                       (start, now)).fetchone()
        return {"stages": stages, "published": published, "viewed": viewed}


def stats(home: Path, days: int, *, now: float | None = None) -> dict:
    if not 1 <= days <= 90:
        raise ValueError("Follow-up stats requires 1–90 days.")
    now = time.time() if now is None else now
    start = now - days * DAY
    passes, events, tokens, first = _read(home, start, now)
    added = Counter({"event": 0, "commitment": 0, "followup": 0})
    added.update(e["kind"] for e in events if e["event"] == "added")
    rejected = Counter()
    for p in passes:
        rejected.update(json.loads(p["rejected"]))
    planner = {"passes": len(passes), "ok": sum(p["outcome"] == "ok" for p in passes),
               "failed": sum(p["outcome"] == "failed" for p in passes), "added": dict(added), "rejected": dict(rejected),
               "median_seconds": _median(p["finished_at"] - p["started_at"] for p in passes if p["finished_at"] is not None)}
    for key in ("messages", "updated", "closed", "prompt_tokens", "completion_tokens"):
        planner[key] = sum(p[key] for p in passes)

    reminders = [e for e in events if e["kind"] != "followup"]
    counts = Counter(e["event"] for e in reminders)
    deferred = Counter(e["reason"] for e in reminders if e["event"] == "deferred")
    closed = Counter(e["reason"] for e in reminders if e["event"] == "closed")
    delays = [e["detail"]["delay_s"] for e in reminders if e["event"] in ("mentioned", "attached")
              and "delay_s" in e["detail"]]
    lead = [e["detail"]["lead_s"] for e in reminders if e["event"] == "added" and "lead_s" in e["detail"]]
    reminder_stats = {"created": {k: added[k] for k in ("event", "commitment")}, "pushed": counts["mentioned"],
                      "attached": counts["attached"], "skipped_at_fire": closed["not_needed"],
                      "push_failed": deferred["run_failed_to_attach"] + deferred["run_stalled_to_attach"],
                      "to_attach": {k: deferred[k+"_to_attach"] + rejected[k+"_to_attach"] for k in ("cap", "quiet", "inactive")},
                      "quiet_shift": deferred["quiet_shift"] + rejected["quiet_shift"], "late_plan": rejected["late_plan"],
                      "median_lead_hours": _median(lead, 3600), "median_delivery_delay_minutes": _median(delays, 60),
                      "engaged_2h": _engagement(reminders), "closed": dict(closed)}

    research = [e for e in events if e["kind"] == "followup"]
    done = [e["detail"] for e in research if e["event"] == "check_done"]
    outcomes = Counter(d.get("outcome") for d in done)
    reasons = Counter(e["reason"] for e in research if e["event"] == "deferred")
    research_stats = {"created": added["followup"], "checks": sum(e["event"] == "check_started" for e in research),
                      **{key: outcomes[key] for key in ("quiet", "reported", "failed")},
                      "answered": sum(d.get("answered") is True for d in done),
                      "deferred": {k: reasons[k] for k in ("cap", "inactive")},
                      "window_moves": sum(d.get("moved") is True for d in done),
                      "median_lateness_hours": _median((d["lateness_s"] for d in done if "lateness_s" in d), 3600),
                      "checks_before_first_report": _median(first), "engaged_2h": _engagement(research),
                      "closed": dict(Counter(e["reason"] for e in research if e["event"] == "closed")),
                      "tokens": tokens, "median_check_minutes": _median((d["seconds"] for d in done if "seconds" in d), 60)}
    return {"days": days, "from": start, "to": now, "planner": planner, "reminders": reminder_stats,
            "research": research_stats, "assistance": _assistance(home, start, now)}
