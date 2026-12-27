"""Versioned handoffs in the local mailbox. All writes use PeerLink's BEGIN IMMEDIATE transaction."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

TASK_COLUMNS = {
    "versioned": "INTEGER NOT NULL DEFAULT 0",  # old tasks keep the protocol they began with
    "requirements": "INTEGER NOT NULL DEFAULT 0",
    "revision": "INTEGER NOT NULL DEFAULT 0",
    "current_delivery": "TEXT NOT NULL DEFAULT ''",
    "workdir": "TEXT NOT NULL DEFAULT ''",
    "work_branch": "TEXT NOT NULL DEFAULT ''",
    "item_owner": "TEXT NOT NULL DEFAULT ''",
    "original_request": "TEXT NOT NULL DEFAULT ''",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS peer_deliveries(
    delivery_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, requirements INTEGER NOT NULL, revision INTEGER NOT NULL,
    first_seq INTEGER NOT NULL, last_seq INTEGER NOT NULL UNIQUE, submitted_at REAL NOT NULL,
    worker TEXT NOT NULL, agent TEXT NOT NULL, model TEXT NOT NULL, workspace TEXT NOT NULL, branch TEXT NOT NULL,
    item TEXT NOT NULL, goal TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS deliveries_task ON peer_deliveries(task_id,last_seq);
CREATE INDEX IF NOT EXISTS peer_messages_task ON peer_messages(task_id,seq);
CREATE TABLE IF NOT EXISTS peer_decisions(
    delivery_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, requester TEXT NOT NULL, requirements INTEGER NOT NULL,
    revision INTEGER NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL, message_id TEXT, decided_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS peer_operations(
    actor TEXT NOT NULL, operation_id TEXT NOT NULL, task_id TEXT NOT NULL, version TEXT NOT NULL,
    action TEXT NOT NULL, body TEXT NOT NULL, receipt TEXT NOT NULL, pending INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(actor,operation_id)
);
CREATE INDEX IF NOT EXISTS peer_operations_waiting ON peer_operations(actor,pending);
CREATE TABLE IF NOT EXISTS peer_attempts(
    attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, delivery_id TEXT, requirements INTEGER NOT NULL,
    first_seq INTEGER NOT NULL, started_at REAL NOT NULL, finished_at REAL, status TEXT NOT NULL,
    seconds REAL, cost REAL, currency TEXT, denials TEXT NOT NULL DEFAULT '[]', recovery TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL, agent TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS attempts_task ON peer_attempts(task_id,first_seq);
"""

# Old processes have their own SQLite connections. Do not depend on a Python function or a TEMP trigger.
# A legacy post inserts its message and changes the task in one transaction. Abort that transaction's
# update if it didn't advance the protocol or doesn't have the corresponding decision/delivery.
READ_GUARD = """
CREATE TRIGGER IF NOT EXISTS peer_read_guard BEFORE UPDATE OF delivered_at ON peer_messages
WHEN NEW.read_generation=OLD.read_generation AND OLD.protocol=1
AND EXISTS(SELECT 1 FROM peer_tasks WHERE task_id=OLD.task_id AND versioned=1)
BEGIN SELECT RAISE(ABORT,'Upgrade Astra to receive this delivery.'); END
"""

MESSAGE_GUARD = """
CREATE TRIGGER IF NOT EXISTS peer_message_guard BEFORE INSERT ON peer_messages
WHEN NEW.protocol=0 AND EXISTS(SELECT 1 FROM peer_tasks WHERE task_id=NEW.task_id AND versioned=1)
BEGIN SELECT RAISE(ABORT,'Upgrade Astra to post on this task.'); END
"""

