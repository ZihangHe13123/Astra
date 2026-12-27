"""Cross-process read/modify/write for the small shared preferences document."""
from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from .instance_lock import InstanceAlreadyRunning, InstanceLock


class UnreadablePreferences(OSError):
    """The file exists but does not hold a JSON object, so a change written over it would lose what it holds."""


def unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate settings key")
    return data


def _replace(source: str, target: Path) -> None:
    """os.replace, waiting up to a second while Windows refuses it because the file is in use.

    Windows does not replace a file that another thread or process has open the way Python's open() opens it
    (error 5), nor move one that a virus scanner is looking at (32). Both normally pass quickly. A missing
    permission looks the same but lasts, so it is still raised. Other systems never set ``winerror``.
    """
    deadline = time.monotonic() + 1
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


@contextmanager
def preference_lock(path: Path):
    """Serialize writers of one resolved settings or model file."""
    lock = InstanceLock(path.with_suffix(path.suffix + ".lock"))
    deadline = time.monotonic() + 5
    while True:
        try:
            lock.acquire()
            break
        except InstanceAlreadyRunning as exc:
            if time.monotonic() >= deadline:
                raise OSError("Settings are being updated by another Astra instance; try again.") from exc
            time.sleep(0.02)
    try:
        yield
    finally:
        lock.release()


def read_preferences(path: Path, *, keep_unreadable: bool = True, allow_utf8_bom: bool = False) -> dict:
    """Read with the same validation for a preflight and the actual write."""
    value: object
    try:
        text = path.read_bytes().decode("utf-8-sig" if allow_utf8_bom else "utf-8")
    except FileNotFoundError:
        value = {}
    except (OSError, ValueError):
        value = None
    else:
        try:
            if text.strip():
                value = json.loads(text, object_pairs_hook=unique_object if keep_unreadable else None)
            else:
                value = None if keep_unreadable else {}
        except ValueError:
            value = None
    if not isinstance(value, dict):
        if keep_unreadable:
            raise UnreadablePreferences(f"{path.name} is not a JSON object; it was left as it is. Fix it and try again: {path}")
        value = {}
    return value


def update_preferences(path: Path, change: Callable[[dict], None], *, keep_unreadable: bool = True,
                       check: Callable[[dict], None] | None = None, allow_utf8_bom: bool = False) -> Path:
    """Apply ``change`` to the JSON object in ``path`` under a cross-process lock, and write it back atomically.

    A missing file starts as {}. One that is there but does not hold a JSON object (empty, or a syntax error
    while someone edits it) is left alone and UnreadablePreferences says so: writing one setting over it would
    lose all the others. ``keep_unreadable=False`` replaces it, for a file whose whole content the caller
    writes or can do without.
    """
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with preference_lock(path):
        data = read_preferences(path, keep_unreadable=keep_unreadable, allow_utf8_bom=allow_utf8_bom)
        temporary = ""
        try:
            if check is not None:
                check(data)
            change(data)
            fd, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=True, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            _replace(temporary, path)
            return path
        finally:
            if temporary:
                Path(temporary).unlink(missing_ok=True)
