"""Host-only filesystem primitives for publishing an approved regular-file candidate."""

from __future__ import annotations

import base64
import contextlib
import ctypes
import errno
import hashlib
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .strict_files import MAX_FILE, File, _read_at, digest, relative_name
from .transaction import check_trusted_directory


class Conflict(ValueError):
    """The observed workspace no longer meets an approved precondition."""


def identity(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino]


def named(directory: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None


def mount_identity(fd: int) -> tuple[int, ...]:
    device = os.fstat(fd).st_dev
    if sys.platform == "linux":
        # Separate bind mounts can report the same device but reject a rename between them.
        for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
            if line.startswith("mnt_id:"):
                return device, int(line.partition(":")[2])
        raise Conflict("cannot verify the Linux mount of a writeback file or directory")
    return (device,)


def _linux_file_flags(fd: int, *, directory: bool = False):
    if sys.platform == "win32":
        raise ValueError("exclusive writeback is unsupported on this platform")
    import fcntl

    # FS_IOC_GETFLAGS is _IOR('f', 1, long). These Linux architectures use the other
    # read-direction bit. The kernel returns the inode flags as a native unsigned int.
    arch = os.uname().machine.lower()
    alternate = arch.startswith(("alpha", "mips", "ppc", "powerpc", "sparc", "parisc", "hppa"))
    size = ctypes.sizeof(ctypes.c_long)
    request = (0x40000000 if alternate else 0x80000000) | (size << 16) | 0x6601
    try:
        result = fcntl.ioctl(fd, request, bytes(size))
    except OSError as exc:
        if exc.errno not in (errno.ENOTTY, errno.EOPNOTSUPP):
            raise
        return
    flags = struct.unpack_from("=I", result)[0]
    # Extent, inline-data and huge-file bits describe storage layout. Directory indexing,
    # dirsync, topdir and casefold describe the directory itself.
    ordinary = 0x00080000 | 0x10000000 | 0x00040000
    if directory:
        ordinary |= 0x00001000 | 0x00010000 | 0x00020000 | 0x40000000
    if flags & ~ordinary:
        raise ValueError("files with special Linux inode flags require manual application")


def _linux_birth_time(fd: int) -> tuple[int, int]:
    query = getattr(ctypes.CDLL(None, use_errno=True), "statx", None)
    if query is None:
        raise ValueError("writeback requires Linux statx to verify inode creation time")
    data = ctypes.create_string_buffer(256)  # Linux UAPI struct statx
    query.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p]
    query.restype = ctypes.c_int
    if query(fd, b"", 0x1000, 0x0800, data):  # AT_EMPTY_PATH, STATX_BTIME
        raise OSError(ctypes.get_errno(), "cannot verify Linux inode creation time")
    if not struct.unpack_from("=I", data)[0] & 0x0800:
        raise ValueError("this filesystem does not expose inode creation time for writeback recovery")
    # In the fixed ABI stx_btime starts at 0x50, with seconds then nanoseconds.
    return struct.unpack_from("=qI", data, 0x50)


@dataclass
class Destination:
    fd: int
    name: str
    verify: Callable[[], None]


@contextlib.contextmanager
def destination(source: Path, path: str, parents: dict, *, learn: bool = False) -> Iterator[Destination]:
    if sys.platform == "win32":
        raise ValueError("exclusive writeback is unsupported on this platform")
    parts = relative_name(path, source=True).split("/")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as handles:
        try:
            root = os.open(source, flags)
            handles.callback(os.close, root)
            chain = []
            current = root
            for index, part in enumerate(parts[:-1], 1):
                child = os.open(part, flags, dir_fd=current)
                handles.callback(os.close, child)
                chain.append((current, part, child, "/".join(parts[:index])))
                current = child
                if named(current, ".git") is not None:
                    raise Conflict("nested Git workspace is outside the approved source")
        except OSError as exc:
            raise Conflict(f"source root or parent is unavailable for {path}") from exc

        def verify():
            try:
                for ancestor in reversed(source.parents):
                    check_trusted_directory(ancestor, ancestor.lstat())
                root_info = os.fstat(root)
                root_id = identity(root_info)
                if learn:
                    parents.setdefault("", root_id)
                if root_id != parents.get("") or identity(source.lstat()) != root_id:
                    raise Conflict("source root identity changed")
                check_trusted_directory(source, root_info)
                for parent, part, child, key in chain:
                    child_info = os.fstat(child)
                    child_id = identity(child_info)
                    if learn:
                        parents.setdefault(key, child_id)
                    entry = named(parent, part)
                    if entry is None or identity(entry) != child_id or child_id != parents.get(key):
                        raise Conflict(f"source parent identity changed for {path}")
                    check_trusted_directory(source / key, child_info)
                    if named(child, ".git") is not None:
                        raise Conflict("nested Git workspace is outside the approved source")
            except PermissionError as exc:
                raise Conflict(f"untrusted source parent for {path}: {exc}") from exc
            except OSError as exc:
                raise Conflict(f"source path changed for {path}") from exc

        verify()
        yield Destination(current, parts[-1], verify)