GUARD = """
CREATE TRIGGER IF NOT EXISTS peer_delivery_guard BEFORE UPDATE OF
    messages,state,accepted_at,review,current_delivery,requirements,versioned ON peer_tasks
WHEN OLD.versioned=1 AND (
    NEW.versioned!=1 OR OLD.accepted_at IS NOT NULL OR
    (NEW.revision!=OLD.revision+1 AND NOT (
        OLD.state!='completed' AND NEW.revision=OLD.revision
        AND (NEW.state IN ('working','input-required') OR (
            OLD.state='submitted' AND NEW.state='submitted' AND NEW.review=OLD.review
            AND NEW.messages=OLD.messages+1
            AND NEW.messages=(SELECT count(*) FROM peer_messages WHERE task_id=OLD.task_id)))
        AND NEW.requirements=OLD.requirements AND NEW.current_delivery=OLD.current_delivery AND NEW.accepted_at IS NULL)) OR
    (OLD.state='completed' AND NOT EXISTS (
        SELECT 1 FROM peer_decisions d WHERE d.delivery_id=OLD.current_delivery AND d.task_id=OLD.task_id
        AND d.revision=OLD.revision AND d.requirements=OLD.requirements AND d.requester=OLD.requester
        AND ((NEW.accepted_at IS NOT NULL AND d.action='accepted' AND NEW.state='completed' AND NEW.review=d.reason)
          OR (NEW.accepted_at IS NULL AND NEW.state='working' AND d.action='returned')
          OR (NEW.accepted_at IS NULL AND NEW.state='canceled' AND d.action='canceled')))) OR
    (NEW.state='completed' AND OLD.state!='completed' AND NOT EXISTS (
        SELECT 1 FROM peer_deliveries d JOIN peer_messages m ON m.message_id=d.delivery_id
        WHERE d.delivery_id=NEW.current_delivery AND d.task_id=OLD.task_id AND d.requirements=OLD.requirements
        AND m.sender=OLD.assignee AND m.recipient=OLD.requester AND m.state='completed' AND m.task_id=OLD.task_id))
)
BEGIN SELECT RAISE(ABORT,'This task needs a delivery-aware Astra. Refresh before deciding.'); END
"""


class PeerError(ValueError):
    """A request the mailbox refuses; the message is written for the model to act on."""


def version(task: sqlite3.Row | dict) -> str:
    """One copyable reference. It is a precondition, never authority to act as the requester."""
    if "versioned" not in task.keys() or not task["versioned"]:
        return ""
    return f"{task['task_id']}#{task['requirements']}.{task['revision']}.{task['current_delivery'] or '-'}"


def reference(task: sqlite3.Row) -> dict:
    return {"version": version(task)} if task["versioned"] else {}


def check(task: sqlite3.Row, expected: str) -> None:
    if version(task) != expected:
        raise PeerError("This task or delivery changed. Read peer_list and the actual report again. "
                        "Use its exact version as task_id. Do not repeat an earlier decision.")


@dataclass(frozen=True)
class Operation:
    task_id: str
    version: str
    action: str
    text: str
    operation_id: str = ""

    @property
    def key(self) -> str:
        # A model may use the same frozen schema as before. A revision admits one such operation.
        return self.operation_id or f"{self.version}/{self.action}"

    def replay(self, db: sqlite3.Connection, actor: str) -> dict | None:
        if not self.version:
            if self.operation_id:
                raise PeerError("A version is required with an operation ID.")
            return None
        if not isinstance(self.key, str) or len(self.key) > 256 or len(self.version) > 200:
            raise PeerError("Invalid delivery reference.")
        row = db.execute("SELECT * FROM peer_operations WHERE actor=? AND operation_id=?", (actor, self.key)).fetchone()
        if row is None:
            return None
        if (row["task_id"], row["version"], row["action"], row["body"]) != (
                self.task_id, self.version, self.action, self.text):
            if not self.operation_id:
                raise PeerError("This version was already used. Read peer_list and check the latest instructions "
                                "and report. Use the new version as task_id for any further action.")
            raise PeerError("This operation was already recorded with different arguments.")
        return json.loads(row["receipt"])

    def save(self, db: sqlite3.Connection, actor: str, result: dict, *, pending: bool = False) -> dict:
        if self.version:
            db.execute("INSERT INTO peer_operations(actor,operation_id,task_id,version,action,body,receipt,pending) "
                       "VALUES (?,?,?,?,?,?,?,?)", (actor, self.key, self.task_id, self.version, self.action,
                                                    self.text, json.dumps(result), int(pending)))
        return result


def decide(db: sqlite3.Connection, task: sqlite3.Row, action: str, reason: str, now: float,
           message_id: str | None = None) -> None:
    if not task["versioned"]:
        return
    if not task["current_delivery"] or task["accepted_at"] is not None or task["state"] != "completed":
        raise PeerError("No pending delivery to decide.")
    db.execute("INSERT INTO peer_decisions(delivery_id,task_id,requester,requirements,revision,action,reason,message_id,decided_at) "
               "VALUES (?,?,?,?,?,?,?,?,?)", (task["current_delivery"], task["task_id"], task["requester"],
                                             task["requirements"], task["revision"], action, reason, message_id, now))


