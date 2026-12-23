"""Publish one locally approved batch through verified parent directories."""
from __future__ import annotations

import hashlib
import os
import stat
import sys
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _windows_read_stable(name, info, opened, after) -> bool:
    # On Windows stat() can report creation time for ctime while fstat()
    # reports change time. Check both clocks against their own source.
    current = os.stat(name, follow_symlinks=False)
    return (
        _identity(info) == _identity(opened) == _identity(after) == _identity(current)
        and info.st_ctime_ns == current.st_ctime_ns
        and opened.st_ctime_ns == after.st_ctime_ns
        and info.st_mtime_ns == opened.st_mtime_ns == after.st_mtime_ns == current.st_mtime_ns
        and info.st_size == opened.st_size == after.st_size == current.st_size
        and info.st_mode == current.st_mode
        and opened.st_mode == after.st_mode
    )


@dataclass(frozen=True)
class FileVersion:
    identity: tuple[int, int]
    mode: int
    changed_ns: int
    digest: str


def _read(name: Path | str, parent: int | None = None, *, retain: bool = False) -> tuple[FileVersion | None, bytes | None]:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None, None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular file at {name}")
    fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0), dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(fd)
        if _identity(opened) != _identity(info):
            raise ValueError(f"File changed before reading {name}")
        data = stream.read() if retain else None
        digest = hashlib.sha256(data) if data is not None else hashlib.file_digest(stream, "sha256")
        after = os.fstat(fd)
        if os.name == "nt":
            stable = _windows_read_stable(name, info, opened, after)
        else:
            stable = after.st_ctime_ns == opened.st_ctime_ns == info.st_ctime_ns
        if not stable:
            raise ValueError(f"File changed while reading {name}")
        return FileVersion(_identity(info), stat.S_IMODE(info.st_mode), opened.st_ctime_ns, digest.hexdigest()), data


@dataclass(frozen=True)
class BoundFile:
    requested: str
    path: Path
    anchor: Path
    parent_id: tuple[int, int]
    before: FileVersion | None
    raw_path: Path
    links: tuple

    @staticmethod
    def _links(path: Path) -> tuple:
        links = []
        for name in (*reversed(path.parents), path):
            try:
                info = name.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0):
                links.append((name, _identity(info), info.st_ctime_ns))
        return tuple(links)

    @classmethod
    def capture(cls, requested: str, raw_path: Path, path: Path) -> BoundFile:
        anchor = path.parent
        while not anchor.exists():
            anchor = anchor.parent
        return cls(requested, path, anchor, _identity(anchor.stat()), _read(path)[0], raw_path, cls._links(raw_path))

    def verify(self, resolve: Callable[[str], Path]) -> None:
        if (resolve(self.requested) != self.path or _identity(self.anchor.stat()) != self.parent_id
                or self._links(self.raw_path) != self.links or _read(self.path)[0] != self.before
                or self.anchor != self.path.parent and next(p for p in self.path.parents if p.exists()) != self.anchor):
            raise ValueError(f"Approved file or parent changed: {self.path}")


@dataclass(frozen=True)
class Change:
    target: BoundFile
    operation: str
    content: bytes | None
    mode: int | None
    creation_mode: int = 0o600


@contextmanager
def _windows_directory(path: Path, *, freeze_contents: bool = False) -> Iterator[None]:
    # Holding a directory without FILE_SHARE_DELETE prevents its rename or
    # removal. Hold the entire canonical chain for path-based Win32 operations.
    if sys.platform != "win32":
        raise RuntimeError("Windows directory locking requires Win32")
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x80, 1 if freeze_contents else 3, None, 3, 0x02000000 | 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Directory changed while opening {path}")
        yield
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


def _make_parent(stack: ExitStack, path: Path, fd: int | None, created: dict[Path, tuple[int, int]] | None) -> None:
    name = path if fd is None else path.name
    try:
        os.mkdir(name, dir_fd=fd)
    except FileExistsError:
        if created is not None and created.get(path) != _identity(os.stat(name, dir_fd=fd, follow_symlinks=False)):
            raise ValueError(f"Directory appeared after approval: {path}") from None
        return
    if created is None:
        return
    ident = created[path] = _identity(os.stat(name, dir_fd=fd, follow_symlinks=False))

    def undo_empty_directory(exc_type, exc_value, traceback):
        if exc_type is not None:
            try:
                if _identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) == ident:
                    os.rmdir(name, dir_fd=fd)
            except OSError:
                pass  # A concurrent writer may own a new entry here.
    stack.push(undo_empty_directory)


