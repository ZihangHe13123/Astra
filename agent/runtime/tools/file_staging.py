"""Transactions may access only their regular staging files, including during recovery."""
from __future__ import annotations

import os
import stat
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import IO, Literal

from ..approved_file_write import pin_directory
from ..workspace_artifacts import ignore_runtime_files

StageMode = Literal["rb", "xb", "ab", "audit"]


class FileStaging:
    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.directory = workspace / ".astra" / "file-transactions"
        self._identity: tuple[int, int] | None = None

    @contextmanager
    def _parent(self, *, create: bool = False) -> Iterator[int | None]:
        with ExitStack() as stack:
            anchor = self.workspace
            while create and not anchor.exists():
                anchor = anchor.parent
            info = anchor.stat()
            fd = pin_directory(stack, anchor, (info.st_dev, info.st_ino), self.directory, create=create)
            info = self.directory.stat() if fd is None else os.fstat(fd)
            identity = info.st_dev, info.st_ino
            if self._identity is not None and identity != self._identity:
                raise ValueError("Transaction staging directory changed")
            self._identity = identity
            if create:
                ignore_runtime_files(self.directory, directory_fd=fd)
            yield fd

    def _name(self, path: Path, parent: int | None) -> Path | str:
        if path.parent != self.directory:
            raise ValueError("Invalid transaction storage path")
        return path if parent is None else path.name

    @contextmanager
    def _open(self, path: Path, parent: int | None, mode: StageMode) -> Iterator[IO[bytes]]:
        name = self._name(path, parent)
        flags = {"rb": os.O_RDONLY, "xb": os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                 "ab": os.O_WRONLY | os.O_APPEND, "audit": os.O_CREAT | os.O_WRONLY | os.O_APPEND}[mode]
        fd = os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0), 0o600, dir_fd=parent)
        with os.fdopen(fd, "ab" if mode == "audit" else mode) as stream:
            info = os.fstat(fd)
            entry = os.stat(name, follow_symlinks=False, dir_fd=parent)
            if not stat.S_ISREG(entry.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, entry):
                raise ValueError("Invalid transaction staging file")
            yield stream

    def read(self, path: Path) -> bytes:
        with self._parent() as directory, self._open(path, directory, "rb") as stream:
            return stream.read()

    def write(self, path: Path, data: bytes, mode: Literal["xb", "ab", "audit"]) -> None:
        with self._parent(create=mode in {"xb", "audit"}) as directory, self._open(path, directory, mode) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    def manifest(self, path: Path, data: bytes) -> None:
        temporary = self.directory / f"{uuid.uuid4().hex}.tmp"
        with self._parent() as directory:
            with self._open(temporary, directory, "xb") as stream:
                stream.write(data)
            try:
                os.replace(self._name(temporary, directory), self._name(path, directory),
                           src_dir_fd=directory, dst_dir_fd=directory)
            finally:
                self._unlink(temporary, directory)

    def _unlink(self, path: Path, directory: int | None) -> None:
        try:
            os.unlink(self._name(path, directory), dir_fd=directory)
        except FileNotFoundError:
            pass

    def remove(self, path: Path) -> None:
        with self._parent() as directory:
            self._unlink(path, directory)
