"""Disposable, branch-local evidence of bytes appended by the leased session writer."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from .file_change_time import change_time_token
from .paths import state_path

if TYPE_CHECKING:
    from .session_store import SessionStore

VERSION = 6  # Rebuild projections that skipped legacy documents containing lone surrogates.
PENDING_APPEND = "_pending_journal_append"
_MAX_SEGMENTS = 16
_MAX_RECEIPT_BYTES = 64 * 1024
_MAX_HEADER_BYTES = 1024 * 1024
Stamp = tuple[int, int, int, int, int]


def _stamp(path: Path) -> Stamp | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, change_time_token(path, stat)


class Sources(NamedTuple):
    legacy: Stamp | None
    snapshot: Stamp | None
    journal: Stamp | None
    header: Stamp | None

    def signature(self) -> str:
        return json.dumps([VERSION, *self], separators=(",", ":"))


def sources(store: SessionStore) -> Sources:
    return Sources(
        _stamp(store.legacy_path), _stamp(store.snapshot_path), _stamp(store.jsonl_path), _stamp(store.header_path)
    )


def cache_file(source: Path, version: int, extension: str) -> Path:
    directory = Path(os.environ.get("ASTRA_GUI_HISTORY_CACHE", "").strip() or state_path("gui", "history-index"))
    identity = hashlib.sha256(str(source.resolve()).encode()).hexdigest()
    return directory / f"v{version}-{identity}.{extension}"


def _read_json(path: Path, limit: int):
    # A damaged optional sidecar must not block the writer on a pipe.
    extra_flags = getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    # FileIO owns the descriptor even if it rejects a directory while opening.
    with open(path, "rb", opener=lambda name, flags: os.open(name, flags | extra_flags)) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        data = stream.read(limit + 1)
    if len(data) > limit:
        return None
    return json.loads(data)


def plain_header(path: Path) -> bool:
    """Large, unreadable or pending headers require replay with the commit boundary."""
    try:
        header = _read_json(path, _MAX_HEADER_BYTES)
    except FileNotFoundError:
        return True
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(header, dict) and "messages" not in header and PENDING_APPEND not in header


class Segment(NamedTuple):
    before: str
    after: str
    start: int
    end: int
    digest: str


def _read_chain(path: Path, branch: str) -> list[Segment]:
    try:
        obj = _read_json(path, _MAX_RECEIPT_BYTES)
        if not isinstance(obj, dict) or obj.get("head") != path.name or obj.get("branch") != branch:
            return []
        items = obj.get("segments")
        if not isinstance(items, list) or not 1 <= len(items) <= _MAX_SEGMENTS:
            return []
        chain = []
        for item in items:
            if not isinstance(item, list) or len(item) != 5:
                return []
            before, after, start, end, digest = item
            if (
                not isinstance(before, str)
                or not isinstance(after, str)
                or before == after
                or type(start) is not int
                or type(end) is not int
                or not 0 <= start <= end
                or not isinstance(digest, str)
                or len(digest) != 64
            ):
                return []
            if chain and (chain[-1].after != before or chain[-1].end != start):
                return []
            chain.append(Segment(before, after, start, end, digest))
        return chain
    except (OSError, ValueError, RecursionError):
        return []


def matching_chain(store: SessionStore, before: str, after: str) -> list[Segment]:
    path = cache_file(store.legacy_path, VERSION, "receipts.json")
    chain = _read_chain(path, store.branch_id)
    if chain and chain[-1].after == after:
        for index, segment in enumerate(chain):
            if segment.before == before:
                return chain[index:]
    return []


def _publish(store: SessionStore, segment: Segment) -> None:
    path = cache_file(store.legacy_path, VERSION, "receipts.json")
    chain = _read_chain(path, store.branch_id)
    if chain and (chain[-1].after != segment.before or chain[-1].end != segment.start):
        chain = []
    chain.append(segment)
    value = {"head": path.name, "branch": store.branch_id, "segments": chain[-_MAX_SEGMENTS:]}
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Only the leased writer holds this head's journal lock. A known staging
    # name can also be cleaned after process death, deletion or rename.
    temp = path.with_suffix(".tmp")
    temp.unlink(missing_ok=True)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            json.dump(value, stream, separators=(",", ":"))
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def discard(source: Path) -> None:
    path = cache_file(source, VERSION, "receipts.json")
    for candidate in (path, path.with_suffix(".tmp")):
        try:
            # A directory at either name is unrelated. Unlink actual files
            # and symlinks without following them or their contents.
            if not stat.S_ISDIR(candidate.lstat().st_mode):
                candidate.unlink()
        except FileNotFoundError:
            continue


class AppendCapture:
    """Observe one canonical append. A failed hint never owns the save outcome."""

    def __init__(self, before: Sources):
        self.before = before
        self.start: int | None = None
        self.end: int | None = None
        self.digest = hashlib.sha256()
        self.failed = False

    def observe(self, data: bytes) -> None:
        if not self.failed:
            try:
                self.digest.update(data)
            except Exception:
                # Cache observation is separate from the actual file write.
                self.failed = True

    @classmethod
    def begin(cls, store: SessionStore) -> AppendCapture | None:
        before = sources(store)
        if before.journal is None or before.snapshot is None or not plain_header(store.header_path):
            return None
        return cls(before)

    def publish(self, store: SessionStore) -> None:
        if self.failed or self.start is None or self.end is None:
            return
        after = sources(store)
        old, new = self.before.journal, after.journal
        if (
            old is None
            or new is None
            or old[:2] != new[:2]
            or not old[1]
            or (old[2], new[2]) != (self.start, self.end)
            or self.before[:2] != after[:2]
            or (self.start == self.end and old != new)
            or self.before == after
            or not plain_header(store.header_path)
        ):
            return
        _publish(
            store, Segment(self.before.signature(), after.signature(), self.start, self.end, self.digest.hexdigest())
        )