def pin_directory(stack: ExitStack, anchor: Path, anchor_id: tuple[int, int], parent: Path, *,
                  create: bool = True, created: dict[Path, tuple[int, int]] | None = None) -> int | None:
    """Hold the canonical parent for relative IO, creating only missing descendants."""
    if os.name == "nt":
        for path in (*reversed(parent.parents), parent):
            if create and path.is_relative_to(anchor) and path != anchor:
                _make_parent(stack, path, None, created)
            stack.enter_context(_windows_directory(path))
            if path == anchor and _identity(anchor.stat()) != anchor_id:
                raise ValueError(f"Approved parent changed: {anchor}")
        return None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(anchor, flags)
    stack.callback(os.close, fd)
    if _identity(os.fstat(fd)) != anchor_id:
        raise ValueError(f"Approved parent changed: {anchor}")
    path = anchor
    for component in parent.relative_to(anchor).parts:
        path = path / component
        if create:
            _make_parent(stack, path, fd, created)
        fd = os.open(component, flags, dir_fd=fd)
        stack.callback(os.close, fd)
    return fd


def _publish(name: str | Path, parent: int | None, data: bytes | None, mode: int | None,
             expected: FileVersion | None, verify_parent: Callable[[], None], creation_mode: int = 0o600) -> None:
    def validate() -> None:
        verify_parent()
        if _read(name, parent)[0] != expected:
            raise ValueError(f"File changed before publishing {name}")

    if data is None:
        validate()
        if expected is not None:
            os.unlink(name, dir_fd=parent)
        return
    temp = Path(name).with_name(f".astra-write-{uuid.uuid4().hex}.tmp")
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), creation_mode, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            if mode is not None:
                if os.name == "nt":
                    os.chmod(temp, mode)
                else:
                    os.fchmod(fd, mode)
            os.fsync(fd)
            identity = _identity(os.fstat(fd))
        staged, _ = _read(temp, parent)
        if staged is None or staged.identity != identity or staged.digest != hashlib.sha256(data).hexdigest():
            raise ValueError("Staged file changed before publication")
        validate()
        if expected is None and os.name != "nt":
            # Publish without replacing a file that appeared after validation.
            os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        elif expected is None:
            os.rename(temp, name)  # Win32 rename fails when the destination exists.
        else:
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        try:
            os.unlink(temp, dir_fd=parent)
        except FileNotFoundError:
            pass


def publish(changes: tuple[Change, ...], resolve: Callable[[str], Path]) -> None:
    # Validate the *entire* batch before creating directories or touching any file.
    for change in changes:
        change.target.verify(resolve)
    with ExitStack() as stack:
        ready = []
        created: dict[Path, tuple[int, int]] = {}
        for change in changes:
            target = change.target
            parent = pin_directory(stack, target.anchor, target.parent_id, target.path.parent, created=created)
            name = target.path if parent is None else target.path.name
            before, original = _read(name, parent, retain=True)
            if before != target.before or resolve(target.requested) != target.path:
                raise ValueError(f"Approved target changed: {target.path}")
            ready.append((change, parent, name, original))
        completed = []
        try:
            for change, parent, name, original in ready:
                def verify_parent(target=change.target, directory=parent):
                    if (resolve(target.requested) != target.path or target._links(target.raw_path) != target.links or
                            directory is not None and _identity(target.path.parent.stat()) != _identity(os.fstat(directory))):
                        raise ValueError(f"Approved parent changed: {target.path}")
                _publish(name, parent, change.content, change.mode, change.target.before, verify_parent, change.creation_mode)
                published, _ = _read(name, parent)
                completed.append((change, parent, name, original, published))
        except BaseException:
            for change, parent, name, original, published in reversed(completed):
                if _read(name, parent)[0] == published:
                    before = change.target.before
                    _publish(name, parent, original, before.mode if before else None, published, lambda: None)
            raise


def execution_file_version(bound: BoundFile) -> tuple:
    """Portable comparison material for an immutable host execution input."""
    before = bound.before
    return (
        str(bound.raw_path),
        str(bound.path),
        str(bound.anchor),
        bound.parent_id,
        (before.identity, before.mode, before.changed_ns, before.digest) if before else None,
        tuple((str(path), identity, stamp) for path, identity, stamp in bound.links),
    )


