#!/usr/bin/env python3
"""
Session Recall — Long-term conversation search for the local agent.

Usage (from agent tools):
    from agent.runtime.session_recall import SessionRecall
    sr = SessionRecall()
    sr.init_db()
    sr.log_message(session_id, "user", "hello")
    sr.log_message(session_id, "assistant", "hi back")
    results = sr.search("hello", limit=5)
    sessions = sr.browse(limit=10)
"""

from agent.runtime.paths import state_dir

import json
import logging
import os
import re
import sqlite3
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Collection, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

DB_DIR = state_dir()
DB_PATH = DB_DIR / "sessions.db"
SESSION_RECALL_DB_ENV = "ASTRA_SESSION_RECALL_DB"
logger = logging.getLogger(__name__)

_FTS_TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content)
    VALUES('delete', old.id, old.content);
END;
CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content)
    VALUES('delete', old.id, old.content);
    INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
END;
"""
# Two-character Chinese words (牙医, 车位) are shorter than a trigram, so
# messages_fts cannot find them. messages_cjk holds each message's distinct CJK
# character pairs. Python writes it in the same transaction as the message and
# records the highest indexed id; readers scan only messages past that id.
# Pure-SQL triggers keep deletes and edits exact for writers without this code.
CJK_PAIRS_TABLE = "messages_cjk"
CJK_PAIRS_THROUGH = "cjk_pairs_through"
_CJK_RUN = re.compile(r"[\u3400-\u9fff]{2,}")
_CJK_PAIRS_TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS messages_cjk_ad AFTER DELETE ON messages BEGIN
    DELETE FROM messages_cjk WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS messages_cjk_au AFTER UPDATE OF content ON messages BEGIN
    DELETE FROM messages_cjk WHERE rowid = old.id;
    UPDATE recall_meta SET value = CAST(min(CAST(value AS INTEGER), old.id - 1) AS TEXT)
    WHERE key = 'cjk_pairs_through';
END;
"""


def cjk_pairs(text: str) -> str:
    """Distinct overlapping CJK character pairs, space-separated for unicode61."""
    value = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return " ".join(dict.fromkeys(
        run[index:index + 2] for run in _CJK_RUN.findall(value) for index in range(len(run) - 1)
    ))


_DROP_FTS_TRIGGERS_SQL = """
DROP TRIGGER IF EXISTS messages_ai;
DROP TRIGGER IF EXISTS messages_ad;
DROP TRIGGER IF EXISTS messages_au;
"""


def _session_id() -> str:
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    suffix = uuid.uuid4().hex[:6]
    return f"{stamp}_{suffix}"


def _fmt_ts(ts: Optional[float]) -> str:
    if ts is None:
        return "unknown"
    try:
        dt = datetime.fromtimestamp(ts)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(ts)


@dataclass(frozen=True)
class TurnMessages:
    """Messages a turn wrote to one archive before its model ran."""

    path: Path
    ids: frozenset[int]


# The request a turn is answering is archived before the model runs, so a
# search during that turn would otherwise hand the request back as history.
_TURN_MESSAGES: ContextVar[TurnMessages | None] = ContextVar("astra_turn_archived_messages", default=None)


def turn_messages(recall: object, message_id: object) -> TurnMessages | None:
    """Identify the archive row written at the start of the turn."""
    if not isinstance(recall, SessionRecall):
        return None
    if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0:
        return None
    return TurnMessages(recall.db_path.resolve(), frozenset({message_id}))


def hide_turn_messages(messages: TurnMessages | None) -> Token[TurnMessages | None]:
    """Keep these messages out of conversation search until the token is restored."""
    return _TURN_MESSAGES.set(messages)


def restore_turn_messages(token: Token[TurnMessages | None]) -> None:
    try:
        _TURN_MESSAGES.reset(token)
    except ValueError:
        # Async generators can be finalized from another context.
        pass


def hidden_message_ids(recall: "SessionRecall") -> frozenset[int]:
    """Ids the running turn hides in this archive; another archive's ids never apply."""
    messages = _TURN_MESSAGES.get()
    if messages is None or recall.db_path.resolve() != messages.path:
        return frozenset()
    return messages.ids


def _hidden_clause(column: str, hide: Collection[int]) -> tuple[str, tuple[int, ...]]:
    """``AND column NOT IN (...)`` for hidden ids, or nothing when none are hidden."""
    ids = tuple(sorted(hide))
    if not ids:
        return "", ()
    return f" AND {column} NOT IN ({','.join('?' * len(ids))})", ids


