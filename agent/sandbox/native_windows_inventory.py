"""Per-sandbox NTFS directory listings, never cached policy decisions.

Only ordinary names in directories covered by a continuous watch can be
replayed. Identity, change time and file link counts are read on every scan.
All other entries use the normal boundary walker.
"""

from __future__ import annotations

import ctypes as ct
import os
import stat
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from weakref import finalize

from .native_git import path_stamp

_MAX_WATCHES = 128
_MIN_DIRECTORIES = 8
_PARALLEL_DIRECTORIES = 512
_FILE_STAT_INFORMATION = 68


# NtQueryInformationByName(FileStatInformation) reads link counts without opening
# a file stream. Windows DirEntry.stat() reports zero for that field.
class _Name(ct.Structure):
    _fields_ = [("length", ct.c_ushort), ("maximum", ct.c_ushort), ("buffer", ct.c_wchar_p)]


class _Attributes(ct.Structure):
    _fields_ = [
        ("size", ct.c_uint32), ("root", ct.c_void_p), ("name", ct.POINTER(_Name)),
        ("flags", ct.c_uint32), ("security", ct.c_void_p), ("quality", ct.c_void_p),
    ]


class _FileStat(ct.Structure):
    _fields_ = [
        ("identity", ct.c_uint64), ("creation", ct.c_int64), ("access", ct.c_int64),
        ("write", ct.c_int64), ("change", ct.c_int64), ("allocation", ct.c_int64),
        ("size", ct.c_int64), ("attributes", ct.c_uint32), ("tag", ct.c_uint32),
        ("links", ct.c_uint32), ("rights", ct.c_uint32),
    ]


@lru_cache(maxsize=1)
def _kernel():
    kernel = getattr(ct, "WinDLL")("kernel32", use_last_error=True)
    kernel.FindFirstChangeNotificationW.argtypes = (ct.c_wchar_p, ct.c_int, ct.c_uint32)
    kernel.FindFirstChangeNotificationW.restype = ct.c_void_p
    kernel.FindCloseChangeNotification.argtypes = (ct.c_void_p,)
    kernel.WaitForSingleObject.argtypes = (ct.c_void_p, ct.c_uint32)
    kernel.WaitForSingleObject.restype = ct.c_uint32
    kernel.GetDriveTypeW.argtypes = (ct.c_wchar_p,)
    kernel.GetVolumeInformationW.argtypes = (
        ct.c_wchar_p, ct.c_wchar_p, ct.c_uint32, ct.c_void_p, ct.c_void_p,
        ct.c_void_p, ct.c_wchar_p, ct.c_uint32,
    )
    return kernel


def _local_ntfs(root: Path) -> bool:
    if not root.drive.endswith(":"):
        return False
    kernel = _kernel()
    filesystem = ct.create_unicode_buffer(32)
    return (
        kernel.GetDriveTypeW(root.anchor) == 3  # DRIVE_FIXED
        and bool(kernel.GetVolumeInformationW(root.anchor, None, 0, None, None, None, filesystem, len(filesystem)))
        and filesystem.value == "NTFS"
    )


