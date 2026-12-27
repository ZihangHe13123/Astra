"""Durable task, step, checkpoint, and event storage.

The task database is an execution journal beside the existing conversation
store. It never replaces session history; it makes long-running turns
observable and prevents known tool results from being replayed after restart.
"""

from __future__ import annotations

from agent.runtime.paths import state_path
from agent.runtime.process_identity import journal_owner, journal_owner_exited
from agent.runtime.session_identity import session_key
from agent.runtime.session_records import task_checkpoint_owner
from agent.runtime.sqlite_wal import enable_wal
from agent.runtime.utf8_text import utf8_text

import hashlib
import json
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


TERMINAL_TASK_STATUSES = {"completed", "failed", "cancelled", "done_verified"}
RESUMABLE_TASK_STATUSES = {"interrupted", "failed", "cancelled"}
BLOCKED_TASK_STATUSES = {"blocked_on_user", "waiting_external"}
SCHEDULED_TASK_STATUSES = {"scheduled"}
NON_RUNNING_ACTIVE_STATUSES = BLOCKED_TASK_STATUSES | SCHEDULED_TASK_STATUSES

# Session goal mode: one live goal per session, verified round by round.
GOAL_ACTIVE_STATUSES = {"active", "paused"}
GOAL_TERMINAL_STATUSES = {"completed", "cleared", "exhausted"}
GOAL_STATUSES = GOAL_ACTIVE_STATUSES | GOAL_TERMINAL_STATUSES

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    # Escape after serialization. Decoding restores the actual path, while a
    # literal backslash remains distinct in the durable execution key.
    return utf8_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _loads(value: str | None, fallback: Any = None) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return fallback


def tool_outcome(step: dict) -> dict:
    """Small, text-free receipt. A completed RPC can report a failed command."""
    result = step.get("output")
    # Older journals can retain a preceding attempt's output even after
    # crash recovery has closed the new attempt with an unknown outcome.
    result = result if step["finished_at"] and step["status"] != "unknown" and isinstance(result, dict) else {}
    receipt = {"attempt": step["attempt"], "status": step["status"], "started_at": step["started_at"],
               "finished_at": step["finished_at"]}
    execution = result.get("execution")
    if isinstance(execution, dict):
        if type(execution.get("exit_code")) is int:
            receipt["exit_code"] = execution["exit_code"]
        if execution.get("status") in ("completed", "cancelled", "timed_out", "running", "interrupted", "unknown"):
            receipt["execution_status"] = execution["status"]
    receipt["outcome"] = step["status"]
    if result.get("not_executed"):
        receipt["outcome"] = "not_started"
    elif receipt.get("execution_status") in ("cancelled", "timed_out", "running", "interrupted", "unknown"):
        receipt["outcome"] = receipt["execution_status"]
    elif receipt.get("exit_code"):
        receipt["outcome"] = "failed"
    # Event.code also carries the command for some successful tools. Never copy that fallback.
    if step["status"] == "failed":
        args = step.get("input") or {}
        code = result.get("code")
        if not code or not isinstance(args, dict) or code in (args.get("command"), args.get("code")):
            code = result.get("error_type")
        if isinstance(code, str) and len(code) <= 64 and code.isascii() and code.isidentifier():
            receipt["error_code"] = code
    return receipt


