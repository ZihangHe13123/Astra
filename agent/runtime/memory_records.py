"""Auditable structured long-term memory records backed by SQLite."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from agent.runtime.sqlite_wal import enable_wal
from agent.runtime.time_utils import user_zone


NON_PAGE_KINDS = ("persona", "user_fact", "preference", "episode", "observation", "task_ref")
MEMORY_KINDS = (*NON_PAGE_KINDS, "page")
MEMORY_STATUSES = ("active", "superseded", "expired", "forgotten")
_MEMORY_FTS_TABLE_SQL = """
CREATE VIRTUAL TABLE memory_records_fts USING fts5(
    id UNINDEXED,
    content,
    tags,
    tokenize='trigram'
);
"""
_MEMORY_FTS_TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS memory_records_ai AFTER INSERT ON memory_records BEGIN
    INSERT INTO memory_records_fts(id, content, tags)
    SELECT new.id, new.content, new.tags_json WHERE new.kind != 'page';
END;
CREATE TRIGGER IF NOT EXISTS memory_records_ad AFTER DELETE ON memory_records BEGIN
    DELETE FROM memory_records_fts WHERE id = old.id;
END;
CREATE TRIGGER IF NOT EXISTS memory_records_au AFTER UPDATE ON memory_records BEGIN
    DELETE FROM memory_records_fts WHERE id = old.id;
    INSERT INTO memory_records_fts(id, content, tags)
    SELECT new.id, new.content, new.tags_json WHERE new.kind != 'page';
END;
"""
_DROP_MEMORY_FTS_TRIGGERS_SQL = """
DROP TRIGGER IF EXISTS memory_records_ai;
DROP TRIGGER IF EXISTS memory_records_ad;
DROP TRIGGER IF EXISTS memory_records_au;
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


def instant(value: str) -> float:
    """An ISO timestamp's epoch, using the user's timezone when no offset is present."""
    moment = datetime.fromisoformat(value.strip())
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=user_zone())
    return moment.timestamp()  # A naive value left here is the system's local time.


def _local_time(value: str) -> datetime | None:
    """An offsetless memory timestamp is already on the user's clock."""
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.strip())
        return stamp.astimezone(user_zone()) if stamp.tzinfo is not None else stamp
    except (ValueError, OSError, OverflowError):
        return None


def local_timestamp(value: str) -> str:
    """Preserve bare dates and unreadable legacy fields in record details."""
    stamp = _local_time(value)
    return stamp.isoformat() if stamp and not _DATE_ONLY.fullmatch(value) else value


def local_date(value: str) -> str:
    stamp = _local_time(value)
    return stamp.date().isoformat() if stamp else ""


def validity_end(value: str | None) -> float | None:
    """Epoch at which a ``valid_until`` value stops holding, or ``None`` when open-ended.

    A bare date holds through the end of that day in the user's timezone
    (``AGENT_TIMEZONE``, else the system's). A timestamp keeps its own
    precision. An unreadable value has already ended, so it never keeps a
    memory in view.
    """
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if _DATE_ONLY.fullmatch(text):
            day = date.fromisoformat(text)
            if day == date.max:
                return float("inf")
            next_day = datetime.combine(day + timedelta(days=1), datetime.min.time(), user_zone())
            return next_day.timestamp()
        return instant(text)
    except (OSError, OverflowError, ValueError):
        return float("-inf")


def holds_at(valid_until: str | None, now_epoch: float) -> bool:
    """Whether a memory with this ``valid_until`` still holds at the given epoch."""
    end = validity_end(valid_until)
    return end is None or end > now_epoch


def _json_object(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _json_strings(raw: str) -> tuple[str, ...]:
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return ()
    if not isinstance(value, list):
        return ()
    return tuple(str(item) for item in value if str(item).strip())


def note_record_use(
    path: Path, record_ids: Iterable[str], *, read: bool = False, now: str | None = None, timeout: float = 1.0,
) -> None:
    """Count usage in an existing database without initializing its schema."""
    ids = tuple(dict.fromkeys(str(record_id) for record_id in record_ids if record_id))
    if not ids:
        return
    column = "reads" if read else "recalls"
    current = MemoryRecordRepository._timestamp(now, default=_now())
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, timeout=timeout)) as db, db:
        db.executemany(
            f"INSERT INTO memory_usage(record_id, {column}, last_used_at) VALUES (?, 1, ?) "
            f"ON CONFLICT(record_id) DO UPDATE SET {column} = {column} + 1, last_used_at = excluded.last_used_at",
            [(record_id, current) for record_id in ids],
        )


