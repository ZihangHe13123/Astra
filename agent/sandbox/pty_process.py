"""Kernel-reported executable, working directory and start identity of a persistent POSIX shell."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import sys


@dataclass(frozen=True)
class ShellProcessIdentity:
    executable: str
    cwd: str
    start_token: str


# Darwin sys/proc_info.h. PROC_PIDVNODEPATHINFO returns both the cwd and root.
class _DarwinVinfoStat(ctypes.Structure):
    _fields_ = [
        ("vst_dev", ctypes.c_uint32),
        ("vst_mode", ctypes.c_uint16),
        ("vst_nlink", ctypes.c_uint16),
        ("vst_ino", ctypes.c_uint64),
        ("vst_uid", ctypes.c_uint32),
        ("vst_gid", ctypes.c_uint32),
        ("vst_atime", ctypes.c_int64),
        ("vst_atimensec", ctypes.c_int64),
        ("vst_mtime", ctypes.c_int64),
        ("vst_mtimensec", ctypes.c_int64),
        ("vst_ctime", ctypes.c_int64),
        ("vst_ctimensec", ctypes.c_int64),
        ("vst_birthtime", ctypes.c_int64),
        ("vst_birthtimensec", ctypes.c_int64),
        ("vst_size", ctypes.c_int64),
        ("vst_blocks", ctypes.c_int64),
        ("vst_blksize", ctypes.c_int32),
        ("vst_flags", ctypes.c_uint32),
        ("vst_gen", ctypes.c_uint32),
        ("vst_rdev", ctypes.c_uint32),
        ("vst_qspare", ctypes.c_int64 * 2),
    ]


class _DarwinFsid(ctypes.Structure):
    _fields_ = [("val", ctypes.c_int32 * 2)]


class _DarwinVnodeInfo(ctypes.Structure):
    _fields_ = [
        ("vi_stat", _DarwinVinfoStat),
        ("vi_type", ctypes.c_int),
        ("vi_pad", ctypes.c_int),
        ("vi_fsid", _DarwinFsid),
    ]


class _DarwinVnodeInfoPath(ctypes.Structure):
    _fields_ = [("vip_vi", _DarwinVnodeInfo), ("vip_path", ctypes.c_char * 1024)]


class _DarwinProcVnodePathInfo(ctypes.Structure):
    _fields_ = [("pvi_cdir", _DarwinVnodeInfoPath), ("pvi_rdir", _DarwinVnodeInfoPath)]


@lru_cache(maxsize=1)
def _libproc():
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    library.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    library.proc_pidpath.restype = ctypes.c_int
    library.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    library.proc_pidinfo.restype = ctypes.c_int
    return library


def _darwin_shell(pid: int) -> ShellProcessIdentity | None:
    from agent.runtime.appshot_process import read_process_identity

    before = read_process_identity(pid)
    library = _libproc()
    executable = ctypes.create_string_buffer(4096)
    directories = _DarwinProcVnodePathInfo()
    size = ctypes.sizeof(directories)
    if library.proc_pidpath(pid, executable, len(executable)) <= 0:
        return None
    if library.proc_pidinfo(pid, 9, 0, ctypes.byref(directories), size) != size:
        return None
    cwd = os.fsdecode(directories.pvi_cdir.vip_path)
    if not cwd or not executable.value or read_process_identity(pid) != before:
        return None
    return ShellProcessIdentity(os.fsdecode(executable.value), cwd, before.process_start)


def _linux_start(proc: Path) -> str:
    # The command name in parentheses may contain spaces and closing parentheses.
    fields = (proc / "stat").read_bytes().rsplit(b") ", 1)[1].split()
    return str(int(fields[19]))  # field 22, clock ticks since boot


def read_shell_process(pid: int) -> ShellProcessIdentity | None:
    """Reject a process that exits or changes identity while its paths are being observed."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        if sys.platform == "darwin":
            return _darwin_shell(pid)
        if sys.platform.startswith("linux"):
            proc = Path("/proc") / str(pid)
            boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
            start = _linux_start(proc)
            executable, cwd = os.readlink(proc / "exe"), os.readlink(proc / "cwd")
            if boot and os.path.isabs(executable) and os.path.isabs(cwd) and start == _linux_start(proc):
                return ShellProcessIdentity(executable, cwd, f"{boot}:{start}")
    except (OSError, ValueError, IndexError, AttributeError, ctypes.ArgumentError):
        return None
    return None
