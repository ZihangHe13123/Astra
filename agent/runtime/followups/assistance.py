"""Revalidate a personal task at dispatch, every request and publication."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from agent.cli import followup_preferences as prefs
from agent.runtime.jobs.store import INACTIVE_SECONDS, JobStore, last_interaction
from agent.runtime.usage import budget_exceeded

from . import projects
from .opportunities import covered, digest, memory, reports, web_available
from .research import daily_thread_count
from .store import DAY
from .timing import day_bounds, local_zone, stamp


def silence(db, identity: str, reason: str) -> None:
    db.execute("""UPDATE assistance SET state='silent',reason=?,material='',opening='',goal='',step=''
                  WHERE id=? AND state NOT IN ('silent','writing','sent')""", (reason, identity))


def _limited(db, now: float) -> bool:
    level = prefs.assistance_level()
    limit, hours = prefs.LEVELS.get(level, (0, 24))
    start, end = day_bounds(now, local_zone())
    count, latest = db.execute("""SELECT count(*) FILTER(WHERE published>=? AND published<?),
                                max(published) FROM assistance""", (start, end)).fetchone()
    return (count >= limit or (latest is not None and now < latest + hours * 3600)
            or count + daily_thread_count(db, start, end) >= (4 if level == "high" else 3)
            or bool(db.execute("""SELECT 1 FROM followups WHERE (plan_how='push' OR (plan_how='check' AND ?))
                AND state='open' AND plan_at<=? LIMIT 1""", (prefs.load_research_mode() == "on", now)).fetchone()))


def _once(cache, key, read):
    """Only a single list or maintenance pass supplies a cache. Opening and delivery read fresh."""
    if cache is None:
        return read()
    if key not in cache:
        cache[key] = read()
    return cache[key]


def inputs(jobs: JobStore | Path, db, item: sqlite3.Row, now: float, *, strict=True, cache=None, executing=False) -> dict | None:
    """Revalidate evidence on every use. A planner change affects delivery, not a running lookup."""
    if item["expires"] <= now or _once(cache, "epoch", prefs.assistance_epoch) != item["epoch"]:
        return None
    # A read-only suggestion listing has a home and an open connection, never a migrating JobStore.
    home = jobs.resolve() if isinstance(jobs, Path) else jobs.home
    interaction = last_interaction(home) if strict else None
    if interaction is not None and now - interaction >= INACTIVE_SECONDS:
        return None
    ref = json.loads(item["evidence"])
    if not executing:
        if ref.get("goal_id") and db.execute("""SELECT 1 FROM assistance_goals WHERE id=?
                AND (last_item!=? OR state NOT IN ('open','offered','snoozed'))""",
                                             (ref["goal_id"], item["id"])).fetchone():
            return None
        if covered(db, item["step"]):
            return None
    texts = _once(cache, ("messages", tuple(ref["ids"])), lambda: [r[0].strip() for r in db.execute("""
        SELECT text FROM personal_messages
        WHERE id IN (SELECT value FROM json_each(?)) AND at>=? ORDER BY id""",
        (json.dumps(ref["ids"]), now - 14 * DAY))])
    if digest(texts) != ref["hash"]:
        return None
    tz = local_zone()
    data = {"now": stamp(now, tz), "goal": item["goal"], "step": item["step"], "messages": texts}
    if "project" in ref:
        groups = cache.setdefault("projects", {}) if cache is not None else None
        sources = projects.resolve(home, ref["project"], now, cache=groups)
        if not sources:
            return None
        data.update(project=sources, messages=[s["text"] for s in sources if s["kind"] == "message"],
                    shared_theme=ref["project"]["theme"])
    if "report" in ref:
        report = _once(cache, ("report", ref["report"]),
                       lambda: next(iter(reports(db, now, identity=ref["report"])), None))
        if not report or report["last_report_at"] != ref["version"]:
            return None
        data.update(report=report["last_report"], reported=stamp(ref["version"], tz))
    if ref["memories"]:
        _, summaries = _once(cache, ("memories", frozenset(ref["memories"])),
                             lambda: memory(home, now, selected=ref["memories"]))
        if any(digest(summaries.get(k)) != v for k, v in ref["memories"].items()):
            return None
        data["memories"] = [summaries[k] for k in ref["memories"]]
    return data


def dispatch(jobs: JobStore, now: float, *, paused: bool) -> None:
    from .suggestions import maintain

    with jobs.connect() as db:
        if not db.execute("SELECT 1 FROM assistance WHERE state IN ('ready','waiting','preparing','prepared',"
                          "'suggested','snoozed') OR expires<=? UNION ALL SELECT 1 FROM assistance_goals "
                          "LIMIT 1", (now,)).fetchone():
            return
    epoch = prefs.assistance_epoch()
    with jobs.transaction() as db:
        maintain(jobs, db, now, epoch)
        # A job deferred for nearly seven days can expire on the day it first used the web.
        # Purge its evidence without reopening a daily slot. Keep only the start time.
        expired = db.execute("DELETE FROM assistance WHERE expires<=? AND state!='preparing' RETURNING web_at",
                             (now,)).fetchall()
        if expired:
            start, end = day_bounds(now, local_zone())
            db.executemany("INSERT INTO assistance_events(at,stage,outcome) VALUES (?,'web','expired')",
                           [(r[0],) for r in expired if r[0] is not None and start <= r[0] < end])
        for item in db.execute("""SELECT * FROM assistance WHERE state IN ('ready','waiting','preparing','prepared')
                                 ORDER BY created""").fetchall():
            if item["epoch"] != epoch or item["expires"] <= now:
                silence(db, item["id"], "revoked")
                continue
            if item["state"] == "preparing" and item["started"] < now - 7200:
                if not db.execute("SELECT 1 FROM runs WHERE job_id=? AND state IN ('claimed','running')",
                                  (item["job_id"],)).fetchone():
                    jobs.settle_followup_work(db, item["job_id"])
                    silence(db, item["id"], "stalled")
                continue
            if item["state"] != "ready" or paused:
                continue
            if not inputs(jobs, db, item, now):
                silence(db, item["id"], "stale")
                continue
            if budget_exceeded():
                silence(db, item["id"], "budget")
                continue
            if not prefs.executor().status.ready:
                continue
            job = jobs.add_assistance(db, item["id"], now)
            db.execute("UPDATE assistance SET state='preparing',started=?,job_id=? WHERE id=?", (now, job, item["id"]))
            break


def authorized(jobs: JobStore | Path, db, item, now: float, *, strict=True, cache=None, executing=False) -> dict | None:
    if not item or item["state"] not in ("preparing", "prepared", "suggested", "snoozed") or not item["model"]:
        return None
    status = _once(cache, ("executor", item["model"]), lambda: prefs.executor(started_model=item["model"]).status)
    if not status.ready or item["destination"] != status.destination_id:
        return None
    return inputs(jobs, db, item, now, strict=strict, cache=cache, executing=executing)


def reserve_web(jobs: JobStore, identity: str, now: float) -> bool:
    # JobStore takes BEGIN IMMEDIATE before the count, serializing reservations and expiry.
    with jobs.transaction() as db:
        if not web_available(db, now):
            return False
        return bool(db.execute("""UPDATE assistance SET web_at=? WHERE id=? AND web_at IS NULL
                               AND state='preparing' AND expires>?""", (now, identity, now)).rowcount)


def settle(jobs: JobStore, db, run, now: float) -> bool:
    jobs.settle_followup_work(db, run["job_id"])
    item = db.execute("SELECT * FROM assistance WHERE job_id=?", (run["job_id"],)).fetchone()
    if not item:
        return False
    usage = json.loads(run["usage"] or "{}")
    outcome = "silent" if run["quiet"] else run["state"]
    db.execute("""INSERT INTO assistance_events(at,stage,outcome,model,requests,tokens)
        VALUES (?,'preparation',?,?,?,?)""", (now, outcome, item["model"] or "", usage.get("requests", 0),
        usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)))
    if item["state"] != "preparing":
        return False
    empty = run["state"] != "completed" or run["quiet"] or not item["material"]
    if empty or not authorized(jobs, db, item, now):
        reason = ("low_priority" if run["quiet"] else run["state"]) if empty else "stale"
        silence(db, item["id"], reason)
        return False
    if run["detail"] == "suggest" or _limited(db, now):
        from .suggestions import offer
        offer(db, item, run["id"], now, "suggest" if run["detail"] == "suggest" else "limit")
        return False
    db.execute("UPDATE assistance SET state='prepared',run_id=? WHERE id=?", (run["id"], item["id"]))
    return True


def publishable(jobs: JobStore, db, run_id: str, now: float):
    """Apply the same delivery rules before composing and again before taking the receipt."""
    item = db.execute("SELECT * FROM assistance WHERE run_id=?", (run_id,)).fetchone()
    if not item or item["state"] != "prepared":
        return None
    data = authorized(jobs, db, item, now)
    if not data:
        silence(db, item["id"], "stale")
        return None
    if _limited(db, now):
        from .suggestions import offer
        offer(db, item, run_id, now, "limit")
        return None
    return item, data


def reserve_message(jobs: JobStore, db, run_id: str, now: float) -> str:
    ready = publishable(jobs, db, run_id, now)
    if not ready:
        return ""
    item, _ = ready
    db.execute("UPDATE assistance SET state='writing',published=? WHERE id=?", (now, item["id"]))
    return item["material"]
