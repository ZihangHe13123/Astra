"""Rebuildable, archive-scoped vectors for canonical session and memory records.

Activity's existing vector table and encoding stay unchanged. This table contains
locators, revisions and vectors, never memory bodies. Query readers do not migrate it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
import hashlib
import math
import os
from pathlib import Path
import sqlite3
import struct
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence

from ..activity_store import _redact_text
from ..session_identity import retained_sql
from . import embedder
from .record_source import _eligible_metadata, _epoch, _revision, record_kind_sql
from .session_source import session_revision
from .query import QueryPlan
from .sqlite_reader import open_readonly, remaining_read_ms
from .vector_index import VectorStore, matrix_from_blobs, row_norms, snapshot_version, vector_search

ENCODE_CHARS = 900
ARCHIVE_LIMIT = 5000
SESSION_INDEX_LIMIT = 100_000
SESSION_SCAN_BATCH = 1000
SESSION_VALIDATION_SECONDS = 0.200
_LAYOUT = "memory-evidence-v1"
_cache_lock = threading.Lock()
_cache: OrderedDict[tuple, tuple] = OrderedDict()


def archive_key(path: Path) -> str:
    return hashlib.sha256(os.path.normcase(str(path.expanduser().resolve())).encode()).hexdigest()


@dataclass(frozen=True)
class IndexItem:
    item_id: str
    revision: str
    timestamp: float
    available_at: float
    content: str = field(repr=False)

    @cached_property
    def text(self) -> str:
        """What is embedded, redacted and bounded. Each indexer pass encodes only a
        few changed items, so redaction runs for those, not the whole archive."""
        return _redact_text(self.content)[:ENCODE_CHARS]


def canonical_items(path: Path, source: str, *, limit: int = ARCHIVE_LIMIT) -> list[IndexItem]:
    with open_readonly(path, deadline_ms=2000) as db:
        if source == "session":
            has_source_key = any(r[1] == "source_session_key" for r in db.execute("PRAGMA table_info(sessions)"))
            rows = db.execute(
                "SELECT m.id, m.session_id, m.role, m.content, m.timestamp FROM messages m "
                "JOIN sessions s ON s.id = m.session_id "
                "WHERE m.role IN ('user', 'assistant') AND length(trim(m.content)) > 1 "
                f"AND NOT {retained_sql(has_source_key)} "
                "ORDER BY m.timestamp DESC, m.id DESC LIMIT ?", (limit,),
            ).fetchall()
            return [
                IndexItem(str(row["id"]), session_revision(row["session_id"], row["id"], row["role"],
                          row["content"], row["timestamp"]), float(row["timestamp"]), float(row["timestamp"]),
                          str(row["content"]))
                for row in rows
            ]
        if source != "memory":
            raise ValueError("Unknown semantic source")
        # The shared index spans workspaces; enforce learning scope when a
        # request reads canonical candidates, not while building the index.
        db.create_function("memory_eligible", 1, lambda raw: _eligible_metadata(raw, respect_scope=False), deterministic=True)
        # Each kind retains its own recent population in the shared vector table.
        def recent(pages_only: bool) -> str:
            return (
                f"SELECT * FROM memory_records WHERE status = 'active' AND {record_kind_sql(pages_only)} "
                "AND memory_eligible(metadata_json) AND length(trim(content)) > 1 "
                "ORDER BY last_confirmed_at DESC, id LIMIT ?"
            )

        rows = db.execute(
            f"SELECT * FROM ({recent(False)}) UNION ALL SELECT * FROM ({recent(True)}) "
            "ORDER BY last_confirmed_at DESC, id",
            (limit, limit),
        ).fetchall()
        return [IndexItem(str(row["id"]), _revision(row), _epoch(row["last_confirmed_at"]),
                          _epoch(row["created_at"]), str(row["content"]))
                for row in rows]


def _blob(vector: Sequence[float]) -> bytes:
    values = [float(value) for value in vector]
    if not values or len(values) > 16384 or not all(math.isfinite(value) for value in values):
        raise ValueError("Invalid semantic vector")
    if not any(values):
        raise ValueError("Zero semantic vector")
    return struct.pack(f"<{len(values)}f", *values)


class EvidenceVectorStore(VectorStore):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self._connection.execute(
            """CREATE TABLE IF NOT EXISTS context_memory_vectors (
                source TEXT NOT NULL, archive TEXT NOT NULL, item_id TEXT NOT NULL,
                revision TEXT NOT NULL, layout TEXT NOT NULL, timestamp REAL NOT NULL,
                available_at REAL NOT NULL, vec BLOB NOT NULL,
                PRIMARY KEY(source, archive, item_id))"""
        )
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS context_memory_vectors_order ON context_memory_vectors "
            "(source, archive, layout, timestamp DESC, item_id)"
        )
        self._track_changes("context_memory_vectors")

    def revisions(self, source: str, archive: str) -> dict[str, str]:
        return dict(self._connection.execute(
            "SELECT item_id, revision FROM context_memory_vectors WHERE source=? AND archive=? AND layout=?",
            (source, archive, _LAYOUT),
        ))

    def pending_memories(self, archive: str, items: list[IndexItem]) -> list[IndexItem]:
        # A zone change can move an offsetless memory across a search boundary without editing it.
        indexed = set(self._connection.execute(
            "SELECT item_id, revision, timestamp, available_at FROM context_memory_vectors "
            "WHERE source='memory' AND archive=? AND layout=?", (archive, _LAYOUT),
        ))
        return [item for item in items
                if (item.item_id, item.revision, item.timestamp, item.available_at) not in indexed]

    def write_batch(self, source: str, archive: str, items: Sequence[IndexItem],
                    vectors: Sequence[Sequence[float]]) -> None:
        if len(items) != len(vectors):
            raise ValueError("Embedding count mismatch")
        blobs = [_blob(vector) for vector in vectors]
        if len({len(value) for value in blobs}) > 1:
            raise ValueError("Embedding dimension mismatch")
        existing = self._connection.execute(
            "SELECT length(vec) FROM context_memory_vectors LIMIT 1",
        ).fetchone()
        if blobs and existing is not None and existing[0] != len(blobs[0]):
            raise ValueError("Embedding dimension changed; build a separate vector index")
        rows = [(source, archive, item.item_id, item.revision, _LAYOUT,
                 item.timestamp, item.available_at, blob) for item, blob in zip(items, blobs)]
        with self._connection:
            self._connection.executemany(
                "INSERT INTO context_memory_vectors VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(source, archive, item_id) DO UPDATE SET revision=excluded.revision, "
                "layout=excluded.layout, timestamp=excluded.timestamp, "
                "available_at=excluded.available_at, vec=excluded.vec", rows,
            )
            self._bump_revision()

    def prune(self, source: str, archive: str, retained: set[str]) -> int:
        ids = [row[0] for row in self._connection.execute(
            "SELECT item_id FROM context_memory_vectors WHERE source=? AND archive=?", (source, archive),
        ) if row[0] not in retained]
        if ids:
            with self._connection:
                self._connection.executemany(
                    "DELETE FROM context_memory_vectors WHERE source=? AND archive=? AND item_id=?",
                    ((source, archive, item) for item in ids),
                )
                self._bump_revision()
        return len(ids)


def rebuild_source(path: Path, vectors_db: Path, source: str, *, backend=None,
                   max_encode: int | None = None, force: bool = False) -> dict[str, int]:
    items = canonical_items(path, source, limit=SESSION_INDEX_LIMIT if source == "session" else ARCHIVE_LIMIT)
    archive = archive_key(path)
    vectors_db.parent.mkdir(parents=True, exist_ok=True)
    store = EvidenceVectorStore(vectors_db)
    try:
        if force:
            pending = items
        elif source == "memory":
            pending = store.pending_memories(archive, items)
        else:
            existing = store.revisions(source, archive)
            pending = [item for item in items if existing.get(item.item_id) != item.revision]
        selected = pending if max_encode is None else pending[:max(0, max_encode)]
        encoded = 0
        if selected:
            backend = backend or embedder.get_embedder()
            if backend is None:
                raise RuntimeError("Embedding backend unavailable")
            for item in selected:
                vectors = backend.encode([item.text])
                if vectors is None:
                    raise RuntimeError("Embedding batch failed")
                store.write_batch(source, archive, [item], vectors)
                encoded += 1
        removed = store.prune(source, archive, {item.item_id for item in items})
        return {"encoded": encoded, "pending": len(pending) - encoded, "removed": removed, "retained": len(items)}
    finally:
        store.close()


def read_snapshot(
    vectors_db: Path, source: str, archive_path: Path, *,
    deadline_ms: int = 75, cancelled: Callable[[], bool] | None = None,
    with_norms: bool = False,
) -> tuple:
    """Read the cached (rows, matrix) pair, optionally including its row norms."""
    (data, norms), _ = _read_snapshot(vectors_db, source, archive_path, deadline_ms=deadline_ms, cancelled=cancelled)
    return (*data, norms) if with_norms else data


def warm_snapshot(vectors_db: Path, source: str, archive_path: Path, *,
                  cancelled: Callable[[], bool] = lambda: False) -> bool:
    """Fill the cache within a cooperative 2 s budget; false means version changed."""
    deadline = time.perf_counter() + 2.0

    def stopped() -> bool:
        return cancelled() or time.perf_counter() >= deadline

    _check_cancelled(stopped)
    if not archive_path.is_file():
        raise FileNotFoundError(archive_path)
    return _read_snapshot(vectors_db, source, archive_path, deadline_ms=2000, cancelled=stopped)[1]


def _check_cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise sqlite3.OperationalError("interrupted")


def _read_snapshot(vectors_db: Path, source: str, archive_path: Path, *, deadline_ms: int,
                   cancelled: Callable[[], bool] | None = None) -> tuple[tuple, bool]:
    _check_cancelled(cancelled)
    identity = embedder.embedding_identity()
    archive = archive_key(archive_path)
    scope = (str(vectors_db.resolve()), source, archive, identity)
    version = snapshot_version(vectors_db, source)
    with _cache_lock:
        previous = _cache.get(scope)
        if previous is not None and previous[0] == version:
            _check_cancelled(cancelled)
            _cache.move_to_end(scope)
            return previous[1], True
    _check_cancelled(cancelled)
    reader = (open_readonly(vectors_db, deadline_ms=deadline_ms, cancelled=cancelled)
              if cancelled is not None else open_readonly(vectors_db, deadline_ms=deadline_ms))
    with reader as db:
        _check_cancelled(cancelled)
        model = db.execute("SELECT identity FROM embedding_metadata LIMIT 1").fetchone()
        if model is None or model[0] != identity:
            raise ValueError("Vector model identity mismatch")
        rows = db.execute(
            "SELECT item_id, revision, timestamp, available_at, vec FROM context_memory_vectors "
            "WHERE source=? AND archive=? AND layout=? ORDER BY timestamp DESC, item_id LIMIT ?",
            (source, archive, _LAYOUT, 2 * ARCHIVE_LIMIT if source == "memory" else ARCHIVE_LIMIT),
        ).fetchall()
    _check_cancelled(cancelled)
    if any(len(row["vec"]) > 65536 for row in rows):
        raise ValueError("Invalid vector dimensions")
    matrix = matrix_from_blobs([row["vec"] for row in rows])
    matrix.flags.writeable = False
    _check_cancelled(cancelled)
    metadata = tuple((str(row["item_id"]), str(row["revision"]), float(row["timestamp"]),
                      float(row["available_at"])) for row in rows)
    result = ((metadata, matrix), row_norms(matrix))
    try:
        current = snapshot_version(vectors_db, source)
    except sqlite3.Error:
        current = None  # A writer holds the file: these rows stand, but are not cached.
    published = False
    with _cache_lock:
        _check_cancelled(cancelled)
        # A slower read must not replace a snapshot published after a WAL commit
        # or file replacement. The recheck opens SQLite, so it runs before this
        # lock; an entry that still slips through fails the next version check.
        if current == version:
            _cache[scope] = (version, result)
            _cache.move_to_end(scope)
            while len(_cache) > 4:
                _cache.popitem(last=False)
            published = True
    return result, published


@dataclass
class SessionVectorScan:
    # Each retained hit carries its own indexed revision for canonical validation.
    hits: list[tuple[str, float, str]] = field(default_factory=list)
    scores: dict[str, tuple[str, float]] | None = None
    scanned: int = 0
    oldest: float | None = None
    complete: bool = False


def session_vector_identity(vectors_db: Path, archive_path: Path, deadline: float) -> str | None:
    """An absent archive partition takes precedence over the encoder's state."""
    with open_readonly(vectors_db, remaining_read_ms(deadline)) as db:
        if db.execute("SELECT 1 FROM context_memory_vectors WHERE source='session' AND archive=? AND layout=? LIMIT 1",
                      (archive_key(archive_path), _LAYOUT)).fetchone() is None:
            return None
        row = db.execute("SELECT identity FROM embedding_metadata LIMIT 1").fetchone()
        return str(row[0]) if row else ""


