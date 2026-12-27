"""Rebuildable, disk-backed read projection of the existing session formats.

Sources stay untouched. Stable pages read only stat metadata and SQLite rows.
Rebuilding streams one message at a time, including giant replace records.
Owned appends can extend a verified byte prefix. Other changes replay the sources.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, NamedTuple, TextIO

from agent.cli.images import message_display_text
from agent.runtime import file_change_time, history_receipts as receipts
from agent.runtime.conversation_branches import BranchConflict, ConversationBranches, checked_branch_id
from agent.runtime.session_store import SessionStore
from agent.runtime.utf8_text import utf8_values
from agent.ui.reasoning import legacy_reasoning_text, reasoning_display_fields

# Display changes invalidate saved rows even when the history itself has
# not changed. Keep the shared source signatures used by wiki and skills.
_VERSION = 7  # Rebuild older attachment labels that included URL parameters.
_CHUNK = 64 * 1024


class _JSONStream:
    """Small incremental object reader; large message arrays are never decoded whole."""

    def __init__(self, source: TextIO, *, lines: bool = False):
        self.source = source
        self.lines = lines
        self.buffer = ""
        self.pos = 0
        self.eof = False
        self.decoder = json.JSONDecoder()

    def _fill(self) -> None:
        self.buffer = self.buffer[self.pos:]
        self.pos = 0
        part = self.source.read(_CHUNK)
        self.buffer += part
        self.eof = not part

    def peek(self) -> str:
        if self.pos >= len(self.buffer) and not self.eof:
            self._fill()
        return self.buffer[self.pos:self.pos + 1]

    def whitespace(self) -> None:
        allowed = " \t\r" if self.lines else " \t\r\n"
        while (char := self.peek()) and char in allowed:
            self.pos += 1

    def take(self, expected: str) -> None:
        self.whitespace()
        if self.peek() != expected:
            raise ValueError("Invalid session JSON")
        self.pos += 1

    def value(self):
        self.whitespace()
        # Compact consumed prefixes before decoding another potentially large
        # message. Memory is proportional to the largest individual value.
        if self.pos:
            self.buffer = self.buffer[self.pos:]
            self.pos = 0
        while True:
            boundary = self.buffer.find("\n") if self.lines else -1
            available = self.buffer if boundary < 0 else self.buffer[:boundary]
            try:
                result, end = self.decoder.raw_decode(available)
            except json.JSONDecodeError:
                if self.eof or boundary >= 0:
                    raise ValueError("Invalid session JSON") from None
                self._fill()
                continue
            # A number may end at a chunk boundary but continue in the next
            # chunk. Wait for a delimiter/EOF before accepting that value.
            if end == len(available) and boundary < 0 and not self.eof:
                self._fill()
                continue
            # raw_decode accepts the integer prefix of an incomplete fraction
            # or exponent ("1." / "1e+"). Fetch the rest before accepting it.
            if (isinstance(result, (int, float)) and not isinstance(result, bool)
                    and available[end:end + 1] in (".", "e", "E")
                    and boundary < 0 and not self.eof):
                self._fill()
                continue
            self.pos = end
            return result

    def object(self, begin: Callable[[], None], add: Callable[[object], None]) -> dict:
        self.take("{")
        result = {}
        self.whitespace()
        if self.peek() == "}":
            self.pos += 1
            return result
        while True:
            key = self.value()
            if not isinstance(key, str):
                raise ValueError("Invalid session JSON key")
            self.take(":")
            self.whitespace()
            if key == "messages" and self.peek() == "[":
                self.pos += 1
                begin()
                self.whitespace()
                if self.peek() != "]":
                    while True:
                        add(self.value())
                        self.whitespace()
                        if self.peek() != ",":
                            break
                        self.pos += 1
                self.take("]")
                result[key] = True
            else:
                result[key] = self.value()
            self.whitespace()
            if self.peek() != ",":
                break
            self.pos += 1
        self.take("}")
        self.whitespace()
        if self.peek() not in (("", "\n") if self.lines else ("",)):
            raise ValueError("Trailing session JSON")
        return result

    def next_line(self) -> bool:
        while True:
            end = self.buffer.find("\n", self.pos)
            if end >= 0:
                self.pos = end + 1
                return True
            if self.eof:
                return False
            self.pos = len(self.buffer)
            self._fill()


class _Projection:
    def __init__(self, db: sqlite3.Connection, table: str):
        self.db, self.table = db, table
        self.raw_count = self.total = 0
        self.hidden = False

    def reset(self) -> None:
        self.db.execute(f"DELETE FROM {self.table}")
        self.db.execute(f"DELETE FROM raw_{self.table}")
        self.db.execute(f"DELETE FROM calls_{self.table}")
        self.raw_count = self.total = 0
        self.hidden = False

    def add(self, message: object) -> None:
        # Match SessionStore replay, including legacy escaped filename bytes.
        message = utf8_values(message)
        if not isinstance(message, dict):
            raise ValueError("Session message must be an object")
        raw_index = self.raw_count
        self.raw_count += 1
        from agent.runtime.message_source import message_source_ref
        from agent.ui.session_log import MAX_RECORD_BYTES
        reference = message_source_ref(message, raw_index)
        tool_calls = message.get("tool_calls")
        calls = [call["id"] for call in tool_calls
                 if isinstance(call, dict) and isinstance(call.get("id"), str) and 1 <= len(call["id"]) <= 512] if isinstance(tool_calls, list) else []
        if isinstance(message.get("tool_call_id"), str) and 1 <= len(message["tool_call_id"]) <= 512:
            calls.append(message["tool_call_id"])
        # Keep only bounded JSON excerpts in the new inspection projection.
        # The source parser already holds one canonical message; avoid another
        # history-sized raw copy in memory or in the disposable cache.
        excerpt = bytearray()
        raw_bytes = 0
        for chunk in json.JSONEncoder(ensure_ascii=False).iterencode(message):
            for offset in range(0, len(chunk), _CHUNK):
                encoded = chunk[offset:offset + _CHUNK].encode("utf-8")
                raw_bytes += len(encoded)
                if len(excerpt) < MAX_RECORD_BYTES:
                    excerpt.extend(encoded[:MAX_RECORD_BYTES - len(excerpt)])
        self.db.execute(f"INSERT INTO raw_{self.table} VALUES (?,?,?,?,?,?)",
                        (raw_index, reference["digest"], bytes(excerpt),
                         str(message.get("role", ""))[:128], None, raw_bytes))
        self.db.executemany(f"INSERT INTO calls_{self.table} VALUES (?,?)",
                            ((raw_index, call) for call in dict.fromkeys(calls)))
        provenance = message.get("provenance", "")
        if (message.get("role") == "user" and provenance in ("", "session_wakeup", "background_completion")
                and (message.get("_meta") or {}).get("type") != "reasoning_context"):
            self.hidden = provenance == "session_wakeup"
        if provenance != "wakeup_notification" and self.hidden:
            return
        position = self.total
        self.total += 1
        if message.get("role") not in ("user", "assistant"):
            return
        legacy_reasoning = legacy_reasoning_text(message)
        if (message.get("_meta") or {}).get("type") == "reasoning_context" and not legacy_reasoning:
            return
        self.db.execute(f"UPDATE raw_{self.table} SET chat_position=? WHERE position=?", (position, raw_index))
        payload = {"role": "system" if provenance in {"peer_message", "background_completion", "background_run"} else message["role"],
                   "content": message_display_text(message.get("display_command", message.get("content", ""))),
                   "timestamp": message.get("timestamp"), "source_ref": reference}
        if legacy_reasoning:
            payload.update(role="reasoning", content=legacy_reasoning)
        else:
            payload.update(reasoning_display_fields(message))
        self.db.execute(f"INSERT INTO {self.table} VALUES (?,?)",
                        (position, json.dumps(payload, ensure_ascii=False)))

    def adopt(self, staged: _Projection) -> None:
        # Swap table names instead of copying another history-sized set of
        # text rows. The previous generation becomes reusable scratch space.
        for prefix in ("", "raw_", "calls_"):
            self.db.execute(f"ALTER TABLE {prefix}messages RENAME TO {prefix}discarded")
            self.db.execute(f"ALTER TABLE {prefix}staged RENAME TO {prefix}messages")
            self.db.execute(f"ALTER TABLE {prefix}discarded RENAME TO {prefix}staged")
            self.db.execute(f"DELETE FROM {prefix}staged")
        self.raw_count, self.total, self.hidden = staged.raw_count, staged.total, staged.hidden


def _signature(store: SessionStore) -> str:
    return receipts.sources(store).signature()


def _source_digest(path: Path) -> str:
    # Never block on a special file substituted between stat and open.
    flags = getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise OSError("History source is not a regular file")
        return hashlib.file_digest(source, "sha256").hexdigest()


def _check_sources(
    store: SessionStore, db: sqlite3.Connection, sources: receipts.Sources, previous: str | None,
) -> tuple[bool, str, dict[Path, str]]:
    """Track only files that could still change without a new stat signature."""
    signature = sources.signature()
    revision = hashlib.sha256(signature.encode()).hexdigest()
    tick = file_change_time.linux_coarse_time_ns()
    if tick is None:
        return False, revision, {}

    # Keep the check in the same transaction as the index. A different process
    # may serve the next page long after the ambiguous tick has ended.
    saved = db.execute("SELECT pending, revision FROM validation WHERE id=1").fetchone()
    if saved and saved[0] == "{}" and previous == signature:
        return False, saved[1], {}
    prior = json.loads(saved[0]) if saved and previous else {}
    if saved and signature == previous:
        revision = saved[1]
    # A pre-upgrade index has no evidence for its first page.
    changed = previous is not None and not saved
    pending: dict[str, str] = {}
    reading: dict[Path, str] = {}
    paths = (store.legacy_path, store.snapshot_path, store.jsonl_path, store.header_path)
    for i, (path, stamp) in enumerate(zip(paths, sources)):
        if stamp is None or (i == 0 and sources.snapshot is not None):
            continue
        key = f"{i}:{stamp}"
        if stamp[-1] < tick and key not in prior:
            continue
        digest = _source_digest(path)
        if key in prior and prior[key] != digest:
            changed = True
            revision = hashlib.sha256((revision + digest).encode()).hexdigest()
        if stamp[-1] >= tick:
            pending[key] = digest
            reading[path] = digest
    if not saved or prior != pending or revision != saved[1]:
        db.execute("INSERT OR REPLACE INTO validation VALUES (1,?,?)", (json.dumps(pending), revision))
    return changed, revision, reading


class _IndexState(NamedTuple):
    total: int
    raw_count: int
    hidden: bool
    indexed_offset: int | None
    prefix_sha256: str | None
    header_has_messages: bool | None


class _JournalChanged(Exception):
    """The opened file and the journal currently named by the store differ."""


class _HashedJournal(io.RawIOBase):
    """Hash exactly the bytes supplied to the ordinary streaming text decoder."""

    def __init__(self, source: io.FileIO, store: SessionStore):
        self.source = source
        self.limit, self.warning = store.preview_size(os.fstat(source.fileno()))
        self.sha256 = hashlib.sha256()
        self.size = 0
        self.terminated = False

    def readable(self) -> bool:
        return True

    def readinto(self, buffer):
        count = self.source.readinto(memoryview(buffer)[:self.limit - self.size])
        if count:
            chunk = memoryview(buffer)[:count]
            self.sha256.update(chunk)
            self.size += count
            self.terminated = chunk[-1] == 10
        return count


def _read_document(path: Path, db: sqlite3.Connection, staged: _Projection) -> dict | None:
    db.execute("SAVEPOINT document")
    staged.reset()
    try:
        with path.open(encoding="utf-8") as handle:
            value = _JSONStream(handle).object(staged.reset, staged.add)
    except (OSError, ValueError):
        db.execute("ROLLBACK TO document")
        return None
    finally:
        db.execute("RELEASE document")
    return value


def _rebuild(store: SessionStore, db: sqlite3.Connection) -> tuple[_IndexState, str]:
    if os.name == "nt":
        # Replacing a large generation securely clears both the chat and the raw rows.
        # Batch more dirty pages before each journal sync on slow Windows disks. This
        # connection closes after the query. Ordinary page reads keep the 2 MiB budget.
        db.execute("PRAGMA cache_size=-16384")
    current, staged = _Projection(db, "messages"), _Projection(db, "staged")
    current.reset()
    baseline = store.snapshot_path if store.snapshot_path.exists() else store.legacy_path
    document = _read_document(baseline, db, staged)
    if document and document.get("messages") is True:
        current.adopt(staged)
    offset: int | None = None
    digest: str | None = None
    warning = ""
    if store.jsonl_path.exists():
        with io.FileIO(store.jsonl_path, "r") as source, io.TextIOWrapper(
                io.BufferedReader(journal := _HashedJournal(source, store)),
                encoding="utf-8") as handle:
            warning = journal.warning
            reader = _JSONStream(handle, lines=True)
            complete = False
            while reader.peek():
                db.execute("SAVEPOINT record")
                staged.reset()
                try:
                    event = reader.object(staged.reset, staged.add)
                except ValueError:
                    db.execute("ROLLBACK TO record")
                    complete = False
                else:
                    complete = True
                    if event.get("type") == "replace":
                        # A missing messages field means an empty replacement.
                        current.adopt(staged)
                    elif event.get("type") == "message":
                        index = event.get("index", current.raw_count)
                        message = event.get("message")
                        if isinstance(message, dict) and not (isinstance(index, int) and index < current.raw_count):
                            current.add(message)
                finally:
                    db.execute("RELEASE record")
                if not reader.next_line():
                    break
            if not os.path.samestat(os.fstat(source.fileno()), store.jsonl_path.stat()):
                raise _JournalChanged
            if complete and journal.terminated:
                offset, digest = journal.size, journal.sha256.hexdigest()
    # SessionStore applies the header last. Normal headers have no messages,
    # but honoring a legacy one keeps projection semantics compatible.
    header = _read_document(store.header_path, db, staged)
    if header and header.get("messages") is True:
        current.adopt(staged)
    staged.reset()
    header_has_messages = None if header is None and store.header_path.exists() else "messages" in (header or {})
    return _IndexState(current.total, current.raw_count, current.hidden, offset, digest, header_has_messages), warning


def _cache_path(store: SessionStore, *, version: int = _VERSION) -> Path:
    return _source_cache_path(store.legacy_path, version=version)


def _source_cache_path(source: Path, *, version: int = _VERSION) -> Path:
    return receipts.cache_file(source, version, "sqlite3")


def _create_private(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Cache files contain a presentation copy of private session messages.
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)


def _corrupt(exc: sqlite3.DatabaseError) -> bool:
    # Extended result codes keep the primary SQLite error in their low byte.
    code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(code, int) and code & 0xff in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


@contextmanager
def _database(path: Path) -> Iterator[sqlite3.Connection]:
    _create_private(path)
    db = sqlite3.connect(path, timeout=15)
    try:
        db.execute("PRAGMA cache_size=-2048")
        db.execute("PRAGMA temp_store=FILE")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("""CREATE TABLE IF NOT EXISTS metadata (
            id INTEGER PRIMARY KEY, signature TEXT, total INTEGER, raw_count INTEGER, hidden INTEGER,
            indexed_offset INTEGER, prefix_sha256 TEXT, header_has_messages INTEGER)""")
        db.execute("CREATE TABLE IF NOT EXISTS validation (id INTEGER PRIMARY KEY, pending TEXT, revision TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS messages (position INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS staged (position INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        for table in ("messages", "staged"):
            db.execute(f"CREATE TABLE IF NOT EXISTS raw_{table} (position INTEGER PRIMARY KEY, digest TEXT NOT NULL, payload BLOB NOT NULL, role TEXT NOT NULL, chat_position INTEGER, raw_bytes INTEGER NOT NULL)")
            db.execute(f"CREATE TABLE IF NOT EXISTS calls_{table} (position INTEGER NOT NULL, call_id TEXT NOT NULL, PRIMARY KEY (position, call_id))")
            db.execute(f"CREATE INDEX IF NOT EXISTS calls_{table}_id ON calls_{table} (call_id)")
            db.execute(f"CREATE INDEX IF NOT EXISTS raw_{table}_digest ON raw_{table} (digest)")
        db.commit()
        yield db
    finally:
        db.close()


def discard_history_index(store: SessionStore, *, related_paths: list[Path] | None = None) -> None:
    """Remove this session's known cache generations, waiting for active readers."""
    # Upgrading the projection leaves the old private presentation copy on
    # disk. Delete only exact identities for schemas we created, never glob
    # across other sessions or infer a source path from cache contents.
    related = store.related_paths() if related_paths is None else related_paths
    heads = ConversationBranches(store.logical_path).root / "heads"
    sources = {store.logical_path, store.legacy_path}
    for path in related:
        # Paths came from SessionStore's symlink-checked ownership inventory.
        # Include orphan heads too: a failed publication can leave their files
        # behind, but must not leave a recoverable private presentation cache.
        if path.parent == heads and (match := re.fullmatch(r"([0-9a-f]{32})(?:\.snapshot|\.header)?\.(?:json|jsonl)", path.name)):
            sources.add(heads / f"{match[1]}.json")
    for source in sources:
        receipts.discard(source)
        for version in range(1, _VERSION + 1):
            _discard_index(_source_cache_path(source, version=version))


