"""Bounded, volatile JSON values and the workspace reads on which they depend."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from .review_sources import is_file_read
from .unicode_guard import sensitive_approval_text


def _version(st: os.stat_result) -> tuple:
    # On Windows the handle and path APIs can report different creation
    # times for the same file. Keep identity, size, mtime and the SHA-256.
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns if os.name != "nt" else None


@dataclass
class Observations:
    files: dict[Path, tuple] = field(default_factory=dict)
    pages: dict[Path, list[tuple[int, int, bytes]]] = field(default_factory=dict)
    store_error: str = ""

    def observe(self, name: str, args: dict, event: dict) -> None:
        if self.store_error or event.get("error") or not is_file_read(name, args):
            return
        if name != "read_file":
            self.store_error = (
                f"Cannot verify {name} results for store. Use read_file for reusable data "
                f"or run {name} in a separate program."
            )
            return
        source = event.get("_review_source")
        fact = getattr(source, "fact", None)
        st = getattr(source, "file_stat", None)
        page = getattr(source, "file_page", None)
        # Never accept paths supplied by a program as a reason to open host files.
        if (not fact or not st or page is None or st.st_nlink != 1 or not stat.S_ISREG(st.st_mode)
                or fact.target.name.startswith((".env", "id_")) or fact.target.suffix.lower() in {".pem", ".key"}
                or set(fact.target.parts).intersection({".ssh", ".aws", ".netrc"})):
            self.store_error = "Cannot verify this read_file result for reuse. Process it without store."
            return
        digest = page[2] if page[:2] == (0, st.st_size) else None
        if not digest:
            self.pages.setdefault(fact.target, []).append(page)
        self.merge({fact.target: (_version(st), digest)})

    def merge(self, files: dict) -> None:
        if self.store_error:
            return
        for path, stamp in files.items():
            old = self.files.setdefault(path, stamp)
            if old[0] != stamp[0] or (old[1] and stamp[1] and old[1] != stamp[1]):
                self.store_error = "Source changed between reads. Read it again in a new program."
                return
            elif stamp[1]:
                self.files[path] = stamp
        if len(self.files) > 16 or sum(v[0][2] for v in self.files.values()) > 4 * 1024 * 1024:
            self.store_error = "Store can track up to 16 files totaling 4 MiB. Read fewer or smaller files."


def _check(files: dict, pages: dict | None = None) -> dict | None:
    """Check identity both sides of the bounded hash, even on coarse timestamp filesystems."""
    checked = {}
    try:
        for path, (version, digest) in files.items():
            if path.resolve(strict=True) != path or _version(path.stat()) != version:
                return None
            with path.open("rb") as handle:
                if _version(os.fstat(handle.fileno())) != version:
                    return None
                data = handle.read(version[2] + 1)
                if len(data) != version[2]:
                    return None
                actual = hashlib.sha256(data).digest()
                if digest and digest != actual:
                    return None
                for start, size, expected in (pages or {}).get(path, ()):
                    if hashlib.sha256(data[start:start + size]).digest() != expected:
                        return None
                if _version(os.fstat(handle.fileno())) != version or _version(path.stat()) != version:
                    return None
            checked[path] = (version, actual)
        return checked
    except (OSError, RuntimeError):
        return None


@dataclass(frozen=True)
class Entry:
    payload: bytes
    expires: float
    files: dict


class CodeState:
    ttl = 900
    max_keys = 32
    max_item = 256 * 1024
    max_total = 1024 * 1024

    def __init__(self) -> None:
        self.entries: dict[str, Entry] = {}
        self.authority: tuple | None = None
        self.lock = asyncio.Lock()

    def bind(self, authority: tuple) -> None:
        if self.authority != authority:
            self.clear()
            self.authority = authority

    def clear(self) -> None:
        # Replace the map so in-flight validation can never repopulate a new session.
        self.entries = {}
        self.authority = None

    async def apply(self, msg: dict, sources: Observations):
        key, action = msg.get("key"), msg.get("action")
        if action == "keys":
            key = ""
        elif not isinstance(key, str) or not re.fullmatch(r"[\w.-]{1,64}", key) or sensitive_approval_text(key):
            raise ValueError("Choose a short non-sensitive state key.")
        entries = self.entries
        async with self.lock:
            for k in list(entries):
                if entries[k].expires <= time.monotonic():
                    del entries[k]
            if action == "delete":
                return entries.pop(key, None) is not None
            if action == "store":
                if sources.store_error:
                    raise ValueError(sources.store_error)
                data = json.dumps(msg["value"], ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                payload = data.encode("utf-8")
                if (len(payload) > self.max_item or (key not in entries and len(entries) >= self.max_keys)
                        or sum(len(v.payload) for k, v in entries.items() if k != key) + len(payload) > self.max_total):
                    raise ValueError("Code state quota exceeded.")
                if sensitive_approval_text(data):
                    raise ValueError("Sensitive values cannot be stored.")
                files = await asyncio.to_thread(_check, sources.files, sources.pages) if sources.files else {}
                if files is None:
                    raise ValueError("Source changed before store.")
                entries[key] = Entry(payload, time.monotonic() + self.ttl, files)
                return True
            if action not in ("keys", "load"):
                raise ValueError("Unknown state operation.")
            for k in list(entries) if action == "keys" else [key]:
                entry = entries.get(k)
                if entry and entry.files and await asyncio.to_thread(_check, entry.files) is None:
                    del entries[k]
            if action == "keys":
                return sorted(entries)
            if entry := entries.get(key):
                sources.merge(entry.files)
                return json.loads(entry.payload)
            return None