def file_metadata(directory: int, name: str, file_id: list[int], private: Path, *, check_ctime: bool = False) -> str:
    if sys.platform == "win32":
        raise ValueError("exclusive writeback is unsupported on this platform")
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb") as stream:
        fd = stream.fileno()
        info = os.fstat(fd)
        if (
            identity(info) != file_id[:2]
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (check_ctime and info.st_ctime_ns != file_id[2])
        ):
            raise Conflict("file identity changed while checking ownership and access metadata")
        if sys.platform == "darwin":
            birth = info.st_birthtime
            # Apple's AppleDouble encoder includes the ACL, xattrs, Finder info and resource fork.
            # Stream the encoded metadata so a large resource fork does not become a Python buffer.
            with tempfile.TemporaryFile(dir=private) as packed:
                _darwin_copy(fd, packed.fileno(), 1 | 4 | (1 << 22))  # ACL | XATTR | PACK
                packed.seek(0)
                attributes = hashlib.file_digest(packed, "sha256").hexdigest()
        else:
            _linux_file_flags(fd)
            birth = _linux_birth_time(fd)
            keys = sorted(os.listxattr(fd))
            if "security.capability" in keys:
                raise ValueError("capability-bearing files require manual application")
            attributes = digest([[key, hashlib.sha256(os.getxattr(fd, key)).hexdigest()] for key in keys])
        if info.st_ctime_ns != os.fstat(fd).st_ctime_ns:
            raise Conflict("file metadata changed while it was being checked")
        # Creation time distinguishes a newly allocated file if the filesystem recycles the inode.
        return digest([birth, info.st_uid, info.st_gid, getattr(info, "st_flags", 0), attributes])


def matches(
    directory: int, name: str, expected: dict, file_id: list[int], *, check_ctime: bool = False,
    metadata: str | None = None, private: Path | None = None,
) -> bool:
    info = named(directory, name)
    if (
        info is None
        or identity(info) != file_id[:2]
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or (check_ctime and info.st_ctime_ns != file_id[2])
    ):
        return False
    data = _read_at(directory, name, MAX_FILE)
    if metadata is not None and (private is None or file_metadata(directory, name, file_id, private) != metadata):
        return False
    after = named(directory, name)
    return (
        after is not None
        and identity(after) == file_id[:2]
        and after.st_ctime_ns == info.st_ctime_ns
        and data["mode"] == expected["mode"]
        and hashlib.sha256(base64.b64decode(data["data"])).hexdigest() == expected["sha256"]
    )


def move_exclusive(src_fd: int, src: str, dst_fd: int, dst: str) -> None:
    # Each basename is interpreted relative to a held directory; never use replacing rename as a fallback.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        move, flag = getattr(libc, "renameatx_np", None), 4  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        move, flag = getattr(libc, "renameat2", None), 1  # RENAME_NOREPLACE
    else:
        raise ValueError("exclusive writeback is unsupported on this platform")
    if move is None:
        raise ValueError("exclusive rename is unavailable")
    move.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    move.restype = ctypes.c_int
    if move(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), flag) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), dst)


def sync_move(src_fd: int, src: str, dst_fd: int, dst: str):
    move_exclusive(src_fd, src, dst_fd, dst)
    os.fsync(dst_fd)
    os.fsync(src_fd)


def probe_exclusive(directory: int) -> None:
    for name in ("probe-a", "probe-b"):
        os.close(os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory))
    try:
        try:
            move_exclusive(directory, "probe-a", directory, "probe-b")
        except FileExistsError:
            pass
        else:
            raise ValueError("filesystem did not enforce exclusive rename")
        move_exclusive(directory, "probe-a", directory, "probe-c")
    finally:
        for name in ("probe-a", "probe-b", "probe-c"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=directory)


