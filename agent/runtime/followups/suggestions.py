"""Quiet prepared results in the personal conversation. Only explicit choices count as feedback."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, time as day_time, timedelta
from pathlib import Path

from agent.cli import followup_preferences as prefs
from agent.runtime.jobs.calendar import quiet_hours, quiet_until
from agent.runtime.jobs.store import JobStore
from . import goals, suggestion_archive
from .assistance import _limited, authorized, ending, silence
from .opportunities import digest
from .timing import local_zone


def _event(db, now, outcome):
    db.execute("INSERT INTO assistance_events(at,stage,outcome) VALUES (?,'suggestion',?)", (now, outcome))


def _goal(db, item, state, now, due=None):
    goal_id = json.loads(item["evidence"]).get("goal_id")
    db.execute("UPDATE assistance_goals SET state=?,updated=?,due=coalesce(?,due) WHERE id=? AND last_item=?",
               (state, now, due, goal_id, item["id"]))


def offer(db, item, run_id: str, now: float, reason: str):
    if db.execute("INSERT OR IGNORE INTO assistance_suggestions(run_id,created) VALUES(?,?)",
                  (run_id, now)).rowcount:
        suggestion_archive.save(db, run_id, item)
    db.execute("""UPDATE assistance SET state='suggested',run_id=?,reason=? WHERE id=?""",
               (run_id, reason, item["id"]))
    _goal(db, item, "offered", now)
    _event(db, now, "offered" if reason == "suggest" else "limited")


def offer_again(db, item, now) -> bool:
    """Put a promoted suggestion that was not sent back in the list."""
    if not item["run_id"] or not db.execute("SELECT 1 FROM assistance_suggestions WHERE run_id=?",
                                            (item["run_id"],)).fetchone():
        return False
    db.execute("UPDATE assistance SET state='suggested',reason='' WHERE id=?", (item["id"],))
    _goal(db, item, "offered", now)
    return True


def maintain(jobs, db, now, permit):
    cache = {"permit": permit}
    db.execute("DELETE FROM assistance_goals WHERE expires<=?", (now,))
    goals.adopt(db, permit)
    db.execute("""DELETE FROM assistance_goals WHERE json_extract(evidence,'$.project.epoch') IS NOT NULL
                  AND json_extract(evidence,'$.project.epoch')!=?""", (prefs.project_epoch(),))
    for item in db.execute("""SELECT * FROM assistance WHERE state IN ('snoozed','suggested')
                              AND expires>?""", (now,)).fetchall():
        if not authorized(jobs, db, item, now, strict=False, cache=cache):
            silence(db, item["id"], ending(item, now, permit) or "stale")
            # A new project revision can invalidate a draft without completing the user's goal.
            _goal(db, item, "stale", now)
        elif item["state"] == "snoozed" and item["due"] <= now:
            db.execute("UPDATE assistance SET state='suggested' WHERE id=?", (item["id"],))
            _goal(db, item, "offered", now)
            _event(db, now, "returned")


def listing(home: Path, *, now: float | None = None):
    """A read-only view. No body reaches the renderer until it opens one specific result."""
    now = time.time() if now is None else now
    path = home / "jobs" / "jobs.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA user_version").fetchone()[0] < 12:
            return []
        items = db.execute("""SELECT a.*,s.read_at,s.created AS offered FROM assistance a
            JOIN assistance_suggestions s ON s.run_id=a.run_id WHERE a.state='suggested' AND a.expires>?
            ORDER BY s.created DESC""", (now,)).fetchall()
        if not items:
            return []
        cache = {}
        results = []
        for item in items:
            if not authorized(home, db, item, now, strict=False, cache=cache):
                continue
            source = suggestion_archive.source(item["evidence"])
            results.append({"id": item["run_id"], "summary": item["material"].partition("\n\n")[0],
                            "unread": item["read_at"] is None, "created": item["offered"], "source": source})
        return results


def _current(jobs, db, run_id, now):
    item = db.execute("""SELECT a.*,s.read_at FROM assistance a JOIN assistance_suggestions s ON s.run_id=a.run_id
        WHERE a.run_id=? AND a.state='suggested'""", (run_id,)).fetchone()
    if not item or not authorized(jobs, db, item, now, strict=False):
        raise ValueError("建议已处理、依据已变化或授权已失效。")
    return item


def mark_viewed(db, run_id, now):
    if db.execute("UPDATE assistance_suggestions SET read_at=? WHERE run_id=? AND read_at IS NULL",
                  (now, run_id)).rowcount:
        _event(db, now, "viewed")


def feedback(jobs: JobStore, run_id: str, action: str, now: float):
    with jobs.transaction() as db:
        item = _current(jobs, db, run_id, now)
        if action == "open":
            mark_viewed(db, run_id, now)
            return {"id": run_id, "material": item["material"].partition("\n\n")[2]}
        if action not in ("later", "weekend", "ignore", "decline"):
            raise ValueError("未知建议操作。")
        due = None
        if action in ("later", "weekend"):
            zone = local_zone()
            today = datetime.fromtimestamp(now, zone).date()
            # "Weekend" is the first Saturday 09:00 after now: before nine on a Saturday that is today,
            # since the next one would come after the material's seven days.
            days = 1 if action == "later" else (5 - today.weekday()) % 7
            due = datetime.combine(today + timedelta(days=days), day_time(9), zone).timestamp()
            if due <= now:
                due = datetime.combine(today + timedelta(days=days + 7), day_time(9), zone).timestamp()
            if due >= item["expires"]:
                raise ValueError("到那时材料已过期，请选择更早的时间。")
            state = "snoozed"
        else:
            state = "declined" if action == "decline" else "ignored"
        apply_feedback(db, item, state, now, due)
        return {"id": run_id, "state": state, "due": due}


def apply_feedback(db, item, state, now, due):
    run_id = item["run_id"]
    if state == "snoozed":
        db.execute("UPDATE assistance SET state='snoozed',due=? WHERE run_id=?", (due, run_id))
    else:
        db.execute("UPDATE assistance SET state=?,material='',opening='',goal='',step='' WHERE run_id=?", (state, run_id))
    _goal(db, item, state, now, due)
    db.execute("UPDATE assistance_suggestions SET feedback=?,feedback_at=?,snooze_until=? WHERE run_id=?",
               (state, now, due, run_id))
    _event(db, now, state)


def reserve_selection(jobs, run_id, now):
    """Only the personal thread writer may consume this reservation."""
    with jobs.transaction() as db:
        item = _current(jobs, db, run_id, now)
        db.execute("INSERT INTO personal_receipts(run_id,read_at) VALUES(?,?)", (run_id, now))
        db.execute("UPDATE assistance SET state='writing',reason='selection' WHERE run_id=?", (run_id,))
        return dict(item)


def finish_selection(jobs, run_id, now, saved):
    with jobs.transaction() as db:
        if not saved:
            db.execute("DELETE FROM personal_receipts WHERE run_id=? AND written IS NULL", (run_id,))
            db.execute("UPDATE assistance SET state='suggested',reason='' WHERE run_id=? AND state='writing'", (run_id,))
            return
        acknowledge_selection(db, run_id, now)


def acknowledge_selection(db, run_id, now):
    item = db.execute("""SELECT * FROM assistance WHERE run_id=? AND state='writing'
                         AND reason='selection'""", (run_id,)).fetchone()
    if item:
        mark_viewed(db, run_id, now)
        db.execute("UPDATE personal_receipts SET written=? WHERE run_id=?", (now, run_id))
        db.execute("UPDATE assistance_suggestions SET feedback='adopted',feedback_at=? WHERE run_id=?", (now, run_id))
        db.execute("UPDATE assistance SET state='sent',material='',opening='' WHERE run_id=?", (run_id,))
        _goal(db, item, "adopted", now)
        _event(db, now, "adopted")


def promote(db, match, ref, batch, now):
    """Promote only with evidence of a material change and keep the existing result and read state."""
    if not match or match["state"] != "offered":
        return "invalid_promotion"
    item = db.execute("SELECT * FROM assistance WHERE id=? AND state='suggested' AND expires>?",
                      (match["last_item"], now)).fetchone()
    if not item or item["epoch"] != batch["epoch"] or not authorized(batch["jobs"], db, item, now, strict=False):
        return "stale"
    prior = json.loads(item["evidence"])
    if "project" in ref:
        old = prior.get("project", {})
        project = ref["project"]
        if (old.get("scope") != project["scope"] or old.get("version") == project["version"]
                or not any(old["refs"].get(k) != v for k, v in project["refs"].items())
                or not set(old["anchors"]).intersection(project["anchors"])):
            return "unchanged"
        project["refs"].update(old["refs"])
        for key in ("anchors", "scopes"):
            project[key] = sorted(set(old[key]) | set(project[key]))
    elif not (set(prior["ids"]).intersection(ref["ids"]) and any(k > item["through"] for k in ref["ids"])):
        return "unchanged"
    else:
        # The new message explains the urgency. The unchanged material still needs
        # its original messages, memories and report at delivery.
        ids = sorted(set(prior["ids"]) | set(ref["ids"]))
        ref = {**prior, "ids": ids, "hash": digest([batch["rows"][k]["text"].strip() for k in ids])}
    if _limited(db, now):
        return "limit"
    run_id = item["run_id"]
    if db.execute("SELECT 1 FROM pushes WHERE run_id=?", (run_id,)).fetchone():
        return "duplicate"
    db.execute("UPDATE assistance SET state='prepared',through=?,evidence=?,reason='promoted' WHERE run_id=?",
               (batch["through"], json.dumps(ref), run_id))
    db.execute("UPDATE assistance_suggestions SET promoted_at=? WHERE run_id=?", (now, run_id))
    release = quiet_until(quiet_hours(batch["jobs"].home), now)
    for target in ("thread", "desktop"):
        db.execute("""INSERT INTO pushes(run_id,target,state,next_try,updated_at,quiet_end)
                      VALUES (?,?,'pending',?,?,?)""", (run_id, target, now, now, release))
    goals.save(db, ref, item["goal"], item["step"], batch["epoch"], now, item=item["id"])
    _event(db, now, "promoted")
    return "promoted"