@dataclass(frozen=True)
class MemoryRecord:
    record_id: str
    kind: str
    content: str
    source_session_id: str
    source_message_id: str
    created_at: str
    last_confirmed_at: str
    valid_from: str
    valid_until: str
    confidence: float
    salience: float
    status: str
    supersedes_id: str
    tags: tuple[str, ...]
    metadata: dict[str, Any]

    @property
    def source_date(self) -> str:
        """Recorded conversation day. A foreground write can be a retelling."""
        return local_date(self.last_confirmed_at) or "unrecorded"

    @property
    def source_instant(self) -> float:
        """Order by instant across offsets and put undated legacy records last."""
        try:
            return instant(self.last_confirmed_at)
        except (ValueError, OSError, OverflowError):
            return float("-inf")

    @property
    def saved_date(self) -> str:
        """Local write date of this version, independent of its evidence and validity."""
        return local_date(self.created_at) or "unrecorded"

    @property
    def saved_timestamp(self) -> str:
        return local_timestamp(self.created_at) if _local_time(self.created_at) else "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.record_id,
            "kind": self.kind,
            "content": self.content,
            "source_session_id": self.source_session_id,
            "source_message_id": self.source_message_id,
            "created_at": self.created_at,
            "last_confirmed_at": self.last_confirmed_at,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "confidence": self.confidence,
            "salience": self.salience,
            "status": self.status,
            "supersedes_id": self.supersedes_id,
            "tags": list(self.tags),
            "metadata": dict(self.metadata),
        }