def scan_session_vectors(
    vectors_db: Path, archive_path: Path, query_vector: Sequence[float], plan: QueryPlan, *,
    minimum: float, limit: int, all_scores: bool, deadline: float,
) -> SessionVectorScan:
    """Search the shared recent snapshot and stream older pages without caching them."""
    scan_until = deadline - SESSION_VALIDATION_SECONDS
    scan = SessionVectorScan(scores={} if all_scores else None)
    in_window: set[str] = set()

    def stopped() -> bool:
        return time.perf_counter() >= scan_until

    def consume(rows, matrix, *, skip: set[str], norms=None) -> None:
        indices = []
        for i, (key, _revision_id, stamp, available_at) in enumerate(rows):
            if key in skip:
                continue
            scan.scanned += 1
            scan.oldest = stamp if scan.oldest is None else min(scan.oldest, stamp)
            if plan.window_only and stamp < plan.time_start:
                scan.complete = True
                break
            if plan.allows(stamp) and available_at <= plan.cutoff:
                indices.append(i)
                if plan.contains(stamp):
                    in_window.add(key)
        if not indices:
            return
        if len(indices) != len(rows):
            matrix = matrix[indices]
            if norms is not None:
                norms = norms[indices]
        revisions = {rows[i][0]: rows[i][1] for i in indices}
        hits = vector_search(query_vector, matrix, list(revisions), k=len(indices), norms=norms,
                             include_nonpositive=scan.scores is not None)
        if scan.scores is not None:
            scan.scores.update((key, (revisions[key], score)) for key, score in hits)
        scan.hits.extend((key, score, revisions[key]) for key, score in hits if score >= minimum)
        scan.hits.sort(key=lambda hit: (hit[0] not in in_window, -hit[1], hit[0]))
        del scan.hits[limit:]

    rows, matrix, norms = read_snapshot(vectors_db, "session", archive_path, deadline_ms=remaining_read_ms(scan_until),
                                        cancelled=stopped, with_norms=True)
    consume(rows, matrix, skip=set(), norms=norms)
    if len(rows) < ARCHIVE_LIMIT or scan.complete:
        scan.complete = True
        return scan
    snapshot_ids = {row[0] for row in rows}
    cursor_stamp, cursor_id = rows[-1][2], rows[-1][0]
    if stopped():
        return scan
    archive = archive_key(archive_path)
    try:
        with open_readonly(vectors_db, remaining_read_ms(scan_until), cancelled=stopped) as db:
            # Pin a read transaction across pages. A writer may have committed since the snapshot.
            db.execute("BEGIN")
            model = db.execute("SELECT identity FROM embedding_metadata LIMIT 1").fetchone()
            if model is None or model[0] != embedder.embedding_identity():
                raise ValueError("Vector model identity mismatch")
            while not stopped():
                page = db.execute(
                    "SELECT item_id, revision, timestamp, available_at, vec FROM context_memory_vectors "
                    "WHERE source='session' AND archive=? AND layout=? AND timestamp <= ? "
                    "AND (timestamp < ? OR item_id > ?) ORDER BY timestamp DESC, item_id LIMIT ?",
                    (archive, _LAYOUT, cursor_stamp, cursor_stamp, cursor_id, SESSION_SCAN_BATCH),
                ).fetchall()
                if not page:
                    scan.complete = True
                    break
                consume([tuple(row[:4]) for row in page], matrix_from_blobs([row["vec"] for row in page]),
                        skip=snapshot_ids)
                if len(page) < SESSION_SCAN_BATCH or scan.complete:
                    scan.complete = True
                    break
                cursor_stamp, cursor_id = page[-1]["timestamp"], page[-1]["item_id"]
    except sqlite3.OperationalError:
        if not stopped():
            raise
    return scan
