"""Process-local observation and locking of a conversation journal."""

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from agent.ui.session_ownership import session_path_identity

FileState = tuple[int, int] | None
JournalState = tuple[FileState, FileState]


class SessionWriteConflict(OSError):
    code = "session_write_conflict"

    def __init__(self, path: Path, data: dict[str, Any]):
        directory = path.parent / ".conflicts"
        directory.mkdir(mode=0o700, exist_ok=True)
        stem = f"{path.stem}-{time.time_ns()}"
        pid = os.getpid()
        self.path = directory / f"{stem}-{pid}.json"
        counter = 0
        while True:
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                break
            except FileExistsError:
                if counter == 100:
                    raise
                counter += 1
                self.path = directory / f"{stem}.{counter}-{pid}.json"
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        super().__init__(f"对话已被另一个进程改动，这一轮没有写入，内容已另存到 {self.path}")


class SessionJournal:
    def __init__(self, legacy_path: Path):
        self.legacy_path = legacy_path
        self.jsonl_path = legacy_path.with_suffix(".jsonl")
        self.lock = threading.RLock()
        self.seen: JournalState | None = None

    @staticmethod
    def _stat(path: Path) -> FileState:
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_size

    def state(self) -> JournalState:
        return self._stat(self.jsonl_path), self._stat(self.legacy_path)

    def changed(self, state: JournalState) -> bool:
        return self.seen is not None and any(
            current is not None and current != previous
            for current, previous in zip(state, self.seen, strict=True)
        )


_journals: dict[str, SessionJournal] = {}
_guard = threading.Lock()


def session_journal(path: Path) -> SessionJournal:
    canonical, key = session_path_identity(path)
    with _guard:
        journal = _journals.get(key)
        if journal is None:
            journal = _journals[key] = SessionJournal(canonical)
        return journal


def move_journal_file(source: Path, destination: Path) -> None:
    """A rename performed by the local owner is part of its observation."""
    previous, target = session_journal(source.with_suffix(".json")), session_journal(destination.with_suffix(".json"))
    first, second = sorted((previous, target), key=lambda journal: journal.legacy_path)
    with first.lock, second.lock:
        source.rename(destination)
        previous.seen = previous.state()
        target.seen = target.state()
