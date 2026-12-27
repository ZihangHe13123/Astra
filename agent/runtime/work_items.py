"""The personal thread's work items: what is being pursued for the user, across conversations.

An item is one matter the user wants done. It says what done means, how far it is, what waits for the
user and what came out of it. The tasks handed to other sessions for it (agent/runtime/peer_link.py)
are linked to it and read live, so their state is never copied here. It lives in the same SQLite file.

The items belong to the personal thread as such, not to one of its histories: ``/new`` keeps them.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import datetime
from pathlib import Path

from agent.runtime.peer_deliveries import reference
from agent.runtime.peer_link import ONLINE_SECONDS, STOPPED, Conversation, agent_access
from agent.runtime.sqlite_wal import enable_wal
from agent.runtime.time_utils import user_zone

OPEN, DONE, DROPPED = "open", "done", "dropped"
SETTLED = frozenset({"accepted", "canceled", "rejected", "failed"})  # a task nothing more is due on
MAX_OPEN_ITEMS = 50
MAX_TITLE = 120
MAX_FIELD = 4_000
MAX_DELIVERABLES = 20
MAX_DELIVERABLE = 500
# Closed items shown next to the open ones: enough to answer "what became of it" without the whole past, which
# WorkItems.closed gives when asked.
RECENT_CLOSED = 10
MAX_CLOSED = 1_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_items(
    item_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    progress TEXT NOT NULL DEFAULT '',
    waiting TEXT NOT NULL DEFAULT '',
    deliverables TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    closed_at REAL,
    owner TEXT NOT NULL DEFAULT 'personal'
);
"""
# Added later: the thread that keeps an item (Conversation.owner). The default is the thread they all were of until then.
OWNER = "ALTER TABLE work_items ADD COLUMN owner TEXT NOT NULL DEFAULT 'personal'"


class WorkItemError(ValueError):
    """A change the list refuses; the message is written for the model to act on."""


def require_open_item(db: sqlite3.Connection, item_id: str, owner: str) -> str:
    """Check the destination for a new task, both before opening a session and inside the mailbox write."""
    row = db.execute("SELECT item_id, state FROM work_items WHERE item_id=? AND owner=?", (item_id.strip(), owner)).fetchone()
    if row is None:
        raise WorkItemError(f"No work item {item_id!r}; list them to see their ids.")
    if row["state"] != OPEN:
        raise WorkItemError(f"Work item {item_id!r} is closed. Reopen it with work_items action=save before sending work.")
    return row["item_id"]


def _text(name: str, value: str, limit: int) -> str:
    text = str(value).strip()
    if len(text) > limit:
        raise WorkItemError(f"{name} is limited to {limit} characters.")
    return text