class FileMetadata:
    """Scratch buffers for one synchronous scan, never shared between calls."""

    def __init__(self, watched=None):
        self.pending = watched if isinstance(watched, _InspectionStamps) else None
        try:
            query = getattr(ct, "WinDLL")("ntdll").NtQueryInformationByName
        except (AttributeError, OSError):
            self.query = None
            return
        query.argtypes = (ct.POINTER(_Attributes), ct.c_void_p, ct.POINTER(_FileStat), ct.c_uint32, ct.c_uint32)
        query.restype = ct.c_int32
        self.query = query
        self.name = _Name()
        self.attributes = _Attributes(ct.sizeof(_Attributes), None, ct.pointer(self.name), 0, None, None)
        self.status = (ct.c_void_p * 2)()
        self.info = _FileStat()

    def read(self, path: str) -> _FileStat | None:
        if self.query is None or path[1:3] != ":\\":
            return None
        name = "\\??\\" + path
        size = len(name.encode("utf-16-le", "surrogatepass"))
        if size > 65532:
            return None
        self.name.buffer = name
        self.name.length = self.name.maximum = size
        if self.query(self.attributes, self.status, self.info, ct.sizeof(_FileStat), _FILE_STAT_INFORMATION) != 0:
            return None
        if self.info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT or not self.info.identity:
            return None
        return self.info

    def multiple_links(self, path: str) -> bool:
        info = self.read(path)
        if info is not None and info.links and not info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
            return info.links > 1
        current = os.stat(path, follow_symlinks=False)
        return not stat.S_ISREG(current.st_mode) or current.st_nlink != 1

    def single_links(self, paths: list[str]) -> bool:
        for path in paths:
            info = self.read(path)
            if not info or info.links != 1 or info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                return False
        return True

    def same_directory(self, folder: Path, listing: Listing) -> bool:
        info = self.read(str(folder))
        return bool(
            info and info.identity == listing.stamp[1] and info.change == listing.change
            and info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY
        )


@dataclass
class Listing:
    stamp: tuple[int, int, int, int]
    change: int
    children: list[Path] = field(default_factory=list)
    files: list[str] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.children) + len(self.files)


class WindowsStamps(dict):
    """Invocation-local witnesses, independent of subsequent sandbox calls."""

    def __init__(self):
        super().__init__()
        self.leaves: dict[Path, Listing] = {}

    def same_leaf(self, folder: Path, current) -> bool:
        # Tools such as indexers can create and remove transient files while
        # approval is pending. Re-enumerate only strictly ordinary leaf folders.
        if sys.platform != "win32":
            return False
        listing = self.leaves.get(folder)
        if listing is None or current is None or current[:2] != listing.stamp[:2] or current[3] != listing.stamp[3]:
            return False
        try:
            if folder.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return False
            remaining = set(listing.files)
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.path not in remaining:
                        return False
                    info = os.stat(entry.path, follow_symlinks=False)
                    if (
                        not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    ):
                        return False
                    remaining.remove(entry.path)
            return not remaining and path_stamp(folder) == current
        except OSError:
            return False


class _Branch:
    """Watch a top-level subtree before scanning. A signalled handle is never reset."""

    def __init__(self, root: Path, identity: tuple[int, int]):
        kernel = _kernel()
        # File and directory names, attributes and access control.
        handle = kernel.FindFirstChangeNotificationW(str(root), True, 0x01 | 0x02 | 0x04 | 0x100)
        if handle in (None, ct.c_void_p(-1).value):
            raise OSError("Directory change notifications unavailable")
        self.handle = handle
        self.identity = identity
        self.close = finalize(self, kernel.FindCloseChangeNotification, handle)
        self.listings: dict[Path, Listing] = {}
        self.hits = 0

    def quiet(self) -> bool:
        return self.close.alive and _kernel().WaitForSingleObject(self.handle, 0) == 258  # WAIT_TIMEOUT

    def capture(self, folder: Path, stamp, metadata: FileMetadata) -> Listing | None:
        self.listings.pop(folder, None)
        if stamp is None:
            return None
        info = metadata.read(str(folder))
        if not info or info.identity != stamp[1] or not info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
            return None
        return Listing(stamp, info.change)

    def lookup(self, folder: Path, metadata: FileMetadata) -> Listing | None:
        listing = self.listings.get(folder)
        if listing is None:
            return None
        checked = metadata.pending is not None and metadata.pending.directories.get(folder) is listing
        if not checked and not metadata.same_directory(folder, listing):
            return None
        # Another hard link can be created outside the monitored subtree.
        # Never infer link counts, even for an otherwise unchanged directory.
        if metadata.pending is not None:
            metadata.pending.files.extend(listing.files)
            metadata.pending.branches.add(self)
        elif not metadata.single_links(listing.files):
            return None
        self.hits += 1
        return listing