def publish(db: sqlite3.Connection, task: sqlite3.Row, message_id: str, seq: int, now: float) -> None:
    """The completed message is the report. Do not copy its body to the ledger."""
    peer = db.execute("SELECT * FROM peers WHERE peer_id=?", (task["assignee"],)).fetchone()
    if peer is None or (task["workdir"] and task["workdir"] != peer["workspace"]):
        raise PeerError("The work folder changed. Check the task before reporting.")
    item = None
    if task["item_id"]:
        item = db.execute("SELECT title,goal FROM work_items WHERE item_id=? AND owner=?",
                          (task["item_id"], task["item_owner"])).fetchone()
    start = db.execute("SELECT min(seq) FROM peer_messages WHERE task_id=? AND seq > "
                       "(SELECT coalesce(max(last_seq),0) FROM peer_deliveries WHERE task_id=?)",
                       (task["task_id"], task["task_id"])).fetchone()[0]
    db.execute("INSERT INTO peer_deliveries(delivery_id,task_id,requirements,revision,first_seq,last_seq,submitted_at,"
               "worker,agent,model,workspace,branch,item,goal) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (message_id, task["task_id"], task["requirements"], task["revision"] + 1, start, seq, now,
                peer["name"], peer["agent"], peer["model"], peer["workspace"], task["work_branch"],
                item["title"] if item else "", item["goal"] if item else ""))
    db.execute("UPDATE peer_attempts SET delivery_id=? WHERE task_id=? AND delivery_id IS NULL AND first_seq>=? "
               "AND first_seq<=? AND status IN ('continued','completed')", (message_id, task["task_id"], start, seq))


def post(db: sqlite3.Connection, task: sqlite3.Row, message_id: str, seq: int, sender: str, state: str | None,
         body: str, now: float) -> None:
    """Advance the task, and any corresponding delivery, as part of the mailbox post."""
    guarded = task["versioned"]
    if guarded and task["state"] == "completed":
        decide(db, task, "canceled" if state == "canceled" else "returned", body, now, message_id)
    if guarded and state == "completed":
        publish(db, task, message_id, seq, now)
    # Starting, reporting progress and stopping do not replace instructions or a deliverable.
    # In particular, reopening a stopped worker must preserve the reference the requester saw.
    instruction = sender == task["requester"] and state != "canceled"
    advances = instruction or state in ("completed", "failed", "canceled", "rejected")
    changed = db.execute(
        "UPDATE peer_tasks SET messages=messages+1,updated_at=?,state=COALESCE(?,state),revision=revision+?,"
        "requirements=requirements+?,current_delivery=? WHERE task_id=? AND revision=?",
        (now, state, int(advances), int(instruction),
         message_id if state == "completed" and guarded else "", task["task_id"], task["revision"]))
    if changed.rowcount != 1:
        raise PeerError("Task changed before posting.")
    if guarded:
        db.execute("UPDATE peer_operations SET pending=0 WHERE task_id=? AND pending=1", (task["task_id"],))
        if state in ("canceled", "input-required", "failed", "rejected"):
            db.execute("UPDATE peer_attempts SET status=?,finished_at=? WHERE task_id=? "
                       "AND (status='running' OR (status='unconfirmed' AND ?!='input-required'))",
                       ("canceled" if state == "canceled" else "interrupted", now, task["task_id"], state))


@dataclass(frozen=True)
class Attempt:
    id: str
    seconds: float | None
    cost: float | None
    denials: tuple[str, ...]

    def finish(self, db: sqlite3.Connection, task: sqlite3.Row, status: str, now: float) -> None:
        from .activity_store import _redact_text
        denied = [_redact_text(" ".join(s.split()))[:160] for s in self.denials[:10]]
        changed = db.execute(
            "UPDATE peer_attempts SET finished_at=?, status=?,seconds=?,cost=?,currency=?,denials=? "
            "WHERE task_id=? AND attempt_id=? AND status IN ('running','unconfirmed') AND (requirements=? OR ?!='completed')",
            (now, status, self.seconds, self.cost, "USD" if self.cost is not None else None, json.dumps(denied),
             task["task_id"], self.id, task["requirements"], status))
        if not changed.rowcount:
            raise PeerError("The run is no longer current. Check its result before continuing.")
