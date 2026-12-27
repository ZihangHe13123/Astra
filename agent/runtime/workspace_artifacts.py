"""Keep workspace-local recovery data out of Git without hiding project settings."""

import os
import stat
from pathlib import Path


RUNTIME_DIRECTORIES = (
    "checkpoints", "turn-changes", "processes", "process-output", "handoffs", "tool-results",
    "file-transactions", "delegate-worktrees",
)


def _write_ignore(path: str | Path, directory_fd: int | None) -> None:
    # Exclusive creation also leaves existing rules and links untouched.
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
    except FileExistsError:
        return
    with os.fdopen(fd, "wb") as handle:
        handle.write(b"*\n")


def is_directory_link(path: Path) -> bool:
    """Include junctions and other Windows reparse points, without following them."""
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def ignore_runtime_files(directory: Path, *, directory_fd: int | None = None, configured: Path | None = None) -> None:
    """Install a local ignore rule before publishing files in an Astra-owned directory."""
    if directory.parent.name != ".astra" or directory.name not in RUNTIME_DIRECTORIES:
        return
    # A store may pin the resolved destination when it opens. Its configured
    # path still determines whether Astra owns the directory's Git rules.
    original = configured or directory
    if is_directory_link(original.parent) or is_directory_link(original):
        return
    if directory_fd is not None:
        _write_ignore(".gitignore", directory_fd)
    elif os.name == "nt":
        _write_ignore(directory / ".gitignore", None)
    else:
        # A link in the project must never cause us to ignore an unrelated tree.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(directory.parent, flags)
        try:
            child = os.open(directory.name, flags, dir_fd=parent)
            try:
                _write_ignore(".gitignore", child)
            finally:
                os.close(child)
        finally:
            os.close(parent)
