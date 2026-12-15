"""Start the trusted Native controller in its selected WSL2 distribution."""

# Windows reads this source as text. The controller runs it only on Linux.
# pyright: reportAttributeAccessIssue=false

import configparser
import ctypes
import json
import os
from pathlib import Path
import stat
import sys


_REGISTRY = Path("/proc/sys/fs/binfmt_misc")
_USER_NS = Path("/proc/self/ns/user")
_BWRAP = "/usr/bin/bwrap"
_UNSHARE = "/usr/bin/unshare"
_SETPRIV = "/usr/bin/setpriv"


def _shared_interop_is_active():
    # This selects a startup path. The controller verifies the resulting
    # kernel state itself, including when taking the original direct path.
    try:
        if (_REGISTRY / "status").read_text().strip() == "disabled":
            return False
        for entry in _REGISTRY.iterdir():
            if entry.name in {"register", "status"}:
                continue
            rule = entry.read_text()
            if rule.startswith("enabled") and (
                "interop" in entry.name.lower() or "/init" in rule or "4d5a" in rule.lower()
            ):
                return True
    except OSError:
        return False
    return False


def _controller(loader, verified_bwrap=None):
    exec(compile(loader, "<astra-native-controller>", "exec"), {
        "__name__": "__main__",
        "_wsl_bootstrap_bwrap": verified_bwrap,
    })


def _stage(name, loader, *state):
    # The Windows transport supplies this fixed source with -c. Re-exec it
    # without consuming the controller's private stdin frames.
    source = sys.orig_argv[sys.orig_argv.index("-c") + 1]
    return [sys.executable, "-I", "-S", "-c", source, name, loader, *state]


def _system_executable(path):
    info = os.stat(path)
    if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
        raise ValueError(f"Native requires a system-owned executable at {path}")
    return info


def _start(loader):
    if not _shared_interop_is_active():
        _controller(loader)
        return

    settings = configparser.ConfigParser(interpolation=None)
    with open("/etc/wsl.conf", encoding="utf-8") as stream:
        settings.read_file(stream)
    if settings.getboolean("interop", "enabled", fallback=True):
        raise ValueError("Native needs Windows interop disabled in this distro's /etc/wsl.conf and WSL restarted")
    if os.geteuid() == 0:
        raise ValueError("Native requires an unprivileged Linux account")
    for executable in (_UNSHARE, _SETPRIV, sys.executable):
        _system_executable(executable)
    # The distro's system UID will no longer be mapped after unshare.
    info = _system_executable(_BWRAP)
    verified = json.dumps([info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns])
    os.execv(_UNSHARE, [
        _UNSHARE, "--map-current-user", "--mount", "--propagation", "private", "--keep-caps", "--",
        *_stage("mount", loader, str(_USER_NS.stat().st_ino), verified),
    ])


def _mount_registry(loader, parent_namespace, verified):
    if _USER_NS.stat().st_ino == int(parent_namespace) or os.geteuid() == 0:
        raise ValueError("Cannot verify the separate Native user namespace")
    previous = _REGISTRY.stat().st_dev
    mount = ctypes.CDLL(None, use_errno=True).mount
    mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_void_p]
    mount.restype = ctypes.c_int
    flags = os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC
    if mount(b"binfmt_misc", os.fsencode(_REGISTRY), b"binfmt_misc", flags, None):
        error = ctypes.get_errno()
        raise OSError(error, "Cannot mount a private binfmt_misc registry: " + os.strerror(error))
    if _REGISTRY.stat().st_dev == previous or {p.name for p in _REGISTRY.iterdir()} != {"register", "status"}:
        raise ValueError("Cannot verify the new, empty Native binfmt_misc registry")
    os.execv(_SETPRIV, [
        _SETPRIV, "--bounding-set=-all", "--inh-caps=-all", "--ambient-caps=-all", "--no-new-privs", "--",
        *_stage("controller", loader, verified),
    ])


def _start_controller(loader, verified):
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    caps = ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")
    if (
        os.geteuid() == 0
        or any(int(status[key], 16) for key in caps)
        or status["NoNewPrivs"].strip() != "1"
        or not os.statvfs(_REGISTRY).f_flag & os.ST_RDONLY
    ):
        raise ValueError("Cannot verify that Native namespace setup privileges were dropped")
    _controller(loader, tuple(json.loads(verified)))


if __name__ == "__main__":
    try:
        stage, *args = sys.argv[1:]
        {"start": _start, "mount": _mount_registry, "controller": _start_controller}[stage](*args)
    except (KeyError, OSError, ValueError) as exc:
        raise SystemExit(f"Native WSL startup: {exc}") from None
