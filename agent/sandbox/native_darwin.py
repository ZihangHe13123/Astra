"""Read directory entry types and live hard-link counts together on macOS."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
import os
import struct
import sys

from .native_git import path_stamp

# Darwin sys/attr.h. getattrlistbulk returns the length, five attribute
# bitmaps, an attrreference for the name, vnode type, then (files only) nlink.
_COMMON = 0x80000000 | 1 | 8  # ATTR_CMN_RETURNED_ATTRS | NAME | OBJTYPE
_LINKS = 1  # ATTR_FILE_LINKCOUNT
_REQUEST = struct.pack("=HH5I", 5, 0, _COMMON, 0, 0, _LINKS, 0)
_HEADER = struct.Struct("=II8xI4xiII")
_NLINK = struct.Struct("=I")
_FILE = 1  # VREG
_NAME_REF = 24
_WORKERS = 4
_CHUNK_LIMIT = 16_384


class BulkReader:
    """Per-inventory storage. On unsupported volumes retry the entire directory with scandir."""

    def __init__(self):
        self._read = getattr(ctypes.CDLL(None, use_errno=True), "getattrlistbulk", None)
        if self._read:
            self._read.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint64)
            self._read.restype = ctypes.c_int
        self._buffer = bytearray(64 * 1024)
        self._ptr = ctypes.c_char.from_buffer(self._buffer)

    def entries(self, folder, remaining: int) -> list[tuple[str, int]] | None:
        if sys.platform != "darwin" or self._read is None:
            return None
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            result = []
            data = self._buffer
            while True:
                count = self._read(fd, _REQUEST, ctypes.byref(self._ptr), len(data), 0)
                if not count:
                    return result
                if count < 0 or len(result) + count > remaining:
                    return None
                offset = 0
                for _ in range(count):
                    if offset + _HEADER.size > len(data):
                        return None
                    size, common, files, delta, length, kind = _HEADER.unpack_from(data, offset)
                    start = offset + _NAME_REF + delta
                    end = start + length
                    if (
                        common != _COMMON
                        or size > len(data) - offset
                        or length < 2
                        or start < offset + _HEADER.size
                        or end > offset + size
                        or data[end - 1]
                    ):
                        return None
                    if kind == _FILE:
                        if files != _LINKS or start < offset + _HEADER.size + _NLINK.size:
                            return None
                        if _NLINK.unpack_from(data, offset + _HEADER.size)[0] != 1:
                            kind = 0
                    result.append((data[start : end - 1].decode("utf-8", "surrogateescape"), kind))
                    offset += size
        finally:
            os.close(fd)


def directory_batches(pending, omitted, visited, watched, limit):
    """Read only already-discovered directories. No metadata survives this scan."""

    def read(items, cap):
        reader = BulkReader()
        rows = []
        for item in items:
            entries = reader.entries(item[0], cap)
            if entries is not None:
                cap -= len(entries)
            rows.append((item, entries))
        return rows

    # Partition only large batches. Each chunk gets a private buffer and
    # a share of the directory budget. Larger folders fall back to scandir.
    with ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="native-inventory") as pool:
        while pending:
            paths = []
            while pending and len(paths) < 1024:
                item = pending.pop()
                if item[0] not in visited and item[0] not in omitted:
                    visited.add(item[0])
                    paths.append(item)
            stamps = {item[0]: path_stamp(item[0]) for item in paths} if watched is not None else {}
            if len(paths) < 32:
                groups = (read(paths, min(_CHUNK_LIMIT, limit)),)
            else:
                cap = min(_CHUNK_LIMIT, limit // _WORKERS)
                jobs = [pool.submit(read, paths[i::_WORKERS], cap) for i in range(_WORKERS)]
                groups = (job.result() for job in jobs)
            for group in groups:
                for item, entries in group:
                    if entries is not None:
                        limit -= len(entries)
                    yield item, stamps.get(item[0]), entries