def _discard_index(path: Path) -> None:
    if not path.exists():
        return
    cleared = False
    try:
        with _database(path) as db:
            db.execute("BEGIN IMMEDIATE")
            for table in ("messages", "staged", "raw_messages", "raw_staged", "calls_messages", "calls_staged",
                          "metadata", "validation"):
                db.execute(f"DELETE FROM {table}")
            db.commit()
            # Shrink any pages previously used by an older cached generation too.
            db.execute("VACUUM")
            cleared = True
    except sqlite3.DatabaseError as exc:
        if not _corrupt(exc):
            raise
        # A broken disposable cache cannot be vacuumed; close it and unlink.
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        # Windows can retain an already-open handle briefly. The cache is now
        # empty and contains no history; a later query still checks the source.
        if not cleared:
            raise


def check_query_branch(store: SessionStore, branch_id: str | None = None) -> str:
    """Keep a pinned read view on the currently selected logical branch."""
    if branch_id is not None and checked_branch_id(branch_id) != store.branch_id:
        raise BranchConflict("Conversation branch changed; refresh before reading")
    active, _ = ConversationBranches(store.logical_path).resolve()
    if active != store.branch_id:
        raise BranchConflict("Conversation branch changed while reading; refresh before continuing")
    return active


def history_page(store: SessionStore, *, before: int | None = None, limit: int = 200, source_ref: dict | None = None,
                 branch_id: str | None = None) -> dict:
    """Return a stable page without keeping complete histories in memory."""
    check_query_branch(store, branch_id)
    if source_ref is not None:
        from agent.ui.session_log import checked_source_ref
        checked_source_ref(source_ref)
    path = _cache_path(store)
    for attempt in range(2):
        try:
            result = _read_page(store, path, before=before, limit=limit, source_ref=source_ref)
            check_query_branch(store, branch_id)
            return {**result, "branch_id": store.branch_id}
        except sqlite3.DatabaseError as exc:
            if attempt or not _corrupt(exc):
                raise
            # _read_page has already closed its connection, including failures
            # during SELECT/rebuild. Never discard caches for locks/permissions.
            path.unlink(missing_ok=True)
    raise AssertionError("Unreachable history cache retry")