def _shows_session(marks: str) -> str:
    """A session is listed unless it holds hidden messages and nothing else; bind the ids twice."""
    return (f"NOT (EXISTS (SELECT 1 FROM messages WHERE session_id = s.id AND id IN ({marks})) "
            f"AND NOT EXISTS (SELECT 1 FROM messages WHERE session_id = s.id AND id NOT IN ({marks})))")


# A scroll returns its anchor message whole up to this bound, so one long
# message can be read; its neighbours and all other views are short excerpts.
SCROLL_ANCHOR_CHARS = 20_000
_SCROLL_NEIGHBOUR_CHARS = 500
_WINDOW_CHARS = 200
_LIKE_SNIPPET_CHARS = 200
# Matches beyond the rows returned are counted exactly up to this many. Past it
# the count is a lower bound, which keeps a broad substring query from reading
# the whole archive only to count.
MATCH_COUNT_CAP = 1_000
_LIKE_TOKEN = re.compile(r'"([^"]*)"|(\S+)')


def _mark_cut(item: Dict[str, Any], shown: str, full: Optional[str]) -> Dict[str, Any]:
    """Flag an item whose text is only part of the stored message."""
    full = full or ""
    if shown != full:
        item["truncated"] = True
        item["content_chars"] = len(full)
    return item


class SearchResults(List[Dict[str, Any]]):
    """Search rows plus how the query was matched and how many messages match.

    ``matching`` is "fts" for the full-text index and "substring" when the
    query fell back to LIKE; ``note`` then says why and what that changes.
    ``total`` counts the matching messages, which can be more than the rows
    listed; with ``total_is_lower_bound`` set, at least that many match.
    """

    matching = "fts"
    note = ""
    total = 0
    total_is_lower_bound = False


def _count_matches(
    conn: sqlite3.Connection, fetched: int, limit: int, from_where: str, params: tuple,
) -> tuple[int, bool]:
    """Count a query's matches after ``limit + 1`` of its rows were fetched.

    Returns ``(count, is_lower_bound)``. A fetch that did not fill the extra
    row already saw every match, so nothing more is read. Otherwise the
    matches are counted up to MATCH_COUNT_CAP.
    """
    if fetched <= limit:
        return fetched, False
    try:
        counted = conn.execute(
            f"SELECT COUNT(*) FROM (SELECT 1 {from_where} LIMIT ?)", (*params, MATCH_COUNT_CAP + 1),
        ).fetchone()[0]
    except sqlite3.DatabaseError:
        return fetched, True
    if counted > MATCH_COUNT_CAP:
        return MATCH_COUNT_CAP, True
    return max(counted, fetched), False


def _like_alternatives(query: str) -> List[tuple[List[str], List[str]]]:
    """Read an FTS-style query as OR-alternatives of (required, excluded) substrings."""
    alternatives: List[tuple[List[str], List[str]]] = [([], [])]
    negate = False
    for phrase, word in _LIKE_TOKEN.findall(query):
        if word == "OR":
            alternatives.append(([], []))
            negate = False
        elif word == "NOT":
            negate = True
        elif word != "AND":
            term = (phrase or word).replace("*", "").strip('"').strip()
            if term:
                alternatives[-1][1 if negate else 0].append(term)
            negate = False
    # An alternative with nothing required would match almost every message.
    return [item for item in alternatives if item[0]]


def configured_session_recall_path() -> Path:
    configured = os.getenv(SESSION_RECALL_DB_ENV, "").strip()
    return Path(configured).expanduser() if configured else Path(DB_PATH).expanduser()


