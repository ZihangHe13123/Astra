"""Install-scoped update exclusion and process-lifetime runtime leases."""

from __future__ import annotations

import atexit
import json
import os
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

from agent.runtime.instance_lock import InstanceAlreadyRunning, InstanceLock

from .common import LauncherError, read_json, write_json
from .installation import Installation, discover, runtime_environment


def active_instances(install: Installation) -> list[dict]:
    active = []
    folder = install.control / "instances"
    if not folder.exists():
        return active
    for path in sorted(folder.glob("*.lock")):
        lock = InstanceLock(path)
        try:
            lock.acquire()
        except InstanceAlreadyRunning:
            try:
                metadata = read_json(path.with_suffix(".json"))
            except LauncherError:
                metadata = {}
            active.append(metadata or {"role": "unknown Astra process", "pid": "unknown"})
        else:
            lock.release()
            _remove_lease(path)
    return active


def _remove_lease(path: Path) -> None:
    """Remove a free lease's files: its metadata first, then the lock file through which it is found.

    Windows refuses to remove a file while another process has it open without sharing deletion, as Python
    opens files. Another Astra process has them open that way while its active_instances probes this lock or
    reads this metadata, and a virus scanner may. A refused file stays, and so does the lock file beside
    metadata that could not go: a later active_instances finds the lease free and removes them.
    """
    with suppress(OSError):
        path.with_suffix(".json").unlink(missing_ok=True)
        # Runtime lease names are unique and never reused. The shared
        # update.lock inode, in contrast, must never be unlinked.
        path.unlink(missing_ok=True)


@contextmanager
def exclusive(install: Installation, *, allow_pending: bool = False, wait_seconds: float = 0):
    lock = InstanceLock(install.control / "update.lock")
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            lock.acquire()
            break
        except InstanceAlreadyRunning as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LauncherError("Another Astra startup, setup or update is running. Wait for it to finish.") from exc
            time.sleep(min(0.05, remaining))
    try:
        # These checks must run after acquisition: the operation we waited for
        # may have left a pending transaction. Never retry checks or the body.
        if not allow_pending and (install.control / "desktop-pending.json").exists():
            raise LauncherError("A desktop update was interrupted. Run the desktop updater recover action first.")
        if not allow_pending and any((install.control / name).exists() for name in ("pending.json", "services.json")):
            raise LauncherError("An update was interrupted. Run astra update --recover before starting Astra.")
        yield
    finally:
        lock.release()


class RuntimeLease:
    def __init__(self, install: Installation, role: str):
        self.install = install
        self.path = install.control / "instances" / f"{uuid.uuid4().hex}.lock"
        self.lock = InstanceLock(self.path)
        # Other runtimes briefly hold update.lock while registering their
        # independent leases. Allow those legitimate concurrent starts to drain.
        with exclusive(install, wait_seconds=5):
            self.lock.acquire()
            try:
                # Registration must not run Git while owning update.lock.
                # Source diagnostics can invoke slow fsmonitor hooks; runtime
                # ownership needs only this installation and process identity.
                write_json(self.path.with_suffix(".json"), {
                    "pid": os.getpid(), "role": role, "root": str(install.root),
                    "commit": None, "version": install.version, "dirty": None,
                })
            except BaseException:
                self.lock.release()
                raise

    def close(self) -> None:
        # The lease ends with its lock. Removing its files only tidies up, and may be refused.
        self.lock.release()
        _remove_lease(self.path)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def protect_backend(install: Installation | None = None) -> RuntimeLease:
    """Called before optional imports when a backend is launched directly."""
    install = install or discover()
    lease = RuntimeLease(install, "backend")
    atexit.register(lease.close)
    # Reassigning an inherited empty value can delete it from the native
    # Windows environment, even though Python's mapping still contains it.
    for name, value in runtime_environment(install, Path.cwd()).items():
        if os.environ.get(name) != value:
            os.environ[name] = value
    return lease


def require_idle(install: Installation) -> None:
    active = active_instances(install)
    if active:
        raise LauncherError("Close these Astra instances before updating: " + json.dumps(active, ensure_ascii=False))
