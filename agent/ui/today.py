"""Read-only views for Lyra. A task can return several reports under the same task id.

The completed mailbox message, not the latest activity time, identifies a particular
delivery. Reading either view never joins the mailbox, consumes results or starts a job.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, time, timedelta
from pathlib import Path

from agent.runtime.activity_store import _redact_text
from agent.runtime.jobs.store import personal_result
from agent.runtime.peer_deliveries import version
from agent.runtime.peer_link import MAX_TEXT, ONLINE_SECONDS, STOPPED, Conversation, agent_access
from agent.runtime.time_utils import user_zone
from agent.runtime.work_items import MAX_CLOSED, WorkItems
from agent.ui.activity import _clip, _columns, _connect

_PAGE = 50
_RUNNING = {"running", "claimed"}
_OPEN = {"working", "submitted", "input-required", "stopped", "to-check"}


def _text(value: str, limit: int = 200) -> str:
    safe = _redact_text(value)
    return safe if len(safe) <= limit else safe[:limit - 1] + "…"


def _mailbox(home: Path) -> Path:
    return Path(os.environ.get("ASTRA_PEER_DB") or home / "peers.db").resolve()


def _reader(path: Path) -> sqlite3.Connection:
    db = _connect(path)
    if db is None:
        raise sqlite3.OperationalError("Store unavailable")
    db.execute("BEGIN")
    return db


def _thread(db: sqlite3.Connection) -> Conversation:
    from agent.cli.sessions import session_path

    return Conversation.find(db, session_path("personal"))


def _conversation(db: sqlite3.Connection, task: sqlite3.Row) -> tuple[str, str]:
    """Only link to a known conversation with the same assignee, including its reply branch."""
    from agent.cli.sessions import session_path

    name = task["conversation"]
    if not name or task["agent"]:
        return "", ""
    assignee = task["assignee"]
    try:
        saved = Conversation.find(db, session_path(name))
        branch = "main" if assignee == saved.main else assignee.rsplit("_", 1)[-1]
        if assignee == saved.version(branch):
            return name, branch
    except ValueError:
        pass
    return "", ""


def _jobs(db: sqlite3.Connection, window: dict):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    quiet = "r.quiet" if "quiet" in _columns(db, "runs") else "0"
    receipt = "LEFT JOIN personal_receipts p ON p.run_id=r.id" if "personal_receipts" in tables else ""
    sent = "p.written" if receipt else "NULL"
    read = "p.read_at" if receipt else "NULL"
    push = ("(SELECT count(*) FROM pushes WHERE run_id=r.id AND state='failed')" if "pushes" in tables else "0")
    rows = db.execute(f"""
        SELECT r.id, r.state, r.spec, coalesce({sent},r.finished_at,r.created_at) AS at_time,
               {quiet} AS quiet, {sent} AS written, {read} AS personal_read, {push} AS failed_pushes,
               r.state IN ('running','claimed') AS active,
               d.state AS delivery, i.read_at, i.received_at, substr(r.output,1,1024) AS output,
               substr(r.detail,1,1024) AS detail
        FROM runs r LEFT JOIN deliveries d ON d.run_id=r.id LEFT JOIN inbox i ON i.run_id=r.id {receipt}
        WHERE CASE WHEN active THEN :live AND :cut IS NULL
                   ELSE at_time>=:start AND at_time<:end AND
                        (:cut IS NULL OR (at_time,'job:'||r.id)<(:cut,:key)) END
        ORDER BY active DESC, at_time DESC, r.id DESC""", window)
    for row in rows:
        spec = json.loads(row["spec"])
        if not isinstance(spec, dict):
            raise ValueError("Invalid job record")
        personal = personal_result(spec)
        # A suggestion, unpublished research or a revoked follow-up has no public body.
        # Only a confirmed personal delivery may refer to its already-visible message.
        if personal and row["written"] is None:
            continue
        title = ("主动调研" if spec.get("assistance") else "跟进检查") if personal else spec["name"]
        summary = "" if personal else row["output"] or row["detail"]
        yield {"kind": "job", "id": row["id"], "state": row["state"], "time": row["at_time"],
               "title": _text(title, 100), "summary": _clip(_text(summary), 200),
               "quiet": bool(row["quiet"]) and row["state"] == "completed",
               "delivery": "failed" if row["failed_pushes"] else row["delivery"],
               "unread": row["personal_read"] is None if personal else row["received_at"] is not None and row["read_at"] is None,
               "personal": personal}


def _state(task: sqlite3.Row, note: str) -> str:
    if task["state"] == "completed":
        return "accepted" if task["accepted_at"] is not None else "to-check"
    return "stopped" if task["state"] == "input-required" and note == STOPPED else task["state"]


def _elsewhere(task: sqlite3.Row, owner: str, state: str) -> dict:
    """An open task given out in another reply version is settled there, as WorkItems.overview says too."""
    return {"other_version": True} if task["requester"] != owner and state in _OPEN else {}


def _session_status(task: sqlite3.Row, now: float) -> str:
    return task["status"] if (task["heartbeat_at"] or 0) >= now - ONLINE_SECONDS else "closed"


def _access_column(db: sqlite3.Connection) -> str:
    # This reader also opens mailboxes that have not been upgraded by a running session.
    return "p.agent_read_only" if "agent_read_only" in _columns(db, "peers") else "NULL AS agent_read_only"


def _tasks(db: sqlite3.Connection, branch: str, window: dict, now: float):
    thread = _thread(db)
    owner = thread.version(branch)
    # A return on an earlier day remains reachable even after the same task was sent back.
    rows = db.execute(f"""
        WITH reports AS (
            SELECT m.task_id, max(m.seq) AS last_seq,
                   max(CASE WHEN m.sender=t.assignee AND m.recipient=t.requester
                             AND m.state='completed' AND m.created_at<:end THEN m.seq END) AS returned_seq
            FROM peer_messages m
            JOIN peer_tasks t ON t.task_id=m.task_id
            WHERE {Conversation.ASKED}
            GROUP BY m.task_id
        ), tasks AS (
            SELECT t.task_id, t.item_id, t.title, t.state, t.accepted_at, t.assignee_name, t.updated_at, t.requester,
                   p.agent, {_access_column(db)}, p.status, p.heartbeat_at,
                   m.message_id, m.created_at AS returned_at, substr(m.body,1,1024) AS report, last.note,
                   (t.state IN ('submitted','working','input-required')
                    OR (t.state='completed' AND t.accepted_at IS NULL)) AS active
            FROM peer_tasks t LEFT JOIN peers p ON p.peer_id=t.assignee
            LEFT JOIN reports ON reports.task_id=t.task_id
            LEFT JOIN peer_messages m ON m.seq=reports.returned_seq
            LEFT JOIN peer_messages last ON last.seq=reports.last_seq
            WHERE {Conversation.ASKED}
        )
        SELECT *, :live AND active AS ongoing,
               NOT :live AND (active OR updated_at>=:end) AS historical,
               CASE WHEN NOT :live AND (active OR updated_at>=:end) THEN returned_at ELSE updated_at END AS at_time
        FROM tasks
        WHERE CASE WHEN ongoing THEN :cut IS NULL
                   ELSE at_time>=:start AND at_time<:end AND
                        (:cut IS NULL OR (at_time,'task:'||task_id)<(:cut,:key)) END
        ORDER BY ongoing DESC, at_time DESC, task_id DESC""", {**window, **thread.values})
    for task in rows:
        state = "returned" if task["historical"] else _state(task, task["note"])
        report = state in {"accepted", "to-check", "returned"}
        yield {"kind": "task", "id": task["task_id"], "item_id": task["item_id"], "time": task["at_time"],
               "title": _text(task["title"], 100), "state": state,
               "agent": task["agent"] or "", **agent_access(task), "with": _text(task["assignee_name"], 64),
               "session_status": _session_status(task, now),
               "delivery_id": task["message_id"] if report else None,
               "summary": _clip(_text(task["report"] or ""), 200) if report else "",
               **_elsewhere(task, owner, state)}


def today(home: Path, *, period: str = "today", before: list | None = None, branch: str = "main") -> dict:
    if period not in ("today", "yesterday", "earlier"):
        raise ValueError("Unknown day range")
    if before is not None and not (isinstance(before, list) and len(before) == 3
                                   and type(before[0]) in (float, int) and 0 <= before[0] < 1e12
                                   and isinstance(before[1], str) and len(before[1]) <= 180
                                   and isinstance(before[2], str)):
        raise ValueError("Invalid page boundary")
    zone = user_zone()
    now = datetime.now(zone)
    day = now.date()
    live = period == "today"
    if before and before[2] != day.isoformat():
        before = None  # The day rolled over between pages. Start with the new day, including live work.
    midnight = datetime.combine(day, time.min, zone)
    yesterday = (midnight - timedelta(days=1)).timestamp()
    tomorrow = (midnight + timedelta(days=1)).timestamp()
    start, end = {"today": (midnight.timestamp(), tomorrow),
                  "yesterday": (yesterday, midnight.timestamp()), "earlier": (0, yesterday)}[period]
    window = {"start": start, "end": end, "live": live, "cut": before[0] if before else None,
              "key": before[1] if before else None}
    errors: list[str] = []
    active, history = [], []

    def key(row: dict) -> tuple[float, str]:
        return row["time"], row["kind"] + ":" + row["id"]

    for source, path in (("jobs", home / "jobs/jobs.sqlite3"), ("tasks", _mailbox(home))):
        if not path.is_file():
            continue
        try:
            with closing(_reader(path)) as db:
                rows = (_jobs(db, window) if source == "jobs"
                        else _tasks(db, branch, window, now.timestamp()))
                # Both stores order active rows first. At most one page from each can reach the merged list.
                count = 0
                for row in rows:
                    row["stamp"] = datetime.fromtimestamp(row["time"], zone).strftime("%m/%d %H:%M")
                    if row["state"] in _RUNNING | _OPEN:
                        active.append(row)
                    else:
                        history.append(row)
                        count += 1
                        if count > _PAGE:
                            break
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, OverflowError):
            errors.append(source)
    history.sort(key=key, reverse=True)
    active.sort(key=key, reverse=True)
    return {"date": day.isoformat(), "rows": active + history[:_PAGE], "errors": errors,
            "next": [*key(history[_PAGE - 1]), day.isoformat()] if len(history) > _PAGE and not errors else None}


def closed_items(home: Path, *, limit: int | None) -> dict:
    """The personal thread's ended items, newest first, further back than its live list goes."""
    from agent.cli.sessions import session_path

    if type(limit) is not int or not 0 < limit <= MAX_CLOSED:
        raise ValueError("Invalid number of items")
    path = _mailbox(home)
    if not path.is_file():
        return {"closed": [], "earlier": 0}
    return WorkItems(path, thread=session_path("personal"), read_only=True).closed(limit=limit)


