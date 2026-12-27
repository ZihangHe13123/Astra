"""Kernel process identity used by persistent Bash and managed native integrations."""

from __future__ import annotations

import ctypes
import os
import sys
from dataclasses import dataclass
from pathlib import Path


def posix_getpgid(pid: int) -> int:
    getpgid = getattr(os, "getpgid", None)
    if getpgid is None:
        raise OSError("Native process groups are unavailable on this platform")
    return int(getpgid(pid))


@dataclass(frozen=True)
class NativeProcessIdentity:
    pid: int
    executable: str
    argv: tuple[str, ...]
    cwd: str
    start_token: str
    pgid: int


def linux_process_start_token(pid: int, *, proc_root: Path = Path("/proc"), require_live: bool = False) -> str:
    try:
        boot_id = (proc_root / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        process_stat = (proc_root / str(pid) / "stat").read_text(
            encoding="utf-8", errors="replace",
        )
    except OSError:
        return ""
    fields = process_stat[process_stat.rfind(")") + 2:].split()
    if not boot_id or len(fields) <= 19:
        return ""
    if require_live and fields[0] in {"Z", "X"}:
        raise ProcessLookupError(pid)
    return f"linux:{boot_id}:{fields[19]}"


def _linux_process_identity(pid: int) -> NativeProcessIdentity | None:
    process_dir = Path("/proc") / str(pid)
    try:
        executable = os.path.realpath(os.readlink(process_dir / "exe"))
        cwd = os.path.realpath(os.readlink(process_dir / "cwd"))
        raw = (process_dir / "cmdline").read_bytes()
        argv = tuple(os.fsdecode(part) for part in raw.split(b"\0") if part)
        start_token = linux_process_start_token(pid)
        pgid = posix_getpgid(pid)
    except OSError:
        return None
    if not executable or not argv or not cwd or not start_token:
        return None
    return NativeProcessIdentity(pid, executable, argv, cwd, start_token, pgid)


class DarwinProcBsdInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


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


def darwin_libproc():
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    proc_pidinfo = libproc.proc_pidinfo
    proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    proc_pidinfo.restype = ctypes.c_int
    proc_pidpath = libproc.proc_pidpath
    proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    proc_pidpath.restype = ctypes.c_int
    return proc_pidinfo, proc_pidpath


def darwin_process_start_token(pid: int, *, require_live: bool = False) -> str:
    try:
        proc_pidinfo, _ = darwin_libproc()
        info = DarwinProcBsdInfo()
        size = ctypes.sizeof(info)
        result = proc_pidinfo(pid, 3, 0, ctypes.byref(info), size)
    except (AttributeError, OSError):
        return ""
    if result != size or info.pbi_pid != pid:
        return ""
    if require_live and info.pbi_status == 5:  # SZOMB
        raise ProcessLookupError(pid)
    return f"darwin:{info.pbi_start_tvsec}:{info.pbi_start_tvusec}"


def _live_start_token(pid: int) -> str:
    if sys.platform == "darwin":
        return darwin_process_start_token(pid, require_live=True)
    if sys.platform.startswith("linux"):
        return linux_process_start_token(pid, require_live=True)
    if sys.platform == "win32":
        from .appshot_process import AppshotProcessIdentityError
        from .appshot_windows_process import read_windows_process_identity

        try:
            return "windows:" + read_windows_process_identity(pid).process_start
        except (AppshotProcessIdentityError, OSError):
            return ""
    return ""


def journal_owner() -> str:
    """The backend, distinct from the worker handle used in a tool call."""
    pid = os.getpid()
    return f"{pid} {_live_start_token(pid)}"


def journal_owner_exited(owner: str) -> bool:
    """Only recover on definite process loss, including PID reuse and unreaped children."""
    from .process_env import pid_alive

    if not isinstance(owner, str):
        return False
    number, _, start = owner.partition(" ")
    if not (0 < len(number) <= 10 and number.isascii() and number.isdecimal() and 0 < int(number) < 2**31):
        return False
    pid = int(number)
    try:
        current = _live_start_token(pid)
    except ProcessLookupError:
        return True
    if not current:
        return not pid_alive(pid)
    return bool(start and current != start)


def _darwin_process_argv(pid: int) -> tuple[str, ...]:
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        sysctl = libc.sysctl
        sysctl.argtypes = [
            ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t,
        ]
        sysctl.restype = ctypes.c_int
        mib = (ctypes.c_int * 3)(1, 49, pid)
        size = ctypes.c_size_t()
        if sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value <= 4:
            return ()
        buffer = ctypes.create_string_buffer(size.value)
        if sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) != 0:
            return ()
    except (AttributeError, OSError, ValueError):
        return ()

    raw = buffer.raw[:size.value]
    argc = int.from_bytes(raw[:4], byteorder=sys.byteorder, signed=True)
    if argc <= 0:
        return ()
    offset = raw.find(b"\0", 4)
    if offset < 0:
        return ()
    offset += 1
    while offset < len(raw) and raw[offset] == 0:
        offset += 1
    argv: list[str] = []
    while offset < len(raw) and len(argv) < argc:
        end = raw.find(b"\0", offset)
        if end < 0:
            return ()
        argv.append(os.fsdecode(raw[offset:end]))
        offset = end + 1
    return tuple(argv) if len(argv) == argc else ()


def _darwin_process_identity(pid: int) -> NativeProcessIdentity | None:
    try:
        proc_pidinfo, proc_pidpath = darwin_libproc()
        executable_buffer = ctypes.create_string_buffer(4096)
        executable_size = proc_pidpath(pid, executable_buffer, len(executable_buffer))
        cwd_info = _DarwinProcVnodePathInfo()
        cwd_size = ctypes.sizeof(cwd_info)
        cwd_result = proc_pidinfo(pid, 9, 0, ctypes.byref(cwd_info), cwd_size)
        pgid = posix_getpgid(pid)
    except (AttributeError, OSError, ValueError):
        return None
    argv = _darwin_process_argv(pid)
    start_token = darwin_process_start_token(pid)
    if executable_size <= 0 or cwd_result != cwd_size or not argv or not start_token:
        return None
    executable = os.fsdecode(executable_buffer.value)
    cwd = os.fsdecode(cwd_info.pvi_cdir.vip_path)
    if not executable or not cwd:
        return None
    return NativeProcessIdentity(pid, executable, argv, cwd, start_token, pgid)


def native_process_identity(pid: int) -> NativeProcessIdentity | None:
    if sys.platform == "darwin":
        return _darwin_process_identity(pid)
    if sys.platform.startswith("linux"):
        return _linux_process_identity(pid)
    return None