def apply_execution_write(version: tuple, actual, data: bytes | None, append: bool, result):
    """Reopen the reviewed version and publish through the pinned parent at the actual statement."""
    requested = Path(actual).absolute()
    target = requested.resolve()
    bound = BoundFile.capture(str(requested), requested, target)
    if execution_file_version(bound) != version:
        raise ValueError("The reviewed file or its parent changed before this statement")
    before = bound.before
    if append and data is not None and before is not None:
        existing, contents = _read(target, retain=True)
        if existing != before or contents is None:
            raise ValueError("The file changed before append")
        data = contents + data
    publish(
        (Change(bound, "delete" if data is None else "write", data, before.mode if before else None, 0o666),),
        lambda raw: Path(raw).resolve(),
    )
    return result


def apply_execution_transfer(source_version, destination_version, source, destination, action):
    """Copy or rename two regular files after checking both reviewed identities."""
    src = Path(source).absolute()
    dst = Path(destination).absolute()
    src_file = BoundFile.capture(str(src), src, src.resolve())
    dst_file = BoundFile.capture(str(dst), dst, dst.resolve())
    if execution_file_version(src_file) != source_version or execution_file_version(dst_file) != destination_version:
        raise ValueError("The reviewed transfer source or destination changed")
    if src_file.before is None or src_file.path == dst_file.path:
        raise ValueError("Transfer requires distinct regular files")
    resolve = lambda raw: Path(raw).resolve()
    if action in {"copy", "copyfile"}:
        version, data = _read(src_file.path, retain=True)
        if version != src_file.before or data is None:
            raise ValueError("The reviewed copy source changed")
        creation_mode = src_file.before.mode & 0o777 if action == "copy" else 0o666
        publish(
            (Change(dst_file, "copy", data, dst_file.before.mode if dst_file.before else None, creation_mode),), resolve
        )
        return
    if action != "move":
        raise ValueError("Unknown reviewed file transfer")
    with ExitStack() as stack:
        srcdir = pin_directory(stack, src_file.anchor, src_file.parent_id, src_file.path.parent, create=False)
        dstdir = pin_directory(stack, dst_file.anchor, dst_file.parent_id, dst_file.path.parent, create=False)
        src_file.verify(resolve)
        dst_file.verify(resolve)
        a = src_file.path.name if srcdir is not None else src_file.path
        b = dst_file.path.name if dstdir is not None else dst_file.path
        if dst_file.before is not None:
            os.replace(a, b, src_dir_fd=srcdir, dst_dir_fd=dstdir)
        elif os.name == "nt":
            os.rename(a, b)
        else:
            os.link(a, b, src_dir_fd=srcdir, dst_dir_fd=dstdir, follow_symlinks=False)
            try:
                if _identity(os.stat(a, dir_fd=srcdir, follow_symlinks=False)) != src_file.before.identity:
                    raise ValueError("The reviewed source changed during move")
                os.unlink(a, dir_fd=srcdir)
            except BaseException:
                if _identity(os.stat(b, dir_fd=dstdir, follow_symlinks=False)) == src_file.before.identity:
                    os.unlink(b, dir_fd=dstdir)
                raise


def verify_execution_script(raw: str, expected: str, identity: tuple, checksum: str) -> None:
    path = Path(raw)
    if path.resolve() != Path(expected):
        raise ValueError("The named script changed before execution")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(expected, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != identity or not stat.S_ISREG(
            info.st_mode
        ):
            raise ValueError("The named script changed before execution")
        body = stream.read(16385)
    if len(body) > 16384 or hashlib.sha256(body).hexdigest() != checksum:
        raise ValueError("The named script changed before execution")


def run_execution_script(source: str, expected: str, identity: tuple, checksum: str) -> None:
    import types
    from importlib.machinery import SourceFileLoader

    filename = sys.argv.pop(1)
    verify_execution_script(filename, expected, identity, checksum)
    sys.argv[0] = filename
    full = os.path.abspath(filename)
    # The selected system Python may predate safe_path (3.11). -I already
    # excluded the script directory on those versions and must keep doing so.
    if not getattr(sys.flags, "safe_path", sys.flags.isolated):
        sys.path[:1] = [os.path.dirname(os.path.realpath(full))]
    module = types.ModuleType("__main__")
    module.__dict__.update(
        __file__=full, __package__=None, __spec__=None, __cached__=None, __loader__=SourceFileLoader("__main__", full)
    )
    sys.modules["__main__"] = module
    exec(compile(source, full, "exec", dont_inherit=True), module.__dict__)