def check_ignores(source: Path, paths: list[str], private: Path) -> None:
    repo = any(os.path.lexists(p / ".git") for p in (source, *source.parents))
    has_local_rules = any(
        os.path.lexists(parent / ".gitignore")
        for path in paths
        for parent in (source / path).parents
        if parent == source or parent.is_relative_to(source)
    )
    if not repo and not has_local_rules:
        return
    bins = [p for p in os.get_exec_path() if os.path.isabs(p) and not Path(p).resolve().is_relative_to(source)]
    executable = shutil.which("git", path=os.pathsep.join(bins))
    if not executable or Path(executable).resolve().is_relative_to(source):
        raise ValueError("trusted Git is required to verify source ignore rules")
    env = {k: os.environ[k] for k in ("HOME", "XDG_CONFIG_HOME", "LANG", "SYSTEMROOT") if k in os.environ}
    env.update(PATH=os.pathsep.join(bins), GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    git = [executable, "--no-pager", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
    try:
        with contextlib.ExitStack() as stack:
            if not repo:
                temp = stack.enter_context(tempfile.TemporaryDirectory(dir=private, prefix="ignore-"))
                subprocess.run(
                    [*git, "init", "--bare", "--template=", "-q", temp],
                    env=env,
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
                git.extend(["--git-dir=" + temp, "--work-tree=" + str(source)])
            result = subprocess.run(
                [*git, "check-ignore", "--no-index", "--stdin", "-z"],
                cwd=source,
                env=env,
                input=b"\0".join(os.fsencode(p) for p in paths) + b"\0",
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
    except subprocess.SubprocessError as exc:
        raise Conflict("could not verify source ignore rules") from exc
    if result.returncode == 0:
        ignored = os.fsdecode(result.stdout.split(b"\0")[0])
        raise Conflict(f"ignored destination cannot be published: {ignored}")
    if result.returncode != 1:
        raise Conflict("could not verify source ignore rules")


def _check_new_parent(fd: int):
    if sys.platform == "win32":
        raise ValueError("exclusive writeback is unsupported on this platform")
    # A file prepared in private storage would not inherit this directory's default ACL.
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        libc.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
        libc.acl_get_fd_np.restype = ctypes.c_void_p
        acl = libc.acl_get_fd_np(fd, 0x100)  # ACL_TYPE_EXTENDED
        if acl:
            libc.acl_free.argtypes = [ctypes.c_void_p]
            libc.acl_get_entry.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
            libc.acl_get_flagset_np.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            libc.acl_get_flag_np.argtypes = [ctypes.c_void_p, ctypes.c_int]
            try:
                entry, flags = ctypes.c_void_p(), ctypes.c_void_p()
                which = 0  # ACL_FIRST_ENTRY
                while libc.acl_get_entry(acl, which, ctypes.byref(entry)) == 0:
                    if libc.acl_get_flagset_np(entry, ctypes.byref(flags)) != 0:
                        raise ValueError("cannot verify destination directory ACL flags")
                    if libc.acl_get_flag_np(flags, 1 << 5) != 0:  # ACL_ENTRY_FILE_INHERIT
                        raise ValueError("new files with inherited access rules require manual application")
                    which = -1  # ACL_NEXT_ENTRY
                if ctypes.get_errno() != errno.EINVAL:
                    raise ValueError("cannot enumerate destination directory ACL")
            finally:
                libc.acl_free(acl)
        elif ctypes.get_errno() != errno.ENOENT:
            raise ValueError("cannot verify destination directory ACL")
    else:
        _linux_file_flags(fd, directory=True)
        if "system.posix_acl_default" in os.listxattr(fd):
            raise ValueError("new files in a directory with a default ACL require manual application")


def _darwin_copy(src: int, dst: int, flags: int):
    copy = ctypes.CDLL(None, use_errno=True).fcopyfile
    copy.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    copy.restype = ctypes.c_int
    if copy(src, dst, None, flags):
        raise OSError(ctypes.get_errno(), "cannot read or preserve file ACL and extended attributes")


def _copy_metadata(src: int, dst: int):
    if sys.platform == "win32":
        raise ValueError("exclusive writeback is unsupported on this platform")
    if sys.platform == "darwin":
        _darwin_copy(src, dst, 1 | 4)  # COPYFILE_ACL | COPYFILE_XATTR
    else:
        source_attrs = set(os.listxattr(src))
        if "security.capability" in source_attrs:
            raise ValueError("capability-bearing files require manual application")
        for key in set(os.listxattr(dst)) - source_attrs:
            os.removexattr(dst, key)
        for key in source_attrs:
            value = os.getxattr(src, key)
            if key not in os.listxattr(dst) or os.getxattr(dst, key) != value:
                os.setxattr(dst, key, value)


def new_file_gid(parent_fd: int) -> int:
    if sys.platform == "win32":
        raise ValueError("exclusive writeback is unsupported on this platform")
    _check_new_parent(parent_fd)
    if sys.platform == "linux" and any(k.startswith("security.") for k in os.listxattr(parent_fd)):
        raise ValueError("new files in a mandatory-access-labelled directory require manual application")
    parent = os.fstat(parent_fd)
    return parent.st_gid if sys.platform == "darwin" or parent.st_mode & stat.S_ISGID else os.getegid()


def prepare_file(
    directory: int, slot: str, candidate: File, target: Destination, original: list[int] | None
) -> list[int]:
    if sys.platform == "win32":
        raise ValueError("exclusive writeback is unsupported on this platform")
    _check_new_parent(directory)
    with contextlib.ExitStack() as stack:
        fd = os.open(slot, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        stream = stack.enter_context(os.fdopen(fd, "wb"))
        stream.write(base64.b64decode(candidate["data"], validate=True))
        stream.flush()
        src = None
        if original is not None:
            src = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=target.fd)
            stack.callback(os.close, src)
            info = os.fstat(src)
            if identity(info) + [info.st_ctime_ns] != original or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise Conflict("source file identity changed while preparing replacement")
            if info.st_uid != os.geteuid() or getattr(info, "st_flags", 0):
                raise ValueError("files with another owner or special file flags require manual application")
            gid = info.st_gid
        else:
            gid = new_file_gid(target.fd)
        if os.fstat(fd).st_gid != gid:
            os.fchown(fd, -1, gid)
        if src is not None:
            _copy_metadata(src, fd)
        os.fchmod(fd, candidate["mode"])
        os.fsync(fd)
        return identity(os.fstat(fd))