def task_detail(home: Path, task_id: str, *, delivery_id: str | None = None, branch: str = "main",
                progress: bool = False) -> dict:
    path = _mailbox(home)
    missing = "这项任务或交付已不可用"
    if not path.is_file() or not isinstance(task_id, str) or not task_id or (
            delivery_id is not None and (not isinstance(delivery_id, str) or not delivery_id)):
        raise ValueError(missing)
    with closing(_reader(path)) as db:
        thread = _thread(db)
        owner = thread.version(branch)
        task = db.execute(f"""SELECT t.*, p.agent, {_access_column(db)}, p.conversation, p.workspace, p.model, p.heartbeat_at, p.status
                              FROM peer_tasks t LEFT JOIN peers p ON p.peer_id=t.assignee
                              WHERE t.task_id=:task AND {Conversation.ASKED}""", {"task": task_id, **thread.values}).fetchone()
        if task is None:
            raise ValueError(missing)
        item = db.execute("SELECT title, goal FROM work_items WHERE item_id=? AND owner=?",
                          (task["item_id"], thread.owner)).fetchone() if task["item_id"] else None
        last = db.execute("SELECT message_id, note FROM peer_messages WHERE task_id=? ORDER BY seq DESC LIMIT 1",
                          (task_id,)).fetchone()
        state = _state(task, last["note"] if last else "")
        result = db.execute("""SELECT message_id, state, body, created_at FROM peer_messages
                               WHERE task_id=? AND sender=? AND recipient=? AND state IS NOT NULL
                               AND (? IS NULL OR (message_id=? AND state='completed')) ORDER BY seq DESC LIMIT 1""",
                            (task_id, task["assignee"], task["requester"], delivery_id, delivery_id)).fetchone()
        if delivery_id and not result:
            raise ValueError(missing)
        current = bool(result and last and result["state"] == task["state"] == "completed"
                       and last["message_id"] == result["message_id"])
        # A previous return is not progress on the new attempt. A bare "working" is just a status.
        report = ""
        if result and (current or delivery_id):
            report = result["body"]
        elif result and result["state"] == task["state"] and state in {"failed", "working", "input-required", "stopped", "rejected"}:
            if state != "working" or result["body"] != "working":
                report = result["body"]
        zone = user_zone()
        stamp = datetime.fromtimestamp(result["created_at"], zone).strftime("%Y-%m-%d %H:%M") if result and report else ""
        session, session_branch = _conversation(db, task)
        shown = state if not delivery_id or current else "returned"
        attempts: list[tuple[str, dict]] = []
        detail = {"id": task_id, "title": _text(task["title"], 100),
                "item": _text(item["title"], 120) if item else "",
                "goal": _text(item["goal"], 1000) if item else "",
                "state": shown, **_elsewhere(task, owner, shown),
                "agent": task["agent"] or "", **agent_access(task), "with": _text(task["assignee_name"], 64),
                "session": session, "session_branch": session_branch,
                "model": _text(task["model"] or "", 100),
                "delivery_id": result["message_id"] if result and (current or delivery_id) else None,
                "session_status": _session_status(task, datetime.now(zone).timestamp()),
                "report": _text(report, MAX_TEXT), "report_stamp": stamp,
                "review": _text(task["review"], MAX_TEXT) if current else "",
                "workspace": _redact_text(task["workspace"] or ""),
                **_delivery_history(db, task, owner, result["message_id"] if result and (current or delivery_id) else None,
                                    attempts)}
    if progress and attempts:  # peer_list uses this same function. Never put the display stream in a model turn.
        from agent.ui.execution import add_progress

        add_progress(home, task["assignee"], attempts)
    return detail