class MemoryRecordRepository:
    def __init__(self, path: str | Path, lock: threading.RLock | None = None):
        self.path = Path(path)
        self._lock = lock or threading.RLock()
        self._tx: sqlite3.Connection | None = None
        self.fts_enabled = False
        self._initialize()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        # Even direct callers must wait for the owner before inspecting or borrowing _tx.
        with self._lock:
            if self._tx is not None:
                db = self._tx
                # SQLite resolves a repeated savepoint name to the innermost one.
                db.execute("SAVEPOINT memory_operation")
                try:
                    yield db
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK TO memory_operation")
                        db.execute("RELEASE memory_operation")
                    raise
                else:
                    db.execute("RELEASE memory_operation")
                return
            with closing(sqlite3.connect(self.path, timeout=10)) as db:
                db.row_factory = sqlite3.Row
                db.create_function("memory_holds", 2, holds_at, deterministic=True)
                db.execute("PRAGMA busy_timeout=10000")
                db.execute("PRAGMA foreign_keys=ON")
                with db:
                    yield db

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Serialize the decision and its memory operations on one connection."""
        with self._lock:
            previous = self._tx
            try:
                with self._connection() as db:
                    if previous is None:
                        db.execute("BEGIN IMMEDIATE")
                        self._tx = db
                    yield
            finally:
                self._tx = previous

    def _initialize(self) -> None:
        with self._lock, self._connection() as db:
            enable_wal(db)
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS memory_records (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source_session_id TEXT NOT NULL DEFAULT '',
                    source_message_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    last_confirmed_at TEXT NOT NULL,
                    valid_from TEXT NOT NULL,
                    valid_until TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL,
                    salience REAL NOT NULL,
                    status TEXT NOT NULL,
                    supersedes_id TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_memory_records_status_kind
                    ON memory_records(status, kind);
                CREATE INDEX IF NOT EXISTS idx_memory_records_source_session
                    ON memory_records(source_session_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_memory_records_source_message
                    ON memory_records(source_message_id) WHERE source_message_id <> '';
                CREATE INDEX IF NOT EXISTS idx_memory_records_supersedes
                    ON memory_records(supersedes_id);
                CREATE TABLE IF NOT EXISTS memory_usage (
                    record_id TEXT PRIMARY KEY,
                    recalls INTEGER NOT NULL DEFAULT 0,
                    reads INTEGER NOT NULL DEFAULT 0,
                    last_used_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS memory_proposals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    decided_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS memory_review_counts (
                    day TEXT NOT NULL, source TEXT NOT NULL, metric TEXT NOT NULL, total INTEGER NOT NULL,
                    PRIMARY KEY (day, source, metric)
                );
                CREATE TABLE IF NOT EXISTS wiki_passes (
                    id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT NOT NULL, model TEXT NOT NULL,
                    digest_ids TEXT NOT NULL, operations TEXT NOT NULL, status TEXT NOT NULL,
                    error_type TEXT NOT NULL DEFAULT '', error_code TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS wiki_digests (
                    id INTEGER PRIMARY KEY, session_key TEXT NOT NULL, branch TEXT NOT NULL,
                    start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL, file_identity TEXT NOT NULL,
                    fingerprints TEXT NOT NULL, checkpoint TEXT NOT NULL DEFAULT '{}', claims TEXT NOT NULL,
                    model TEXT NOT NULL, created_at TEXT NOT NULL, day TEXT NOT NULL, status TEXT NOT NULL,
                    pass_id INTEGER REFERENCES wiki_passes(id)
                );
                CREATE INDEX IF NOT EXISTS idx_wiki_digest_cursor ON wiki_digests(session_key, branch, id);
                CREATE INDEX IF NOT EXISTS idx_wiki_digest_pending ON wiki_digests(status, day, id);
                CREATE TABLE IF NOT EXISTS wiki_input_receipts (
                    receipt TEXT PRIMARY KEY, outcome INTEGER NOT NULL, clipped INTEGER NOT NULL, observed REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wiki_merge_coverage (
                    pass_id INTEGER PRIMARY KEY REFERENCES wiki_passes(id),
                    parent INTEGER UNIQUE REFERENCES wiki_passes(id),
                    total INTEGER NOT NULL, ignored TEXT NOT NULL, remaining TEXT NOT NULL,
                    state TEXT NOT NULL, authorization TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wiki_recovery_runs (
                    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, model TEXT NOT NULL, authorization TEXT NOT NULL,
                    state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', day TEXT NOT NULL,
                    ceiling INTEGER NOT NULL, requests INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS wiki_recovery_items (
                    run_id INTEGER NOT NULL REFERENCES wiki_recovery_runs(id), claim_id TEXT NOT NULL,
                    source_pass INTEGER NOT NULL, page TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0, pass_id INTEGER REFERENCES wiki_passes(id),
                    PRIMARY KEY(run_id,claim_id)
                );
                CREATE INDEX IF NOT EXISTS idx_wiki_recovery_pass ON wiki_recovery_items(pass_id);
                CREATE TABLE IF NOT EXISTS wiki_recovery_checks (
                    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES wiki_recovery_runs(id),
                    page TEXT NOT NULL, checked_at TEXT NOT NULL, detail TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wiki_session_work (
                    session_key TEXT PRIMARY KEY, branch TEXT NOT NULL, stamp TEXT NOT NULL,
                    complete INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', retry_at REAL NOT NULL DEFAULT 0,
                    staged TEXT NOT NULL DEFAULT '', staged_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS wiki_citations (
                    page_id TEXT NOT NULL REFERENCES memory_records(id) ON DELETE CASCADE,
                    archive_message_id INTEGER NOT NULL, PRIMARY KEY(page_id, archive_message_id)
                );
                CREATE INDEX IF NOT EXISTS idx_wiki_citation_message ON wiki_citations(archive_message_id);
                CREATE TABLE IF NOT EXISTS memory_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            try:
                self._initialize_fts(db)
            except sqlite3.DatabaseError:
                if db.in_transaction:
                    db.rollback()
                self.fts_enabled = self._fts_usable(db)
                if not self.fts_enabled:
                    self._detach_fts_triggers(db)

    @staticmethod
    def _fts_sql(db: sqlite3.Connection) -> str:
        row = db.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name='memory_records_fts'"
        ).fetchone()
        return "" if row is None else str(row["sql"] or "")

    @classmethod
    def _fts_uses_trigram(cls, db: sqlite3.Connection) -> bool:
        definition = " ".join(cls._fts_sql(db).casefold().split())
        return re.search(r"tokenize\s*=\s*['\"]?trigram\b", definition) is not None

    @classmethod
    def _fts_usable(cls, db: sqlite3.Connection) -> bool:
        if not cls._fts_sql(db):
            return False
        try:
            db.execute(
                "SELECT rowid FROM memory_records_fts "
                "WHERE memory_records_fts MATCH ? LIMIT 1",
                ('"contextindexprobe"',),
            ).fetchone()
            db.execute(
                "INSERT INTO memory_records_fts(memory_records_fts) "
                "VALUES('integrity-check')"
            )
        except sqlite3.DatabaseError:
            if db.in_transaction:
                db.rollback()
            return False
        return True

    @staticmethod
    def _detach_fts_triggers(db: sqlite3.Connection) -> None:
        try:
            db.executescript(
                "BEGIN IMMEDIATE;"
                + _DROP_MEMORY_FTS_TRIGGERS_SQL
                + "COMMIT;"
            )
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise

    def _initialize_fts(self, db: sqlite3.Connection) -> None:
        if not self._fts_uses_trigram(db):
            self._rebuild_fts_trigram(db)
        else:
            old = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='memory_records_ai'").fetchone()
            if old and "new.kind" not in old[0]:
                db.executescript("BEGIN IMMEDIATE;" + _DROP_MEMORY_FTS_TRIGGERS_SQL + _MEMORY_FTS_TRIGGERS_SQL
                                 + "COMMIT;")
            else:
                db.executescript(_MEMORY_FTS_TRIGGERS_SQL)
            db.execute(
                "INSERT INTO memory_records_fts(id, content, tags) "
                "SELECT r.id, r.content, r.tags_json FROM memory_records AS r "
                "WHERE r.kind != 'page' AND NOT EXISTS ("
                "SELECT 1 FROM memory_records_fts AS f WHERE f.id = r.id)"
            )
        db.execute("DELETE FROM memory_records_fts WHERE id IN (SELECT id FROM memory_records WHERE kind='page')")
        if not self._fts_usable(db):
            raise sqlite3.DatabaseError("memory records FTS integrity check failed")
        self.fts_enabled = True

    @staticmethod
    def _rebuild_fts_trigram(db: sqlite3.Connection) -> None:
        try:
            db.executescript(
                "BEGIN IMMEDIATE;"
                + _DROP_MEMORY_FTS_TRIGGERS_SQL
                + "DROP TABLE IF EXISTS memory_records_fts;"
                + _MEMORY_FTS_TABLE_SQL
                + "INSERT INTO memory_records_fts(id, content, tags) "
                "SELECT id, content, tags_json FROM memory_records WHERE kind != 'page';"
                + _MEMORY_FTS_TRIGGERS_SQL
                + "COMMIT;"
            )
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise

    @staticmethod
    def _validate_kind(kind: str) -> str:
        value = str(kind).strip().lower()
        if value not in MEMORY_KINDS:
            raise ValueError(f"Unknown memory kind: {kind}")
        return value

    @staticmethod
    def _score(value: float, label: str) -> float:
        score = float(value)
        if not 0.0 <= score <= 1.0:
            raise ValueError(f"{label} must be between 0 and 1")
        return score

    @staticmethod
    def _timestamp(value: str | None, *, default: str = "") -> str:
        text = str(value or default).strip()
        if not text:
            return ""
        try:
            datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"Invalid ISO timestamp: {text}") from exc
        return text

    @staticmethod
    def _tags(values: Iterable[str]) -> tuple[str, ...]:
        clean = []
        for raw in values:
            value = " ".join(str(raw).strip().split())
            if value and value not in clean:
                clean.append(value)
        if len(clean) > 32:
            raise ValueError("Memory records support at most 32 tags")
        if any(len(item) > 80 for item in clean):
            raise ValueError("Memory tag is too long (max 80 characters)")
        return tuple(clean)

    def add(
        self,
        *,
        kind: str,
        content: str,
        source_session_id: str = "",
        source_message_id: str = "",
        valid_from: str | None = None,
        last_confirmed_at: str | None = None,
        valid_until: str | None = None,
        confidence: float = 1.0,
        salience: float = 0.5,
        tags: Iterable[str] = (),
        metadata: dict[str, Any] | None = None,
        supersedes_id: str = "",
        record_id: str | None = None,
        _db: sqlite3.Connection | None = None,
    ) -> MemoryRecord:
        now = _now()
        values = {
            "id": str(record_id or uuid.uuid4().hex),
            "kind": self._validate_kind(kind),
            "content": str(content),
            "source_session_id": str(source_session_id),
            "source_message_id": str(source_message_id),
            "created_at": now,
            "last_confirmed_at": self._timestamp(last_confirmed_at, default=now),
            "valid_from": self._timestamp(valid_from, default=now),
            "valid_until": self._timestamp(valid_until),
            "confidence": self._score(confidence, "confidence"),
            "salience": self._score(salience, "salience"),
            "status": "active",
            "supersedes_id": str(supersedes_id),
            "tags_json": json.dumps(self._tags(tags), ensure_ascii=False),
            "metadata_json": json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True),
        }
        with self._write_connection(_db) as db:
            self._insert(db, values, metadata)
            row = db.execute("SELECT * FROM memory_records WHERE id=?", (values["id"],)).fetchone()
            return self._from_row(row)

    def _insert(self, db: sqlite3.Connection, values: dict[str, Any], metadata: dict[str, Any] | None) -> None:
        db.execute("""
            INSERT INTO memory_records(
                id, kind, content, source_session_id, source_message_id, created_at, last_confirmed_at,
                valid_from, valid_until, confidence, salience, status, supersedes_id, tags_json, metadata_json
            ) VALUES (
                :id, :kind, :content, :source_session_id, :source_message_id, :created_at, :last_confirmed_at,
                :valid_from, :valid_until, :confidence, :salience, :status, :supersedes_id, :tags_json, :metadata_json
            )
        """, values)
        if metadata and metadata.get("standing"):
            self._save_standing_change(db, values["id"], metadata)

    @contextmanager
    def core_transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        """Serialize core-file writes with migrations, including across backend instances."""
        with self._lock, self._connection() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @contextmanager
    def _write_connection(self, db: sqlite3.Connection | None, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        if db is None:
            with self._lock, self._connection() as connection:
                if immediate and not connection.in_transaction:
                    connection.execute("BEGIN IMMEDIATE")
                yield connection
        else:
            if not db.in_transaction:
                raise ValueError("An active memory transaction is required")
            yield db

    def insert_core_migration(self, db: sqlite3.Connection, records: list[MemoryRecord], meta: dict[str, Any]) -> None:
        for record in records:
            values = record.to_dict()
            values["tags_json"] = json.dumps(record.tags, ensure_ascii=False)
            values["metadata_json"] = json.dumps(record.metadata, ensure_ascii=False, sort_keys=True)
            self._insert(db, values, record.metadata)
        db.execute("INSERT INTO memory_meta(key, value) VALUES ('core_migration', ?)", (json.dumps(meta),))

    def roll_back_core_migration(self, db: sqlite3.Connection, records: list[MemoryRecord], meta: dict[str, Any]) -> None:
        at = _now()
        for record in records:
            events = list(record.metadata.get("lifecycle_events", []))
            events.append({"at": at, "event": "core_migration_rolled_back"})
            metadata = {**record.metadata, "lifecycle_events": events[-30:]}
            db.execute("UPDATE memory_records SET status='forgotten', metadata_json=? WHERE id=? AND status='active'",
                       (json.dumps(metadata, ensure_ascii=False, sort_keys=True), record.record_id))
        db.execute("INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('core_migration_rolled_back', ?)",
                   (json.dumps({**meta, "rolled_back_at": at}),))
        db.execute("DELETE FROM memory_meta WHERE key='core_migration'")

    def has_meta(self, key: str) -> bool:
        with self._lock, self._connection() as db:
            return db.execute("SELECT 1 FROM memory_meta WHERE key=?", (key,)).fetchone() is not None

    def get(self, record_id: str, *, include_pages: bool = False) -> MemoryRecord | None:
        with self._lock, self._connection() as db:
            sql = "SELECT * FROM memory_records WHERE id=?" + ("" if include_pages else " AND kind != 'page'")
            row = db.execute(sql, (str(record_id),)).fetchone()
        return self._from_row(row) if row else None

    @staticmethod
    def _save_standing_change(db: sqlite3.Connection, record_id: str, metadata: dict[str, Any]) -> None:
        events = metadata.get("lifecycle_events")
        if not isinstance(events, list) or not events or not isinstance(events[-1], dict):
            return
        event = events[-1]
        if event.get("event") == "standing" and {"at", "source", "to"} <= event.keys():
            change = {"at": event["at"], "source": event["source"], "memory_id": record_id, "to": event["to"]}
            db.execute("INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('standing_last_change', ?)",
                       (json.dumps(change, ensure_ascii=False),))

    def update_metadata(
        self, record_id: str, metadata: dict[str, Any] | Callable[[MemoryRecord], dict[str, Any]],
    ) -> MemoryRecord:
        """Update an active record in place. A transform sees the latest committed metadata."""
        with self._lock, self._connection() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM memory_records WHERE id=? AND status='active' AND kind != 'page'", (record_id,)).fetchone()
            if row is None:
                raise ValueError(f"Active memory not found: {record_id}")
            record = self._from_row(row)
            updated = metadata(record) if callable(metadata) else metadata
            if record.metadata != updated:
                db.execute("UPDATE memory_records SET metadata_json=? WHERE id=?",
                           (json.dumps(updated, ensure_ascii=False, sort_keys=True), record_id))
                if record.metadata.get("standing") != updated.get("standing"):
                    self._save_standing_change(db, record_id, updated)
            return replace(record, metadata=updated)

    def list_records(self, *, status: str = "", limit: int | None = 1000, include_pages: bool = False,
                     valid_at: float | None = None, workspace_key: str | None = None) -> list[MemoryRecord]:
        """List records without invoking FTS ranking.

        Core Block assembly needs a complete, deterministic view rather than a
        query-ranked recall result capped at the normal prompt recall limit.
        Pass limit=None for a complete scan. A workspace sees global and matching project records.
        Use valid_at to exclude expired records even before maintenance has updated their status.
        """
        clean_status = str(status).strip().lower()
        if clean_status and clean_status not in MEMORY_STATUSES:
            raise ValueError(f"Unknown memory status: {status}")
        sql = "SELECT * FROM memory_records WHERE " + ("1" if include_pages else "kind != 'page'")
        params: list[Any] = []
        if clean_status:
            sql += " AND status=?"
            params.append(clean_status)
        if workspace_key is not None:
            # A corrupt legacy row cannot prove its scope and must not break selection of other records.
            sql += """ AND CASE WHEN json_valid(metadata_json) THEN
                        json_extract(metadata_json, '$.scope') IS NOT 'project'
                        OR (? != '' AND json_extract(metadata_json, '$.workspace_key') = ?) END"""
            params.extend((workspace_key, workspace_key))
        if valid_at is not None:
            sql += " AND memory_holds(valid_until, ?)"
            params.append(valid_at)
        sql += " ORDER BY created_at, id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(1, min(int(limit), 5000)))
        with self._lock, self._connection() as db:
            rows = db.execute(sql, params).fetchall()
        return [self._from_row(row) for row in rows]

    def resolve_prefix(self, record_id: str, *, active_only: bool = False, include_pages: bool = False) -> MemoryRecord | None:
        """Resolve a full or abbreviated record id without guessing on ambiguity."""
        needle = str(record_id).strip().lower().lstrip("#")
        if not needle:
            return None
        clauses = ["lower(id) LIKE ?"]
        if not include_pages:
            clauses.append("kind != 'page'")
        params: list[Any] = [f"{needle}%"]
        if active_only:
            clauses.append("status = 'active'")
        with self._lock, self._connection() as db:
            rows = db.execute(
                "SELECT * FROM memory_records WHERE " + " AND ".join(clauses) + " ORDER BY created_at DESC LIMIT 2",
                params,
            ).fetchall()
        if len(rows) > 1:
            raise ValueError(f"Memory id prefix is ambiguous: {record_id}")
        return self._from_row(rows[0]) if rows else None

    def recall(
        self,
        query: str = "",
        *,
        kinds: Iterable[str] = (),
        limit: int = 8,
        now: str | None = None,
        include_pages: bool = False,
    ) -> list[MemoryRecord]:
        clean_kinds = tuple(self._validate_kind(kind) for kind in kinds)
        limit = max(1, min(int(limit), 50))
        current = self._timestamp(now, default=_now())
        query = " ".join(str(query).strip().split())
        if query and self.fts_enabled and not include_pages:
            try:
                matches = self._recall_fts(query, clean_kinds, limit, current)
                if matches:
                    return matches
            except sqlite3.OperationalError:
                pass
        return self._recall_like(query, clean_kinds, limit, current, include_pages=include_pages)

    @staticmethod
    def _fts_query(query: str) -> str:
        terms = re.findall(r"[^\s\"'()]+", query)
        return " OR ".join(f'"{term.replace(chr(34), "")}"' for term in terms[:12])

    def _recall_fts(self, query: str, kinds: tuple[str, ...], limit: int, now: str) -> list[MemoryRecord]:
        match = self._fts_query(query)
        if not match:
            return []
        kind_sql = ""
        params: list[Any] = [match, now, instant(now)]
        if kinds:
            kind_sql = f" AND r.kind IN ({','.join('?' for _ in kinds)})"
            params.extend(kinds)
        params.append(limit)
        with self._lock, self._connection() as db:
            rows = db.execute(
                """
                SELECT r.* FROM memory_records_fts f
                JOIN memory_records r ON r.id = f.id
                WHERE memory_records_fts MATCH ?
                  AND r.status = 'active' AND r.kind != 'page'
                  AND r.valid_from <= ?
                  AND memory_holds(r.valid_until, ?)
                """ + kind_sql + " ORDER BY bm25(memory_records_fts), r.salience DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def _recall_like(self, query: str, kinds: tuple[str, ...], limit: int, now: str, *, include_pages: bool = False) -> list[MemoryRecord]:
        clauses = ["status = 'active'", "valid_from <= ?", "memory_holds(valid_until, ?)"]
        if not include_pages:
            clauses.append("kind != 'page'")
        params: list[Any] = [now, instant(now)]
        if query:
            # Short trigram terms and environments without FTS still need a
            # deterministic local fallback without an embedding service.
            terms = [query]
            terms.extend(term for term in query.split() if term not in terms)
            terms = terms[:12]
            term_clauses = []
            for term in terms:
                term_clauses.append("(content LIKE ? OR tags_json LIKE ?)")
                needle = f"%{term}%"
                params.extend([needle, needle])
            clauses.append("(" + " OR ".join(term_clauses) + ")")
        if kinds:
            clauses.append(f"kind IN ({','.join('?' for _ in kinds)})")
            params.extend(kinds)
        params.append(limit)
        with self._lock, self._connection() as db:
            rows = db.execute(
                "SELECT * FROM memory_records WHERE " + " AND ".join(clauses)
                + " ORDER BY salience DESC, created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def supersede(
        self,
        record_id: str,
        *,
        content: str,
        source_session_id: str = "",
        source_message_id: str = "",
        valid_from: str | None = None,
        last_confirmed_at: str | None = None,
        previous_valid_until: str | None = None,
        valid_until: str | None = None,
        confidence: float = 1.0,
        salience: float | None = None,
        tags: Iterable[str] | None = None,
        metadata: dict[str, Any] | None = None,
        expected_content: str | None = None,
        include_pages: bool = False,
        _db: sqlite3.Connection | None = None,
    ) -> MemoryRecord:
        """End the old version and inherit its expiry unless explicitly changed ("" clears it)."""
        replacement_id = uuid.uuid4().hex
        now = _now()
        with self._write_connection(_db, immediate=True) as db:
            # A proposal may wait while another process corrects this record.
            # Check and replace under one SQLite write lock, with no orphaned
            # replacement if validation or the old-record update fails.
            sql = "SELECT * FROM memory_records WHERE id=? AND status='active'"
            if not include_pages:
                sql += " AND kind != 'page'"
            row = db.execute(sql, (record_id,)).fetchone()
            if row is None:
                raise ValueError(f"Active memory record not found: {record_id}")
            old = self._from_row(row)
            if expected_content is not None and old.content != expected_content:
                raise ValueError("Memory changed; inspect it before correcting")
            db.execute(
                """INSERT INTO memory_records(
                    id, kind, content, source_session_id, source_message_id,
                    created_at, last_confirmed_at, valid_from, valid_until,
                    confidence, salience, status, supersedes_id, tags_json, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)""",
                (replacement_id, old.kind, str(content), str(source_session_id), str(source_message_id),
                 now, self._timestamp(last_confirmed_at, default=now), self._timestamp(valid_from, default=now),
                 old.valid_until if valid_until is None else self._timestamp(valid_until),
                 self._score(confidence, "confidence"),
                 old.salience if salience is None else self._score(salience, "salience"), old.record_id,
                 json.dumps(self._tags(old.tags if tags is None else tags), ensure_ascii=False),
                 json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True)),
            )
            db.execute(
                "UPDATE memory_records SET status='superseded', valid_until=? WHERE id=? AND status='active'",
                (self._timestamp(previous_valid_until, default=now), old.record_id),
            )
            row = db.execute("SELECT * FROM memory_records WHERE id=?", (replacement_id,)).fetchone()
            return self._from_row(row)

    def forget(self, record_id: str) -> bool:
        with self._lock, self._connection() as db:
            cursor = db.execute(
                "UPDATE memory_records SET status='forgotten', valid_until=? WHERE id=? AND status='active' AND kind != 'page'",
                (_now(), str(record_id)),
            )
            return cursor.rowcount > 0

    def note_use(self, record_ids: Iterable[str], *, read: bool = False, now: str | None = None) -> None:
        """Count a recall into a turn, or an explicit read, for each record."""
        with self._lock:
            note_record_use(self.path, record_ids, read=read, now=now, timeout=10.0)

    def usage(self) -> dict[str, tuple[int, int, str]]:
        """Recalls, reads and last use per record that has been used."""
        with self._lock, self._connection() as db:
            rows = db.execute("SELECT record_id, recalls, reads, last_used_at FROM memory_usage "
                              "WHERE NOT EXISTS (SELECT 1 FROM memory_records WHERE id=record_id AND kind='page')").fetchall()
        return {str(row["record_id"]): (int(row["recalls"]), int(row["reads"]), str(row["last_used_at"]))
                for row in rows}

    def add_proposals(self, items: Iterable[tuple[dict[str, Any], list[dict[str, Any]]]], *, model: str) -> list[int]:
        """Store proposed memory changes (payload, evidence) as pending."""
        ids = []
        with self._lock, self._connection() as db:
            for payload, evidence in items:
                cursor = db.execute(
                    "INSERT INTO memory_proposals(created_at, status, payload_json, evidence_json, model) "
                    "VALUES (?, 'pending', ?, ?, ?)",
                    (_now(), json.dumps(payload, ensure_ascii=False), json.dumps(evidence, ensure_ascii=False), model),
                )
                ids.append(int(cursor.lastrowid or 0))
        return ids

    # Older pending revisions did not record the deadline that the revision would inherit.
    # Join the exact live target for both the preview and the decision, without rewriting
    # historical payloads or replacing an explicit expiry snapshot on newer proposals.
    _PROPOSAL_ROWS = """
        SELECT p.*, r.valid_until AS inherited_expiry
        FROM memory_proposals p LEFT JOIN memory_records r
            ON p.status='pending' AND r.status='active' AND r.id=json_extract(p.payload_json, '$.memory_id')
    """

    def proposals(self, *, status: str = "pending") -> list[dict[str, Any]]:
        with self._lock, self._connection() as db:
            rows = db.execute(
                self._PROPOSAL_ROWS + " WHERE p.status = ? ORDER BY p.id", (status,)
            ).fetchall()
        return [self._proposal(row) for row in rows]

    @staticmethod
    def _proposal(row: sqlite3.Row) -> dict[str, Any]:
        payload = json.loads(row["payload_json"])
        if payload.get("action") == "revise" and row["inherited_expiry"]:
            payload.setdefault("previous_expiry", row["inherited_expiry"])
        return {
            "id": int(row["id"]), "created_at": str(row["created_at"]), "status": str(row["status"]),
            "model": str(row["model"]), **payload,
            "evidence": json.loads(row["evidence_json"]),
        }

    @staticmethod
    def _review_counts(db: sqlite3.Connection, day: date, source: str, counts: dict[str, int]) -> None:
        db.executemany(
            "INSERT INTO memory_review_counts(day,source,metric,total) VALUES(?,?,?,?) "
            "ON CONFLICT(day,source,metric) DO UPDATE SET total=total+excluded.total",
            [(day.isoformat(), source, name, n) for name, n in counts.items() if n],
        )

    def count_review(self, day: date, source: str, counts: dict[str, int]) -> None:
        with self._lock, self._connection() as db:
            self._review_counts(db, day, source, counts)

    def pending_proposal(self, proposal_id: int) -> dict[str, Any] | None:
        with self._lock, self._connection() as db:
            row = db.execute(self._PROPOSAL_ROWS + " WHERE p.id=? AND p.status='pending'",
                             (proposal_id,)).fetchone()
        return self._proposal(row) if row is not None else None

    def proposal_pending(self, proposal_id: int) -> bool:
        return self.pending_proposal(proposal_id) is not None

    def update_pending_proposal(self, proposal_id: int, payload: dict[str, Any]) -> None:
        """Retain the recorded evidence, model and decision state."""
        with self._connection() as db:
            db.execute("UPDATE memory_proposals SET payload_json=? WHERE id=? AND status='pending'",
                       (json.dumps(payload, ensure_ascii=False), proposal_id))

    def decide_proposal(self, proposal_id: int, status: str, *, automatic: bool = False) -> bool:
        """Move a pending proposal to accepted or dismissed; False if it was not pending."""
        if status not in {"accepted", "dismissed"}:
            raise ValueError(f"Invalid proposal decision: {status}")
        with self._lock, self._connection() as db:
            changed = db.execute(
                "UPDATE memory_proposals SET status = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
                (status, _now(), int(proposal_id)),
            ).rowcount
            if changed and status == "accepted":
                try:
                    self._review_counts(db, date.today(), "decision", {"automatic" if automatic else "manual": 1})
                except sqlite3.Error:
                    if not db.in_transaction:
                        raise
                    logging.getLogger(__name__).warning("Could not record memory acceptance counts")
        return bool(changed)

    def meta(self, key: str, default: str = "") -> str:
        with self._lock, self._connection() as db:
            row = db.execute("SELECT value FROM memory_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._connection() as db:
            db.execute(
                "INSERT INTO memory_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def stats(self) -> dict[str, Any]:
        with self._lock, self._connection() as db:
            rows = db.execute(
                "SELECT status, COUNT(*) AS count FROM memory_records WHERE kind != 'page' GROUP BY status"
            ).fetchall()
        counts = {status: 0 for status in MEMORY_STATUSES}
        counts.update({str(row["status"]): int(row["count"]) for row in rows})
        return {"fts_enabled": self.fts_enabled, "counts": counts, "total": sum(counts.values())}

    @staticmethod
    def _from_row(row: sqlite3.Row) -> MemoryRecord:
        return MemoryRecord(
            record_id=str(row["id"]),
            kind=str(row["kind"]),
            content=str(row["content"]),
            source_session_id=str(row["source_session_id"]),
            source_message_id=str(row["source_message_id"]),
            created_at=str(row["created_at"]),
            last_confirmed_at=str(row["last_confirmed_at"]),
            valid_from=str(row["valid_from"]),
            valid_until=str(row["valid_until"]),
            confidence=float(row["confidence"]),
            salience=float(row["salience"]),
            status=str(row["status"]),
            supersedes_id=str(row["supersedes_id"]),
            tags=_json_strings(row["tags_json"]),
            metadata=_json_object(row["metadata_json"]),
        )
