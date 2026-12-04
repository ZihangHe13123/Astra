"""Private scratch directories for individual internal follow-up jobs."""

import logging
import os
import shutil
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)


def _plain_directory(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise NotADirectoryError("Expected a directory without a link.")


def _open_directory(path: Path | str, parent: int | None = None) -> int:
    # These flags are required on POSIX and unavailable on Windows.
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY") | getattr(os, "O_NOFOLLOW")
    return os.open(path, flags, dir_fd=parent)


@contextmanager
def _parent(jobs: Path, *, create: bool) -> Iterator[int | None]:
    parent = jobs / "followup-work"
    if os.name == "nt":
        # Windows has no directory-relative rmtree. Reject links and junctions on the way in.
        _plain_directory(jobs.parent)
        _plain_directory(jobs)
        if create:
            parent.mkdir(mode=0o700, exist_ok=True)
        _plain_directory(parent)
        yield None
        return
    with ExitStack() as stack:
        home_fd = _open_directory(jobs.parent)
        stack.callback(os.close, home_fd)
        jobs_fd = _open_directory(jobs.name, home_fd)
        stack.callback(os.close, jobs_fd)
        if create:
            try:
                os.mkdir("followup-work", mode=0o700, dir_fd=jobs_fd)
            except FileExistsError:
                pass
        parent_fd = _open_directory("followup-work", jobs_fd)
        stack.callback(os.close, parent_fd)
        yield parent_fd


def create_work(jobs: Path, identity: str, created: list[str]) -> Path:
    directory = jobs / "followup-work" / identity
    with _parent(jobs, create=True) as fd:
        # mkdir is exclusive. A collision must leave the old directory untouched on rollback.
        os.mkdir(directory if fd is None else identity, mode=0o700, dir_fd=fd)
        created.append(identity)
        if fd is None:
            _plain_directory(directory)
            empty = not any(directory.iterdir())
        else:
            child = _open_directory(identity, fd)
            try:
                os.chmod(child, 0o700)  # mkdir applies the process umask.
                empty = not os.listdir(child)
            finally:
                os.close(child)
        if not empty:
            raise ValueError("The follow-up workspace must be empty.")
    return directory


def remove_work(jobs: Path, identity: str) -> None:
    try:
        if len(identity) != 32 or any(c not in "0123456789abcdef" for c in identity):
            raise ValueError("Invalid follow-up job ID.")
        with _parent(jobs, create=False) as fd:
            if fd is None:
                directory = jobs / "followup-work" / identity
                _plain_directory(directory)
                shutil.rmtree(directory)
            else:
                # rmtree opens the top directory without accepting a symlink and unlinks nested links.
                shutil.rmtree(identity, dir_fd=fd)
    except FileNotFoundError:
        pass
    except Exception as exc:  # Cleanup must never undo a settled item or mask the original failure.
        logger.warning("Follow-up workspace cleanup: %s", type(exc).__name__)