def _delivery_history(db: sqlite3.Connection, task: sqlite3.Row, owner: str, selected: str | None,
                      records: list[tuple[str, dict]]) -> dict:
    """One read snapshot. Only reports from the assignee to this requester are versions."""
    task_id = task["task_id"]
    zone = user_zone()

    def stamp(value: float) -> str:
        return datetime.fromtimestamp(value, zone).strftime("%Y-%m-%d %H:%M")

    rows = db.execute("SELECT seq, message_id, created_at FROM peer_messages "
                      "WHERE task_id=? AND sender=? AND recipient=? AND state='completed' ORDER BY seq",
                      (task_id, task["assignee"], task["requester"])).fetchall()
    current = next((r for r in rows if r["message_id"] == selected), None)
    numbers = {r["message_id"]: i for i, r in enumerate(rows, 1)}
    history: dict = {"deliveries": [{"id": r["message_id"], "number": numbers[r["message_id"]],
                                     "stamp": stamp(r["created_at"])} for r in rows],
                     "latest_delivery_id": rows[-1]["message_id"] if rows else None,
                     "number": numbers.get(selected or ""), "created": stamp(task["created_at"])}
    # Databases from the read-only release have neither the columns nor the ledger. Display only evidence.
    if "versioned" not in task.keys() or not task["versioned"]:
        return history
    if task["requester"] == owner and _state(task, "") in _OPEN and (not selected or selected == task["current_delivery"]):
        history["version"] = version(task)
    snapshot = db.execute("SELECT * FROM peer_deliveries WHERE task_id=? AND delivery_id=?", (task_id, selected)).fetchone()
    decisions = {r["delivery_id"]: r for r in db.execute("SELECT * FROM peer_decisions WHERE task_id=?", (task_id,))}
    for entry in history["deliveries"]:
        if decision := decisions.get(entry["id"]):
            entry["action"] = decision["action"]
    if selected and (decision := decisions.get(selected)):
        history["decision"] = {"action": decision["action"], "reason": _text(decision["reason"], MAX_TEXT),
                               "stamp": stamp(decision["decided_at"])}
    if snapshot:
        history.update(item=_text(snapshot["item"], 120), goal=_text(snapshot["goal"], 1000),
                       model=_text(snapshot["model"], 100), workspace=_redact_text(snapshot["workspace"]),
                       agent=snapshot["agent"], **{"with": _text(snapshot["worker"], 64)})
    history["work_branch"] = _text(snapshot["branch"] if snapshot else task["work_branch"], 200)
    instructions = db.execute(
        "SELECT seq,body,created_at,state FROM peer_messages WHERE task_id=? AND sender=? AND recipient=? "
        "AND state IS NOT 'canceled' AND (? IS NULL OR seq<?) ORDER BY seq",
        (task_id, task["requester"], task["assignee"], current and current["seq"], current and current["seq"])).fetchall()
    history["instructions"] = [
        {"text": _text((task["original_request"] or r["body"]) if i == 0 else r["body"], MAX_TEXT),
         "stamp": stamp(r["created_at"])} for i, r in enumerate(instructions)]
    # Failed and interrupted runs may have no delivery_id. They still belong to
    # the interval of messages leading up to that report, never to later work.
    first_seq = snapshot["first_seq"] if snapshot else (rows[-1]["seq"] + 1 if rows else 0)
    last_seq = snapshot["last_seq"] if snapshot else None
    attempts = db.execute("SELECT * FROM peer_attempts WHERE task_id=? AND "
                          "(delivery_id=? OR (delivery_id IS NULL AND first_seq>=? AND (? IS NULL OR first_seq<=?))) "
                          "ORDER BY rowid", (task_id, selected, first_seq, last_seq, last_seq))
    for r in attempts:
        run = {"status": r["status"], "stamp": stamp(r["started_at"]), "seconds": r["seconds"], "cost": r["cost"],
               "currency": r["currency"], "denials": [_text(s, 160) for s in json.loads(r["denials"])],
               "recovery": r["recovery"], "model": _text(r["model"], 100), "agent": r["agent"]}
        records.append((r["attempt_id"], run))
    history["attempts"] = [run for _, run in records]
    return history
