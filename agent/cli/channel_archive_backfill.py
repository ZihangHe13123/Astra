"""Preview or import private WeChat journals into the Session Recall archive."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from bisect import bisect_left
from collections import Counter
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from agent.runtime.paths import sessions_dir
from agent.runtime.session_recall import SessionRecall, configured_session_recall_path
from agent.runtime.session_store import SessionStore
from agent.runtime.sqlite_snapshot import backup_sqlite, preview_sqlite

_DUPLICATE_SECONDS = 300


@dataclass(frozen=True)
class _Message:
    role: str
    text: str
    timestamp: float


@dataclass
class _Stats:
    records: int = 0
    user: int = 0
    assistant: int = 0
    duplicates: int = 0
    missing_timestamp: int = 0
    bad_lines: int = 0


def _text(role: str, content: object) -> str:
    if isinstance(content, str):
        return content
    if role == "user" and isinstance(content, list):
        return "\n".join(
            block["text"] for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
    return ""


def _timestamp(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _read_journal(path: Path, *, preview: bool = True) -> tuple[list[_Message], _Stats]:
    stats = _Stats()
    messages: list[_Message] = []
    seen: set[_Message] = set()
    assistant: list[_Message] = []

    def flush_assistant() -> None:
        if assistant:
            messages.append(_Message("assistant", "\n\n".join(part.text for part in assistant), assistant[-1].timestamp))
            assistant.clear()

    store = SessionStore(path.with_suffix(".json"), branch_id="main")
    for line in store.committed_lines(preview=preview):
        stats.records += 1
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            stats.bad_lines += 1
            continue
        if not isinstance(event, dict):
            stats.bad_lines += 1
            continue
        if event.get("type") != "message":
            continue
        message = event.get("message")
        if not isinstance(message, dict):
            stats.bad_lines += 1
            continue
        role = message.get("role")
        if role not in ("user", "assistant"):
            continue
        timestamp = _timestamp(message.get("timestamp"))
        if timestamp is None:
            stats.missing_timestamp += 1
            if role == "user":
                flush_assistant()
            continue
        row = _Message(role, _text(role, message.get("content")), timestamp)
        if row in seen:
            stats.duplicates += 1
            continue
        seen.add(row)
        if role == "user":
            flush_assistant()
            if row.text.strip():
                messages.append(row)
        elif row.text.strip():
            assistant.append(row)
    flush_assistant()
    messages.sort(key=lambda message: message.timestamp)
    return messages, stats


def _key(role: str, text: str) -> tuple[str, str]:
    return role, "".join(text.split())


def _already_archived(messages: list[_Message], prior: dict[tuple[str, str], list[float]]) -> set[int]:
    """Pair each pre-existing row with at most one occurrence of the same role and text."""
    groups: dict[tuple[str, str], list[tuple[float, int]]] = {}
    for index, message in enumerate(messages):
        key = _key(message.role, message.text)
        if key in prior:
            groups.setdefault(key, []).append((message.timestamp, index))

    matched: set[int] = set()
    for key, occurrences in groups.items():
        # Exact timestamps include our own earlier imports. Reserve them before
        # accounting for the clock skew between live archival and journal writes.
        available = Counter(prior[key])
        pending = []
        for stamp, index in occurrences:
            if available[stamp]:
                available[stamp] -= 1
                matched.add(index)
            else:
                pending.append((stamp, index))

        # Both inputs are chronological. Reserve the earliest possible match
        # for each old row so overlapping windows cannot starve a later one.
        pairs = []
        cursor = 0
        for stamp in available.elements():
            cursor = bisect_left(pending, (stamp - _DUPLICATE_SECONDS, -1), cursor)
            if cursor == len(pending):
                break
            if pending[cursor][0] <= stamp + _DUPLICATE_SECONDS:
                pairs.append((stamp, cursor))
                cursor += 1
        # Choose the nearest occurrence without displacing a reserved match.
        end = len(pending)
        for stamp, start in reversed(pairs):
            pos = bisect_left(pending, (stamp, -1), start, end)
            if pos == end or (pos > start and stamp - pending[pos - 1][0] <= pending[pos][0] - stamp):
                pos -= 1
            matched.add(pending[pos][1])
            end = pos
    return matched


def _archive_journal(path: Path, db: sqlite3.Connection | None, recall: SessionRecall | None) -> _Stats:
    messages, stats = _read_journal(path, preview=recall is None)
    sid = None
    prior: dict[tuple[str, str], list[float]] = {}
    if db is not None and any(column[1] == "source_session_key" for column in db.execute("PRAGMA table_info(sessions)")):
        found = db.execute("SELECT id FROM sessions WHERE source_session_key = ?", (path.stem,)).fetchone()
        if found is not None:
            sid = found[0]
            for role, text, timestamp in db.execute(
                "SELECT role, content, timestamp FROM messages WHERE session_id = ? ORDER BY timestamp", (sid,)
            ):
                prior.setdefault(_key(role, text or ""), []).append(timestamp)

    archived = _already_archived(messages, prior)
    for index, message in enumerate(messages):
        if index in archived:
            stats.duplicates += 1
            continue
        if recall is not None:
            if sid is None:
                sid = recall.get_or_create_session(path.stem, title=path.stem)
            recall.log_message(sid, message.role, message.text, timestamp=message.timestamp)
        if message.role == "user":
            stats.user += 1
        else:
            stats.assistant += 1

    if recall is not None and db is not None and sid is not None and messages:
        # Recompute even when all messages already exist after an interrupted run.
        with db:
            db.execute(
                "UPDATE sessions SET started_at = MIN(started_at, ?), "
                "message_count = (SELECT COUNT(*) FROM messages WHERE session_id = ?) WHERE id = ?",
                (messages[0].timestamp, sid, sid),
            )
    return stats


def _process_journals(db: sqlite3.Connection | None, recall: SessionRecall | None = None) -> None:
    for path in sorted(sessions_dir().glob("channel_weixin_private_*.jsonl")):
        if (not path.is_file() or path.is_symlink()
                or path.stem.endswith((".header", ".snapshot", "_chat_v1"))):
            continue
        stats = _archive_journal(path, db, recall)
        print(json.dumps({"file": path.name, **asdict(stats)}, ensure_ascii=False), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="back up the SQLite archive and import messages")
    apply = parser.parse_args(argv).apply
    path = configured_session_recall_path().resolve()
    try:
        if apply:
            backup = backup_sqlite(path, label="channel-archive", allow_missing=True)
            print(json.dumps({"backup": str(backup)}, ensure_ascii=False), flush=True)
            recall = SessionRecall(path)
            try:
                recall.init_db()
                with closing(sqlite3.connect(path)) as db:
                    _process_journals(db, recall)
            finally:
                recall.close()
        else:
            with preview_sqlite(path) as db:
                _process_journals(db)
    except (OSError, sqlite3.Error) as exc:
        print(f"Channel archive stopped ({type(exc).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
