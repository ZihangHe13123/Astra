"""Preview or import private WeChat journals into the Session Recall archive."""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
from bisect import bisect_left, insort
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from agent.runtime.paths import sessions_dir
from agent.runtime.session_recall import SessionRecall, configured_session_recall_path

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


def _read_journal(path: Path) -> tuple[list[_Message], _Stats]:
    stats = _Stats()
    messages: list[_Message] = []
    seen: set[_Message] = set()
    assistant: list[_Message] = []

    def flush_assistant() -> None:
        if assistant:
            messages.append(_Message("assistant", "\n\n".join(part.text for part in assistant), assistant[-1].timestamp))
            assistant.clear()

    with path.open("rb") as journal:
        for line in journal:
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


def _archive_journal(path: Path, db: sqlite3.Connection | None, recall: SessionRecall | None) -> _Stats:
    messages, stats = _read_journal(path)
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

    for message in messages:
        timestamps = prior.setdefault(_key(message.role, message.text), [])
        index = bisect_left(timestamps, message.timestamp - _DUPLICATE_SECONDS)
        if index < len(timestamps) and timestamps[index] <= message.timestamp + _DUPLICATE_SECONDS:
            stats.duplicates += 1
            continue
        insort(timestamps, message.timestamp)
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


def _signature(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@contextmanager
def _preview_db(path: Path):
    if not path.exists():
        yield None
        return
    files = [path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-journal")]
    versions = [_signature(file) for file in files]
    if all(version is None or version[2] == 0 for version in versions[1:]):
        # Opening a closed WAL database with mode=ro alone can create sidecars.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            yield db
        return

    # SQLite can write to the source's shared-memory file in read-only mode.
    # Let it recover the copied WAL or journal in a private temporary directory.
    with tempfile.TemporaryDirectory(prefix="astra-channel-archive-") as directory:
        for file, version in zip(files, versions, strict=True):
            if version is not None:
                shutil.copyfile(file, Path(directory) / file.name)
        if [_signature(file) for file in files] != versions:
            raise sqlite3.OperationalError("archive changed during preview snapshot")
        with closing(sqlite3.connect(Path(directory) / path.name)) as db:
            yield db


def _backup_db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup = path.with_name(f"{path.name}.bak-channel-archive-{stamp}")
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        source = path.as_uri() + "?mode=ro" if path.exists() else ":memory:"
        with closing(sqlite3.connect(source, uri=True)) as original, closing(sqlite3.connect(backup)) as destination:
            original.backup(destination)
    except (OSError, sqlite3.Error):
        backup.unlink(missing_ok=True)
        raise
    return backup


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
            backup = _backup_db(path)
            print(json.dumps({"backup": str(backup)}, ensure_ascii=False), flush=True)
            recall = SessionRecall(path)
            try:
                recall.init_db()
                with closing(sqlite3.connect(path)) as db:
                    _process_journals(db, recall)
            finally:
                recall.close()
        else:
            with _preview_db(path) as db:
                _process_journals(db)
    except (OSError, sqlite3.Error) as exc:
        print(f"Channel archive stopped ({type(exc).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
