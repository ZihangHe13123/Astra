"""Open an exact file below a canonical workspace without following redirected components."""

from __future__ import annotations

import os
import stat
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import BinaryIO


def relative_file(value: object, *, allow_brackets: bool = False) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError("Choose an exact workspace-relative file path.")
    parts = value.split("/")
    forbidden = '\\:*?<>|"' + ("" if allow_brackets else "[]")
    if (any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} or c in forbidden for c in value)
            or PureWindowsPath(value).drive
            or any(not p or p.endswith((" ", ".")) or PureWindowsPath(p).is_reserved() for p in parts)):
        raise ValueError("Choose an exact relative file path using / between directories.")
    return value


@contextmanager
def open_regular_file(path: Path, *, single_link: bool = False) -> Iterator[BinaryIO]:
    from agent.runtime.turn_change_store import _walk_open_parent

    if os.name == "nt":
        import msvcrt
        from agent.mail163.attachment_storage import _windows_directory_path

        if path.resolve(strict=True) != path:
            raise ValueError("File path was redirected.")
        fd = os.open(path, os.O_RDONLY | os.O_BINARY)
        try:
            if _windows_directory_path(msvcrt.get_osfhandle(fd)) != path:
                raise ValueError("File path was redirected.")
        except BaseException:
            os.close(fd)
            raise
    else:
        parent, name = _walk_open_parent(path)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or (single_link and info.st_nlink != 1):
        os.close(fd)
        raise ValueError("File type or link count is not allowed.")
    with os.fdopen(fd, "rb") as stream:
        yield stream