class _InspectionStamps(WindowsStamps):
    """Private to inspect_with_files. No provisional witnesses escape to approval."""

    def __init__(self):
        super().__init__()
        self.files: list[str] = []
        self.branches: set[_Branch] = set()
        self.directories: dict[Path, Listing] = {}


def inspect_with_files(build, inspect, watched):
    """Overlap live link counts with *read-only* WSL inspection, never with launch."""
    from concurrent.futures import ThreadPoolExecutor

    pending = _InspectionStamps()
    candidate = build(pending)
    if pending.files:
        # Keep the WSL verifier on its owning thread. Only the immutable path
        # strings cross threads, with independent scratch buffers on the worker.
        with ThreadPoolExecutor(max_workers=1) as pool:
            links = pool.submit(FileMetadata().single_links, pending.files)
            evidence = inspect(candidate)
        valid = links.result()
    else:
        evidence = inspect(candidate)
        valid = True
    if not valid or not all(branch.quiet() for branch in pending.branches):
        # A hard link, missing metadata, or a lost watch invalidates BOTH
        # results. The normal synchronous walk identifies private aliases.
        policy = build(watched)
        return policy, inspect(policy)
    if watched is not None:
        watched.update(pending)
        if isinstance(watched, WindowsStamps):
            watched.leaves.update(pending.leaves)
    return candidate, evidence


class WindowsInventory:
    """Retain a bounded number of watches, owned by one NativeSandbox under its probe lock."""

    stamps = WindowsStamps

    def __init__(self):
        self.branches: dict[Path, _Branch] = {}
        self.key = None

    def clear(self) -> None:
        for branch in self.branches.values():
            branch.close()
        self.branches.clear()

    def _check_directories(self):
        metadata = FileMetadata()
        checked = {}
        for branch in self.branches.values():
            if not branch.quiet():
                continue
            for folder, listing in branch.listings.items():
                if metadata.same_directory(folder, listing):
                    checked[folder] = listing
        return checked

    def during_git(self, workspace, roots, scope, watched, query):
        """Overlap live NTFS directory reads with this build's independent WSL Git query."""
        if (
            not isinstance(watched, _InspectionStamps) or self.key is None or roots != {workspace}
            or self.key[0] != str(workspace) or self.key[2] != scope
            or sum(len(b.listings) for b in self.branches.values()) < _PARALLEL_DIRECTORIES
        ):
            return query()
        from concurrent.futures import ThreadPoolExecutor

        # Join before begin() can change the inventory. A new omission set,
        # replaced root or signalled watch drops the original Listing objects,
        # so lookup() cannot use their results. File links are checked later.
        with ThreadPoolExecutor(max_workers=1) as pool:
            directories = pool.submit(self._check_directories)
            result = query()
            watched.directories = directories.result()
        return result

    def begin(self, workspace, roots, omitted, scope) -> bool:
        key = (str(workspace), frozenset(map(str, omitted)), scope)
        if key != self.key:
            self.clear()
        self.key = key
        if roots != {workspace} or not _local_ntfs(workspace):
            self.clear()
            return False
        for branch in self.branches.values():
            branch.hits = 0
        return True

    def branch(self, group: Path) -> _Branch | None:
        if sys.platform != "win32":
            return None
        try:
            info = group.lstat()
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return None
            identity = info.st_dev, info.st_ino
            prior = self.branches.get(group)
            if prior is not None:
                if prior.identity == identity and prior.quiet():
                    return prior
                prior.close()
                del self.branches[group]
            if len(self.branches) >= _MAX_WATCHES:
                return None
            branch = _Branch(group, identity)
        except OSError:
            return None
        self.branches[group] = branch
        return branch

    def finish(self, visited) -> bool:
        # Changes during replay invalidate the result, including on watcher failure.
        valid = True
        for group, branch in list(self.branches.items()):
            quiet = branch.quiet()
            if not quiet and branch.hits:
                valid = False
            if not quiet or group not in visited or len(branch.listings) < _MIN_DIRECTORIES:
                branch.close()
                del self.branches[group]
        return valid