def task_db_path() -> Path:
    override = os.getenv("AGENT_TASK_DB", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return state_path("tasks.db")


class TaskSessionMismatch(ValueError):
    """A task was recorded for a different conversation or session directory."""


def task_session_key(row: sqlite3.Row) -> str:
    return row["session_path_key"] or task_checkpoint_owner(row["checkpoint_json"])[1]


def preserve_delegate_writer(db: sqlite3.Connection, run_id: str) -> None:
    """Pin legacy notices to their writer before changing a task or team owner."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='delegate_notifications'").fetchone():
        return
    # New notices already identify their writer. Old ones inherited the
    # backend of their owner task, which can change independently of them.
    db.execute(
        """UPDATE delegate_notifications
           SET payload_json=json_insert(payload_json, '$._writer_process',
               (SELECT owner_process FROM task_runs WHERE id=delegate_notifications.owner_task_id))
           WHERE owner_task_id=? AND status IN ('running','idle') AND delivered=0
             AND json_valid(payload_json)""", (run_id,),
    )


@dataclass(frozen=True)
class ToolClaim:
    action: str  # execute | cached | uncertain
    step_id: str
    output: dict[str, Any] | None = None


class TaskStore:
    def __init__(
        self,
        path: str | Path | None = None,
        *,
        busy_timeout_ms: int = 10_000,
    ):
        self.path = Path(path) if path is not None else task_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._busy_timeout_ms = max(1, int(busy_timeout_ms))
        self._lock = threading.RLock()
        self._initialize()

    @contextmanager
    def keep_open(self) -> Iterator[None]:
        """Keep the WAL open for an interactive session. Business transactions own their connections."""
        with ExitStack() as lifetime:
            try:
                uri = self.path.absolute().as_uri() + "?mode=rw"
                db = lifetime.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=0)))
                # Reading the schema attaches the WAL. Finishing the statement releases its read snapshot.
                db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").close()
            except sqlite3.Error as exc:
                lifetime.close()
                logging.getLogger(__name__).warning("Could not keep task journal open: %s", exc)
            yield

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=self._busy_timeout_ms / 1000)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
            # A tool may act as soon as its claim commits, while another process still holds the WAL open.
            # Pin at least FULL on this connection, including across initialization's switch to WAL.
            synchronous = connection.execute("PRAGMA main.synchronous").fetchone()[0]
            connection.execute(f"PRAGMA main.synchronous = {max(2, synchronous)}")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._lock, self._connection() as db:
            enable_wal(db)
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS task_runs (
                    id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL UNIQUE,
                    parent_id TEXT REFERENCES task_runs(id),
                    session_id TEXT NOT NULL DEFAULT '',
                    input_text TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    error TEXT NOT NULL DEFAULT '',
                    checkpoint_json TEXT NOT NULL DEFAULT '{}',
                    resume_count INTEGER NOT NULL DEFAULT 0,
                    last_event_seq INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                );
                CREATE TABLE IF NOT EXISTS steps (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES task_runs(id) ON DELETE CASCADE,
                    step_key TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    risk TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 1,
                    input_hash TEXT NOT NULL DEFAULT '',
                    input_json TEXT NOT NULL DEFAULT '{}',
                    output_json TEXT,
                    error TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    UNIQUE(run_id, step_key)
                );
                CREATE TABLE IF NOT EXISTS task_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL REFERENCES task_runs(id) ON DELETE CASCADE,
                    step_id TEXT REFERENCES steps(id) ON DELETE SET NULL,
                    seq INTEGER NOT NULL,
                    event_key TEXT NOT NULL,
                    type TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    UNIQUE(run_id, seq),
                    UNIQUE(run_id, event_key)
                );
                CREATE INDEX IF NOT EXISTS idx_task_runs_status_updated
                    ON task_runs(status, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_steps_run_ordinal
                    ON steps(run_id, ordinal);
                CREATE TABLE IF NOT EXISTS session_goals (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    criteria TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    round INTEGER NOT NULL DEFAULT 0,
                    max_rounds INTEGER NOT NULL DEFAULT 20,
                    last_verdict_json TEXT NOT NULL DEFAULT '{}',
                    history_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_session_goals_session
                    ON session_goals(session_id, updated_at DESC);
                """
            )
            db.execute("BEGIN IMMEDIATE")
            if "model_call_id" not in {row["name"] for row in db.execute("PRAGMA table_info(steps)")}:
                db.execute("ALTER TABLE steps ADD COLUMN model_call_id TEXT")
            goal_columns = {row["name"] for row in db.execute("PRAGMA table_info(session_goals)")}
            for name, default in (("checks_json", "[]"), ("workspace", ""), ("check_receipts_json", "[]"), ("check_token", "")):
                if name not in goal_columns:
                    db.execute(f"ALTER TABLE session_goals ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'")
            columns = {str(row["name"]) for row in db.execute("PRAGMA table_info(task_runs)")}
            if "session_path_key" not in columns:
                db.execute("ALTER TABLE task_runs ADD COLUMN session_path_key TEXT NOT NULL DEFAULT ''")
            if "owner_process" not in columns:
                db.execute("ALTER TABLE task_runs ADD COLUMN owner_process TEXT NOT NULL DEFAULT ''")
            # Phase 4: task lifecycle columns
            if "block_reason" not in columns:
                db.execute("ALTER TABLE task_runs ADD COLUMN block_reason TEXT NOT NULL DEFAULT ''")
            if "blocked_at" not in columns:
                db.execute("ALTER TABLE task_runs ADD COLUMN blocked_at TEXT")
            if "scheduled_at" not in columns:
                db.execute("ALTER TABLE task_runs ADD COLUMN scheduled_at TEXT")
            if "verification_json" not in columns:
                db.execute("ALTER TABLE task_runs ADD COLUMN verification_json TEXT NOT NULL DEFAULT '{}'")
            if "verified_at" not in columns:
                db.execute("ALTER TABLE task_runs ADD COLUMN verified_at TEXT")
            # Where the request came from: desktop, terminal, or a channel such as weixin.
            if "source" not in columns:
                db.execute("ALTER TABLE task_runs ADD COLUMN source TEXT NOT NULL DEFAULT ''")
            db.execute("DROP INDEX IF EXISTS idx_task_runs_case_updated")
            db.execute("CREATE INDEX IF NOT EXISTS idx_task_runs_status_scheduled ON task_runs(status, scheduled_at)")

    def recover_interrupted(self, *, session_id: str | None = None, session_path: str | Path | None = None) -> int:
        """Mark work left in-flight by a previous process as interrupted/unknown."""
        now = _now()
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            runs = db.execute(
                """SELECT id, owner_process, session_path_key,
                          CASE WHEN session_path_key='' THEN checkpoint_json END AS checkpoint_json
                   FROM task_runs WHERE status IN ('pending','running','cancelling')"""
                + (" AND session_id=?" if session_id is not None else ""),
                (session_id,) if session_id is not None else (),
            ).fetchall()
            if session_path:
                key = session_key(session_path)
                runs = [row for row in runs if task_session_key(row) in ("", key)]
            owners = {row["owner_process"] for row in runs}
            expired = {owner for owner in owners if journal_owner_exited(owner)}
            if "" in owners and session_path and session_id:
                # Only the writer for this session may recover legacy rows
                # without owner stamps. Keep its lease through the transaction.
                from agent.ui.session_ownership import claim_session
                try:
                    lease = claim_session(session_path)
                except OSError:
                    pass
                else:
                    if lease.owns(session_path):
                        expired.add("")
            run_ids = [row["id"] for row in runs if row["owner_process"] in expired]
            if not run_ids:
                return 0
            if session_path and session_id:
                # Minimal uses a separate session file but shares the work task
                # namespace. Defer ambiguous rows while that file has a writer.
                # The write transaction keeps new runs out of this recovery.
                from agent.ui.session_ownership import session_may_be_in_use
                if session_may_be_in_use(Path(session_path).parent / "minimal" / f"{session_id}.json"):
                    return 0
            placeholders = ",".join("?" for _ in run_ids)
            db.execute(
                f"UPDATE steps SET status='unknown', error=?, finished_at=? "
                f"WHERE status='running' AND run_id IN ({placeholders})",
                ["Process ended before step completion could be confirmed", now, *run_ids],
            )
            db.execute(
                f"UPDATE task_runs SET status='interrupted', error=?, updated_at=? "
                f"WHERE id IN ({placeholders})",
                ["Previous process ended before task completion", now, *run_ids],
            )
        for run_id in run_ids:
            self.append_event(run_id, f"recovered:{now}", "task_interrupted", {"reason": "process_restart"})
        return len(run_ids)

    def start_run(
        self,
        request_id: str,
        input_text: str,
        *,
        session_id: str = "",
        session_path: str | Path | None = None,
        model: str = "",
        parent_id: str | None = None,
        source: str = "",
    ) -> dict[str, Any]:
        with self._lock, self._connection() as db:
            existing = db.execute("SELECT * FROM task_runs WHERE request_id=?", (request_id,)).fetchone()
        if existing is not None:
            return self._task_dict(existing)
        now = _now()
        run_id = uuid.uuid4().hex[:12]
        # The journal is written before AgentContext sees the incoming text.
        # Use the same visible escapes, without changing a path used for I/O.
        input_text = utf8_text(input_text)
        with self._lock, self._connection() as db:
            db.execute(
                """INSERT OR IGNORE INTO task_runs
                   (id, request_id, parent_id, session_id, input_text, model, status, created_at, updated_at, source, owner_process, session_path_key)
                   VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)""",
                (run_id, request_id, parent_id, session_id, input_text, model, now, now, source, journal_owner(),
                 session_key(session_path)),
            )
            row = db.execute("SELECT * FROM task_runs WHERE request_id=?", (request_id,)).fetchone()
        assert row is not None
        result = self._task_dict(row)
        self.append_event(result["id"], "task:started", "task_started", {
            "request_id": request_id,
        })
        return result

    def start_step(
        self,
        run_id: str,
        step_key: str,
        kind: str,
        *,
        name: str = "",
        risk: str = "",
        input_value: Any = None,
    ) -> dict[str, Any]:
        now = _now()
        payload = _json(input_value if input_value is not None else {})
        input_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        step_id = uuid.uuid4().hex[:12]
        with self._lock, self._connection() as db:
            # BEGIN IMMEDIATE: ordinal 的“读后写”(MAX+1) 与插入必须在同一
            # 写事务内，否则跨进程并发时两个 step 可能拿到相同 ordinal。
            db.execute("BEGIN IMMEDIATE")
            ordinal = int(db.execute(
                "SELECT COALESCE(MAX(ordinal), 0) + 1 FROM steps WHERE run_id=?", (run_id,)
            ).fetchone()[0])
            db.execute(
                """INSERT OR IGNORE INTO steps
                   (id, run_id, step_key, ordinal, kind, name, risk, status, input_hash, input_json, started_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)""",
                (step_id, run_id, step_key, ordinal, kind, name, risk, input_hash, payload, now),
            )
            row = db.execute(
                "SELECT * FROM steps WHERE run_id=? AND step_key=?", (run_id, step_key)
            ).fetchone()
        assert row is not None
        result = self._step_dict(row)
        self.append_event(run_id, f"step:{result['id']}:started", "step_started", {
            "step_id": result["id"], "kind": kind, "name": name, "risk": risk,
        }, step_id=result["id"])
        return result

    def claim_tool(
        self,
        run_id: str,
        name: str,
        args: dict[str, Any],
        risk: str,
        invocation_id: str | None = None,
        replay: str = "never",
        rerun_failed: bool = False,
        model_call_id: str | None = None,
    ) -> ToolClaim:
        """Claim one tool step.

        ``rerun_failed`` is for repeatable observations: a failed earlier
        attempt with the same key is run again instead of being answered with
        the old failure, so a transient error can be retried.
        """
        if replay not in {"never", "safe"}:
            raise ValueError(f"invalid tool replay policy: {replay}")
        payload = _json(args)
        digest = hashlib.sha256(f"{name}\0{payload}".encode("utf-8")).hexdigest()
        step_key = f"tool:{name}:{digest}"
        if invocation_id:
            invocation_digest = hashlib.sha256(invocation_id.encode("utf-8")).hexdigest()[:16]
            step_key = f"{step_key}:{invocation_digest}"
        previous = None
        with self._lock, self._connection() as db:
            # 单事务原子 claim：查重 → 创建 running step → 判断执行权。
            # 旧实现把“查重”和“创建”拆在两个事务里，跨进程并发时两个执行者
            # 都可能看到“尚不存在”并各自拿到 execute，重复触发有副作用的工具。
            # BEGIN IMMEDIATE 让后到的执行者等待先到的写事务提交后再查重，
            # 因此只会有一个执行者得到 execute。
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM steps WHERE run_id=? AND step_key=?", (run_id, step_key)
            ).fetchone()
            if existing is not None:
                step = self._step_dict(existing)
                if step["status"] == "completed":
                    return ToolClaim("cached", step["id"], step.get("output"))
                # A not_started step never entered its tool: running it now is
                # its first execution, not a possible duplicate.
                if (step["status"] == "unknown" and replay == "safe") or step["status"] == "not_started" or (
                    rerun_failed and step["status"] == "failed"
                ):
                    now = _now()
                    # Keep the step identity for deduplication, but order this new
                    # attempt after its own model response. Recovery must not
                    # mistake a re-authorized call for one that never started.
                    db.execute(
                        """UPDATE steps SET status='running', attempt=attempt+1,
                           ordinal=(SELECT COALESCE(MAX(ordinal), 0) + 1 FROM steps WHERE run_id=?),
                           output_json=NULL, error='', finished_at=NULL, started_at=?, model_call_id=? WHERE id=?""",
                        (run_id, now, model_call_id, step["id"]),
                    )
                    replay_step_id = str(step["id"])
                    replay_attempt = int(step.get("attempt") or 1) + 1
                    previous = tool_outcome(step)
                elif step["status"] in {"running", "unknown"}:
                    return ToolClaim("uncertain", step["id"])
                else:
                    return ToolClaim("cached", step["id"], step.get("output") or {
                        "output": "", "error": step.get("error") or "Previous tool attempt failed"
                    })
                # Reuse the original durable step identity, but record a new
                # attempt so recovery remains auditable and race-safe.
                step_id = replay_step_id
                event_kind = "step_replayed"
                event_key = f"step:{step_id}:replayed:{replay_attempt}"
            else:
                # 不存在：在同一写事务内创建 running step（含 ordinal 计算）。
                now = _now()
                step_id = uuid.uuid4().hex[:12]
                payload = _json(args)
                input_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                ordinal = int(db.execute(
                    "SELECT COALESCE(MAX(ordinal), 0) + 1 FROM steps WHERE run_id=?", (run_id,)
                ).fetchone()[0])
                db.execute(
                    """INSERT INTO steps
                       (id, run_id, step_key, ordinal, kind, name, risk, status, input_hash, input_json, started_at, model_call_id)
                       VALUES (?, ?, ?, ?, 'tool', ?, ?, 'running', ?, ?, ?, ?)""",
                    (step_id, run_id, step_key, ordinal, name, risk, input_hash, payload, now, model_call_id),
                )
                event_kind = "step_started"
                event_key = f"step:{step_id}:started"
        self.append_event(run_id, event_key, event_kind, {
            "step_id": step_id, "kind": "tool", "name": name, "risk": risk,
            "replay": replay, **({"previous": previous} if previous else {}),
        }, step_id=step_id)
        return ToolClaim("execute", step_id)

    def prior_tool_attempts(self, run_id: str) -> dict[str, list[dict]]:
        with self._lock, self._connection() as db:
            rows = db.execute("""SELECT step_id, payload_json FROM task_events
                                 WHERE run_id=? AND type='step_replayed' AND step_id IS NOT NULL
                                 ORDER BY seq""", (run_id,)).fetchall()
        attempts: dict[str, list[dict]] = {}
        for row in rows:
            previous = _loads(row["payload_json"], {}).get("previous")
            if previous:
                attempts.setdefault(row["step_id"], []).append(previous)
        return attempts

    def skill_review_runs(self, after: int | None = None, *, since="", scope="", library="") -> tuple[int, list[str]]:
        """Read a bounded page of completed turns. Enabling review just takes the tail."""
        with self._lock, self._connection() as db:
            tail = db.execute("SELECT coalesce(max(id),0) FROM task_events").fetchone()[0]
            if after is None or after >= tail:
                return tail, []
            rows = db.execute(
                """SELECT e.id, e.run_id FROM task_events e JOIN task_runs r ON r.id=e.run_id
                   WHERE e.id>? AND e.id<=? AND r.created_at>=?
                   AND e.type IN ('task_completed','task_failed','task_cancelled')
                   AND EXISTS (SELECT 1 FROM steps s WHERE s.run_id=e.run_id AND s.kind='llm'
                       AND json_extract(s.input_json,'$.skill_scope.scope')=?
                       AND json_extract(s.input_json,'$.skill_scope.library')=?)
                   ORDER BY e.id LIMIT 16""", (after, tail, since, scope, library),
            ).fetchall()
        return (rows[-1]["id"] if len(rows) == 16 else tail), list(dict.fromkeys(r["run_id"] for r in rows))

    def tool_step_names(self, run_id: str) -> list[str]:
        """Names of every tool step recorded for a run, in order."""
        with self._lock, self._connection() as db:
            rows = db.execute(
                "SELECT name FROM steps WHERE run_id=? AND kind='tool' ORDER BY ordinal", (run_id,)
            ).fetchall()
        return [str(row["name"] or "") for row in rows]

    def finish_step(
        self,
        step_id: str,
        *,
        status: str = "completed",
        output: Any = None,
        error: str = "",
    ) -> None:
        now = _now()
        error = utf8_text(error)
        with self._lock, self._connection() as db:
            row = db.execute(
                "SELECT run_id FROM steps WHERE id=?",
                (step_id,),
            ).fetchone()
            if row is None:
                return
            db.execute(
                "UPDATE steps SET status=?, output_json=?, error=?, finished_at=? WHERE id=?",
                (status, _json(output) if output is not None else None, error, now, step_id),
            )
            run_id = row["run_id"]
        self.append_event(run_id, f"step:{step_id}:finished", "step_finished", {
            "step_id": step_id, "status": status, "error": error,
        }, step_id=step_id)

    def checkpoint(self, run_id: str, data: dict[str, Any]) -> None:
        now = _now()
        with self._lock, self._connection() as db:
            db.execute(
                "UPDATE task_runs SET checkpoint_json=?, updated_at=? WHERE id=?",
                (_json(data), now, run_id),
            )
        # The replay payload belongs only to the replaceable checkpoint, not
        # the event log (which would retain reasoning after a successful turn).
        event = {k: v for k, v in data.items() if k not in {"assistant", "saved_prefix"}}
        self.append_event(run_id, f"checkpoint:{data.get('iteration', 0)}:{data.get('phase', '')}",
                          "checkpoint", event)

    def finish_run(self, run_id: str, status: str, error: str = "") -> None:
        now = _now()
        error = utf8_text(error)
        finished_at = now if status in TERMINAL_TASK_STATUSES else None
        with self._lock, self._connection() as db:
            if status in {"cancelled", "failed", "interrupted"}:
                # A cancellation may arrive during the durable claim, before
                # its caller receives the step id. Never leave that claim
                # looking active after its owning task has ended.
                db.execute(
                    "UPDATE steps SET status='unknown', error=?, finished_at=? "
                    "WHERE run_id=? AND status='running'",
                    ("Task ended before the step outcome was confirmed", now, run_id),
                )
            db.execute(
                "UPDATE task_runs SET status=?, error=?, updated_at=?, finished_at=? WHERE id=?",
                (status, error, now, finished_at, run_id),
            )
        self.append_event(run_id, f"task:{status}:{now}", f"task_{status}", {"error": error})

    def request_cancel(self, run_id: str) -> bool:
        with self._lock, self._connection() as db:
            row = db.execute("SELECT status FROM task_runs WHERE id=?", (run_id,)).fetchone()
            if row is None or row["status"] in TERMINAL_TASK_STATUSES:
                return False
            db.execute(
                "UPDATE task_runs SET status='cancelling', updated_at=? WHERE id=?", (_now(), run_id)
            )
        self.append_event(run_id, "task:cancel_requested", "cancel_requested", {})
        return True

    def prepare_resume(self, run_id: str, *, session_id: str | None = None,
                       session_path: str | Path | None = None) -> dict[str, Any]:
        now = _now()
        key = session_key(session_path)
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM task_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task: {run_id}")
            recorded = task_session_key(row)
            if ((session_id is not None and row["session_id"] and row["session_id"] != session_id)
                    or (key and recorded and key != recorded)):
                raise TaskSessionMismatch("Task belongs to another session. Switch to it before resuming.")
            if row["status"] not in RESUMABLE_TASK_STATUSES:
                raise ValueError(f"Task {run_id} is {row['status']}; only interrupted/failed/cancelled tasks can resume")
            preserve_delegate_writer(db, run_id)
            # A new checkpoint can replace the only legacy path evidence.
            if key and recorded == key and not row["session_path_key"]:
                db.execute("UPDATE task_runs SET session_path_key=? WHERE id=?", (key, run_id))
            db.execute(
                """UPDATE task_runs SET status='running', error='', updated_at=?, finished_at=NULL,
                   resume_count=resume_count+1, owner_process=? WHERE id=?""",
                (now, journal_owner(), run_id),
            )
        self.append_event(run_id, f"task:resumed:{now}", "task_resumed", {})
        result = self.get_task(run_id)
        assert result is not None
        return result

    # ------------------------------------------------------------------
    # Phase 4: Task lifecycle — block / unblock / schedule / verify
    # ------------------------------------------------------------------

    def block_run(self, run_id: str, reason: str, *, kind: str = "blocked_on_user") -> dict[str, Any]:
        """Transition a running task to a blocked state.

        kind must be 'blocked_on_user' (waiting for user input/decision)
        or 'waiting_external' (waiting for email reply, API callback, etc.).
        """
        if kind not in BLOCKED_TASK_STATUSES:
            raise ValueError(f"Invalid block kind: {kind}; must be one of {BLOCKED_TASK_STATUSES}")
        now = _now()
        with self._lock, self._connection() as db:
            row = db.execute("SELECT status FROM task_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task: {run_id}")
            if row["status"] != "running":
                raise ValueError(f"Task {run_id} is {row['status']}; only running tasks can be blocked")
            db.execute(
                "UPDATE task_runs SET status=?, block_reason=?, blocked_at=?, updated_at=? WHERE id=?",
                (kind, " ".join(str(reason).split())[:500], now, now, run_id),
            )
        self.append_event(run_id, f"task:{kind}:{now}", f"task_{kind}", {"reason": reason})
        result = self.get_task(run_id)
        assert result is not None
        return result

    def unblock_run(self, run_id: str) -> dict[str, Any]:
        """Resume a blocked/scheduled task back to running."""
        now = _now()
        resumable = BLOCKED_TASK_STATUSES | SCHEDULED_TASK_STATUSES
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM task_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task: {run_id}")
            if row["status"] not in resumable:
                raise ValueError(
                    f"Task {run_id} is {row['status']}; only blocked/scheduled tasks can be unblocked"
                )
            preserve_delegate_writer(db, run_id)
            db.execute(
                "UPDATE task_runs SET status='running', block_reason='', blocked_at=NULL, "
                "scheduled_at=NULL, updated_at=?, owner_process=? WHERE id=?",
                (now, journal_owner(), run_id),
            )
        self.append_event(run_id, f"task:unblocked:{now}", "task_unblocked", {})
        result = self.get_task(run_id)
        assert result is not None
        return result

    def schedule_run(self, run_id: str, scheduled_at: str) -> dict[str, Any]:
        """Defer a task to run at a specific time (ISO 8601).

        The task must be running or blocked. It transitions to 'scheduled'
        and can be picked up by a scheduler via due_scheduled_runs().
        """
        now = _now()
        with self._lock, self._connection() as db:
            row = db.execute("SELECT status FROM task_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task: {run_id}")
            if row["status"] not in {"running"} | BLOCKED_TASK_STATUSES:
                raise ValueError(
                    f"Task {run_id} is {row['status']}; only running or blocked tasks can be scheduled"
                )
            db.execute(
                "UPDATE task_runs SET status='scheduled', scheduled_at=?, block_reason='', "
                "blocked_at=NULL, updated_at=? WHERE id=?",
                (scheduled_at, now, run_id),
            )
        self.append_event(run_id, f"task:scheduled:{scheduled_at}", "task_scheduled", {
            "scheduled_at": scheduled_at,
        })
        result = self.get_task(run_id)
        assert result is not None
        return result

    def verify_completion(
        self,
        run_id: str,
        *,
        verifier: str = "",
        evidence: dict[str, Any] | None = None,
        passed: bool = True,
    ) -> dict[str, Any]:
        """Mark a completed task as verified (or reject verification).

        The task must be 'completed'. If passed=True, transitions to
        'done_verified'. If passed=False, reverts to 'running' with the
        verification failure recorded.
        """
        now = _now()
        verification = {
            "verifier": verifier,
            "passed": passed,
            "evidence": evidence or {},
            "verified_at": now,
        }
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM task_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task: {run_id}")
            if row["status"] != "completed":
                raise ValueError(
                    f"Task {run_id} is {row['status']}; only completed tasks can be verified"
                )
            if passed:
                db.execute(
                    "UPDATE task_runs SET status='done_verified', verification_json=?, "
                    "verified_at=?, updated_at=? WHERE id=?",
                    (_json(verification), now, now, run_id),
                )
            else:
                preserve_delegate_writer(db, run_id)
                db.execute(
                    "UPDATE task_runs SET status='running', verification_json=?, "
                    "verified_at=NULL, finished_at=NULL, updated_at=?, owner_process=? WHERE id=?",
                    (_json(verification), now, journal_owner(), run_id),
                )
        event_type = "task_verified" if passed else "task_verification_failed"
        self.append_event(run_id, f"task:verify:{now}", event_type, verification)
        result = self.get_task(run_id)
        assert result is not None
        return result

    def record_verification_contract(self, run_id: str, contract: dict[str, Any]) -> dict[str, Any]:
        """Persist coding evidence without changing the task completion state.

        ``verify_completion`` remains the only API that may transition a task
        to ``done_verified``. This prevents a passing command from becoming a
        task-completion claim by itself.
        """
        payload = dict(contract)
        payload["recorded_at"] = _now()
        now = _now()
        with self._lock, self._connection() as db:
            row = db.execute("SELECT id FROM task_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task: {run_id}")
            db.execute(
                "UPDATE task_runs SET verification_json=?, updated_at=? WHERE id=?",
                (_json(payload), now, run_id),
            )
        self.append_event(run_id, f"verification-contract:{payload['recorded_at']}", "verification_contract", payload)
        result = self.get_task(run_id)
        assert result is not None
        return result

    def blocked_runs(self, *, kind: str = "", limit: int = 20) -> list[dict[str, Any]]:
        """List tasks currently blocked on user or external events."""
        statuses = BLOCKED_TASK_STATUSES if not kind else {kind}
        if not statuses <= BLOCKED_TASK_STATUSES:
            raise ValueError(f"Invalid block kind filter: {kind}")
        placeholders = ",".join("?" for _ in statuses)
        with self._lock, self._connection() as db:
            rows = db.execute(
                f"SELECT * FROM task_runs WHERE status IN ({placeholders}) "
                "ORDER BY blocked_at DESC LIMIT ?",
                (*statuses, max(1, min(limit, 100))),
            ).fetchall()
        return [self._task_dict(row) for row in rows]

    def due_scheduled_runs(self, *, as_of: str = "", limit: int = 20) -> list[dict[str, Any]]:
        """List scheduled tasks whose scheduled_at <= as_of (default: now)."""
        cutoff = as_of or _now()
        with self._lock, self._connection() as db:
            rows = db.execute(
                "SELECT * FROM task_runs WHERE status='scheduled' AND scheduled_at <= ? "
                "ORDER BY scheduled_at ASC LIMIT ?",
                (cutoff, max(1, min(limit, 100))),
            ).fetchall()
        return [self._task_dict(row) for row in rows]

    # ── Session goal mode ──

    @staticmethod
    def _goal_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["last_verdict"] = _loads(result.pop("last_verdict_json", None), {})
        result["history"] = _loads(result.pop("history_json", None), [])
        result.pop("check_token", None)
        result["checks"] = _loads(result.pop("checks_json"), [])
        result["check_receipts"] = _loads(result.pop("check_receipts_json"), [])
        return result

    def set_goal(
        self,
        session_id: str,
        objective: str,
        *,
        criteria: str = "",
        max_rounds: int = 0,
        checks: list[dict] | None = None,
        workspace: Path | None = None,
        replace_gated: bool = False,
    ) -> dict[str, Any]:
        """Set the session goal, replacing any previous unfinished goal.

        A session has one live goal at a time. Setting a new goal clears
        the previous active/paused one and starts round counting from zero.
        """
        text = " ".join(str(objective or "").split())
        if not text:
            raise ValueError("Goal objective must not be empty")
        if len(text) > 2000:
            raise ValueError("Goal objective is too long (max 2000 chars)")
        from .goal_checks import normalize_checks
        normalized = normalize_checks(checks) if checks is not None else []
        if normalized and (workspace is None or not workspace.is_dir()):
            raise ValueError("Executable checks need the active workspace.")
        bound_root = str(workspace.resolve()) if normalized and workspace is not None else ""
        budget = int(max_rounds) if int(max_rounds) > 0 else int(os.getenv("GOAL_MAX_ROUNDS", "20") or 20)
        budget = max(1, min(budget, 50))
        now = _now()
        goal_id = uuid.uuid4().hex[:16]
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not replace_gated and db.execute("SELECT 1 FROM session_goals WHERE session_id=? AND status IN "
                    "('active','paused') AND checks_json != '[]'", (session_id,)).fetchone():
                raise ValueError("This goal has binding checks. Use /goal replace or /goal clear to change it.")
            db.execute(
                "UPDATE session_goals SET status='cleared', updated_at=?, finished_at=? "
                "WHERE session_id=? AND status IN ('active', 'paused')",
                (now, now, session_id),
            )
            db.execute(
                "INSERT INTO session_goals (id, session_id, objective, criteria, status, "
                "round, max_rounds, last_verdict_json, history_json, created_at, updated_at, checks_json, workspace) "
                "VALUES (?, ?, ?, ?, 'active', 0, ?, '{}', '[]', ?, ?, ?, ?)",
                (goal_id, session_id, text, str(criteria or "").strip()[:2000], budget, now, now, _json(normalized), bound_root),
            )
        row = self.get_goal(goal_id)
        assert row is not None
        return row

    def get_goal(self, goal_id: str) -> dict[str, Any] | None:
        with self._lock, self._connection() as db:
            row = db.execute("SELECT * FROM session_goals WHERE id=?", (goal_id,)).fetchone()
        return self._goal_dict(row) if row is not None else None

    def active_goal_for_session(self, session_id: str) -> dict[str, Any] | None:
        """Return the session's live goal (active or paused), if any."""
        with self._lock, self._connection() as db:
            row = db.execute(
                "SELECT * FROM session_goals WHERE session_id=? AND status IN ('active', 'paused') "
                "ORDER BY updated_at DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        return self._goal_dict(row) if row is not None else None

    def _transition_session_goal(self, session_id: str, *, from_status: str, to_status: str,
                                 allow_gated: bool = True) -> dict[str, Any] | None:
        now = _now()
        finished = now if to_status in GOAL_TERMINAL_STATUSES else None
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM session_goals WHERE session_id=? AND status=? "
                "ORDER BY updated_at DESC LIMIT 1",
                (session_id, from_status),
            ).fetchone()
            if row is None:
                return None
            if not allow_gated and row["checks_json"] != "[]":
                raise ValueError("Use /goal clear to remove a goal with binding checks.")
            db.execute(
                "UPDATE session_goals SET status=?, updated_at=?, finished_at=?,check_token='' WHERE id=?",
                (to_status, now, finished, row["id"]),
            )
        return self.get_goal(str(row["id"]))

    def pause_goal(self, session_id: str) -> dict[str, Any] | None:
        """Pause the active session goal; completed rounds and files stay."""
        return self._transition_session_goal(session_id, from_status="active", to_status="paused")

    def resume_goal(self, session_id: str) -> dict[str, Any] | None:
        """Resume a paused session goal."""
        return self._transition_session_goal(session_id, from_status="paused", to_status="active")

    def clear_goal(self, session_id: str, *, allow_gated: bool = False) -> dict[str, Any] | None:
        """Clear the live session goal (active or paused)."""
        goal = self._transition_session_goal(session_id, from_status="active", to_status="cleared", allow_gated=allow_gated)
        if goal is None:
            goal = self._transition_session_goal(session_id, from_status="paused", to_status="cleared", allow_gated=allow_gated)
        return goal

    def begin_goal_checks(self, goal_id: str, *, explicit: bool = False) -> str:
        token = uuid.uuid4().hex
        with self._lock, self._connection() as db:
            # Check and reserve together. An ordinary post-turn hook can be
            # racing a different backend which just saved a timeout receipt.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT check_receipts_json FROM session_goals "
                             "WHERE id=? AND status='active' AND checks_json!='[]'", (goal_id,)).fetchone()
            if row is None:
                return ""
            held = any(r.get("timed_out") for r in _loads(row["check_receipts_json"], []))
            if held and not explicit:
                return ""
            # If the explicit recheck is cancelled, keep the old receipt
            # until a fresh set is saved under the new token.
            db.execute("UPDATE session_goals SET check_token=?,check_receipts_json=? WHERE id=?",
                       (token, row["check_receipts_json"] if held else "[]", goal_id))
        return token

    def save_goal_checks(self, goal_id: str, token: str, receipts: list[dict]) -> bool:
        if not token or not receipts or any(r.get("state") not in {"pending", "passed", "failed"}
                                           or not isinstance(r.get("check"), dict) for r in receipts):
            return False
        with self._lock, self._connection() as db:
            return bool(db.execute("UPDATE session_goals SET check_receipts_json=?,updated_at=? "
                "WHERE id=? AND status='active' AND check_token=? AND checks_json=?",
                (_json(receipts), _now(), goal_id, token, _json([r["check"] for r in receipts]))).rowcount)

    def record_goal_round(self, goal_id: str, verdict: dict[str, Any], *, check_token: str = "") -> dict[str, Any]:
        """Record one verification round and advance the goal state machine.

        met=True completes the goal. Otherwise the round counter advances and
        the goal becomes 'exhausted' once it reaches its max_rounds budget.
        """
        from .goal_verifier import verdict_is_usable
        if not verdict_is_usable(verdict):
            # Defense in depth for callers other than the current backend.
            # Unusable evidence neither completes the goal nor spends a round.
            current = self.get_goal(goal_id)
            if current is None:
                raise KeyError(f"Unknown goal: {goal_id}")
            return current
        now = _now()
        met = bool(verdict.get("met"))
        entry = {
            "at": now,
            "met": met,
            "evidence": str(verdict.get("evidence") or "")[:1000],
            "next_step": str(verdict.get("next_step") or "")[:1000],
        }
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM session_goals WHERE id=?", (goal_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown goal: {goal_id}")
            if row["status"] != "active":
                raise ValueError(f"Goal {goal_id} is {row['status']}; only active goals log rounds")
            if row["checks_json"] != "[]":
                receipts = _loads(row["check_receipts_json"], [])
                states = {r["state"] for r in receipts}
                if (not check_token or check_token != row["check_token"] or not states
                        or any(r.get("timed_out") for r in receipts)
                        or (met and states != {"passed"}) or (not met and "failed" not in states and "pending" in states)):
                    return self._goal_dict(row)
                entry["checks"] = receipts
            round_no = int(row["round"]) + 1
            entry["round"] = round_no
            history = _loads(row["history_json"], [])
            if not isinstance(history, list):
                history = []
            history.append(entry)
            history = history[-20:]
            if met:
                status, finished = "completed", now
            elif round_no >= int(row["max_rounds"]):
                status, finished = "exhausted", now
            else:
                status, finished = "active", None
            db.execute(
                "UPDATE session_goals SET round=?, status=?, last_verdict_json=?, history_json=?, "
                "updated_at=?, finished_at=?,check_token='' WHERE id=?",
                (round_no, status, _json({**entry, "verifier": str(verdict.get("verifier") or "")}),
                 _json(history), now, finished, goal_id),
            )
        result = self.get_goal(goal_id)
        assert result is not None
        return result

    def format_goal_status(self, session_id: str) -> str:
        """Human-readable goal status for commands and tool output."""
        goal = self.active_goal_for_session(session_id)
        if goal is None:
            return "No active session goal. Set one with /goal <objective> or the goal tool."
        lines = [
            f"Goal [{goal['status']}] round {goal['round']}/{goal['max_rounds']}",
            f"Objective: {goal['objective']}",
        ]
        if goal.get("criteria"):
            lines.append(f"Criteria: {goal['criteria']}")
        if goal.get("checks"):
            from .goal_checks import label, receipt_lines
            lines.append(f"Acceptance workspace: {goal['workspace']}")
            receipts = goal["check_receipts"]
            lines.append(receipt_lines(receipts) if receipts else "\n".join("[unchecked] " + label(c) for c in goal["checks"]))
        verdict = goal.get("last_verdict") or {}
        if verdict:
            lines.append(
                f"Last verdict: {'MET' if verdict.get('met') else 'not met'}"
                + (f" — next: {verdict['next_step']}" if verdict.get("next_step") else "")
            )
        return "\n".join(lines)

    def format_goal_history(self, session_id: str) -> str:
        from .goal_checks import receipt_lines
        pair = self.get_goal_history(session_id)
        if pair is None:
            return "No live goal. Set one with the goal tool (action=set)."
        goal, history = pair
        pending = ("\n" + receipt_lines(goal["check_receipts"])) if goal.get("check_receipts") else ""
        if not history:
            return (
                f"Goal [{goal['status']}] round {goal['round']}/{goal['max_rounds']} has "
                f"no verification rounds yet: {goal['objective']}{pending}"
            )
        total = int(goal.get("round") or 0)
        lines = [
            f"Goal [{goal['status']}] history — "
            + (
                # Only the newest rounds are stored; say so instead of presenting them as all.
                f"the last {len(history)} of {total} verification rounds (earlier ones are not kept): "
                if total > len(history) else f"{len(history)} verification round(s): "
            )
            + f"{goal['objective']}"
        ]
        for entry in history:
            round_no = entry.get("round", "?")
            mark = "MET" if entry.get("met") else "not met"
            evidence = str(entry.get("evidence") or "(none)").strip()
            line = f"round {round_no}: {mark} — evidence: {evidence}"
            next_step = str(entry.get("next_step") or "").strip()
            if next_step:
                line += f" | next: {next_step}"
            lines.append(line)
            if entry.get("checks"):
                lines.append(receipt_lines(entry["checks"]))
        if pending and goal["check_receipts"] != history[-1].get("checks"):
            lines.append(pending.lstrip())
        return "\n".join(lines)

    def get_goal_history(self, session_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        """Return the session's goal plus its verification rounds, oldest first.

        Prefers the live goal (active or paused); falls back to the most
        recently updated goal so history stays visible after completion or
        exhaustion. Returns None when the session has never set a goal.
        """
        goal = self.active_goal_for_session(session_id)
        if goal is None:
            with self._lock, self._connection() as db:
                row = db.execute(
                    "SELECT * FROM session_goals WHERE session_id=? "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
            goal = self._goal_dict(row) if row is not None else None
        if goal is None:
            return None
        return goal, list(goal.get("history") or [])

    def append_event(
        self,
        run_id: str,
        event_key: str,
        event_type: str,
        payload: Any,
        *,
        step_id: str | None = None,
    ) -> int:
        now = _now()
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT seq FROM task_events WHERE run_id=? AND event_key=?", (run_id, event_key)
            ).fetchone()
            if existing is not None:
                return int(existing["seq"])
            row = db.execute("SELECT last_event_seq FROM task_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown task: {run_id}")
            seq = int(row["last_event_seq"]) + 1
            db.execute(
                """INSERT INTO task_events
                   (run_id, step_id, seq, event_key, type, payload_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (run_id, step_id, seq, event_key, event_type, _json(payload), now),
            )
            db.execute(
                "UPDATE task_runs SET last_event_seq=?, updated_at=? WHERE id=?", (seq, now, run_id)
            )
            return seq

    def get_task(self, run_id: str) -> dict[str, Any] | None:
        with self._lock, self._connection() as db:
            row = db.execute("SELECT * FROM task_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return None
            steps = db.execute(
                "SELECT * FROM steps WHERE run_id=? ORDER BY ordinal", (run_id,)
            ).fetchall()
        result = self._task_dict(row)
        result["steps"] = [self._step_dict(step) for step in steps]
        return result

    def list_tasks(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, self._connection() as db:
            rows = db.execute(
                """SELECT task_runs.*,
                   (SELECT COUNT(*) FROM steps WHERE steps.run_id=task_runs.id) AS step_count
                   FROM task_runs ORDER BY updated_at DESC LIMIT ?""",
                (max(1, min(limit, 100)),),
            ).fetchall()
        return [self._task_dict(row) | {"step_count": int(row["step_count"])} for row in rows]

    def recent_tool_results(self, session_id: str, limit: int = 100) -> list[dict[str, Any]]:
        """Read completed tool events for one session, in completion order."""
        with self._lock, self._connection() as db:
            rows = db.execute(
                """SELECT s.output_json FROM steps s
                   JOIN task_runs t ON t.id=s.run_id
                   WHERE t.session_id=? AND s.kind='tool'
                     AND s.status IN ('completed', 'failed') AND s.output_json IS NOT NULL
                   ORDER BY s.finished_at DESC, s.rowid DESC LIMIT ?""",
                (str(session_id), max(1, min(limit, 100))),
            ).fetchall()
        results = [_loads(row["output_json"], {}) for row in reversed(rows)]
        return [result for result in results if isinstance(result, dict) and result.get("type") == "tool_result"]

    def last_started_task_id(self, session_id: str) -> str | None:
        """Cancellation also touches updated_at. Only starts and resumes select work."""
        with self._lock, self._connection() as db:
            row = db.execute(
                """SELECT e.run_id FROM task_events e JOIN task_runs t ON t.id=e.run_id
                   WHERE t.session_id=? AND e.type IN ('task_started', 'task_resumed')
                   ORDER BY e.id DESC LIMIT 1""",
                (session_id,),
            ).fetchone()
        return row["run_id"] if row else None

    def latest_task_for_session(
        self,
        session_id: str,
        *,
        session_path: str | Path | None = None,
        statuses: tuple[str, ...] = (
            "running", "cancelling", "interrupted",
            "blocked_on_user", "waiting_external", "scheduled",
        ),
    ) -> dict[str, Any] | None:
        """Return the newest relevant task for a session, including its steps."""
        if not statuses:
            return None
        placeholders = ",".join("?" for _ in statuses)
        key = session_key(session_path)
        with self._lock, self._connection() as db:
            params = [str(session_id), *statuses]
            by_path = ""
            if key:
                db.create_function("checkpoint_matches", 1,
                                   lambda raw: task_checkpoint_owner(raw)[1] in ("", key), deterministic=True)
                by_path = " AND (session_path_key=? OR (session_path_key='' AND checkpoint_matches(checkpoint_json)))"
                params.append(key)
            row = db.execute(
                f"SELECT id FROM task_runs WHERE session_id=? AND status IN ({placeholders})"
                + by_path + " ORDER BY updated_at DESC LIMIT 1", params,
            ).fetchone()
        return self.get_task(str(row["id"])) if row else None

    @staticmethod
    def _task_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        # Existing databases may retain the removed Case compatibility column.
        result.pop("case_id", None)
        result.pop("owner_process", None)
        result.pop("session_path_key", None)
        result["checkpoint"] = _loads(result.pop("checkpoint_json", None), {})
        result["verification"] = _loads(result.pop("verification_json", None), {})
        return result

    @staticmethod
    def _step_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["input"] = _loads(result.pop("input_json", None), {})
        result["output"] = _loads(result.pop("output_json", None), None)
        return result


def format_task_list(tasks: list[dict[str, Any]]) -> str:
    if not tasks:
        return "No recorded tasks."
    lines = [f"Tasks ({len(tasks)} shown):"]
    for task in tasks:
        text = " ".join(task["input_text"].split())
        if len(text) > 60:
            text = text[:57] + "..."
        lines.append(f"  {task['id']}  {task['status']:<11}  steps={task.get('step_count', 0):<3}  {text}")
    return "\n".join(lines)


def format_task_detail(task: dict[str, Any]) -> str:
    lines = [
        f"Task {task['id']}",
        f"Status: {task['status']}",
        f"Model: {task['model'] or '(unknown)'}",
        f"Session: {task['session_id'] or '(unknown)'}",
        f"Resumes: {task['resume_count']}",
        f"Input: {task['input_text']}",
    ]
    if task.get("error"):
        lines.append(f"Error: {task['error']}")
    if task.get("block_reason"):
        lines.append(f"Blocked: {task['block_reason']}")
    if task.get("blocked_at"):
        lines.append(f"Blocked at: {task['blocked_at']}")
    if task.get("scheduled_at"):
        lines.append(f"Scheduled at: {task['scheduled_at']}")
    verification = task.get("verification") or {}
    if verification:
        if verification.get("required"):
            lines.append("Verification: UNVERIFIED — execution receipts require assessment")
            for check in (verification.get("checks") or [])[-3:]:
                lines.append(f"  {check.get('tool', '?')}: exit={check.get('exit_code', 'unknown')} "
                             f"state={check.get('execution_status', 'unknown')}")
        else:
            v_status = "PASSED" if verification.get("passed") else "FAILED"
            lines.append(f"Verification: {v_status} by {verification.get('verifier') or '(unknown)'}")
        if verification.get("evidence"):
            lines.append(f"  Evidence: {verification['evidence']}")
    checkpoint = task.get("checkpoint") or {}
    if checkpoint:
        lines.append(f"Checkpoint: {checkpoint.get('phase', '?')} iteration={checkpoint.get('iteration', '?')}")
    lines.append("Steps:")
    for step in task.get("steps", []):
        suffix = f" — {step['error']}" if step.get("error") else ""
        lines.append(f"  {step['ordinal']:>2}. {step['kind']} {step['name']} [{step['status']}]{suffix}")
    if not task.get("steps"):
        lines.append("  (none)")
    return "\n".join(lines)


def format_today(store: TaskStore) -> str:
    """Build a /today dashboard from durable TaskRun state."""
    sections: list[str] = []

    # 1. Blocked on user
    user_blocked = store.blocked_runs(kind="blocked_on_user", limit=10)
    if user_blocked:
        lines = ["⏳ Waiting for YOU:"]
        for task in user_blocked:
            text = " ".join(task["input_text"].split())[:60]
            reason = task.get("block_reason") or ""
            lines.append(f"  • {task['id']}  {text}")
            if reason:
                lines.append(f"    → {reason}")
        sections.append("\n".join(lines))

    # 2. Waiting on external
    ext_blocked = store.blocked_runs(kind="waiting_external", limit=10)
    if ext_blocked:
        lines = ["📬 Waiting on external:"]
        for task in ext_blocked:
            text = " ".join(task["input_text"].split())[:60]
            reason = task.get("block_reason") or ""
            lines.append(f"  • {task['id']}  {text}")
            if reason:
                lines.append(f"    → {reason}")
        sections.append("\n".join(lines))

    # 3. Scheduled / due
    due = store.due_scheduled_runs(limit=10)
    if due:
        lines = ["📅 Scheduled (due):"]
        for task in due:
            text = " ".join(task["input_text"].split())[:60]
            lines.append(f"  • {task['id']}  {task.get('scheduled_at', '?')}  {text}")
        sections.append("\n".join(lines))

    # 4. Recently completed / verified
    recent = store.list_tasks(limit=5)
    done_recent = [t for t in recent if t["status"] in ("completed", "done_verified")]
    if done_recent:
        lines = ["✅ Recently done:"]
        for task in done_recent:
            text = " ".join(task["input_text"].split())[:60]
            verified = " ✓" if task["status"] == "done_verified" else ""
            lines.append(f"  • {task['id']}  {text}{verified}")
        sections.append("\n".join(lines))

    if not sections:
        return "🎉 All clear — no pending items, no blocked tasks, nothing scheduled."

    return "\n\n".join(sections)