class SessionRecall:
    """Persistent session history with FTS5 search."""

    def __init__(self, db_path: Union[str, Path, None] = None):
        self._db_path = (
            Path(db_path).expanduser()
            if db_path is not None
            else configured_session_recall_path()
        )
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: Optional[sqlite3.Connection] = None
        self._fts_stale = False

    @property
    def db_path(self) -> Path:
        """The archive file this instance reads and writes."""
        return self._db_path

    # ── connection ────────────────────────────────────────────

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(
                str(self._db_path), timeout=5.0, check_same_thread=False
            )
            self._conn.row_factory = sqlite3.Row
            try:
                self._conn.execute("PRAGMA busy_timeout=5000")
                try:
                    self._conn.execute("PRAGMA journal_mode=WAL")
                except sqlite3.OperationalError as exc:
                    # WAL can be unavailable on locked or WSL-mounted
                    # databases. Recall is best-effort, so continue with the
                    # default journal mode instead of failing every request.
                    logger.warning(
                        "Session Recall WAL unavailable; falling back to default journal mode: %s",
                        exc,
                    )
                self._conn.execute("PRAGMA foreign_keys=ON")
            except sqlite3.Error:
                self._conn.close()
                self._conn = None
                raise
        return self._conn

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # ── schema ────────────────────────────────────────────────

    def init_db(self):
        """Create tables and FTS5 index if they don't exist."""
        try:
            self._init_db_once()
        except sqlite3.OperationalError:
            # A transient disk/lock failure during restart should not make
            # recall permanently unavailable for the process.
            self.close()
            time.sleep(0.1)
            self._init_db_once()

    def _init_db_once(self):
        conn = self._get_conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                title TEXT DEFAULT '',
                started_at REAL NOT NULL,
                ended_at REAL,
                message_count INTEGER DEFAULT 0,
                personality TEXT DEFAULT '',
                source_session_key TEXT,
                workspace_key TEXT,
                workspace_root TEXT
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL REFERENCES sessions(id),
                role TEXT NOT NULL CHECK(role IN ('user','assistant','tool','system')),
                content TEXT DEFAULT '',
                tool_name TEXT DEFAULT '',
                timestamp REAL NOT NULL,
                msg_index INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_messages_session
                ON messages(session_id, msg_index);

            CREATE TABLE IF NOT EXISTS recall_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
        """)
        stale = conn.execute(
            "SELECT 1 FROM recall_meta WHERE key='fts_stale' AND value='1'"
        ).fetchone() is not None
        fts_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'"
        ).fetchone() is not None
        if stale:
            try:
                self._rebuild_fts(conn)
            except sqlite3.DatabaseError as exc:
                logger.warning("Session Recall FTS rebuild failed; search remains degraded: %s", exc)
                self._detach_fts(conn, exc)
        elif not fts_exists:
            conn.executescript("""
                CREATE VIRTUAL TABLE messages_fts USING fts5(
                    content, content=messages, content_rowid=id, tokenize='trigram'
                );
            """ + _FTS_TRIGGERS_SQL)
        else:
            conn.executescript(_FTS_TRIGGERS_SQL)
        # Migrate legacy unicode61 FTS index to trigram for CJK support.
        fts_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='messages_fts'"
        ).fetchone()
        if fts_sql and "unicode61" in str(fts_sql[0]):
            self._migrate_fts_trigram(conn)
        session_columns = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "source_session_key" not in session_columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN source_session_key TEXT")
        if "workspace_key" not in session_columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN workspace_key TEXT")
        if "workspace_root" not in session_columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN workspace_root TEXT")
        conn.executescript("""
            CREATE INDEX IF NOT EXISTS idx_messages_timestamp
                ON messages(timestamp DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_messages_session_timestamp
                ON messages(session_id, timestamp DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_sessions_workspace_key
                ON sessions(workspace_key);
        """)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_source_key "
            "ON sessions(source_session_key) WHERE source_session_key IS NOT NULL"
        )
        conn.commit()
        if self._ensure_cjk_pairs(conn):
            # A first build after upgrade is bounded; later messages finish it.
            deadline = time.perf_counter() + 0.5
            while self._index_cjk_pairs(conn, 2000) and time.perf_counter() < deadline:
                pass

    @staticmethod
    def _ensure_cjk_pairs(conn: sqlite3.Connection) -> bool:
        try:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (CJK_PAIRS_TABLE,)
            ).fetchone() is None:
                try:
                    conn.execute(
                        f"CREATE VIRTUAL TABLE {CJK_PAIRS_TABLE} USING fts5("
                        "grams, content='', contentless_delete=1, tokenize='unicode61')"
                    )
                except sqlite3.OperationalError:
                    # SQLite before 3.43 cannot delete from a contentless table.
                    conn.execute(
                        f"CREATE VIRTUAL TABLE {CJK_PAIRS_TABLE} USING fts5("
                        "grams, detail=none, tokenize='unicode61')"
                    )
                conn.execute(
                    "INSERT INTO recall_meta(key, value) VALUES(?, '0') "
                    "ON CONFLICT(key) DO UPDATE SET value='0'",
                    (CJK_PAIRS_THROUGH,),
                )
            conn.executescript(_CJK_PAIRS_TRIGGERS_SQL)
            return True
        except sqlite3.DatabaseError as exc:
            conn.rollback()
            logger.warning("Session Recall short-word index unavailable: %s", exc)
            return False

    @staticmethod
    def _index_cjk_pairs(conn: sqlite3.Connection, limit: int) -> bool:
        """Index the oldest messages past the watermark; True when more remain.

        Idempotent: a concurrent writer may index the same rows again. Commits
        only a transaction it opened itself.
        """
        own = not conn.in_transaction
        try:
            if own:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT value FROM recall_meta WHERE key=?", (CJK_PAIRS_THROUGH,)
            ).fetchone()
            if row is None:
                if own:
                    conn.rollback()
                return False
            rows = conn.execute(
                "SELECT id, content FROM messages WHERE id > ? ORDER BY id LIMIT ?",
                (int(row[0]), limit),
            ).fetchall()
            if rows:
                conn.executemany(
                    f"INSERT OR REPLACE INTO {CJK_PAIRS_TABLE}(rowid, grams) VALUES (?, ?)",
                    [(message_id, grams) for message_id, content in rows if (grams := cjk_pairs(content))],
                )
                conn.execute(
                    "UPDATE recall_meta SET value=? WHERE key=?", (str(rows[-1][0]), CJK_PAIRS_THROUGH)
                )
            if own:
                conn.commit()
            return len(rows) == limit
        except (sqlite3.DatabaseError, ValueError) as exc:
            if own:
                conn.rollback()
            logger.debug("Session Recall short-word indexing deferred: %s", exc)
            return False

    def _migrate_fts_trigram(self, conn: sqlite3.Connection) -> None:
        """Rebuild the FTS index with the trigram tokenizer for CJK support."""
        self._rebuild_fts(conn)

    @staticmethod
    def _is_fts_write_failure(exc: sqlite3.DatabaseError) -> bool:
        text = str(exc).lower()
        return any(marker in text for marker in (
            "fts", "malformed", "corrupt", "database disk image is malformed",
            "vtable", "shadow table",
        ))

    def _detach_fts(self, conn: sqlite3.Connection, exc: BaseException) -> None:
        """Atomically mark derived search stale and detach its write triggers."""
        conn.rollback()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO recall_meta(key, value) VALUES('fts_stale', '1') "
                "ON CONFLICT(key) DO UPDATE SET value='1'"
            )
            for trigger in ("messages_ai", "messages_ad", "messages_au"):
                conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        self._fts_stale = True
        logger.error(
            "Session Recall FTS disabled after write failure; canonical messages remain writable: %s",
            exc,
        )

    def _rebuild_fts(self, conn: sqlite3.Connection) -> None:
        """Rebuild all derived rows before atomically restoring sync triggers."""
        conn.executescript(
            "BEGIN IMMEDIATE;"
            + _DROP_FTS_TRIGGERS_SQL
            + """
            DROP TABLE IF EXISTS messages_fts;
            CREATE VIRTUAL TABLE messages_fts USING fts5(
                content, content=messages, content_rowid=id, tokenize='trigram'
            );
            INSERT INTO messages_fts(messages_fts) VALUES('rebuild');
            DELETE FROM recall_meta WHERE key='fts_stale';
            """
            + _FTS_TRIGGERS_SQL
            + "COMMIT;"
        )
        self._fts_stale = False

    # ── session lifecycle ─────────────────────────────────────

    def create_session(
        self,
        title: str = "",
        personality: str = "",
        *,
        workspace_key: str = "",
        workspace_root: str = "",
    ) -> str:
        """Start a new session, return its id."""
        sid = _session_id()
        now = time.time()
        conn = self._get_conn()
        conn.execute(
            "INSERT INTO sessions "
            "(id, title, started_at, personality, workspace_key, workspace_root) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sid, title, now, personality, workspace_key, workspace_root),
        )
        conn.commit()
        return sid

    def get_or_create_session(
        self,
        source_session_key: str,
        *,
        title: str = "",
        personality: str = "",
        workspace_key: str = "",
        workspace_root: str = "",
    ) -> str:
        """Resolve one durable Recall session for an application session.

        Reopening a previously closed application session clears ``ended_at``
        instead of creating a duplicate row or appending to a closed record.
        """
        key = str(source_session_key or "").strip()
        if not key:
            raise ValueError("source_session_key must be non-empty")
        conn = self._get_conn()
        row = conn.execute(
            "SELECT id FROM sessions WHERE source_session_key = ?",
            (key,),
        ).fetchone()
        if row is not None:
            sid = str(row["id"])
            conn.execute(
                "UPDATE sessions SET ended_at = NULL, "
                "title = CASE WHEN ? <> '' THEN ? ELSE title END, "
                "personality = CASE WHEN ? <> '' THEN ? ELSE personality END, "
                "workspace_key = CASE WHEN ? <> '' THEN ? ELSE workspace_key END, "
                "workspace_root = CASE WHEN ? <> '' THEN ? ELSE workspace_root END "
                "WHERE id = ?",
                (
                    title,
                    title,
                    personality,
                    personality,
                    workspace_key,
                    workspace_key,
                    workspace_root,
                    workspace_root,
                    sid,
                ),
            )
            conn.commit()
            return sid

        sid = _session_id()
        try:
            conn.execute(
                "INSERT INTO sessions "
                "(id, title, started_at, personality, source_session_key, workspace_key, workspace_root) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, title, time.time(), personality, key, workspace_key, workspace_root),
            )
            conn.commit()
            return sid
        except sqlite3.IntegrityError:
            # Another writer may have created the same durable mapping.
            conn.rollback()
            row = conn.execute(
                "SELECT id FROM sessions WHERE source_session_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                raise
            return str(row["id"])

    def close_session(self, session_id: str):
        conn = self._get_conn()
        conn.execute(
            "UPDATE sessions SET ended_at = ?, message_count = ("
            "SELECT COUNT(*) FROM messages WHERE session_id = ?"
            ") WHERE id = ?",
            (time.time(), session_id, session_id),
        )
        conn.commit()

    # ── logging ───────────────────────────────────────────────

    def log_message(
        self,
        session_id: str,
        role: str,
        content: str,
        tool_name: str = "",
        *,
        timestamp: float | None = None,
    ) -> int:
        """Write one message to the DB. Returns the message id."""
        conn = self._get_conn()
        # get next msg_index
        row = conn.execute(
            "SELECT COALESCE(MAX(msg_index), 0) + 1 FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        next_idx = row[0]
        now = time.time() if timestamp is None else timestamp
        try:
            message_id = conn.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, timestamp, msg_index) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, role, content, tool_name, now, next_idx),
            ).lastrowid
            conn.execute(
                "UPDATE sessions SET message_count = message_count + 1 WHERE id = ?",
                (session_id,),
            )
            self._index_cjk_pairs(conn, 500)
            conn.commit()
        except sqlite3.DatabaseError as exc:
            if not self._is_fts_write_failure(exc):
                conn.rollback()
                raise
            self._detach_fts(conn, exc)
            message_id = conn.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, timestamp, msg_index) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, role, content, tool_name, now, next_idx),
            ).lastrowid
            conn.execute(
                "UPDATE sessions SET message_count = message_count + 1 WHERE id = ?",
                (session_id,),
            )
            self._index_cjk_pairs(conn, 500)
            conn.commit()
        # The short-word index writes rows too; return the message's own id.
        return int(message_id or 0)

    # ── search ────────────────────────────────────────────────

    @staticmethod
    def _source_filter_sql(source_type: str) -> str:
        """Return a fixed SQL predicate for one Recall source category."""
        if source_type == "":
            return "1 = 1"
        if source_type == "hermes":
            return "s.source_session_key LIKE 'hermes:%'"
        if source_type == "api":
            return "substr(s.source_session_key, 1, 12) = 'session_api_'"
        if source_type == "astra":
            return (
                "(s.source_session_key IS NULL OR "
                "(s.source_session_key NOT LIKE 'hermes:%' AND "
                "substr(s.source_session_key, 1, 12) <> 'session_api_'))"
            )
        raise ValueError("source_type must be one of: astra, hermes, api")

    def search(
        self,
        query: str,
        limit: int = 5,
        window: int = 3,
        sort: Optional[str] = None,
        source_type: str = "",
        *,
        hide: Collection[int] = (),
    ) -> List[Dict[str, Any]]:
        """FTS5 full-text search across all session messages.

        Returns list of dicts, each with:
          message_id, session_id, role, content snippet, timestamp,
          session_title, and a window_context list. Messages in ``hide`` are
          neither matched, counted nor shown in a window.
        """
        if not query or not query.strip():
            return []
        source_filter = self._source_filter_sql(source_type)
        hidden, hidden_ids = _hidden_clause("m.id", hide)

        def like(reason: str) -> List[Dict[str, Any]]:
            return self._search_like(
                query.strip(), limit, source_type=source_type, window=window, sort=sort, reason=reason,
                hide=hide,
            )

        if self._fts_stale:
            return like("the full-text index is unavailable")

        # Trigram tokenizer requires >= 3 chars per *search term* for MATCH.
        # Strip FTS5 boolean operators (OR / NOT / AND) and quoted phrases
        # before checking lengths so operators don't trigger LIKE fallback.
        clean = query.strip()
        _no_quotes = re.sub(r'"[^"]*"', ' ', clean)
        _no_ops = re.sub(r'\b(?:OR|NOT|AND)\b', '', _no_quotes)
        _no_ops = _no_ops.replace('*', '')
        actual_terms = _no_ops.split()
        if any(len(t) < 3 for t in actual_terms):
            return like("a query term is shorter than 3 characters, which the full-text index cannot match")
        # Strip FTS5 prefix operators that trigram doesn't support.
        query = query.replace("*", "")

        conn = self._get_conn()

        order_sql = "ORDER BY rank"
        if sort == "newest":
            order_sql = "ORDER BY m.timestamp DESC, rank"
        elif sort == "oldest":
            order_sql = "ORDER BY m.timestamp ASC, rank"

        from_where = f"""
            FROM messages_fts
            JOIN messages m ON m.rowid = messages_fts.rowid
            JOIN sessions s ON s.id = m.session_id
            WHERE messages_fts MATCH ? AND {source_filter}{hidden}
        """
        sql = f"""
            SELECT
                m.id, m.session_id, m.role,
                snippet(messages_fts, 0, '>>>', '<<<', '...', 40) AS snippet,
                m.content, m.timestamp,
                s.title AS session_title,
                s.started_at
            {from_where}
            {order_sql}
            LIMIT ?
        """
        try:
            # One extra row tells a full page from a complete result set.
            rows = conn.execute(sql, (query, *hidden_ids, limit + 1)).fetchall()
        except sqlite3.DatabaseError:
            return like("the full-text index could not run this query")

        results = SearchResults()
        results.total, results.total_is_lower_bound = _count_matches(
            conn, len(rows), limit, from_where, (query, *hidden_ids),
        )
        for row in rows[:limit]:
            snippet = row["snippet"] or (row["content"][:120] if row["content"] else "")
            r = _mark_cut({
                "message_id": row["id"],
                "session_id": row["session_id"],
                "role": row["role"],
                "snippet": snippet,
                "timestamp": _fmt_ts(row["timestamp"]),
                "session_title": row["session_title"],
            }, snippet.replace(">>>", "").replace("<<<", ""), row["content"])
            r["window_context"] = self._get_window(
                row["session_id"], row["id"], window, hide=hide,
            )
            results.append(r)

        return results

    def _search_like(
        self,
        query: str,
        limit: int,
        *,
        source_type: str = "",
        window: int = 3,
        sort: Optional[str] = None,
        reason: str = "",
        hide: Collection[int] = (),
    ) -> List[Dict[str, Any]]:
        """Substring fallback for queries the trigram index cannot answer.

        Terms are AND-ed, ``OR`` separates alternatives and ``NOT`` excludes.
        When no message holds every term of a plain multi-word query, messages
        holding any one of them are returned instead. Hidden messages never
        count as holding a term.
        """
        conn = self._get_conn()
        source_filter = self._source_filter_sql(source_type)
        hidden, hidden_ids = _hidden_clause("m.id", hide)
        alternatives = _like_alternatives(query)
        order = "ASC" if sort == "oldest" else "DESC"

        def _run(choices: List[tuple[List[str], List[str]]]) -> tuple[list, tuple[int, bool]]:
            where = " OR ".join(
                "(" + " AND ".join(
                    ["m.content LIKE ?"] * len(required) + ["m.content NOT LIKE ?"] * len(excluded)
                ) + ")"
                for required, excluded in choices
            )
            params = tuple(f"%{term}%" for required, excluded in choices for term in (*required, *excluded))
            params = (*params, *hidden_ids)
            from_where = (
                "FROM messages m JOIN sessions s ON s.id = m.session_id "
                f"WHERE ({where}) AND {source_filter} "
                "AND m.role IN ('user','assistant')" + hidden
            )
            # One extra row tells a full page from a complete result set.
            found = conn.execute(
                "SELECT m.id, m.session_id, m.role, m.content AS snippet, "
                "m.content, m.timestamp, s.title AS session_title, s.started_at "
                f"{from_where} ORDER BY m.timestamp {order} LIMIT ?",
                (*params, limit + 1),
            ).fetchall()
            return found[:limit], _count_matches(conn, len(found), limit, from_where, params)

        rows, total = _run(alternatives) if alternatives else ([], (0, False))
        any_term = False
        if not rows and len(alternatives) == 1 and len(alternatives[0][0]) > 1:
            required, excluded = alternatives[0]
            rows, total = _run([([term], excluded) for term in required])
            any_term = bool(rows)

        results = SearchResults()
        results.total, results.total_is_lower_bound = total
        results.matching = "substring"
        results.note = (
            f"Substring matching was used because {reason or 'the full-text index could not be used'}. "
            "Every term must appear as a substring of a user or assistant message (tool output is not "
            "searched), OR separates alternatives and NOT excludes; relevance ranking does not apply, so "
            "results are newest first unless sort is 'oldest'."
            + (" No message contained all the terms, so messages containing any one of them are listed."
               if any_term else "")
        )
        terms = [term.lower() for required, _excluded in alternatives for term in required]
        for row in rows:
            results.append(self._word_result(row, terms, window, hide))
        return results

    def _word_result(self, row: sqlite3.Row, terms: Sequence[str], window: int, hide: Collection[int]) -> Dict[str, Any]:
        content = row["content"] or ""
        # Show the neighbourhood of a matched term, not an unrelated opening.
        lowered = content.lower()
        hit = min((position for position in map(lowered.find, terms) if position >= 0), default=0)
        begin = max(0, hit - _LIKE_SNIPPET_CHARS // 4)
        snippet = content[begin:begin + _LIKE_SNIPPET_CHARS]
        item = _mark_cut({
            "message_id": row["id"],
            "session_id": row["session_id"],
            "role": row["role"],
            "snippet": snippet,
            "timestamp": _fmt_ts(row["timestamp"]),
            "session_title": row["session_title"],
        }, snippet, content)
        item["window_context"] = self._get_window(row["session_id"], row["id"], window, hide=hide)
        return item

    def ranked_results(
        self, message_ids: Sequence[int], terms: Sequence[str], limit: int, window: int, *, hide: Collection[int],
    ) -> SearchResults:
        """Materialize ranked archive ids and their windows in retrieval order."""
        results = SearchResults()
        if not message_ids:
            return results
        hidden, args = _hidden_clause("m.id", hide)
        rows = self._get_conn().execute(
            "SELECT m.id, m.session_id, m.role, m.content, m.timestamp, s.title AS session_title "
            "FROM messages AS m JOIN sessions AS s ON s.id=m.session_id WHERE m.id IN ("
            + ",".join("?" for _ in message_ids) + ")" + hidden, (*message_ids, *args),
        )
        by_id = {row["id"]: row for row in rows}
        for mid in message_ids:
            if mid in by_id:
                results.append(self._word_result(by_id[mid], terms, window, hide))
                if len(results) >= limit:
                    break
        return results

    # ── browse ────────────────────────────────────────────────

    def browse(
        self,
        limit: int = 10,
        *,
        source_type: str = "",
        hide: Collection[int] = (),
    ) -> List[Dict[str, Any]]:
        """List recent sessions with previews.

        Hidden messages are not previewed, pointed to or counted, and a session
        holding nothing but hidden messages is not listed.
        """
        conn = self._get_conn()
        source_filter = self._source_filter_sql(source_type)
        hidden, ids = _hidden_clause("id", hide)
        if ids:
            marks = ",".join("?" * len(ids))
            count = (
                f"s.message_count - (SELECT COUNT(*) FROM messages "
                f"WHERE session_id = s.id AND id IN ({marks})) AS message_count"
            )
            listed, listed_ids = " AND " + _shows_session(marks), (*ids, *ids)
        else:
            count, listed, listed_ids = "s.message_count", "", ()
        rows = conn.execute(
            f"SELECT s.id, s.title, s.started_at, s.ended_at, {count}, "
            "  (SELECT content FROM messages WHERE session_id = s.id "
            f"   AND role = 'user'{hidden} ORDER BY msg_index ASC LIMIT 1) AS first_msg, "
            f"  (SELECT MIN(id) FROM messages WHERE session_id = s.id{hidden}) AS first_id, "
            f"  (SELECT MAX(id) FROM messages WHERE session_id = s.id{hidden}) AS last_id "
            f"FROM sessions s WHERE {source_filter}{listed} "
            "ORDER BY s.started_at DESC LIMIT ?",
            (*ids, *ids, *ids, *ids, *listed_ids, limit),
        ).fetchall()

        results = []
        for row in rows:
            preview = (row["first_msg"] or "")[:120]
            results.append({
                "session_id": row["id"],
                "title": row["title"],
                "started": _fmt_ts(row["started_at"]),
                "ended": _fmt_ts(row["ended_at"]),
                "messages": row["message_count"],
                # What a scroll needs to open this session from either end.
                "first_message_id": row["first_id"],
                "last_message_id": row["last_id"],
                "preview": preview,
            })
        return results

    def count_sessions(self, *, source_type: str = "", hide: Collection[int] = ()) -> int:
        """Number of sessions ``browse`` can list for one source category."""
        _, ids = _hidden_clause("id", hide)
        listed = " AND " + _shows_session(",".join("?" * len(ids))) if ids else ""
        row = self._get_conn().execute(
            f"SELECT COUNT(*) FROM sessions s WHERE {self._source_filter_sql(source_type)}{listed}",
            (*ids, *ids),
        ).fetchone()
        return int(row[0])

    # ── scroll ────────────────────────────────────────────────

    def scroll(self, session_id: str, around_msg_id: int, window: int = 5) -> Dict[str, Any]:
        """Scroll within a session around a specific message id.

        Returns dict with window, messages_before, messages_after. The anchor
        message is returned whole up to SCROLL_ANCHOR_CHARS; its neighbours are
        cut short and marked. An empty window means the anchor is not in that
        session; ``anchor_session_id`` then names the session that holds it.
        """
        conn = self._get_conn()
        # check anchor exists
        anchor = conn.execute(
            "SELECT 1 FROM messages WHERE id = ? AND session_id = ? LIMIT 1",
            (around_msg_id, session_id),
        ).fetchone()
        if not anchor:
            elsewhere = conn.execute(
                "SELECT session_id FROM messages WHERE id = ? LIMIT 1", (around_msg_id,),
            ).fetchone()
            return {
                "window": [], "messages_before": 0, "messages_after": 0,
                "anchor_session_id": elsewhere["session_id"] if elsewhere else "",
            }

        before = conn.execute(
            "SELECT id, role, content, tool_name, timestamp FROM messages "
            "WHERE session_id = ? AND id <= ? ORDER BY id DESC LIMIT ?",
            (session_id, around_msg_id, window + 1),
        ).fetchall()
        after = conn.execute(
            "SELECT id, role, content, tool_name, timestamp FROM messages "
            "WHERE session_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
            (session_id, around_msg_id, window),
        ).fetchall()

        combined = list(reversed(before)) + list(after)
        msgs = []
        for m in combined:
            limit = SCROLL_ANCHOR_CHARS if m["id"] == around_msg_id else _SCROLL_NEIGHBOUR_CHARS
            shown = (m["content"] or "")[:limit]
            msgs.append(_mark_cut({
                "id": m["id"],
                "role": m["role"],
                "content": shown,
                "tool_name": m["tool_name"],
                "timestamp": _fmt_ts(m["timestamp"]),
            }, shown, m["content"]))

        msgs_before = max(0, len(before) - 1)
        msgs_after = len(after)
        return {
            "window": msgs,
            "messages_before": msgs_before,
            "messages_after": msgs_after,
            "has_more_before": msgs_before >= window,
            "has_more_after": msgs_after >= window,
        }

    # ── internal ──────────────────────────────────────────────

    def _get_window(
        self, session_id: str, around_msg_id: int, window: int = 3, *, hide: Collection[int] = (),
    ) -> List[Dict[str, Any]]:
        """Get ±window messages around a given message id, leaving out hidden ones."""
        conn = self._get_conn()
        hidden, hidden_ids = _hidden_clause("id", hide)

        before = conn.execute(
            "SELECT id, role, content FROM messages "
            f"WHERE session_id = ? AND id <= ?{hidden} "
            "ORDER BY id DESC LIMIT ?",
            (session_id, around_msg_id, *hidden_ids, window + 1),
        ).fetchall()
        after = conn.execute(
            "SELECT id, role, content FROM messages "
            f"WHERE session_id = ? AND id > ?{hidden} "
            "ORDER BY id ASC LIMIT ?",
            (session_id, around_msg_id, *hidden_ids, window),
        ).fetchall()

        combined = list(reversed(before)) + list(after)
        return [
            _mark_cut({
                "id": m["id"],
                "role": m["role"],
                "content": (m["content"] or "")[:_WINDOW_CHARS],
            }, (m["content"] or "")[:_WINDOW_CHARS], m["content"])
            for m in combined
        ]


def _test() -> None:
    """Exercise the archive without reading or changing an installation's data."""
    with tempfile.TemporaryDirectory(prefix="astra-session-recall-test-") as temporary:
        sr = SessionRecall(Path(temporary) / "sessions.db")
        try:
            sr.init_db()
            sid = sr.create_session(title="self-test")
            sr.log_message(sid, "user", "A synthetic message about archive search.")
            sr.log_message(sid, "assistant", "This temporary archive is only a demonstration.")
            sr.close_session(sid)
            print("Session created:", sid)
            print("Browse:", json.dumps(sr.browse(), indent=2, ensure_ascii=False))
            print("Search 'synthetic':", json.dumps(sr.search("synthetic"), indent=2, ensure_ascii=False))
        finally:
            sr.close()


if __name__ == "__main__":
    _test()
