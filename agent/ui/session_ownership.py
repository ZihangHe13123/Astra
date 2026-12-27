"""A shared kernel lease while any local context owns a writable session."""

from __future__ import annotations

import hashlib
import os
import sys
import threading
import unicodedata
import weakref
from pathlib import Path

from agent.runtime.instance_lock import InstanceAlreadyRunning, InstanceLock

_leases: weakref.WeakValueDictionary[str, SessionLease] = weakref.WeakValueDictionary()
_guard = threading.RLock()


def _writer_lock(path: Path, key: str) -> InstanceLock:
    digest = hashlib.sha256(key.encode()).hexdigest()
    return InstanceLock(path.parent / ".writers" / f"{digest}.lock")


class SessionLease:
    def __init__(self, path: Path, key: str):
        lock = _writer_lock(path, key)
        try:
            lock.acquire()
        except InstanceAlreadyRunning as exc:
            raise SessionLeaseUnavailable(f"Session '{path.stem}' is in use by another Astra instance. "
                                          "Close that session there, or view its history read-only.") from exc
        # Context copies share this object. A staged candidate cannot release
        # the live context's lease; the kernel releases it on process death.
        self._finalizer = weakref.finalize(self, lock.release)
        self._pid = os.getpid()

    def owns(self, path: str | Path) -> bool:
        """Check a logical session without acquiring or releasing its kernel lease."""
        _, key = session_path_identity(path)
        with _guard:
            return self._pid == os.getpid() and _leases.get(key) is self and self._finalizer.alive


class SessionLeaseUnavailable(OSError):
    """Another process holds the writable session lease."""


def session_path_identity(path: str | Path) -> tuple[Path, str]:
    canonical = Path(path).expanduser().resolve().with_suffix(".json")
    key = unicodedata.normalize("NFC", os.path.normcase(str(canonical)))
    if sys.platform == "darwin":
        key = key.casefold()
    return canonical, key


def claim_session(path: str | Path) -> SessionLease:
    canonical, key = session_path_identity(path)
    with _guard:
        lease = _leases.get(key)
        if lease is None:
            lease = SessionLease(canonical, key)
            _leases[key] = lease
        return lease


def session_may_be_in_use(path: str | Path) -> bool:
    """Probe an existing lease without creating a session or changing its owner marker."""
    try:
        canonical, key = session_path_identity(path)
        with _guard:
            if key in _leases:
                return True
            lock = _writer_lock(canonical, key)
            lock.acquire(existing=True)
            lock.release()
        return False
    except FileNotFoundError:
        return False
    except (InstanceAlreadyRunning, OSError):
        return True