class WorkItems:
    """``path`` is the peer mailbox's file; a PeerLink on it has to have been made first. ``thread`` is where the
    conversation that keeps the items is saved: it sees its own, and what it handed out in any reply version.
    ``read_only`` is for another process that only looks: it leaves the file as it is."""

    def __init__(self, path: str | Path, *, thread: str | Path | None = None, clock: Callable[[], float] = time.time,
                 read_only: bool = False):
        self.path = Path(path)
        self.thread = thread
        self.clock = clock
        self.read_only = read_only
        if read_only:
            return
        with closing(self._connect()) as db, db:
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            if "owner" not in {row["name"] for row in db.execute("PRAGMA table_info(work_items)")}:
                db.execute(OWNER)

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0, isolation_level=None)
            db.row_factory = sqlite3.Row
            return db
        db = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        db.row_factory = sqlite3.Row
        enable_wal(db)
        db.execute("PRAGMA busy_timeout=5000")
        return db

    def _keeper(self, db: sqlite3.Connection) -> tuple[Conversation | None, str]:
        thread = Conversation.find(db, self.thread) if self.thread else None
        return thread, thread.owner if thread else "personal"

    def _open(self, db: sqlite3.Connection, item_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM work_items WHERE item_id=? AND owner=?",
                         (str(item_id or "").strip(), self._keeper(db)[1])).fetchone()
        if row is None:
            raise WorkItemError(f"No work item {item_id!r}; list them to see their ids.")
        return row

    def save(self, item_id: str = "", *, title: str | None = None, goal: str | None = None, progress: str | None = None,
             waiting: str | None = None, deliverables: list[str] | None = None) -> dict:
        """Start an item, or change the given fields of one. A closed item that is changed is open again."""
        fields: dict[str, str] = {}
        for name, value, limit in (("title", title, MAX_TITLE), ("goal", goal, MAX_FIELD), ("progress", progress, MAX_FIELD),
                                   ("waiting", waiting, MAX_FIELD)):
            if value is not None:
                fields[name] = _text(name, value, limit)
        if "title" in fields and not fields["title"]:
            raise WorkItemError("A work item needs a title.")
        if deliverables is not None:
            kept = [text for value in deliverables if (text := _text("A deliverable", value, MAX_DELIVERABLE))]
            if len(kept) > MAX_DELIVERABLES:
                raise WorkItemError(f"An item keeps at most {MAX_DELIVERABLES} deliverables.")
            fields["deliverables"] = json.dumps(kept, ensure_ascii=False)
        now = self.clock()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if item_id:
                    item_id = self._open(db, item_id)["item_id"]
                    if not fields:
                        raise WorkItemError("Nothing to change: give at least one field.")
                    assigned = ", ".join(f"{name}=?" for name in fields)
                    db.execute(f"UPDATE work_items SET {assigned}, state=?, closed_at=NULL, updated_at=? WHERE item_id=?",
                               (*fields.values(), OPEN, now, item_id))
                else:
                    if "title" not in fields:
                        raise WorkItemError("A new work item needs a title.")
                    owner = self._keeper(db)[1]
                    count = db.execute("SELECT COUNT(*) FROM work_items WHERE state=? AND owner=?", (OPEN, owner)).fetchone()[0]
                    if count >= MAX_OPEN_ITEMS:
                        raise WorkItemError(f"{count} work items are open. Close the ones that are over first.")
                    item_id = f"w-{uuid.uuid4().hex[:8]}"
                    db.execute("INSERT INTO work_items(item_id, title, goal, progress, waiting, deliverables, state, created_at, "
                               "updated_at, owner) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (item_id, fields["title"], fields.get("goal", ""), fields.get("progress", ""),
                                fields.get("waiting", ""), fields.get("deliverables", "[]"), OPEN, now, now, owner))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return self.get(item_id)

    def close(self, item_id: str, outcome: str, progress: str = "") -> dict:
        """End an item. One with a task still being done, or a result nobody checked, is not done."""
        if outcome not in {DONE, DROPPED}:
            raise WorkItemError(f"outcome must be {DONE} or {DROPPED}.")
        note = _text("progress", progress, MAX_FIELD)
        now = self.clock()
        with closing(self._connect()) as db, db:
            # Serialize the check and the close with PeerLink.send in either order.
            db.execute("BEGIN IMMEDIATE")
            item = self._row(db, self._open(db, item_id), thread=self._keeper(db)[0])
            unfinished = [task for task in item["tasks"] if task["state"] not in SETTLED]
            if unfinished:
                names = "; ".join(f"{task['task_id']} ({task['state']})" for task in unfinished)
                raise WorkItemError(f"Its tasks are not closed yet: {names}. Accept, send back or cancel them first.")
            db.execute("UPDATE work_items SET state=?, waiting='', progress=CASE WHEN ?='' THEN progress ELSE ? END, "
                       "closed_at=?, updated_at=? WHERE item_id=?", (outcome, note, note, now, now, item["item_id"]))
        return self.get(item["item_id"])

    def task_destination(self, item_id: str) -> str:
        with closing(self._connect()) as db:
            return require_open_item(db, item_id, self._keeper(db)[1])

    def get(self, item_id: str) -> dict:
        with closing(self._connect()) as db:
            return self._row(db, self._open(db, item_id), thread=self._keeper(db)[0])

    def goals(self, item_ids: list[str]) -> dict[str, str]:
        """What each of these items is for, in a line."""
        found = {}
        with closing(self._connect()) as db:
            owner = self._keeper(db)[1]
            for item_id in {i for i in item_ids if i}:
                row = db.execute("SELECT title, goal FROM work_items WHERE item_id=? AND owner=?", (item_id, owner)).fetchone()
                if row is not None:
                    found[item_id] = f"{row['title']}. {row['goal']}".strip() if row["goal"] else row["title"]
        return found

    def closed(self, item_id: str = "", *, limit: int = RECENT_CLOSED) -> dict:
        """The items that ended last, newest first, from ``item_id`` on back when given, and how many ended before those."""
        with closing(self._connect()) as db:
            thread, owner = self._keeper(db)
            return self._closed(db, thread, owner, limit, self._open(db, item_id) if item_id else None)

    def _closed(self, db: sqlite3.Connection, thread: Conversation | None, owner: str, limit: int = RECENT_CLOSED,
                start: sqlite3.Row | None = None) -> dict:
        where, values = "state!=? AND owner=?", [OPEN, owner]
        if start is not None:
            where, values = f"{where} AND (closed_at, item_id)<=(?, ?)", [*values, start["closed_at"], start["item_id"]]
        rows = db.execute(f"SELECT *, COUNT(*) OVER () AS matching FROM work_items WHERE {where} "
                          "ORDER BY closed_at DESC, item_id DESC LIMIT ?", (*values, limit)).fetchall()
        return {"closed": [self._row(db, row, thread=thread) for row in rows],
                "earlier": rows[0]["matching"] - len(rows) if rows else 0}

    def overview(self, requester: str) -> dict:
        """Open items, those waiting for the user first; recently closed ones; and tasks that belong to none of these
        and are not closed, which ``requester`` handed out, or the thread it is a reply version of. An open task given
        out in another version says so: only there can its result be accepted or sent back."""
        with closing(self._connect()) as db:
            thread, owner = self._keeper(db)
            asked, values = (Conversation.ASKED, thread.values) if thread else ("t.requester=:requester", {"requester": requester})
            rows = db.execute("SELECT * FROM work_items WHERE state=? AND owner=? ORDER BY waiting='' , updated_at DESC",
                              (OPEN, owner)).fetchall()
            loose = db.execute(self._TASKS + f"WHERE {asked} AND t.item_id NOT IN (SELECT item_id FROM work_items "
                               "WHERE owner=:owner) AND (t.state NOT IN "
                               "('completed', 'failed', 'canceled', 'rejected') OR t.state='completed' AND t.accepted_at IS NULL) "
                               "ORDER BY t.updated_at DESC", {**values, "owner": owner}).fetchall()
            return {"items": [self._row(db, row, requester, thread) for row in rows],
                    **self._closed(db, thread, owner),
                    "tasks": [self._task(row, requester, thread) for row in loose]}

    _TASKS = ("SELECT t.*, p.conversation, p.workspace, p.agent, p.agent_read_only, p.status, p.heartbeat_at, "
              "(SELECT note FROM peer_messages m WHERE m.task_id=t.task_id ORDER BY m.seq DESC LIMIT 1) AS note "
              "FROM peer_tasks t LEFT JOIN peers p ON p.peer_id=t.assignee ")

    def _row(self, db: sqlite3.Connection, row: sqlite3.Row, requester: str = "", thread: Conversation | None = None) -> dict:
        # What another thread handed out for it is not this one's to settle.
        asked, values = (f"AND {Conversation.ASKED} ", thread.values) if thread else ("", {})
        tasks = db.execute(self._TASKS + f"WHERE t.item_id=:item {asked}ORDER BY t.created_at",
                           {**values, "item": row["item_id"]}).fetchall()
        return {"item_id": row["item_id"], "title": row["title"], "goal": row["goal"], "progress": row["progress"],
                "waiting": row["waiting"], "deliverables": json.loads(row["deliverables"]), "state": row["state"],
                **({"closed_on": f"{datetime.fromtimestamp(row['closed_at'], user_zone()):%Y-%m-%d}"} if row["closed_at"] else {}),
                "updated_at": row["updated_at"], "tasks": [self._task(task, requester, thread) for task in tasks]}

    def _task(self, row: sqlite3.Row, requester: str = "", thread: Conversation | None = None) -> dict:
        state = row["state"]
        if state == "completed":
            state = "accepted" if row["accepted_at"] is not None else "to-check"
        elif state == "input-required" and row["note"] == STOPPED:
            state = STOPPED
        online = (row["heartbeat_at"] or 0) >= self.clock() - ONLINE_SECONDS
        return {"task_id": row["task_id"], "title": row["title"], "state": state, "with": row["assignee_name"],
                "session": row["conversation"] or row["assignee"].split(":", 1)[-1], "workspace": row["workspace"] or "",
                "session_status": row["status"] if online else "closed", "review": row["review"],
                "agent": row["agent"] or "", **agent_access(row), "updated_at": row["updated_at"],
                **(reference(row) if row["requester"] == requester and state not in SETTLED else {}),
                **({"other_version": True} if thread and requester not in {"", row["requester"]}
                   and row["requester"] in thread and state not in SETTLED else {})}
