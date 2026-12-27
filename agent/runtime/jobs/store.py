"""Atomic schedules, immutable occurrence outcomes and a local delivery outbox."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from agent.runtime.instance_lock import InstanceLock
from agent.runtime.jobs.calendar import calendar_schedule, next_slot, quiet_hours, quiet_until
from agent.runtime.jobs.followup_work import create_work, remove_work
from agent.runtime.jobs.monitor import source_settings, updated_source
from agent.runtime.jobs import attachments as files
from agent.runtime.jobs import webhooks
from agent.runtime.sqlite_wal import enable_wal

logger = logging.getLogger(__name__)

MAX_OUTPUT = 64_000
ONE_SHOT_GRACE = 300
SCHEMA_VERSION = 18
# A job started by events (new mail, a new file) has no time of its own.
NEVER = 253402300799.0
TRIGGER_TYPES = frozenset({"mail", "file", "webhook"})
NOTIFY_POLICIES = frozenset({"always", "on_change"})
# Where results are pushed besides the local inbox, which always receives them.
PUSH_TARGETS = ("desktop", "weixin")
# Where a new job pushes unless it says otherwise: the desktop, which also notifies a paired phone.
DEFAULT_TARGETS = ("desktop",)
# Every result is also written into the personal thread, the conversation the desktop's background host
# keeps (specs/personal-thread.md). It is queued like a push but chosen by no job.
THREAD_TARGET = "thread"
_FOLLOWUP_WRITING = "delivering followup"


def _default_grace(interval_seconds: float, calendar: dict | None) -> float:
    if calendar:
        return 3600
    return min(interval_seconds / 2, 3600) if interval_seconds else ONE_SHOT_GRACE


def always_catch_up(spec: dict, interval_seconds: float, grace_seconds: float) -> bool:
    """Legacy one-time reminders with the default window also catch up indefinitely."""
    return (spec["kind"] == "reminder" and not (interval_seconds or spec.get("calendar") or spec.get("trigger"))
            and not spec.get("grace_explicit") and grace_seconds == ONE_SHOT_GRACE)


def personal_result(spec: dict) -> bool:
    return spec.get("kind") == "followup" and bool(spec.get("check") or spec.get("assistance"))


def _quiet_release(window: dict | None, run: sqlite3.Row, queued: float) -> float | None:
    # The host may have slept between completion and queuing, or between
    # queuing and delivery. Only the first quiet period affects the clock.
    try:
        finished = run["finished_at"]
        ready = finished if finished is not None and run["created_at"] <= finished <= queued else queued
        return quiet_until(window, ready)
    except (OSError, OverflowError, TypeError, ValueError):
        # One malformed legacy timestamp must not prevent the queue from opening.
        logger.warning("Invalid delivery time. Keeping the original expiration.")
        return None


# Exists while a job may still run or a result still waits to be pushed: the desktop starts
# its background host for it.
ACTIVE_MARKER = "active"
# A check under ``on_change`` answers exactly this when it has nothing new to report.
NO_UPDATE = "NO_UPDATE"
FAILURES_BEFORE_PAUSE = 3
# A check's ceilings on model rounds and on wall time. Searching the web takes many more rounds than reading files.
CHECK_ROUNDS, WEB_CHECK_ROUNDS = 10, 30
CHECK_SECONDS, WEB_CHECK_SECONDS = 900.0, 2700.0
FOLLOWUP_RESEARCH_LIMITS = {"max_iterations": 15, "timeout_seconds": 900, "idle_seconds": 180}
# A run a safety guard stopped still answers from what it found: a result, though maybe an incomplete one.
# Out of rounds; the same call again and again; a tool's calls for the turn used up; a tool failing in a row.
ROUNDS_USED_UP = "iteration_budget"
STOPPED_EARLY = frozenset({ROUNDS_USED_UP, "repeated_tool_call", "tool_budget", "tool_circuit"})
BUDGET_NOTICE = "今天的模型用量已超过每日预算，这次检查没有运行；明天照常。"
INACTIVE_SECONDS = 7 * 86400
# How far back a check in a series looks for what the others in it reported.
SERIES_WINDOW = 36 * 3600
INTERACTION_FILE = "last-interaction"
# Columns added after version 1, with their definitions.
_V2_COLUMNS = {
    "jobs": (("paused_reason", "TEXT NOT NULL DEFAULT ''"), ("active_since", "REAL NOT NULL DEFAULT 0"),
             ("run_requested_at", "REAL")),
    "runs": (("quiet", "INTEGER NOT NULL DEFAULT 0"), ("usage", "TEXT NOT NULL DEFAULT ''")),
}


def note_interaction(home: Path, *, now: float | None = None) -> None:
    """Record that the person just talked to Astra; recurring jobs pause after long silence."""
    root = Path(home).expanduser() / "jobs"
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = root / f".{INTERACTION_FILE}.{uuid.uuid4().hex}"
        temporary.write_text(f"{time.time() if now is None else now:.3f}\n", encoding="utf-8")
        os.replace(temporary, root / INTERACTION_FILE)
    except OSError:
        pass


def last_interaction(home: Path) -> float | None:
    """When the person last talked to Astra, or None when it was never recorded."""
    try:
        value = float((Path(home).expanduser() / "jobs" / INTERACTION_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _series(value: object) -> str:
    if not isinstance(value, str) or len(value.strip()) > 60:
        raise ValueError("A series is a short name, at most 60 characters.")
    return value.strip()


def finite(value: float, minimum: float, maximum: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number.")
    if not minimum <= value <= maximum:
        raise ValueError(f"{label} must be between {minimum:g} and {maximum:g}.")
    return float(value)


def normalize_trigger(value: dict) -> dict:
    """A validated trigger: new mail matching from/subject in a folder (of one mailbox, or of every one),
    or a new file matching a pattern."""
    kind = str(value.get("type") or "")
    if kind not in TRIGGER_TYPES:
        raise ValueError("Choose a mail, file or webhook trigger.")
    if kind == "webhook":
        return {"type": kind, "event": webhooks.event_filter(value.get("event"))}
    if kind == "mail":
        folder = str(value.get("folder") or "").strip()
        fields = {"from": str(value.get("from") or "").strip(), "subject": str(value.get("subject") or "").strip(),
                  "folder": "INBOX" if folder.casefold() in {"", "inbox", "收件箱", "received"} else folder}
        # One mailbox by its name or address; without one, every configured mailbox.
        account = str(value.get("account") or "").strip()
        if account:
            fields["account"] = account
    else:
        fields = {"pattern": str(value.get("pattern") or "*").strip() or "*"}
    if any(len(text) > 200 for text in fields.values()):
        raise ValueError("Trigger filters are at most 200 characters.")
    return {"type": kind, **fields}


def _targets(targets: list[str] | tuple[str, ...] | None) -> list[str]:
    chosen: list[str] = list(dict.fromkeys(targets or ()))
    if any(target not in PUSH_TARGETS for target in chosen):
        raise ValueError("Push targets are " + ", ".join(PUSH_TARGETS) + ".")
    return chosen


class JobConnection(sqlite3.Connection):
    """Keep workspace creation and removal paired with the owning SQLite transaction."""

    created_work: list[str]
    settled_work: list[str]
    failed_items: set[str]


class JobStore:
    def __init__(self, home: Path):
        self.home = Path(home).expanduser().resolve()
        self.root = self.home / "jobs"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root / "jobs.sqlite3"
        with self.connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= SCHEMA_VERSION:
                raise ValueError("Unsupported jobs database version; preserve it for inspection.")
            if version == SCHEMA_VERSION:
                return
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, spec TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('enabled','paused','completed','removed')),
                    next_at REAL NOT NULL, interval_seconds REAL NOT NULL,
                    grace_seconds REAL NOT NULL, created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
                    scheduled_at REAL, created_at REAL NOT NULL, finished_at REAL,
                    state TEXT NOT NULL CHECK(state IN ('claimed','running','completed','failed','unknown','skipped')),
                    spec TEXT NOT NULL, output TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '', skipped_count INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(job_id, scheduled_at)
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    run_id TEXT PRIMARY KEY REFERENCES runs(id),
                    state TEXT NOT NULL CHECK(state IN ('pending','delivered')),
                    delivered_at REAL
                );
                CREATE TABLE IF NOT EXISTS inbox (
                    run_id TEXT PRIMARY KEY REFERENCES deliveries(run_id),
                    received_at REAL NOT NULL, read_at REAL
                );
                CREATE INDEX IF NOT EXISTS jobs_due ON jobs(state, next_at);
                CREATE INDEX IF NOT EXISTS runs_owner ON runs(job_id, state);
            """)
            # Migrate in one transaction so a concurrent opener sees all changes or none.
            db.execute("BEGIN IMMEDIATE")
            try:
                current = db.execute("PRAGMA user_version").fetchone()[0]
                if current < 2:
                    for table, columns in _V2_COLUMNS.items():
                        present = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                        for column, definition in columns:
                            if column not in present:
                                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                    db.execute("UPDATE jobs SET active_since=created_at WHERE active_since=0")
                if current < 3:
                    db.execute("""CREATE TABLE IF NOT EXISTS pushes (
                        run_id TEXT NOT NULL REFERENCES runs(id), target TEXT NOT NULL,
                        state TEXT NOT NULL CHECK(state IN ('pending','sent','failed')),
                        attempts INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL, updated_at REAL NOT NULL,
                        detail TEXT NOT NULL DEFAULT '', PRIMARY KEY(run_id, target))""")
                    db.execute("CREATE INDEX IF NOT EXISTS pushes_due ON pushes(state, next_try)")
                if current < 4:
                    db.execute("""CREATE TABLE IF NOT EXISTS trigger_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
                        payload TEXT NOT NULL, created_at REAL NOT NULL, run_id TEXT)""")
                    db.execute("CREATE INDEX IF NOT EXISTS trigger_events_waiting ON trigger_events(run_id, job_id)")
                    db.execute("""CREATE TABLE IF NOT EXISTS trigger_cursors (
                        job_id TEXT PRIMARY KEY REFERENCES jobs(id), cursor TEXT NOT NULL, checked_at REAL NOT NULL)""")
                if current < 5:
                    db.execute("ALTER TABLE pushes ADD COLUMN piece_plan TEXT NOT NULL DEFAULT ''")
                    db.execute("ALTER TABLE pushes ADD COLUMN next_piece INTEGER NOT NULL DEFAULT 0")
                    db.execute("ALTER TABLE pushes ADD COLUMN sending_piece INTEGER NOT NULL DEFAULT 0")
                if current < 6:
                    db.execute("""CREATE TABLE personal_messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
                        place TEXT NOT NULL CHECK(place IN ('personal','weixin')), text TEXT NOT NULL)""")
                    db.execute("CREATE INDEX personal_messages_at ON personal_messages(at)")
                    db.execute("""CREATE TABLE followups (
                        id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('event','commitment')),
                        what TEXT NOT NULL, event_at REAL NOT NULL, all_day INTEGER NOT NULL,
                        evidence TEXT NOT NULL, plan_at REAL NOT NULL, plan_how TEXT NOT NULL,
                        state TEXT NOT NULL CHECK(state IN ('open','firing','mentioned','closed')),
                        closed_reason TEXT NOT NULL DEFAULT '', mentioned_at REAL, mentioned_place TEXT NOT NULL DEFAULT '',
                        job_id TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL)""")
                    db.execute("CREATE INDEX followups_plan ON followups(state,plan_at)")
                    db.execute("CREATE INDEX followups_event ON followups(state,event_at)")
                    db.execute("""CREATE TABLE followup_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL, at REAL NOT NULL,
                        event TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '')""")
                    db.execute("""CREATE TABLE followup_passes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, started_at REAL NOT NULL, finished_at REAL,
                        outcome TEXT NOT NULL CHECK(outcome IN ('ok','failed')), through INTEGER NOT NULL DEFAULT 0,
                        messages INTEGER NOT NULL DEFAULT 0, added INTEGER NOT NULL DEFAULT 0,
                        updated INTEGER NOT NULL DEFAULT 0, closed INTEGER NOT NULL DEFAULT 0,
                        rejected TEXT NOT NULL DEFAULT '{}', model TEXT NOT NULL DEFAULT '',
                        reasoning TEXT NOT NULL DEFAULT '')""")
                if current < 7:
                    db.execute("""CREATE TABLE followups_v7 (
                        id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('event','commitment','followup')),
                        what TEXT NOT NULL, event_at REAL NOT NULL, all_day INTEGER NOT NULL,
                        evidence TEXT NOT NULL, plan_at REAL NOT NULL, plan_how TEXT NOT NULL,
                        state TEXT NOT NULL CHECK(state IN ('open','firing','mentioned','closed')),
                        closed_reason TEXT NOT NULL DEFAULT '', mentioned_at REAL, mentioned_place TEXT NOT NULL DEFAULT '',
                        job_id TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL,
                        question TEXT NOT NULL DEFAULT '', known TEXT NOT NULL DEFAULT '', window_from REAL, window_to REAL,
                        waiting INTEGER NOT NULL DEFAULT 0, urgent INTEGER NOT NULL DEFAULT 0,
                        checks_done INTEGER NOT NULL DEFAULT 0, anchor_done INTEGER NOT NULL DEFAULT 0,
                        last_report TEXT NOT NULL DEFAULT '', last_report_at REAL,
                        closed_run TEXT NOT NULL DEFAULT '')""")
                    columns = ("id,kind,what,event_at,all_day,evidence,plan_at,plan_how,state,closed_reason,"
                               "mentioned_at,mentioned_place,job_id,created_at,updated_at")
                    db.execute(f"INSERT INTO followups_v7({columns}) SELECT {columns} FROM followups")
                    db.execute("DROP TABLE followups")
                    db.execute("ALTER TABLE followups_v7 RENAME TO followups")
                    db.execute("CREATE INDEX followups_plan ON followups(state,plan_at)")
                    db.execute("CREATE INDEX followups_event ON followups(state,event_at)")
                    db.execute("CREATE INDEX followup_events_at ON followup_events(event,at)")
                    db.execute("ALTER TABLE runs ADD COLUMN meta TEXT NOT NULL DEFAULT ''")
                    db.execute("ALTER TABLE followup_passes ADD COLUMN prompt_tokens INTEGER NOT NULL DEFAULT 0")
                    db.execute("ALTER TABLE followup_passes ADD COLUMN completion_tokens INTEGER NOT NULL DEFAULT 0")
                if current < 8:
                    db.execute("""CREATE TABLE IF NOT EXISTS monitor_baselines (
                        job_id TEXT PRIMARY KEY REFERENCES jobs(id), revision TEXT NOT NULL, content TEXT NOT NULL)""")
                if current < 9:
                    db.execute("""CREATE TABLE IF NOT EXISTS webhook_keys (
                        job_id TEXT PRIMARY KEY REFERENCES jobs(id), secret TEXT NOT NULL)""")
                    db.execute("""CREATE TABLE IF NOT EXISTS webhook_deliveries (
                        job_id TEXT NOT NULL REFERENCES jobs(id), delivery_id TEXT NOT NULL, digest TEXT NOT NULL,
                        PRIMARY KEY(job_id,delivery_id), UNIQUE(job_id,digest))""")
                if current < 10:
                    db.execute("""CREATE TABLE IF NOT EXISTS job_attachments (
                        run_id TEXT NOT NULL REFERENCES runs(id), position INTEGER NOT NULL, path TEXT NOT NULL,
                        size INTEGER NOT NULL, sha256 TEXT NOT NULL, data BLOB, state TEXT NOT NULL,
                        detail TEXT NOT NULL, confirmed_at REAL, PRIMARY KEY(run_id,position))""")
                if current < 11:
                    db.execute("""CREATE TABLE IF NOT EXISTS assistance_progress (
                        id INTEGER PRIMARY KEY CHECK(id=1), through INTEGER NOT NULL, report_at REAL NOT NULL,
                        dreaming TEXT NOT NULL, memories TEXT NOT NULL, inspected REAL NOT NULL)""")
                    db.execute("""CREATE TABLE IF NOT EXISTS assistance (
                        id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, goal TEXT NOT NULL, step TEXT NOT NULL,
                        evidence TEXT NOT NULL, through INTEGER NOT NULL, epoch TEXT NOT NULL,
                        state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', created REAL NOT NULL,
                        due REAL NOT NULL, expires REAL NOT NULL, job_id TEXT UNIQUE, started REAL,
                        web_at REAL, model TEXT, destination TEXT, published REAL, run_id TEXT UNIQUE,
                        material TEXT NOT NULL DEFAULT '')""")
                    db.execute("CREATE INDEX IF NOT EXISTS assistance_due ON assistance(state,due)")
                    db.execute("""CREATE TABLE IF NOT EXISTS personal_receipts (
                        run_id TEXT PRIMARY KEY REFERENCES runs(id), written REAL, notified REAL, read_at REAL)""")
                    db.execute("""CREATE TABLE IF NOT EXISTS assistance_events (
                        id INTEGER PRIMARY KEY, at REAL NOT NULL, stage TEXT NOT NULL, outcome TEXT NOT NULL,
                        model TEXT NOT NULL DEFAULT '', requests INTEGER NOT NULL DEFAULT 0,
                        tokens INTEGER NOT NULL DEFAULT 0)""")
                    db.execute("CREATE INDEX IF NOT EXISTS assistance_events_at ON assistance_events(at)")
                if current < 12:
                    db.execute("""CREATE TABLE IF NOT EXISTS assistance_reviews (
                        scope TEXT PRIMARY KEY, version TEXT NOT NULL, reviewed REAL NOT NULL,
                        day TEXT NOT NULL, week TEXT NOT NULL, epoch TEXT NOT NULL)""")
                    db.execute("""CREATE TABLE IF NOT EXISTS assistance_goals (
                        id TEXT PRIMARY KEY, scope TEXT NOT NULL, goal TEXT NOT NULL, step TEXT NOT NULL,
                        state TEXT NOT NULL, evidence TEXT NOT NULL, epoch TEXT NOT NULL, updated REAL NOT NULL,
                        due REAL NOT NULL, expires REAL NOT NULL, last_item TEXT NOT NULL DEFAULT '')""")
                    db.execute("CREATE INDEX IF NOT EXISTS assistance_goal_review ON assistance_goals(state,due)")
                    db.execute("""CREATE TABLE IF NOT EXISTS assistance_suggestions (
                        run_id TEXT PRIMARY KEY REFERENCES runs(id), created REAL NOT NULL, read_at REAL,
                        feedback TEXT NOT NULL DEFAULT '', feedback_at REAL, snooze_until REAL, promoted_at REAL)""")
                if current < 13:
                    db.execute("""CREATE TABLE IF NOT EXISTS assistance_stops (
                        goal_id TEXT NOT NULL REFERENCES assistance_goals(id) ON DELETE CASCADE,
                        step_key TEXT NOT NULL, through INTEGER NOT NULL, stopped_at REAL NOT NULL,
                        place TEXT NOT NULL, source_ids TEXT NOT NULL, PRIMARY KEY(goal_id,step_key))""")
                if current < 14:
                    from agent.runtime.followups import suggestion_archive
                    suggestion_archive.install(db)
                if current < 15:
                    columns = {r["name"] for r in db.execute("PRAGMA table_info(assistance)")}
                    for column in ("opening", "opening_context"):
                        if column not in columns:
                            db.execute(f"ALTER TABLE assistance ADD COLUMN {column} TEXT")
                if current < 16:
                    from agent.runtime.followups.store import FollowupStore
                    FollowupStore.mask_saved(db)
                    if "closed" not in {r["name"] for r in db.execute("PRAGMA table_info(assistance_suggestions)")}:
                        db.execute("ALTER TABLE assistance_suggestions ADD COLUMN closed TEXT NOT NULL DEFAULT ''")
                if current < 17:
                    db.execute("""CREATE TABLE IF NOT EXISTS waiting_checks (
                        job_id TEXT PRIMARY KEY REFERENCES jobs(id), scheduled_at REAL NOT NULL)""")
                if current < 18:
                    if "quiet_end" not in {r["name"] for r in db.execute("PRAGMA table_info(pushes)")}:
                        db.execute("ALTER TABLE pushes ADD COLUMN quiet_end REAL")
                    db.execute("UPDATE pushes SET quiet_end=next_try WHERE state='pending' "
                               "AND detail='quiet hours' AND quiet_end IS NULL")
                    # A v17 host that slept before its first delivery has no
                    # reason yet. Reconstruct it using the available preferences.
                    untried = db.execute("""
                        SELECT DISTINCT p.run_id,p.next_try,coalesce(s.promoted_at,r.created_at) AS created_at,
                               coalesce(s.promoted_at,r.finished_at) AS finished_at
                        FROM pushes p JOIN runs r ON r.id=p.run_id
                        LEFT JOIN assistance_suggestions s ON s.run_id=p.run_id
                        WHERE p.state='pending' AND p.attempts=0 AND p.detail='' AND p.quiet_end IS NULL
                    """).fetchall()
                    if untried and (window := quiet_hours(self.home)):
                        for row in untried:
                            release = _quiet_release(window, row, row["next_try"])
                            if release is not None:
                                db.execute("UPDATE pushes SET quiet_end=? WHERE run_id=? AND state='pending' "
                                           "AND attempts=0 AND detail='' AND quiet_end IS NULL", (release, row["run_id"]))
                if current < SCHEMA_VERSION:
                    db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            except BaseException:
                db.rollback()
                raise
            db.commit()

    @contextmanager
    def connect(self) -> Iterator[JobConnection]:
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None, factory=JobConnection)
        db.created_work, db.settled_work, db.failed_items = [], [], set()
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            enable_wal(db)
            db.execute("PRAGMA synchronous=FULL")
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self) -> Iterator[JobConnection]:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                for identity in db.created_work:
                    remove_work(self.root, identity)
                raise
            for identity in db.settled_work:
                remove_work(self.root, identity)

    @contextmanager
    def followup_step(self, db: JobConnection, identity: str) -> Iterator[None]:
        created, settled = len(db.created_work), len(db.settled_work)
        db.execute("SAVEPOINT followup_item")
        try:
            yield
        except Exception as exc:
            db.execute("ROLLBACK TO followup_item")
            for job in db.created_work[created:]:
                remove_work(self.root, job)
            del db.created_work[created:]
            del db.settled_work[settled:]
            db.failed_items.add(identity)
            logger.warning("Follow-up item: %s", type(exc).__name__)
        finally:
            db.execute("RELEASE followup_item")

    def settle_followup_work(self, db: JobConnection, job: str) -> None:
        row = db.execute("SELECT json_extract(spec,'$.workdir') FROM jobs WHERE id=? "
                         "AND json_extract(spec,'$.kind')='followup'", (job,)).fetchone()
        if row is not None and row[0] == str(self.root / "followup-work" / job):
            db.settled_work.append(job)

    @staticmethod
    def record(row: sqlite3.Row) -> dict:
        result = dict(row)
        if "spec" in result:
            result["spec"] = json.loads(result["spec"])
        if "usage" in result:
            result["usage"] = json.loads(result["usage"]) if result["usage"] else {}
        return result

    def add(self, *, name: str, prompt: str, original_request: str,
            workdir: Path, next_at: float | None = None, interval_seconds: float = 0,
            calendar: dict | None = None, trigger: dict | None = None, notify: str = "always",
            targets: list[str] | tuple[str, ...] = DEFAULT_TARGETS, attachments: list[str] | None = None,
            grace_seconds: float | None = None, kind: str = "check", model: str = "",
            web: bool = False, mail: bool = False, read_calendar: bool = False, idle_seconds: float = 120,
            timeout_seconds: float | None = None, max_iterations: int | None = None, series: str = "",
            monitor_url: str = "", monitor_pointer: str = "", now: float | None = None) -> dict:
        now = time.time() if now is None else now
        series = _series(series)
        monitor = source_settings(monitor_url, monitor_pointer, kind=kind, event=bool(trigger))
        if max_iterations is None:
            max_iterations = WEB_CHECK_ROUNDS if web else CHECK_ROUNDS
        if timeout_seconds is None:
            timeout_seconds = WEB_CHECK_SECONDS if web else CHECK_SECONDS
        if trigger:
            if calendar or interval_seconds or next_at is not None:
                raise ValueError("A job runs on a schedule or on an event, not both.")
            trigger, next_at = normalize_trigger(trigger), NEVER
            # A check started by mail reads it; a reminder only names it.
            mail = mail or (trigger["type"] == "mail" and kind == "check")
        calendar, next_at = self._schedule(calendar, interval_seconds, next_at, now)
        if notify not in NOTIFY_POLICIES:
            raise ValueError("Notify must be 'always' or 'on_change'.")
        targets = _targets(targets)
        grace = (_default_grace(interval_seconds, calendar) if grace_seconds is None
                 else finite(grace_seconds, 1, 86400, "Catch-up grace"))
        finite(idle_seconds, 1, 3600, "Idle budget")
        finite(timeout_seconds, idle_seconds, 86400, "Hard budget")
        if type(max_iterations) is not int or not 1 <= max_iterations <= 50:
            raise ValueError("Iterations must be between 1 and 50.")
        if kind not in {"check", "reminder"} or any(type(flag) is not bool for flag in (web, mail, read_calendar)):
            raise ValueError("Choose a check or reminder and a boolean network option.")
        fields = ((name, 120), (prompt, 4000), (original_request, 8000))
        if any(not isinstance(value, str) or not value.strip() or len(value) > limit for value, limit in fields):
            raise ValueError("A job needs a bounded name, prompt and original user request.")
        directory = Path(workdir).expanduser().resolve(strict=True)
        if not directory.is_dir():
            raise ValueError("The working directory must be a directory.")
        # A check's model is a catalog key, or "" to follow the default model as it is when the check runs.
        if not isinstance(model, str) or len(model) > 200:
            raise ValueError("A check's model is a configured model key, or empty to follow the default.")
        if kind == "reminder" and (model or web or mail or read_calendar or series):
            raise ValueError("A reminder does not use a model, network tools, mail, the calendar or a series.")
        spec = {"name": name.strip(), "prompt": prompt.strip(), "original_request": original_request.strip(),
                "workdir": str(directory), "kind": kind, "model": model, "web": web,
                "idle_seconds": idle_seconds, "timeout_seconds": timeout_seconds,
                "max_iterations": max_iterations, "notify": notify, "targets": targets, "mail": mail,
                "read_calendar": read_calendar, "grace_explicit": grace_seconds is not None}
        if selected := files.selected_files(attachments, targets):
            spec["attachments"] = selected
        if monitor:
            spec["monitor"] = monitor
            spec["monitor_revision"] = uuid.uuid4().hex
        if calendar:
            spec["calendar"] = calendar
        if trigger:
            spec["trigger"] = trigger
        if series:
            spec["series"] = series
        with self.transaction() as db:
            identity = self._insert_job(db, spec, next_at, interval_seconds, grace, now)
            if trigger and trigger["type"] == "webhook":
                db.execute("INSERT INTO webhook_keys VALUES (?,?)", (identity, secrets.token_hex(32)))
        self._sync_active()
        return self.job(identity)

    @staticmethod
    def _insert_job(db: sqlite3.Connection, spec: dict, next_at: float, interval: float, grace: float,
                    now: float, *, identity: str | None = None) -> str:
        identity = identity or uuid.uuid4().hex
        db.execute("INSERT INTO jobs (id,name,spec,state,next_at,interval_seconds,grace_seconds,created_at,"
                   "active_since) VALUES (?,?,?,'enabled',?,?,?,?,?)",
                   (identity, spec["name"], json.dumps(spec), next_at, interval, grace, now, now))
        return identity

    def _insert_followup(self, db: JobConnection, spec: dict, now: float) -> str:
        identity = uuid.uuid4().hex
        spec["workdir"] = str(create_work(self.root, identity, db.created_work))
        return self._insert_job(db, spec, now, 0, 3600, now, identity=identity)

    def add_followup(self, db: JobConnection, item: sqlite3.Row, now: float, *, today: bool) -> str:
        """Create the internal one-shot in the transaction that claims its item."""
        label = f"跟进事项 {item['id']}"
        spec = {"kind": "followup", "followup_id": item["id"], "name": item["what"], "prompt": label,
                "original_request": f"{label}：{item['what']}", "model": "",
                "max_iterations": 2, "timeout_seconds": 300, "idle_seconds": 120, "notify": "always",
                "web": False, "mail": False, "read_calendar": False, "targets": ["desktop"] if today else []}
        return self._insert_followup(db, spec, now)

    def add_followup_check(self, db: JobConnection, item: sqlite3.Row, now: float, *, waiting: bool,
                           model: str = "") -> str:
        """``model`` is the authorized executor, or "" for the main model as it is when the check runs."""
        label = f"跟进事项 {item['id']}"
        spec = {"kind": "followup", "followup_id": item["id"], "check": True, "name": item["what"],
                "prompt": f"{label} 第 {item['checks_done'] + 1} 次检查", "original_request": f"{label}：{item['question']}",
                "model": model, **FOLLOWUP_RESEARCH_LIMITS, "web": True, "targets": ["desktop"]}
        return self._insert_followup(db, spec, now)

    def add_followup_notice(self, db: JobConnection, identity: str, name: str, text: str, now: float) -> str:
        """Tell the person once, in the personal conversation, about an item that no model looked at."""
        spec = {"kind": "followup", "followup_id": identity, "check": True, "notice": True, "name": name,
                "prompt": name, "original_request": name, "model": "", "targets": ["desktop"]}
        job, run = self._insert_job(db, spec, now, 0, 3600, now), uuid.uuid4().hex
        db.execute("UPDATE jobs SET state='completed' WHERE id=?", (job,))
        db.execute("""INSERT INTO runs(id,job_id,scheduled_at,created_at,finished_at,state,spec,output)
                      VALUES (?,?,?,?,?,'completed',?,?)""", (run, job, now, now, now, json.dumps(spec), text))
        db.execute("INSERT INTO deliveries (run_id,state) VALUES (?,'pending')", (run,))
        return run

    def add_assistance(self, db: JobConnection, identity: str, now: float) -> str:
        spec = {"kind": "followup", "followup_id": identity, "assistance": True, "name": "主动帮助",
                "prompt": "主动帮助", "original_request": "主动帮助", "model": "",
                **FOLLOWUP_RESEARCH_LIMITS, "web": False, "targets": ["desktop"]}
        return self._insert_followup(db, spec, now)

    def followup_blocker(self, push: dict) -> str:
        """Recheck each target at delivery, including retries of a busy thread."""
        spec = push["spec"]
        with self.connect() as db:
            row = db.execute("SELECT state,closed_run,job_id FROM followups WHERE id=?",
                             (spec["followup_id"],)).fetchone()
        if row is None or (row["state"] == "closed" and row["closed_run"] != push["run_id"]):
            return "followup closed"
        # A new reminder plan clears job_id atomically, then receives a fresh
        # one-shot when due. Research reports can span several checks instead.
        if not personal_result(spec) and row["job_id"] != push["job_id"]:
            return "followup rescheduled"
        return ""

    @staticmethod
    def revoke_reminder(db: sqlite3.Connection, identity: str, now: float) -> None:
        """Retire the old one-shot's unstarted deliveries in the same transaction as replanning."""
        db.execute("""UPDATE pushes SET state='failed', detail='followup rescheduled', updated_at=?
                      WHERE state='pending' AND detail!=? AND run_id IN (
                          SELECT r.id FROM runs r JOIN followups f ON f.job_id=r.job_id
                          WHERE f.id=? AND f.kind!='followup' AND f.state!='closed')""",
                   (now, _FOLLOWUP_WRITING, identity))

    def begin_reminder_push(self, push: dict, now: float) -> bool:
        """Order the start of this target's write against a concurrent change of plan.

        A write already handed off must keep its real outcome. A busy thread
        returns to pending through mark_push and rechecks the plan on retry.
        """
        with self.transaction() as db:
            return db.execute("""UPDATE pushes SET detail=?, updated_at=?
                                WHERE run_id=? AND target=? AND state='pending' AND EXISTS (
                                    SELECT 1 FROM followups WHERE id=? AND job_id=? AND state!='closed')""",
                              (_FOLLOWUP_WRITING, now, push["run_id"], push["target"],
                               push["spec"]["followup_id"], push["job_id"])).rowcount == 1

    @staticmethod
    def _schedule(calendar: dict | None, interval_seconds: float, next_at: float | None,
                  now: float) -> tuple[dict | None, float]:
        """Validate one schedule: an interval, a wall-clock calendar, or a single instant."""
        finite(interval_seconds, 0, 365 * 86400, "Interval")
        if 0 < interval_seconds < 60:
            raise ValueError("Interval must be at least 60 seconds.")
        if calendar:
            if interval_seconds:
                raise ValueError("Choose a fixed interval or a time of day, not both.")
            calendar = calendar_schedule(calendar.get("time", ""), calendar.get("days"), calendar.get("tz", ""))
            if next_at is None:
                next_at = next_slot(calendar, now)
        if next_at is None:
            raise ValueError("A job needs a first run time.")
        finite(next_at, 0, 253402300799, "First run timestamp")
        return calendar or None, next_at

    def jobs(self) -> list[dict]:
        with self.connect() as db:
            return [self.record(row) for row in db.execute(
                "SELECT jobs.*, (SELECT state FROM runs WHERE job_id=jobs.id "
                "ORDER BY created_at DESC,rowid DESC LIMIT 1) AS last_outcome FROM jobs ORDER BY created_at,id")]

    def job(self, identity: str) -> dict:
        with self.connect() as db:
            row = db.execute(
                "SELECT jobs.*, (SELECT state FROM runs WHERE job_id=jobs.id "
                "ORDER BY created_at DESC,rowid DESC LIMIT 1) AS last_outcome FROM jobs WHERE id=?",
                (identity,)).fetchone()
        if row is None:
            raise ValueError("Unknown job ID.")
        return self.record(row)

    def user_job(self, identity: str) -> dict:
        job = self.job(identity)
        if job["spec"]["kind"] == "followup":
            raise ValueError("这是 Astra 的跟进事项，请使用跟进事项编号管理。")
        return job

    def set_state(self, identity: str, state: str, *, now: float | None = None) -> dict:
        self.user_job(identity)
        if state not in {"enabled", "paused", "removed"}:
            raise ValueError("Invalid job state.")
        now = time.time() if now is None else now
        with self.transaction() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (identity,)).fetchone()
            if row is None:
                raise ValueError("Unknown job ID.")
            if row["state"] == "removed" or (state != "removed" and row["state"] == "completed"):
                raise ValueError("A removed or completed one-shot cannot be resumed; create a new job.")
            next_at = row["next_at"]
            spec = json.loads(row["spec"])
            calendar = spec.get("calendar")
            if (row["state"] == "paused" and state == "enabled"
                    and (spec.get("trigger") or {}).get("type") in {"file", "mail"}):
                # As on creation, the next successful scan sets the baseline.
                # Events accepted before the pause keep their place in the queue.
                db.execute("DELETE FROM trigger_cursors WHERE job_id=?", (identity,))
            if state == "enabled" and next_at < now and (row["interval_seconds"] or calendar):
                # Slots that passed while paused were declined, not missed.
                next_at = self._slots(next_at, row["interval_seconds"], calendar, now)[2]
            db.execute("UPDATE jobs SET state=?,paused_reason='',next_at=?,active_since=? WHERE id=?",
                       (state, next_at, now if state == "enabled" else row["active_since"], identity))
            if state != "enabled":
                db.execute("DELETE FROM waiting_checks WHERE job_id=?", (identity,))
            if state == "removed":
                db.execute("""UPDATE job_attachments SET state='failed',detail='Job removed',data=NULL WHERE state='ready'
                    AND run_id IN (SELECT id FROM runs WHERE job_id=?)""", (identity,))
                db.execute("DELETE FROM webhook_keys WHERE job_id=?", (identity,))
                db.execute("DELETE FROM trigger_events WHERE job_id=? AND run_id IS NULL", (identity,))
        self._sync_active()
        return self.job(identity)

    def update(self, identity: str, *, request: str, name: str | None = None, prompt: str | None = None,
               interval_seconds: float | None = None, calendar: dict | None = None, at: float | None = None,
               notify: str | None = None, web: bool | None = None, targets: list[str] | None = None,
               attachments: list[str] | None = None,
               mail: bool | None = None, read_calendar: bool | None = None, max_iterations: int | None = None,
               timeout_seconds: float | None = None, model: str | None = None, grace_seconds: float | None = None,
               series: str | None = None, monitor_url: str | None = None,
               monitor_pointer: str | None = None, on_webhook: str | None = None, now: float | None = None) -> dict:
        """Change a job's future runs; ``request`` is the person's words asking for the change."""
        self.user_job(identity)
        now = time.time() if now is None else now
        if not isinstance(request, str) or not request.strip():
            raise ValueError("A change needs the person's request.")
        with self.transaction() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (identity,)).fetchone()
            if row is None:
                raise ValueError("Unknown job ID.")
            if row["state"] in {"removed", "completed"}:
                raise ValueError("A removed or completed job cannot be changed; create a new job.")
            spec = json.loads(row["spec"])
            if on_webhook is not None:
                if on_webhook == "" and webhooks.configured_event(spec):
                    db.execute("DELETE FROM trigger_events WHERE job_id=? AND run_id IS NULL "
                               "AND json_extract(payload,'$.type')='webhook'", (identity,))
                if (trigger := spec.get("trigger") or {}).get("type") == "webhook":
                    trigger["event"] = webhooks.event_filter(on_webhook)
                elif on_webhook:
                    spec["webhook_event"] = webhooks.event_filter(on_webhook)
                    db.execute("INSERT OR IGNORE INTO webhook_keys VALUES (?,?)", (identity, secrets.token_hex(32)))
                else:
                    spec.pop("webhook_event", None)
                    db.execute("DELETE FROM webhook_keys WHERE job_id=?", (identity,))
            previous = spec.get("monitor", {})
            monitor = updated_source(spec, monitor_url, monitor_pointer)
            if monitor != previous or (monitor and isinstance(prompt, str) and prompt.strip() != spec["prompt"]):
                db.execute("DELETE FROM monitor_baselines WHERE job_id=?", (identity,))
                if monitor:
                    spec["monitor"], spec["monitor_revision"] = monitor, uuid.uuid4().hex
                else:
                    spec.pop("monitor", None)
                    spec.pop("monitor_revision", None)
            for key, value, limit in (("name", name, 120), ("prompt", prompt, 4000)):
                if value is not None:
                    if not isinstance(value, str) or not value.strip() or len(value) > limit:
                        raise ValueError(f"The {key} must be non-empty and at most {limit} characters.")
                    spec[key] = value.strip()
            if notify is not None:
                if notify not in NOTIFY_POLICIES:
                    raise ValueError("Notify must be 'always' or 'on_change'.")
                spec["notify"] = notify
            if web is not None:
                if type(web) is not bool or (web and spec["kind"] == "reminder"):
                    raise ValueError("A reminder does not use network tools.")
                spec["web"] = web
            if targets is not None:
                spec["targets"] = _targets(targets)
            if attachments is not None or targets is not None:
                previous_files = spec.pop("attachments", [])
                current_targets = spec.get("targets", [])
                selected = files.selected_files(attachments if attachments is not None else
                                                previous_files if "weixin" in current_targets else [], current_targets)
                if selected:
                    spec["attachments"] = selected
                for revoked in set(previous_files) - set(selected):
                    db.execute("""UPDATE job_attachments SET state='failed', detail='Attachment selection revoked', data=NULL
                        WHERE run_id IN (SELECT id FROM runs WHERE job_id=?) AND path=? AND state='ready'""", (identity, revoked))
            if mail is not None:
                if type(mail) is not bool or (mail and spec["kind"] == "reminder"):
                    raise ValueError("A reminder does not read mail.")
                spec["mail"] = mail
            if read_calendar is not None:
                if type(read_calendar) is not bool or (read_calendar and spec["kind"] == "reminder"):
                    raise ValueError("A reminder does not read the calendar.")
                spec["read_calendar"] = read_calendar
            if (max_iterations is not None or timeout_seconds is not None or model is not None) and spec["kind"] == "reminder":
                raise ValueError("A reminder does not use a model, so it has no model, rounds or time limit.")
            if model is not None:
                # The caller checks the key against the configured models; "" follows the default.
                if not isinstance(model, str) or len(model) > 200:
                    raise ValueError("A check's model is a configured model key, or empty to follow the default.")
                spec["model"] = model.strip()
            if max_iterations is not None:
                if type(max_iterations) is not int or not 1 <= max_iterations <= 50:
                    raise ValueError("Iterations must be between 1 and 50.")
                spec["max_iterations"] = max_iterations
            if timeout_seconds is not None:
                spec["timeout_seconds"] = finite(timeout_seconds, spec["idle_seconds"], 86400, "Hard budget")
            grace = row["grace_seconds"]
            if grace_seconds is not None:
                grace = finite(grace_seconds, 1, 86400, "Catch-up grace")
                spec["grace_explicit"] = True
            if series is not None:
                if _series(series) and spec["kind"] == "reminder":
                    raise ValueError("A reminder does not read earlier results, so it has no series.")
                # An empty series takes the job out of its series.
                if series := _series(series):
                    spec["series"] = series
                else:
                    spec.pop("series", None)
            interval, next_at = row["interval_seconds"], row["next_at"]
            if spec.get("trigger") and (interval_seconds or calendar is not None or at is not None):
                raise ValueError("This job starts on an event; add a new job for a schedule.")
            reschedule = interval_seconds is not None or calendar is not None or at is not None
            if reschedule or grace_seconds is not None:
                db.execute("DELETE FROM waiting_checks WHERE job_id=?", (identity,))
            if reschedule:
                # Older clients stored only the effective number. Preserve custom
                # windows and treat an exact match to the old default as implicit.
                spec.setdefault("grace_explicit", grace != _default_grace(interval, spec.get("calendar")))
                interval = interval_seconds or 0
                first = at if at is not None else None if calendar else now + interval if interval else None
                found, next_at = self._schedule(calendar, interval, first, now)
                if not spec["grace_explicit"]:
                    grace = _default_grace(interval, found)
                spec.pop("calendar", None)
                if found:
                    spec["calendar"] = found
            changed = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
            spec["original_request"] = (f"{spec['original_request']}\n\nChanged {changed}: {request.strip()}")[-8000:]
            db.execute("UPDATE jobs SET name=?,spec=?,next_at=?,interval_seconds=?,grace_seconds=? WHERE id=?",
                       (spec["name"], json.dumps(spec), next_at, interval, grace, identity))
        self._sync_active()
        return self.job(identity)

    def request_run(self, identity: str, *, now: float | None = None) -> dict:
        """Ask the scheduler for one extra occurrence now, outside the schedule."""
        self.user_job(identity)
        with self.transaction() as db:
            if not db.execute("UPDATE jobs SET run_requested_at=? WHERE id=? AND state!='removed'",
                              (time.time() if now is None else now, identity)).rowcount:
                raise ValueError("Unknown or removed job ID.")
        self._sync_active()
        return self.job(identity)

    def series_outputs(self, job_id: str, *, before: str, now: float | None = None) -> list[dict]:
        """What the person was last told by each check in this job's series, within ``SERIES_WINDOW``, oldest first.

        Checks in a series (a morning and an evening digest) read these so as not to repeat each other.
        """
        now = time.time() if now is None else now
        with self.connect() as db:
            job = db.execute("SELECT spec FROM jobs WHERE id=?", (job_id,)).fetchone()
            series = json.loads(job["spec"]).get("series") if job is not None else ""
            if not series:
                return []
            members = [row for row in db.execute("SELECT id,name,spec FROM jobs WHERE state!='removed'")
                       if json.loads(row["spec"]).get("series") == series]
            found = []
            for member in members:
                row = db.execute("SELECT output,finished_at FROM runs WHERE job_id=? AND id!=? AND state='completed' "
                                 "AND quiet=0 AND output!='' AND finished_at>=? ORDER BY finished_at DESC,rowid DESC "
                                 "LIMIT 1", (member["id"], before, now - SERIES_WINDOW)).fetchone()
                if row is not None:
                    found.append({"name": member["name"], "finished_at": row["finished_at"], "output": row["output"]})
        return sorted(found, key=lambda item: item["finished_at"])

    def last_reported_output(self, job_id: str, *, before: str) -> str:
        """The latest result the person was actually told, for an ``on_change`` comparison."""
        with self.connect() as db:
            row = db.execute("SELECT output FROM runs WHERE job_id=? AND id!=? AND state='completed' AND quiet=0 "
                             "ORDER BY finished_at DESC,rowid DESC LIMIT 1", (job_id, before)).fetchone()
        return row["output"] if row is not None else ""

    @staticmethod
    def _slots(first: float, period: float, calendar: dict | None, now: float) -> tuple[int, float, float | None]:
        """Slots from ``first`` up to ``now``: how many passed before the latest, the latest, and the next."""
        if calendar:
            older, latest, following = 0, first, next_slot(calendar, first)
            while following <= now:
                older, latest, following = older + 1, following, next_slot(calendar, following)
            return older, latest, following
        if period:
            older = max(0, int((now - first) // period))
            return older, first + older * period, first + (older + 1) * period
        return 0, first, None

    @staticmethod
    def _insert_run(db: sqlite3.Connection, job: sqlite3.Row, slot: float | None,
                    now: float, *, skipped: int = 0, notice: str = "", event: dict | None = None,
                    deliver: bool = True) -> str:
        identity = uuid.uuid4().hex
        state = "skipped" if skipped or notice else "claimed"
        detail = notice or (f"Missed {skipped} slot(s) outside the catch-up policy." if skipped else "")
        db.execute("INSERT INTO runs (id,job_id,scheduled_at,created_at,finished_at,state,spec,detail,skipped_count) "
                   "VALUES (?,?,?,?,?,?,?,?,?)", (identity, job["id"], slot, now, now if state == "skipped" else None,
                                                state, json.dumps({**json.loads(job["spec"]), "event": event})
                                                if event else job["spec"], detail, skipped))
        if state == "skipped" and deliver:
            db.execute("INSERT INTO deliveries (run_id,state) VALUES (?,'pending')", (identity,))
        return identity

    def claim_due(self, *, now: float | None = None, manual_job: str = "",
                  reminders_only: bool = False, last_interaction: float | None = None,
                  over_budget: bool = False, track_waiting: bool = False) -> dict | None:
        """The next run to execute. ``over_budget``: checks that come due are recorded as skipped (not pushed);
        reminders and runs the person asked for still run."""
        if manual_job:
            self.user_job(manual_job)
        now = time.time() if now is None else now
        identity = ""
        with self.transaction() as db:
            if manual_job:
                job = db.execute("SELECT * FROM jobs WHERE id=? AND state!='removed'", (manual_job,)).fetchone()
                if job is None:
                    raise ValueError("Unknown or removed job ID.")
                if db.execute("SELECT 1 FROM runs WHERE job_id=? AND state IN ('claimed','running')",
                              (manual_job,)).fetchone():
                    raise ValueError("This job already has an active occurrence.")
                identity = self._insert_run(db, job, None, now)
            else:
                identity = (self._claim_requested(db, now, reminders_only, over_budget)
                            or self._claim_scheduled(db, now, reminders_only, last_interaction, over_budget))
            if track_waiting and not over_budget and (identity or reminders_only):
                # A serialized worker can outlast another check's entire grace
                # period. Remember that its slot was seen on time, even across
                # the tick limit or restart. It has no execution owner yet.
                db.execute("""INSERT OR IGNORE INTO waiting_checks(job_id,scheduled_at)
                    SELECT id,next_at FROM jobs WHERE state='enabled' AND next_at<=? AND next_at+grace_seconds>=?
                    AND interval_seconds=0 AND json_extract(spec,'$.kind')='check'
                    AND json_extract(spec,'$.calendar') IS NULL AND json_extract(spec,'$.trigger') IS NULL""",
                           (now, now))
        self._sync_active()
        return self.run(identity) if identity else None

    def _claim_requested(self, db: sqlite3.Connection, now: float, reminders_only: bool,
                         over_budget: bool = False) -> str:
        # Older removals left file and mail events waiting forever. Keep the
        # evidence for claimed runs and the queue for jobs that can resume.
        db.execute("DELETE FROM trigger_events WHERE run_id IS NULL AND EXISTS "
                   "(SELECT 1 FROM jobs WHERE jobs.id=trigger_events.job_id AND jobs.state='removed')")
        for job in db.execute("SELECT * FROM jobs WHERE run_requested_at IS NOT NULL AND state!='removed' "
                              "AND NOT EXISTS (SELECT 1 FROM runs WHERE runs.job_id=jobs.id "
                              "AND runs.state IN ('claimed','running')) ORDER BY run_requested_at,id").fetchall():
            if reminders_only and json.loads(job["spec"])["kind"] != "reminder":
                continue
            db.execute("UPDATE jobs SET run_requested_at=NULL WHERE id=?", (job["id"],))
            return self._insert_run(db, job, None, now)
        for event in db.execute("SELECT trigger_events.id AS event_id, trigger_events.payload, jobs.* FROM trigger_events "
                                "JOIN jobs ON jobs.id=trigger_events.job_id WHERE trigger_events.run_id IS NULL "
                                "AND jobs.state='enabled' AND NOT EXISTS (SELECT 1 FROM runs WHERE runs.job_id=jobs.id "
                                "AND runs.state IN ('claimed','running')) ORDER BY trigger_events.id").fetchall():
            if reminders_only and json.loads(event["spec"])["kind"] != "reminder":
                continue
            if over_budget and json.loads(event["spec"])["kind"] != "reminder":
                identity = self._insert_run(db, event, None, now, notice=BUDGET_NOTICE, deliver=False,
                                            event=json.loads(event["payload"]))
                db.execute("UPDATE trigger_events SET run_id=? WHERE id=?", (identity, event["event_id"]))
                continue
            identity = self._insert_run(db, event, None, now, event=json.loads(event["payload"]))
            db.execute("UPDATE trigger_events SET run_id=? WHERE id=?", (identity, event["event_id"]))
            return identity
        return ""

    def trigger_cursor(self, job_id: str) -> str | None:
        """Where a job's trigger last looked, or None before its first look."""
        with self.connect() as db:
            row = db.execute("SELECT cursor FROM trigger_cursors WHERE job_id=?", (job_id,)).fetchone()
        return None if row is None else str(row["cursor"])

    def webhook_key(self, job_id: str, *, rotate: bool = False) -> str:
        with self.transaction() as db:
            row = db.execute("SELECT secret FROM webhook_keys JOIN jobs ON jobs.id=job_id "
                             "WHERE job_id=? AND jobs.state!='removed'", (job_id,)).fetchone()
            if row is None:
                raise ValueError("No webhook configured for this job.")
            if not rotate:
                return row["secret"]
            secret = secrets.token_hex(32)
            db.execute("UPDATE webhook_keys SET secret=? WHERE job_id=?", (secret, job_id))
            return secret

    def receive_webhook(self, job_id: str, signature: str, body: bytes, *,
                        github_event: str | None = None, github_id: str | None = None) -> str:
        if len(body) > webhooks.MAX_BODY_BYTES:
            raise webhooks.WebhookError(413, "Webhook payload is too large.")
        with self.transaction() as db:
            job = db.execute("SELECT jobs.state,jobs.spec,secret FROM webhook_keys JOIN jobs ON jobs.id=job_id "
                             "WHERE job_id=? AND jobs.state!='removed'", (job_id,)).fetchone()
            if job is None:
                raise webhooks.WebhookError(404, "Unknown webhook.")
            webhooks.verify(job["secret"], signature, body)
            identity, name, payload = webhooks.delivery(body, github_event, github_id)
            selected = webhooks.configured_event(json.loads(job["spec"]))
            if github_event == "ping" or selected not in {"*", name, f"{name}.{payload['action']}"}:
                return "ignored"
            digest = hashlib.sha256(body).hexdigest()
            old = db.execute("SELECT digest FROM webhook_deliveries WHERE job_id=? AND delivery_id=?",
                             (job_id, identity)).fetchone()
            if old and old["digest"] != digest:
                raise webhooks.WebhookError(409, "Delivery ID already belongs to a different payload.")
            if old or db.execute("SELECT 1 FROM webhook_deliveries WHERE job_id=? AND digest=?", (job_id, digest)).fetchone():
                return "duplicate"
            if job["state"] != "enabled":
                raise webhooks.WebhookError(409, "This webhook job is inactive.")
            db.execute("INSERT INTO webhook_deliveries VALUES (?,?,?)", (job_id, identity, digest))
            db.execute("INSERT INTO trigger_events(job_id,payload,created_at) VALUES (?,?,?)",
                       (job_id, json.dumps(payload), time.time()))
        self._sync_active()
        return "queued"

    def fire(self, job_id: str, events: list[dict], cursor: str, *, now: float | None = None,
             active_since: float | None = None) -> int:
        """Queue one run per event and move the trigger's cursor past them, in one transaction."""
        now = time.time() if now is None else now
        with self.transaction() as db:
            # A slow scan may cross both pause and resume. Its snapshot must
            # neither enqueue declined events nor reinstate the old baseline.
            row = db.execute("SELECT active_since FROM jobs WHERE id=? AND state='enabled'", (job_id,)).fetchone()
            if row is None or (active_since is not None and row["active_since"] != active_since):
                return 0
            for event in events:
                db.execute("INSERT INTO trigger_events (job_id,payload,created_at) VALUES (?,?,?)",
                           (job_id, json.dumps(event, ensure_ascii=False), now))
            db.execute("INSERT INTO trigger_cursors (job_id,cursor,checked_at) VALUES (?,?,?) ON CONFLICT(job_id) "
                       "DO UPDATE SET cursor=excluded.cursor,checked_at=excluded.checked_at", (job_id, cursor, now))
        if events:
            self._sync_active()
        return len(events)

    def pause_inactive(self, job_id: str, *, now: float | None = None) -> bool:
        """Pause a recurring or event-started job nobody has been around for, and say so once."""
        now = time.time() if now is None else now
        with self.transaction() as db:
            job = db.execute("SELECT * FROM jobs WHERE id=? AND state='enabled'", (job_id,)).fetchone()
            if job is None:
                return False
            db.execute("UPDATE jobs SET state='paused',paused_reason='inactive' WHERE id=?", (job_id,))
            self._insert_run(db, job, None, now, notice=(
                "Paused because nobody talked to Astra for 7 days. Resume the job to continue."))
        self._sync_active()
        return True

    def _claim_scheduled(self, db: sqlite3.Connection, now: float, reminders_only: bool,
                         last_interaction: float | None, over_budget: bool = False) -> str:
        candidates = db.execute("SELECT * FROM jobs WHERE state='enabled' AND next_at<=? "
                                "AND NOT EXISTS (SELECT 1 FROM runs WHERE runs.job_id=jobs.id "
                                "AND runs.state IN ('claimed','running')) ORDER BY next_at,id", (now,)).fetchall()
        for job in candidates:
            spec = json.loads(job["spec"])
            # The supervisor can service lightweight reminders while a
            # check owns the worker. Do not advance other checks here.
            if reminders_only and spec["kind"] != "reminder":
                continue
            period = job["interval_seconds"]
            calendar = spec.get("calendar")
            # Older versions could reactivate a completed one-shot via pause/resume.
            # Its occurrence already exists; retire it and keep looking at other jobs.
            if not (period or calendar or spec.get("trigger")) and db.execute(
                    "SELECT 1 FROM runs WHERE job_id=? AND scheduled_at=?", (job["id"], job["next_at"])).fetchone():
                db.execute("UPDATE jobs SET state='completed' WHERE id=?", (job["id"],))
                continue
            if (period or calendar) and last_interaction is not None and (
                    now - max(last_interaction, job["active_since"]) > INACTIVE_SECONDS):
                # Nobody has talked to Astra for a week: stop spending on a
                # schedule that may no longer matter, and say so once.
                db.execute("UPDATE jobs SET state='paused',paused_reason='inactive' WHERE id=?", (job["id"],))
                self._insert_run(db, job, None, now, notice=(
                    "Paused because nobody talked to Astra for 7 days. Resume the job to continue."))
                continue
            older, latest, following = self._slots(job["next_at"], period, calendar, now)
            grace = job["grace_seconds"]
            waited = (following is None and spec["kind"] == "check" and db.execute(
                "DELETE FROM waiting_checks WHERE job_id=? AND scheduled_at=?", (job["id"], latest)).rowcount == 1)
            eligible = waited or now - latest <= grace or always_catch_up(spec, period, grace)
            missed = older if eligible else older + 1
            if missed:
                self._insert_run(db, job, job["next_at"], now, skipped=missed)
            if following is not None:
                db.execute("UPDATE jobs SET next_at=? WHERE id=?", (following, job["id"]))
            else:
                db.execute("UPDATE jobs SET state='completed' WHERE id=?", (job["id"],))
            if eligible and over_budget and spec["kind"] != "reminder":
                # Over today's budget: the slot passes, quietly; the next one runs as usual.
                self._insert_run(db, job, latest, now, notice=BUDGET_NOTICE, deliver=False)
                continue
            if eligible:
                return self._insert_run(db, job, latest, now)
        return ""

    def run(self, identity: str) -> dict:
        with self.connect() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("Unknown occurrence ID.")
        return self.record(row)

    def history(self, job_id: str = "", *, active: bool = False, limit: int = 50,
                include_internal: bool = True) -> list[dict]:
        limit = min(100, max(1, limit))
        sql = "SELECT * FROM runs WHERE (?='' OR job_id=?)"
        if not include_internal:
            sql += " AND json_extract(spec,'$.kind') IS NOT 'followup'"
        if active:
            sql += " AND state IN ('claimed','running')"
        with self.connect() as db:
            rows = db.execute(sql + " ORDER BY created_at DESC,id DESC" if active else
                              sql + " ORDER BY created_at DESC,id DESC LIMIT ?",
                              (job_id, job_id) if active else (job_id, job_id, limit))
            return [self._run_receipts(db, row) for row in rows]

    def _run_receipts(self, db: sqlite3.Connection, row: sqlite3.Row) -> dict:
        run = self.record(row)
        if run["spec"].get("attachments"):
            run["attachments"] = self._attachments(db, run["id"])
        return run

    def run_lock(self, identity: str) -> InstanceLock:
        # IDs originate in this database, never arbitrary paths from a worker.
        self.run(identity)
        if len(identity) != 32 or any(char not in "0123456789abcdef" for char in identity):
            raise ValueError("Invalid occurrence ID.")
        return InstanceLock(self.root / "owners" / f"{identity}.lock")

    def run_dir(self, identity: str) -> Path:
        self.run_lock(identity)
        path = self.root / "runs" / identity
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path

    def start(self, identity: str) -> bool:
        with self.transaction() as db:
            return db.execute("UPDATE runs SET state='running' WHERE id=? AND state='claimed'", (identity,)).rowcount == 1

    def monitor_baseline(self, job_id: str, revision: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT content FROM monitor_baselines WHERE job_id=? AND revision=?",
                             (job_id, revision)).fetchone()
            return row["content"] if row else None

    def finish(self, identity: str, state: str, *, output: str = "", detail: str = "",
               quiet: bool = False, usage: dict | None = None, meta: str = "", now: float | None = None,
               monitor_content: str | None = None) -> bool:
        if state not in {"completed", "failed", "unknown"}:
            raise ValueError("Invalid occurrence outcome.")
        records = []
        if state == "completed" and not quiet:
            with self.connect() as db:
                row = db.execute("SELECT spec FROM runs WHERE id=? AND state IN ('claimed','running') "
                                 "AND json_array_length(spec,'$.attachments')>0", (identity,)).fetchone()
            if row:
                records = files.snapshots(json.loads(row["spec"]))
        with self.transaction() as db:
            changed = db.execute("UPDATE runs SET state=?,finished_at=?,output=?,detail=?,quiet=?,usage=?,meta=? "
                                 "WHERE id=? AND state IN ('claimed','running')",
                                 (state, time.time() if now is None else now, output[:MAX_OUTPUT], detail[:1000],
                                  int(quiet and state == "completed"), json.dumps(usage) if usage else "", meta,
                                  identity)).rowcount
            if changed:
                if records:
                    db.executemany("""INSERT INTO job_attachments(run_id,position,path,size,sha256,data,state,detail)
                        VALUES (?,?,?,?,?,?,?,?)""", [(identity, *record) for record in records])
                    db.execute("""UPDATE job_attachments SET state='failed',detail='Attachment selection revoked',data=NULL
                        WHERE run_id=? AND state='ready' AND path NOT IN (SELECT a.value FROM runs r JOIN jobs j
                        ON j.id=r.job_id JOIN json_each(j.spec,'$.attachments') a
                        WHERE r.id=? AND j.state!='removed')""", (identity, identity))
                if state == "completed" and monitor_content is not None:
                    db.execute("""INSERT OR REPLACE INTO monitor_baselines(job_id,revision,content)
                        SELECT j.id,json_extract(j.spec,'$.monitor_revision'),? FROM runs r JOIN jobs j ON j.id=r.job_id
                        WHERE r.id=? AND json_extract(j.spec,'$.monitor_revision')=json_extract(r.spec,'$.monitor_revision')""",
                               (monitor_content, identity))
                if state != "completed":
                    self._pause_after_failures(db, identity)
                db.execute("INSERT INTO deliveries (run_id,state) VALUES (?,'pending')", (identity,))
                # A person or the planner can close the item while its worker still needs the directory.
                closed = db.execute("""SELECT f.job_id FROM runs r JOIN followups f ON f.id=json_extract(r.spec,'$.followup_id')
                    WHERE r.id=? AND f.state='closed' AND f.job_id=r.job_id""", (identity,)).fetchone()
                if closed:
                    self.settle_followup_work(db, closed["job_id"])
        return bool(changed)

    @staticmethod
    def _pause_after_failures(db: sqlite3.Connection, run_id: str) -> None:
        """Stop a recurring job after several failed runs in a row, and say so on the last one."""
        job_id = db.execute("SELECT job_id FROM runs WHERE id=?", (run_id,)).fetchone()["job_id"]
        recent = [row["state"] for row in db.execute(
            "SELECT state FROM runs WHERE job_id=? AND state!='skipped' ORDER BY created_at DESC,rowid DESC LIMIT ?",
            (job_id, FAILURES_BEFORE_PAUSE))]
        if len(recent) < FAILURES_BEFORE_PAUSE or any(state not in {"failed", "unknown"} for state in recent):
            return
        if db.execute("UPDATE jobs SET state='paused',paused_reason='failures' WHERE id=? AND state='enabled' "
                      "AND (interval_seconds>0 OR json_extract(spec,'$.calendar') IS NOT NULL "
                      "OR json_extract(spec,'$.trigger') IS NOT NULL)", (job_id,)).rowcount:
            db.execute("UPDATE runs SET detail=substr(? || detail,1,1000) WHERE id=?", (
                f"Paused after {FAILURES_BEFORE_PAUSE} failed runs in a row; resume it once the cause is fixed. ",
                run_id))

    def deliver_pending(self, *, now: float | None = None) -> int:
        """Move finished results into the local inbox, and queue their pushes (due at ``now``), in one transaction."""
        now = time.time() if now is None else now
        with self.transaction() as db:
            pending = db.execute("SELECT runs.* FROM deliveries JOIN runs ON runs.id=deliveries.run_id "
                                 "WHERE deliveries.state='pending'").fetchall()
            window = quiet_hours(self.home) if pending else None
            for run in pending:
                spec = json.loads(run["spec"])
                if spec.get("assistance"):
                    from agent.runtime.followups.assistance import settle
                    publish = settle(self, db, run, now)
                else:
                    publish = True
                if not personal_result(spec):
                    db.execute("INSERT OR IGNORE INTO inbox (run_id,received_at) VALUES (?,?)", (run["id"], now))
                db.execute("UPDATE deliveries SET state='delivered',delivered_at=? WHERE run_id=?", (now, run["id"]))
                # Quiet results and records of missed slots stay in the inbox only.
                if run["quiet"] or (run["state"] == "skipped" and run["skipped_count"]):
                    continue
                if not publish or (spec["kind"] == "followup" and run["state"] != "completed"):
                    continue
                targets = (THREAD_TARGET, "desktop") if personal_result(spec) else (*spec.get("targets", PUSH_TARGETS), THREAD_TARGET)
                release = _quiet_release(window, run, now)
                for target in targets:
                    db.execute("INSERT OR IGNORE INTO pushes (run_id,target,state,next_try,updated_at,quiet_end) "
                               "VALUES (?,?,'pending',?,?,?)", (run["id"], target, now, now, release))
        if pending:
            self._sync_active()
        return len(pending)

    def due_pushes(self, *, now: float | None = None, limit: int = 20) -> list[dict]:
        """Pushes whose time has come, with the run and job they report."""
        with self.connect() as db:
            return [self.record(row) for row in db.execute(
                "SELECT pushes.run_id,pushes.target,pushes.attempts,pushes.quiet_end,runs.job_id,"
                "runs.state AS run_state,runs.output,"
                "runs.detail,runs.spec,runs.scheduled_at,coalesce(s.promoted_at,runs.created_at) AS created_at,"
                "runs.finished_at,"
                "jobs.state AS job_state,jobs.paused_reason "
                "FROM pushes JOIN runs ON runs.id=pushes.run_id JOIN jobs ON jobs.id=runs.job_id "
                "LEFT JOIN assistance_suggestions s ON s.run_id=runs.id "
                "WHERE pushes.state='pending' AND pushes.next_try<=? ORDER BY pushes.next_try,pushes.run_id,"
                "CASE WHEN json_extract(runs.spec,'$.check') OR json_extract(runs.spec,'$.assistance') "
                "THEN pushes.target='thread' ELSE pushes.target='desktop' END DESC LIMIT ?",
                (time.time() if now is None else now, min(100, max(1, limit))))]

    @staticmethod
    def _recipient_plan(recipient: str) -> str:
        return "recipient:" + hashlib.sha256(recipient.encode()).hexdigest()

    def bind_weixin_recipient(self, run_id: str, recipient: str) -> None:
        """Remember an offline push's known destination without changing an existing plan."""
        with self.transaction() as db:
            db.execute("UPDATE pushes SET piece_plan=? WHERE run_id=? AND target='weixin' "
                       "AND state='pending' AND piece_plan=''", (self._recipient_plan(recipient), run_id))

    def reserve_piece(self, run_id: str, plan: str, index: int, recipient: str) -> bool:
        """Fence each WeChat write. After an uncertain send, never start that piece again."""
        with self.transaction() as db:
            row = db.execute("SELECT * FROM pushes WHERE run_id=? AND target='weixin'", (run_id,)).fetchone()
            if row is None or row["state"] != "pending" or row["piece_plan"] not in {
                    "", plan, self._recipient_plan(recipient)}:
                raise LookupError("WeChat delivery or recipient changed; inspect the local inbox")
            if index < row["next_piece"]:
                return False
            if row["sending_piece"] or index != row["next_piece"]:
                raise LookupError("Previous WeChat delivery was not confirmed; inspect the local inbox")
            db.execute("UPDATE pushes SET piece_plan=?,sending_piece=1 WHERE run_id=? AND target='weixin'",
                       (plan, run_id))
            return True

    def settle_piece(self, run_id: str, index: int, accepted: bool, recipient: str) -> None:
        """Only a known-unsent first piece may use a different sender or split, for the same person."""
        rebind = self._recipient_plan(recipient) if not accepted and index == 0 else None
        with self.transaction() as db:
            db.execute("UPDATE pushes SET sending_piece=0,next_piece=?,piece_plan=COALESCE(?,piece_plan) "
                       "WHERE run_id=? AND target='weixin' AND next_piece=? AND sending_piece=1",
                       (index + int(accepted), rebind, run_id, index))

    @staticmethod
    def _attachments(db: sqlite3.Connection, run_id: str) -> list[dict]:
        return [dict(row) for row in db.execute(
            f"SELECT {files.RECEIPT_FIELDS} FROM job_attachments WHERE run_id=? ORDER BY position", (run_id,))]

    def attachments(self, run_id: str) -> list[dict]:
        with self.connect() as db:
            return self._attachments(db, run_id)

    def attachment_bytes(self, run_id: str, position: int) -> bytes | None:
        with self.connect() as db:
            row = db.execute("SELECT data FROM job_attachments WHERE run_id=? AND position=? AND state='ready'",
                             (run_id, position)).fetchone()
            return row["data"] if row else None

    def attachment_state(self, run_id: str, position: int, previous: str, state: str, detail: str = "") -> bool:
        with self.transaction() as db:
            return db.execute("""UPDATE job_attachments SET state=?,detail=?,confirmed_at=?,
                data=CASE WHEN ? IN ('sent','failed','unknown') THEN NULL ELSE data END
                WHERE run_id=? AND position=? AND state=?""",
                (state, detail[:300], time.time() if state == "sent" else None, state, run_id, position, previous)).rowcount == 1

    def defer_push(self, run_id: str, target: str, until: float, now: float) -> None:
        """Remember the first release time separately from retries, without consuming an attempt."""
        with self.transaction() as db:
            db.execute("UPDATE pushes SET quiet_end=COALESCE(quiet_end,?),next_try=?,updated_at=?,"
                       "detail='quiet hours' WHERE run_id=? AND target=? AND state='pending'",
                       (until, until, now, run_id, target))

    def mark_push(self, run_id: str, target: str, state: str, *, detail: str = "",
                  next_try: float | None = None, attempted: bool = True, now: float | None = None) -> None:
        """Record a push's outcome: sent, failed for good, or pending again until ``next_try``."""
        if state not in {"pending", "sent", "failed"} or (state == "pending" and next_try is None):
            raise ValueError("A push is sent, failed, or pending with a next try.")
        now = time.time() if now is None else now
        with self.transaction() as db:
            db.execute("UPDATE pushes SET state=?,attempts=attempts+?,next_try=COALESCE(?,next_try),updated_at=?,"
                       "detail=? WHERE run_id=? AND target=? AND state='pending'",
                       (state, int(attempted), next_try, now, detail[:500], run_id, target))
            if state == "failed" and target == "weixin":
                db.execute("""UPDATE job_attachments SET state=CASE state WHEN 'sending' THEN 'unknown' ELSE 'failed' END,
                    detail=?, data=NULL WHERE run_id=? AND state IN ('ready','sending')""", (detail[:300], run_id))
        if state != "pending":
            self._sync_active()

    def pushes(self, run_id: str) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM pushes WHERE run_id=? ORDER BY target", (run_id,))]

    def _sync_active(self) -> None:
        """Keep the marker that asks the desktop for a background host in step with the database."""
        marker = self.root / ACTIVE_MARKER
        written = None
        with self.connect() as db:
            while True:
                # Only enabled jobs can claim queued triggers. Paused queues wait
                # for resume, which syncs the marker again.
                active = db.execute(
                    "SELECT EXISTS(SELECT 1 FROM jobs WHERE state='enabled' OR (state!='removed' AND run_requested_at "
                    "IS NOT NULL)) OR EXISTS(SELECT 1 FROM runs WHERE state IN ('claimed','running')) OR "
                    "EXISTS(SELECT 1 FROM pushes WHERE state='pending') OR "
                    "EXISTS(SELECT 1 FROM deliveries WHERE state='pending')").fetchone()[0]
                if active == written:
                    return
                try:
                    if active:
                        marker.touch(exist_ok=True)
                    else:
                        marker.unlink(missing_ok=True)
                except OSError:
                    return
                # A concurrent removal can commit and remove the marker between
                # our SELECT and touch. Recheck without holding a writer lock.
                written = active

    def inbox(self, *, limit: int = 50, include_internal: bool = True) -> list[dict]:
        with self.connect() as db:
            return [self._run_receipts(db, row) for row in db.execute(
                "SELECT runs.*,inbox.received_at,inbox.read_at,deliveries.state AS delivery_state,deliveries.delivered_at "
                "FROM inbox JOIN runs ON runs.id=inbox.run_id JOIN deliveries ON deliveries.run_id=runs.id "
                "WHERE (? OR json_extract(runs.spec,'$.kind') IS NOT 'followup') "
                "ORDER BY inbox.received_at DESC,runs.id DESC LIMIT ?", (include_internal, min(100, max(1, limit))))]

    def mark_read(self, identity: str) -> None:
        with self.transaction() as db:
            if db.execute("UPDATE inbox SET read_at=? WHERE run_id=?", (time.time(), identity)).rowcount != 1:
                raise ValueError("Unknown inbox occurrence ID.")