def _hash_prefix(stream: BinaryIO, size: int):
    digest = hashlib.sha256()
    while size:
        block = stream.read(min(size, 1024 * 1024))
        if not block:
            return None
        digest.update(block)
        size -= len(block)
    return digest


def _advance(store: SessionStore, db: sqlite3.Connection, previous: str, state: _IndexState,
             sources: receipts.Sources) -> _IndexState | None:
    offset = state.indexed_offset
    journal = sources.journal
    if type(offset) is not int or offset < 0 or state.header_has_messages != 0 or journal is None:
        return None
    signature = sources.signature()
    chain = receipts.matching_chain(store, previous, signature)
    if not chain or chain[0].start != offset or chain[-1].end != journal[2]:
        return None
    old = json.loads(previous)
    if (not isinstance(old, list) or len(old) != 5 or old[:3] != json.loads(signature)[:3]
            or not isinstance(old[3], list) or len(old[3]) != 5 or old[3][:2] != list(journal[:2])
            or old[3][2] != offset or not receipts.plain_header(store.header_path)):
        return None
    current = _Projection(db, "messages")
    current.total, current.raw_count, current.hidden = state.total, state.raw_count, state.hidden
    with store.jsonl_path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino, info.st_size) != journal[:3]:
            return None
        digest = _hash_prefix(stream, offset)
        if digest is None or digest.hexdigest() != state.prefix_sha256:
            return None
        for segment in chain:
            remaining = segment.end - segment.start
            tail = hashlib.sha256()
            while remaining:
                # An unexpected giant record (including a replacement) must
                # go through the full streaming parser, not a huge readline.
                line = stream.readline(min(remaining, 1024 * 1024))
                if not line.endswith(b"\n"):
                    return None
                event = json.loads(line.decode("utf-8"))
                if not isinstance(event, dict) or set(event) != {"type", "index", "message"}:
                    return None
                index = event["index"]
                if (event["type"] != "message" or type(index) is not int or index != current.raw_count
                        or not isinstance(event["message"], dict)):
                    return None
                tail.update(line)
                digest.update(line)
                remaining -= len(line)
                current.add(event["message"])
            if tail.hexdigest() != segment.digest:
                return None
    return _IndexState(current.total, current.raw_count, current.hidden, journal[2], digest.hexdigest(), False)


