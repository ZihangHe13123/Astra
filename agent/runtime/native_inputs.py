"""Read bounded, physical workspace inputs for host-assisted Native operations."""

from __future__ import annotations

import os
from pathlib import Path
import stat

from agent.sandbox.native_policy import NativeSandboxPolicy
from . import approval_policy


def visible(policy: NativeSandboxPolicy, path: Path, *, tree=False) -> None:
    if (not path.is_relative_to(policy.workspace) or path.resolve() != path
            or any(path.is_relative_to(p) for p in policy.private)
            or any(p.casefold() in {".git", ".astra"} or p == ".." for p in path.relative_to(policy.workspace).parts)):
        raise ValueError("Use a physical, visible path inside the selected Native workspace")
    approval_policy.path_boundary(path, tree=tree)


def _open(root: Path, path: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    if os.name == "nt":
        return os.open(path, flags)
    # Re-walk from the verified root with pinned parents. A concurrently inserted
    # symlink must never turn a workspace read into a read of the user's home.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root, directory_flags)
    try:
        for component in path.relative_to(root).parts[:-1]:
            child = os.open(component, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, flags | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)


def read_input(policy: NativeSandboxPolicy, path: Path, *, limit: int = 8 * 1024 * 1024) -> bytes:
    visible(policy, path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Native inputs must be ordinary, unlinked files within the size limit")
    with os.fdopen(_open(Path(policy.workspace), path), "rb") as handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise ValueError("Native input changed while opening")
        data = handle.read(limit + 1)
        after = os.fstat(handle.fileno())
        visible(policy, path)
        if (len(data) != info.st_size or after.st_nlink != 1 or after.st_mtime_ns != info.st_mtime_ns
                or after.st_ctime_ns != info.st_ctime_ns
                or not os.path.samestat(after, path.lstat())):
            raise ValueError("Native input changed while reading")
        return data
