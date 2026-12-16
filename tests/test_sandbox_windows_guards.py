"""Windows must reject POSIX sandbox and host-read operations before touching the host."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent.evals import sandbox_writeback
from agent.runtime import readonly_review
from agent.sandbox import native_job, strict_files, transaction, writeback, writeback_fs

SNAPSHOT_ERROR = "strict snapshot admission requires POSIX no-follow directory handles"
CONTROL_ERROR = "strict control storage currently requires POSIX ownership checks"
ADMISSION_ERROR = "host writeback requires macOS or Linux exclusive rename support"
FILESYSTEM_ERROR = "exclusive writeback is unsupported on this platform"
OPERATOR_ERROR = "the writeback evaluation requires macOS or Linux"


def tree_state(root: Path) -> dict:
    result = {}
    for path in (root, *root.rglob("*")):
        info = path.lstat()
        result[path.relative_to(root)] = (
            info.st_ino,
            info.st_mode,
            info.st_uid,
            info.st_gid,
            info.st_mtime_ns,
            info.st_ctime_ns,
            path.read_bytes() if path.is_file() else None,
        )
    return result


def forbidden(*args, **kwargs):
    raise AssertionError("Reached host I/O before rejecting the unsupported platform")


class UnreadSeed:
    read = forbidden


def case(function, message, arguments, *, existing=False):
    module = function.__module__.rsplit(".", 1)[-1]
    category = "preserved" if existing else "new"
    return pytest.param(function, message, arguments, id=f"{category}-{module}.{function.__name__}")


@pytest.mark.parametrize(
    ("operation", "message", "arguments"),
    [
        case(strict_files._read_at, SNAPSHOT_ERROR, lambda f: (-1, f.name, 100)),
        case(strict_files.capture_selected, SNAPSHOT_ERROR, lambda f: (f.root, [f.name])),
        case(strict_files.capture_tree, SNAPSHOT_ERROR, lambda f: (f.root,)),
        case(strict_files.main, SNAPSHOT_ERROR, lambda f: ()),
        case(transaction.check_trusted_directory, CONTROL_ERROR, lambda f: (f.root, f.root.stat())),
        case(transaction._sync_directory, CONTROL_ERROR, lambda f: (f.root,)),
        case(writeback._expected, ADMISSION_ERROR, lambda f: ({}, {"path": f.name, "before": None}, f.dest, ())),
        case(writeback._preflight, ADMISSION_ERROR, lambda f: (f.txn, {"source": str(f.root)}, [])),
        case(writeback._slots_fd, ADMISSION_ERROR, lambda f: (f.txn, f.journal)),
        case(writeback.release_unpublished, ADMISSION_ERROR, lambda f: (f.txn, {})),
        case(writeback_fs._linux_file_flags, FILESYSTEM_ERROR, lambda f: (-1,)),
        case(writeback_fs.destination, FILESYSTEM_ERROR, lambda f: (f.root, f.name, {})),
        case(writeback_fs.file_metadata, FILESYSTEM_ERROR, lambda f: (-1, f.name, [], f.root)),
        case(writeback_fs._check_new_parent, FILESYSTEM_ERROR, lambda f: (-1,)),
        case(writeback_fs._copy_metadata, FILESYSTEM_ERROR, lambda f: (-1, -1)),
        case(writeback_fs.new_file_gid, FILESYSTEM_ERROR, lambda f: (-1,)),
        case(
            writeback_fs.prepare_file,
            FILESYSTEM_ERROR,
            lambda f: (-1, "slot", {"mode": 0o600, "data": ""}, f.dest, None),
        ),
        case(sandbox_writeback._operator, OPERATOR_ERROR, lambda f: ([], {}, f.root, False)),
        case(transaction._private_directory, CONTROL_ERROR, lambda f: (f.root,), existing=True),
        case(writeback.admission, ADMISSION_ERROR, lambda f: (f.root, {}, [f.name]), existing=True),
    ],
)
def test_rejects_windows_before_io(tmp_path, monkeypatch, operation, message, arguments):
    sample = tmp_path / "example.txt"
    sample.write_bytes(b"original\n")
    journal = {"approval_digest": "a" * 64}
    args = arguments(
        SimpleNamespace(
            root=tmp_path,
            name=sample.name,
            journal=journal,
            txn=transaction.Transaction(tmp_path, "test-transaction"),
            dest=writeback_fs.Destination(-1, sample.name, forbidden),
        )
    )
    before = tree_state(tmp_path)
    try:
        with pytest.raises(ValueError) as error:
            with monkeypatch.context() as p:
                # Patch the first possible I/O for each path. Do not accidentally make
                # capture_selected pass its Windows test by removing its host capabilities.
                p.setattr(os, "supports_dir_fd", os.supports_dir_fd | {forbidden})
                p.setattr(os, "supports_follow_symlinks", os.supports_follow_symlinks | {forbidden})
                for attr in ("open", "stat", "scandir", "listdir", "geteuid", "uname", "listxattr", "statvfs"):
                    p.setattr(os, attr, forbidden, raising=False)
                p.setitem(sys.modules, "pty", SimpleNamespace(fork=forbidden))
                p.setitem(sys.modules, "fcntl", SimpleNamespace(ioctl=forbidden))
                p.setattr(sys, "argv", ["strict_files", "seed"])
                p.setattr(sys, "stdin", UnreadSeed())
                # The private staging path and its lock must not be touched, even if
                # the platform check in a lower-level helper would itself reject.
                p.setattr(writeback, "_private_directory", forbidden)
                p.setattr(writeback, "_checked_journal", lambda record: journal)
                p.setattr(writeback, "_source_lock", forbidden)
                if operation in (writeback_fs.prepare_file, writeback_fs.new_file_gid):
                    p.setattr(writeback_fs, "_check_new_parent", forbidden)
                p.setattr(sys, "platform", "win32")
                if operation is transaction._private_directory:
                    p.setattr(os, "name", "nt")
                result = operation(*args)
                # Calling a contextmanager alone does not execute its guard.
                if operation in (writeback._slots_fd, writeback_fs.destination):
                    with result:
                        pass
        assert type(error.value) is ValueError and str(error.value) == message
    finally:
        assert tree_state(tmp_path) == before


def test_preserved_admission_rejects_other_platforms(tmp_path, monkeypatch):
    with monkeypatch.context() as p:
        p.setattr(sys, "platform", "freebsd")
        with pytest.raises(ValueError) as error:
            writeback.admission(tmp_path, {}, [])
    assert str(error.value) == ADMISSION_ERROR


def native_case(function, error, message, arguments, *, existing=False):
    category = "preserved" if existing else "new"
    module = function.__module__.rsplit(".", 1)[-1]
    return pytest.param(function, error, message, arguments, id=f"{category}-{module}.{function.__qualname__}")


@pytest.mark.parametrize(
    ("operation", "error", "message", "arguments"),
    [
        native_case(
            native_job.DarwinProcesses.drain,
            OSError,
            "Native coalition cleanup requires macOS",
            lambda f: (f.kernel, 2),
        ),
        native_case(native_job._domain, OSError, "Native launchd domains require macOS", lambda f: ()),
        native_case(
            native_job._serve,
            OSError,
            "Native job handoff requires macOS",
            lambda f: (f.root, str(f.root / "owner"), 1, 1),
        ),
        native_case(
            native_job._serve_request,
            OSError,
            "Native job limits require macOS",
            lambda f: (f.root, f.request, None, f.kernel, 2, 1, 1),
        ),
        native_case(
            native_job._serve_terminal,
            OSError,
            "Native terminal ownership requires macOS",
            lambda f: (f.root, f.request, f.kernel, 2, 1, 1, forbidden),
        ),
        native_case(
            native_job.TerminalChannel.open,
            OSError,
            "Native terminal pipes require macOS",
            lambda f: (native_job.TerminalChannel(None, forbidden, forbidden), f.root, f.stack),
        ),
        native_case(
            native_job.run, OSError, "Native launchd jobs require macOS", lambda f: (f.root, ["true"], f.root, {})
        ),
        native_case(
            readonly_review._open,
            ValueError,
            "Bounded reads require POSIX no-follow handles.",
            lambda f: (f.stack, f.root, (0, 0), f.root / f.name, 100),
        ),
        native_case(
            native_job._serve_rpc,
            OSError,
            "Native RPC ownership requires macOS",
            lambda f: (f.root, f.request, f.kernel, 2, 1, 1, forbidden),
            existing=True,
        ),
        native_case(
            native_job.RpcChannel.open,
            OSError,
            "Native RPC pipes require macOS",
            lambda f: (native_job.RpcChannel(None, forbidden, forbidden, forbidden), f.root, f.stack),
            existing=True,
        ),
    ],
)
def test_native_jobs_and_bounded_reads_reject_windows_before_io(
    tmp_path, monkeypatch, operation, error, message, arguments
):
    sample = tmp_path / "example.txt"
    sample.write_bytes(b"original\n")
    # A kernel handle whose every query is host access; the real one would load libproc.
    kernel = object.__new__(native_job.DarwinProcesses)
    kernel.lib = SimpleNamespace(proc_pidinfo=forbidden, coalition_info_resource_usage=forbidden)
    request = {"argv": ["true"], "cwd": str(tmp_path), "env": {}, "cpu": None, "memory": None}
    with ExitStack() as stack:
        args = arguments(SimpleNamespace(root=tmp_path, name=sample.name, kernel=kernel, request=request, stack=stack))
        before = tree_state(tmp_path)
        try:
            with pytest.raises(error) as raised:
                with monkeypatch.context() as p:
                    # Patch the first host access on each path: libproc, the launchd domain,
                    # the FIFOs, the PTY, the job process and the pinned workspace directory.
                    p.setattr(native_job, "DarwinProcesses", forbidden)
                    p.setattr(readonly_review, "pin_directory", forbidden)
                    p.setattr(subprocess, "Popen", forbidden)
                    for attr in ("open", "mkfifo", "openpty", "getuid"):
                        p.setattr(os, attr, forbidden, raising=False)
                    p.setattr(sys, "platform", "win32")
                    operation(*args)
            assert type(raised.value) is error and str(raised.value) == message
        finally:
            assert tree_state(tmp_path) == before
