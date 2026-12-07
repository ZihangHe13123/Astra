"""Windows must reject POSIX sandbox operations before touching the host."""

from __future__ import annotations

from pathlib import Path
import os
import sys
from types import SimpleNamespace

import pytest

from agent.evals import sandbox_writeback
from agent.sandbox import strict_files, transaction, writeback, writeback_fs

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
