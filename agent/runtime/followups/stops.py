"""Stop one unpublished attempt. The planner, not the chat turn, owns the goal."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from agent.cli import followup_preferences as prefs
from agent.runtime.jobs.store import JobStore
from agent.runtime.paths import state_dir

from . import projects
from .store import DAY
from .turns import _current

# A promoted suggestion can be prepared again but has already been offered.
_ELIGIBLE = """SELECT a.* FROM assistance a
    JOIN assistance_goals g ON g.id=json_extract(a.evidence,'$.goal_id') AND g.epoch=a.epoch
    WHERE a.state IN ('waiting','ready','preparing','prepared')
    AND a.epoch=? AND a.expires>? AND g.expires>? AND g.state='open' AND g.last_item=a.id
    AND NOT EXISTS (SELECT 1 FROM assistance_suggestions s WHERE s.run_id=a.run_id)"""


def _step_key(step: str) -> str:
    # Preserve existing stop keys across upgrades.
    return projects.token("".join(c for c in step.casefold() if c.isalnum()))


def legacy_jobs_note(home: Path, schemas: list[dict]) -> str:
    """Correct older pause instructions without replacing any applied schema or listing a task."""
    from agent.runtime.tools.jobs import DESCRIPTION

    turn = _current.get()
    if not turn or turn.listed is None:
        return ""
    functions = {s["function"]["name"]: s["function"] for s in schemas}
    jobs = functions.get("jobs")
    if not jobs:
        # A deferred tool gets its live description via tool_search. A missing
        # tool in a full frozen list cannot be added by a hint.
        return ""
    fields = jobs.get("parameters", {}).get("properties", {})
    if ("job_id" not in fields or jobs.get("description") == DESCRIPTION
            or not {"list", "pause"} <= set(fields.get("action", {}).get("enum", []))):
        return ""
    path = home / "jobs" / "jobs.sqlite3"
    epoch = prefs.assistance_epoch()
    if not epoch or not path.is_file():
        return ""
    now = time.time()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        if not db.execute("SELECT 1 FROM (" + _ELIGIBLE + """ AND (json_extract(a.evidence,'$.project') IS NULL
                OR json_extract(a.evidence,'$.project.epoch')=?)) LIMIT 1""",
                          (epoch, now, now, prefs.project_epoch())).fetchone():
            return ""
    return (
        "The background planner handles conversational changes. Do not automatically pause jobs for "
        "feedback, deferral or redirection, or claim a change was applied. Only for explicit task "
        "management, list first and pause a specific unpublished assistance ID (a:...) in the same turn."
    )


def listing(jobs: JobStore, now: float) -> list[dict]:
    from .assistance import inputs

    turn = _current.get()
    if not turn or turn.listed is None or jobs.home != state_dir().resolve():
        return []
    epoch = prefs.assistance_epoch()
    if not epoch:
        return []
    result = []
    with jobs.connect() as db:
        cache = {}
        for item in db.execute(_ELIGIBLE + " ORDER BY a.created", (epoch, now, now)):
            if not inputs(jobs, db, item, now, strict=False, cache=cache):
                continue
            identity = "a:" + item["id"]
            turn.listed.add((jobs.home, identity))
            result.append(dict(id=identity, goal=item["goal"], step=item["step"], state=item["state"]))
    return result


def pause(jobs: JobStore, identity: str, now: float) -> bool:
    """Return False for an already stopped attempt listed in this same turn."""
    from .assistance import inputs

    turn = _current.get()
    if not turn or not turn.listed or (jobs.home, identity) not in turn.listed:
        raise ValueError("List active assistance in this turn before stopping it.")
    with jobs.transaction() as db:
        epoch = prefs.assistance_epoch()
        item = db.execute(_ELIGIBLE + " AND a.id=?", (epoch, now, now, identity[2:])).fetchone()
        if not item and epoch and db.execute("""SELECT 1 FROM assistance WHERE id=? AND epoch=? AND expires>?
                AND state='silent' AND reason='stopped_in_chat'""", (identity[2:], epoch, now)).fetchone():
            return False
        if not epoch or not item or not inputs(jobs, db, item, now, strict=False):
            raise ValueError("Unknown, expired or already presented assistance ID.")
        # The write lock covers the eligibility check, the stop record and the state change.
        _record(db, item, now, turn.place)
    return True


def _record(db, item, at: float, place: str) -> None:
    from .assistance import silence

    ref = json.loads(item["evidence"])
    db.execute("""INSERT INTO assistance_stops(goal_id,step_key,through,stopped_at,place,source_ids)
        VALUES(?,?,?,?,?,?) ON CONFLICT(goal_id,step_key) DO UPDATE SET
        through=excluded.through,stopped_at=excluded.stopped_at,place=excluded.place,source_ids=excluded.source_ids""",
               (ref["goal_id"], _step_key(item["step"]), item["through"], at, place, json.dumps(ref["ids"])))
    silence(db, item["id"], "stopped_in_chat")


def include_messages(db, tracked, history, through: int, now: float) -> set[int]:
    """Pin bounded, live first-party references before the 60-row and 10-row projections drop them."""
    selected = set()
    pending = {g["id"]: g for g in tracked if g["state"] == "open" and g["scope"] == "personal"}
    for stop in db.execute("SELECT * FROM assistance_stops ORDER BY stopped_at DESC"):
        goal = pending.pop(stop["goal_id"], None)
        if not goal:
            continue
        if goal["updated"] <= stop["stopped_at"] and _step_key(goal["step"]) == stop["step_key"]:
            goal["attempt_stopped"] = True
        if not set(json.loads(goal["evidence"])["ids"]) <= history.keys():
            continue
        # accept() timestamps before asynchronous insertion. Never rely on the DB cursor at pause time.
        for row in db.execute("""SELECT * FROM personal_messages WHERE id>? AND id<=?
                AND at BETWEEN ? AND ? ORDER BY (place=?) DESC, at DESC, id DESC LIMIT 2""",
                              (stop["through"], through, now - 14*DAY, stop["stopped_at"], stop["place"])):
            history[row["id"]] = dict(row)
            selected.add(row["id"])
    return selected


def permitted(db, batch, ref) -> bool:
    """Only new first-party evidence can supersede an explicit pause, even across a slow plan."""
    stop = db.execute("SELECT max(stopped_at) FROM assistance_stops WHERE goal_id=?",
                      (ref["goal_id"],)).fetchone()[0]
    if stop is None:
        return True
    if project := ref.get("project"):
        return any(batch["project"]["records"][k]["at"] > stop for k in project["anchors"])
    return any(batch["rows"][k]["at"] > stop for k in ref["ids"])