def _refresh(store: SessionStore, db: sqlite3.Connection, row: tuple | None,
             sources: receipts.Sources) -> tuple[_IndexState, str]:
    if row:
        db.execute("SAVEPOINT history_append")
        try:
            state = _advance(store, db, row[0], _IndexState(*row[1:]), sources)
        except (OSError, ValueError, RecursionError):
            state = None
        if state is None:
            db.execute("ROLLBACK TO history_append")
        db.execute("RELEASE history_append")
        if state is not None:
            return state, ""
    return _rebuild(store, db)


def _read_page(store: SessionStore, path: Path, *, before: int | None, limit: int, source_ref: dict | None = None) -> dict:
    with _database(path) as db:
        for _attempt in range(3):
            sources = receipts.sources(store)
            signature = sources.signature()
            if not store.exists:
                raise FileNotFoundError("Session does not exist")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT signature,total,raw_count,hidden,indexed_offset,prefix_sha256,header_has_messages "
                             "FROM metadata WHERE id=1").fetchone()
            try:
                changed, revision, reading = _check_sources(store, db, sources, row[0] if row else None)
                if changed or not row or row[0] != signature:
                    state, warning = _refresh(store, db, None if changed else row, sources)
                    total = state.total
                    db.execute("INSERT OR REPLACE INTO metadata VALUES (1,?,?,?,?,?,?,?)", (signature, *state))
                else:
                    total, warning = row[1], ""
                if sources.journal is None and sources.header is not None:
                    warning = store.missing_journal_warning()
            except (FileNotFoundError, _JournalChanged):
                # A snapshot/legacy baseline may remain after the journal
                # disappeared. Recompute the entire source generation.
                db.rollback()
                continue
            target = {}
            if source_ref is not None:
                from agent.ui.session_log import chat_source, resolve_source
                target_status, target_index = resolve_source(db, source_ref)
                chat_position = None
                if target_index is not None:
                    _, chat_position = chat_source(db, target_index)
                    if chat_position is None:
                        target_status = "unmapped"
                    else:
                        before = min(total, chat_position + max(1, limit // 2) + 1)
                target = {"target_status": target_status, "target_position": chat_position}
            end = max(0, min(total, int(before) if before is not None else total))
            start = max(0, end - min(max(1, limit), 1000))
            messages = [{"position": position, **json.loads(payload)} for position, payload in db.execute(
                "SELECT position,payload FROM messages WHERE position>=? AND position<? ORDER BY position",
                (start, end))]
            if source_ref is not None and target["target_status"] != "found":
                messages = []
            try:
                stale = signature != _signature(store) or any(_source_digest(p) != d for p, d in reading.items())
            except FileNotFoundError:
                stale = True
            if stale:
                db.rollback()
                continue
            if warning:
                # A partial projection must not become a complete warm-cache hit.
                db.rollback()
            else:
                db.commit()
            return {"messages": messages, "before": start, "has_more": start > 0, "total": total,
                    "revision": revision, **target, **({"warning": warning} if warning else {})}
    raise OSError("Session changed while loading history; retry the page")
