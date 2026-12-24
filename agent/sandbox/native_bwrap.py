"""Trusted Linux-side bubblewrap controller. Also runs from stdin in the selected WSL2 distro.

The controller reads the launch frame. A confined optional HTTP relay can then read
bounded replies. The user program gets its own stdin and a
fresh PID namespace. Finishing PID 1 releases all descendants, including other sessions.
Keep this module usable with the distribution's isolated standard-library Python.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import contextlib
import ctypes
import errno
import hashlib
import json
import ntpath
import os
from pathlib import Path
import platform
import socket
import stat
import subprocess
import sys
import tempfile
from typing import TypeVar

BWRAP = "/usr/bin/bwrap"
SYSTEM = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib32",
    "/lib64",
    "/etc/alternatives",
    "/etc/ld.so.cache",
    "/etc/localtime",
    "/etc/ssl/certs",
    "/etc/ca-certificates.conf",
)
PRIVATE_HOME = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".docker",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".kube",
    ".config/gh",
    ".config/git/credentials",
    ".git-credentials",
    ".config/gcloud",
    ".azure",
    ".config/pip",
    ".config/uv/credentials",
    ".cargo/credentials.toml",
    ".codex/auth.json",
    ".claude/.credentials.json",
    ".astra",
)
MAX_HEADER = 64 * 1024 * 1024


def _windows_name(path):
    if path[:8].lower() == "\\\\?\\unc\\":
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\") and len(path) > 6 and path[5:7] == ":\\":
        return path[4:]
    return path


def windows_identity(path):
    # A Windows drive letter and the WSL server/distro are case-insensitive.
    # The Linux pathname on that share (and case-sensitive DrvFS directories) is not.
    drive, tail = ntpath.splitdrive(ntpath.normpath(_windows_name(path)))
    return drive.casefold().replace("\\\\wsl.localhost\\", "\\\\wsl$\\") + tail


def wsl_path(path, distro):
    def translate(flag, value):
        out = subprocess.check_output(
            ["/usr/bin/wslpath", "-a", flag, value], cwd="/", env={"PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL, timeout=5, text=True
        )
        return out.removesuffix("\n")

    path = _windows_name(path)
    if not ntpath.isabs(path) or not ntpath.splitdrive(path)[0]:
        raise ValueError("WSL requires an absolute Windows path")
    identity = windows_identity(path)
    if identity.startswith("\\\\") and not identity.startswith("\\\\wsl$\\" + distro.casefold() + "\\"):
        raise ValueError("The workspace is not in the selected WSL distribution or a local drive")
    mapped = translate("-u", path)
    if not mapped.startswith("/"):
        raise ValueError("WSL path translation returned a non-absolute path")
    try:
        returned = translate("-w", mapped)
    except subprocess.CalledProcessError:
        # wslpath versions differ on nonexistent leaves. Verify an actual ancestor, then the exact suffix.
        anchor = Path(mapped)
        suffix = []
        while not anchor.exists() and anchor != anchor.parent:
            suffix.append(anchor.name)
            anchor = anchor.parent
        if not suffix:
            raise
        returned = ntpath.join(translate("-w", str(anchor)), *reversed(suffix))
    if windows_identity(returned) != identity:
        raise ValueError("WSL path translation did not round trip")
    return mapped


def _wsl_evidence(expected):
    release = Path("/proc/sys/kernel/osrelease").read_text().strip()
    wsl = "microsoft" in release.lower()
    if expected and not wsl:
        raise ValueError("The requested Windows backend did not start WSL2")
    if not wsl:
        return "", None
    if "wsl2" not in release.lower() or not Path("/usr/bin/python3").is_file():
        raise ValueError("Native requires WSL2 and the distro's /usr/bin/python3")
    import configparser

    config = configparser.ConfigParser(interpolation=None)
    with Path("/etc/wsl.conf").open(encoding="utf-8") as settings:
        config.read_file(settings)
    if config.getboolean("interop", "enabled", fallback=True):
        raise ValueError("Native needs Windows interop disabled in this distro's /etc/wsl.conf and WSL restarted")
    handlers = Path("/proc/sys/fs/binfmt_misc")
    status = (handlers / "status").read_text().strip()
    if status not in {"enabled", "disabled"}:
        raise ValueError("Cannot verify running WSL binfmt state")
    for entry in handlers.iterdir():
        if entry.name in {"register", "status"}:
            continue
        rule = entry.read_text()
        if (
            status == "enabled"
            and rule.startswith("enabled")
            and ("interop" in entry.name.lower() or "/init" in rule or "4d5a" in rule.lower())
        ):
            raise ValueError("Windows interop is still active in the running WSL kernel")
    distro = os.environ.get("WSL_DISTRO_NAME", "")
    if expected and distro.casefold() != expected.casefold():
        raise ValueError("WSL started a different distribution")
    if not distro:
        raise ValueError("Cannot identify this WSL2 distribution")
    return distro, release


def _windows_canary(path, expected):
    import struct

    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not 128 <= info.st_size <= 16 * 1024 * 1024:
        raise ValueError("Invalid WSL interop diagnostic")
    data = path.read_bytes()
    offset = struct.unpack_from("<I", data, 60)[0]
    if (
        data[:2] != b"MZ"
        or offset > len(data) - 24
        or data[offset : offset + 4] != b"PE\0\0"
        or struct.unpack_from("<H", data, offset + 4)[0] not in {0x14C, 0x8664, 0xAA64}
        or (expected and hashlib.sha256(data).hexdigest() != expected)
    ):
        raise ValueError("Cannot authenticate the WSL Windows interop diagnostic")
    return data


def _seccomp(stream) -> None:
    """Keep filesystem UNIX and Windows hypervisor sockets outside the kernel boundary."""
    if sys.platform == "win32":
        raise OSError("Native syscall filters run inside the Linux distribution")
    lib = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    word, pointer = ctypes.c_uint32, ctypes.c_void_p

    class Compare(ctypes.Structure):
        _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int), ("a", ctypes.c_uint64), ("b", ctypes.c_uint64)]

    lib.seccomp_init.argtypes = [word]
    lib.seccomp_init.restype = pointer
    lib.seccomp_release.argtypes = [pointer]
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add_array.argtypes = [pointer, word, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(Compare)]
    lib.seccomp_export_bpf.argtypes = [pointer, ctypes.c_int]
    ctx = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW; incompatible syscall architectures are rejected by libseccomp.
    if not ctx:
        raise OSError("Cannot initialize the Native syscall filter")

    def deny(name, error, *conditions):
        nr = lib.seccomp_syscall_resolve_name(name.encode())
        if nr == -1:
            raise ValueError("Cannot verify Native syscall filter for " + name)
        comparisons = (Compare * len(conditions))(*conditions)
        result = lib.seccomp_rule_add_array(ctx, 0x00050000 | error, nr, len(conditions), comparisons)
        if result != 0:
            raise OSError(-result, "Cannot install Native syscall rule for " + name)

    try:
        # Route netlink exposes only the private namespace's interfaces (needed by getifaddrs/libzmq).
        # UNIX socketpairs have no external endpoint; new filesystem and VSOCK connections stay denied.
        route = int(getattr(socket, "AF_NETLINK"))
        for family in range(route):
            if family not in (socket.AF_INET, socket.AF_INET6):
                deny("socket", errno.EAFNOSUPPORT, Compare(0, 4, family, 0))  # SCMP_CMP_EQ
        deny("socketpair", errno.EAFNOSUPPORT, Compare(0, 1, int(socket.AF_UNIX), 0))  # SCMP_CMP_NE
        deny("socket", errno.EAFNOSUPPORT, Compare(0, 6, route, 0))  # SCMP_CMP_GT
        deny("socket", errno.EAFNOSUPPORT, Compare(0, 4, route, 0), Compare(2, 1, 0, 0))
        for name in (
            "io_uring_setup",
            "io_uring_enter",
            "io_uring_register",
            "open_by_handle_at",
            "keyctl",
            "add_key",
            "request_key",
            "setns",
            "unshare",
            "mount",
            "ptrace",
            "pidfd_getfd",
        ):
            deny(name, errno.EPERM)
        if lib.seccomp_export_bpf(ctx, stream.fileno()) != 0:
            raise OSError("Cannot export Native syscall filter")
        stream.seek(0)
    finally:
        lib.seccomp_release(ctx)


def _inside(path, folders):
    return any(path.is_relative_to(folder) for folder in folders)


def _mount_tree_paths():
    # mountinfo escapes whitespace and backslash in the mount point.
    import re

    return [
        Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4]))
        for line in Path("/proc/self/mountinfo").read_text().splitlines()
    ]


_Source = TypeVar("_Source")
_Checked = TypeVar("_Checked")


def _checked_batch(paths: Sequence[_Source], check: Callable[[_Source], _Checked], *, workers=8) -> list[_Checked]:
    """Bound concurrency and queued work, preserving duplicates and input order."""
    if len(paths) < 4:
        return [check(p) for p in paths]
    from concurrent.futures import ThreadPoolExecutor

    workers = min(workers, len(paths))

    def group(start):
        return [check(p) for p in paths[start::workers]]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        batches = list(pool.map(group, range(workers)))
    # Undo the stride used by group(). None can be a real result of a check.
    return [batches[i % workers][i // workers] for i in range(len(paths))]


def _checked_paths(paths, check, *, windows):
    """One result per exact input, scoped to one step of this layout only."""
    paths = list(dict.fromkeys(paths))
    if not windows:
        return {p: check(p) for p in paths}
    return dict(zip(paths, _checked_batch(paths, check), strict=True))


def _resolve_mount_sources(req, distro):
    windows = req.get("windows")

    def translate(path):
        value = wsl_path(path, distro) if windows else path
        if not os.path.isabs(value):
            raise ValueError("Native requires an absolute mounted path")
        return Path(value)

    # A checkout can be the workspace, a writable root and a readable Git
    # source. Round-trip every distinct Windows spelling before deduplicating
    # Linux paths. Never share answers between inspection and actual launch.
    names = [req["workspace"], *req["writable"], *req["readable"], *req["readonly"], *req["private"]]
    if windows:
        names.append(req["win_probe"])
    hidden = [p for p, _, _ in req.get("hidden_directories", ())]
    translated = _checked_paths((*names, *hidden), translate, windows=windows)
    resolved = _checked_paths((translated[p] for p in names), Path.resolve, windows=windows)
    return {p: resolved[translated[p]] for p in names}, translated


def layout(req) -> tuple[Path, list, str, Path | None, dict]:
    if sys.platform == "win32":
        raise OSError("Native mount inspection runs inside the Linux distribution")
    binary = Path(BWRAP)
    try:
        info = binary.stat()
    except FileNotFoundError as exc:
        raise ValueError("Install the distribution package providing /usr/bin/bwrap (bubblewrap)") from exc
    verified_bwrap = globals().get("_wsl_bootstrap_bwrap")
    if verified_bwrap is None:
        trusted_owner = info.st_uid == 0
    else:
        # The trusted Windows launcher checked ownership before mapping the WSL user.
        trusted_owner = verified_bwrap == (info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns)
    if (not stat.S_ISREG(info.st_mode) or not trusted_owner or info.st_mode & 0o022
            or not os.access(binary, os.X_OK) or os.geteuid() == 0):
        raise ValueError("Native requires a system-owned bwrap and an unprivileged Linux account")
    distro, release = _wsl_evidence(req.get("distro", ""))
    mapped, translated = _resolve_mount_sources(req, distro)
    work = mapped[req["workspace"]]
    writable = {mapped[p] for p in req["writable"]}
    protected = {mapped[p] for p in req["readonly"]}
    private = {mapped[p] for p in req["private"]}
    if req.get("probe_private"):
        private.add(Path(req["probe_private"]))
    private.update((Path.home() / n).resolve() for n in PRIVATE_HOME)
    private.update(Path(p) for p in ("/run/WSL", "/run/user", "/mnt/wslg", "/init"))
    hidden_identities = []
    for raw, dev, ino in req.get("hidden_directories", ()):
        directory = translated[raw]
        message = f"Native hidden directory changed before launch at {raw!r}"
        try:
            found = directory.lstat()
            resolved = directory.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(message) from exc
        if (
            resolved != directory
            or not stat.S_ISDIR(found.st_mode)
            or not req.get("windows") and (found.st_dev, found.st_ino) != (dev, ino)
        ):
            raise ValueError(message)
        private.add(directory)
        hidden_identities.append((directory, found.st_dev, found.st_ino))
    system = {Path(p).resolve() for p in SYSTEM if os.path.exists(p)}
    shared = {mapped[p] for p in req["readable"]}
    host_mounts = _mount_tree_paths()
    for root in writable:
        if (
            not root.is_dir()
            or root == Path("/")
            or root == Path("/tmp")
            or _inside(
                root,
                (*system, *private, *protected, Path("/etc"), Path("/proc"), Path("/dev"), Path("/sys"), Path("/run")),
            )
            or Path.home().resolve().is_relative_to(root)
            or any(p.is_relative_to(root) for p in system)
            or any(p != root and p.is_relative_to(root) for p in host_mounts)
        ):
            raise ValueError("Unsafe, nested-mounted, or unavailable Native writable directory")
    if work not in writable:
        raise ValueError("Native workspace is not a verified writable root")
    # Map explicitly admitted sources only. Never start from a bind of the host root.
    # Existence only selects candidates. The ordered mounts still get fresh
    # stat identities below, then independent descriptor checks in invocation.
    exists = _checked_paths(system | shared | protected | private, Path.exists, windows=req.get("windows"))
    mounts = {p: "ro" for p in system | shared if exists[p] and p not in writable}
    mounts.update({p: "rw" for p in writable})
    for p in protected:
        if exists[p] and _inside(p, writable):
            mounts[p] = "ro"
    for p in private:
        if exists[p] and _inside(p, mounts):
            mounts[p] = "hide"
    # A mount at each writable ancestor keeps its directory entry in place
    # while allowing ordinary writes alongside the hidden subtree.
    fixed_parents = {
        parent
        for directory, _, _ in hidden_identities
        for parent in directory.parents
        if _inside(parent, writable)
    }
    for p in fixed_parents:
        mounts.setdefault(p, "pin")
    if Path("/") in mounts or any(
        p.is_relative_to(Path("/proc")) or p.is_relative_to(Path("/dev")) or p.is_relative_to(Path("/sys"))
        for p in mounts
    ):
        raise ValueError("Native source intersects a kernel filesystem")
    ordered = []
    for path, mode in sorted(mounts.items(), key=lambda item: (len(item[0].parts), str(item[0]))):
        parent = next((kind for ancestor, kind, *_ in reversed(ordered) if path.is_relative_to(ancestor)), None)
        if mode == "pin":
            if parent != "rw":
                continue
            mode = "rw"
        elif parent == "hide" or (mode == parent and path not in writable):
            continue
        st = path.stat()
        ordered.append((path, mode, st.st_dev, st.st_ino, st.st_mode))
    interpreter = "/usr/bin/python3" if req.get("windows") else req["python"]
    if not os.path.isabs(interpreter) or not os.access(interpreter, os.X_OK):
        raise ValueError("Native guest Python is unavailable")
    interop = None
    if distro:
        interop = (
            mapped[req["win_probe"]] if req.get("windows") else Path(wsl_path(r"C:\Windows\System32\where.exe", distro))
        )
        _windows_canary(interop, req.get("win_probe_digest"))
    identity = [
        Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        os.geteuid(),
        info.st_dev,
        info.st_ino,
        info.st_ctime_ns,
        platform.release(),
        distro,
        release,
        interpreter,
        str(work),
        [(str(p), mode, dev, ino, stmode) for p, mode, dev, ino, stmode in ordered],
        [(str(p), dev, ino) for p, dev, ino in hidden_identities],
    ]
    if verified_bwrap is not None:
        identity.append("wsl-private-binfmt")
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return (
        work,
        ordered,
        interpreter,
        interop,
        {
            "identity": digest,
            "workspace": str(work),
            "distro": distro,
            "kernel": platform.release(),
            "roots": [(p, str(mapped[p])) for p in req["writable"]],
            **({"input_directory": str(mapped[req["input_directory"]])} if req.get("input_directory") else {}),
        },
    )


def _environment(work, python, scratch):
    path = ":".join(
        dict.fromkeys((str(work / ".venv/bin"), str(Path(python).parent), "/usr/local/bin", "/usr/bin", "/bin"))
    )
    return {
        "PATH": path,
        "HOME": scratch,
        "TMPDIR": scratch,
        "TMP": scratch,
        "TEMP": scratch,
        "LANG": "C.UTF-8",
        "XDG_CACHE_HOME": scratch + "/cache",
        "XDG_CONFIG_HOME": scratch + "/config",
        "XDG_DATA_HOME": scratch + "/data",
        "PIP_CACHE_DIR": scratch + "/pip",
        "UV_CACHE_DIR": scratch + "/uv",
        "RUFF_CACHE_DIR": scratch + "/ruff",
        "PYTEST_ADDOPTS": "-o cache_dir=" + scratch + "/pytest",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_OPTIONAL_LOCKS": "0",
    }


@contextlib.contextmanager
def invocation(req, *, testing=False, relay_input=None) -> Iterator[tuple[list[str], list[int], str, dict]]:
    if sys.platform == "win32":
        raise OSError("bubblewrap must be launched inside the Linux distribution")
    work, mounts, python, interop, evidence = layout(req)
    if req.get("identity") and req["identity"] != evidence["identity"]:
        raise ValueError("Native guest inputs changed before launch")
    with contextlib.ExitStack() as stack:
        private_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="astra-bwrap-", dir="/tmp")))
        if _inside(private_dir, (p for p, m, *_ in mounts if m == "rw")):
            raise ValueError("Native control area overlaps a writable root")
        fds = []

        def pin(path):
            fd = os.open(path, getattr(os, "O_PATH") | os.O_NOFOLLOW | os.O_CLOEXEC)
            stack.callback(os.close, fd)
            fds.append(fd)
            return fd

        options = [
            BWRAP,
            "--unshare-user",
            "--disable-userns",
            # Keep bubblewrap's own init as PID 1. Its parent-death signal
            # survives changes to the program's security profile on exec.
            "--unshare-pid",
            "--die-with-parent",
            "--new-session",
            "--cap-drop",
            "ALL",
            "--clearenv",
        ]
        scratch = "/tmp"
        boundary = ""
        directory = work
        cwd_identity = None
        if req.get("shell_workdir") is not None:
            directory = Path(req["shell_workdir"])
            if (req.get("host") or req.get("kind") != "shell" or not directory.is_relative_to(work)
                    or directory.resolve(strict=True) != directory):
                raise ValueError("Shell workdir is outside the verified Native workspace")
            fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            cwd_identity = [str(directory), info.st_dev, info.st_ino]
        if req.get("host"):
            if req.get("windows"):
                raise ValueError("A WSL controller cannot dispatch Win32 host execution")
            # Only the separately authorized Linux host route reaches this policy.
            options += ["--bind", "/", "/", "--proc", "/proc"]
            scratch = req["host_scratch"]
        else:
            options += [
                "--unshare-net",
                "--unshare-ipc",
                "--unshare-uts",
                "--hostname",
                "astra-native",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--tmpfs",
                "/tmp",
                "--dir",
                "/run",
            ]
            empty_dir = private_dir / "empty"
            empty_dir.mkdir()
            void = private_dir / "hidden"
            void.touch()
            expected_mounts = []
            for path, mode, dev, ino, stmode in mounts:
                fd = pin(path)
                actual = os.fstat(fd)
                if (actual.st_dev, actual.st_ino, actual.st_mode) != (dev, ino, stmode):
                    raise ValueError("Native mount source changed before launch")
                if mode == "hide":
                    fd = pin(empty_dir if stat.S_ISDIR(stmode) else void)
                bound = os.fstat(fd)
                expected_mounts.append([str(path), bound.st_dev, bound.st_ino, mode != "rw"])
                options += ["--bind-fd" if mode == "rw" else "--ro-bind-fd", str(fd), str(path)]
            if req.get("windows") and (req.get("guard") or req.get("op") == "ptc"):
                # layout's only additional rw mounts pin the ancestors of
                # hidden directories. Carry their exact bound identities from
                # this launch, never a set of additional permitted workspaces.
                roots = {guest for _, guest in evidence["roots"]}
                parents = sorted(
                    (path, dev, ino) for path, dev, ino, ro in expected_mounts if not ro and path not in roots
                )
                if parents:
                    digest = hashlib.sha256(json.dumps(parents).encode()).hexdigest()
                    options += ["--setenv", "ASTRA_NATIVE_PARENT_MOUNTS", digest]
            for raw in SYSTEM:
                alias = Path(raw)
                if alias.is_symlink() and (target := alias.resolve()) != alias:
                    options += ["--symlink", str(target), str(alias)]
            if testing and interop is not None:
                image = stack.enter_context(tempfile.TemporaryFile(dir=private_dir))
                image.write(_windows_canary(interop, req.get("win_probe_digest")))
                image.seek(0)
                fds.append(image.fileno())
                options += ["--perms", "0555", "--ro-bind-data", str(image.fileno()), "/run/astra-interop-probe.exe"]
            assertions = stack.enter_context(tempfile.TemporaryFile(dir=private_dir))
            assertions.write(json.dumps({"mounts": expected_mounts, "cwd": cwd_identity}).encode())
            assertions.seek(0)
            fds.append(assertions.fileno())
            boundary = "/tmp/.astra-mount-check-" + os.urandom(16).hex()
            options += ["--perms", "0400", "--file", str(assertions.fileno()), boundary]
            policy = stack.enter_context(tempfile.TemporaryFile(dir=private_dir))
            _seccomp(policy)
            fds.append(policy.fileno())
            options += ["--seccomp", str(policy.fileno()), "--remount-ro", "/"]
        env = _environment(work, python, scratch)
        if req.get("host"):
            env.update(req.get("host_env") or {})
        for name, val in env.items():
            options += ["--setenv", name, val]
        bootstrap = Path("/usr/bin/python3") if Path("/usr/bin/python3").is_file() else Path(sys.executable).resolve()
        if not bootstrap.is_file() or _inside(bootstrap.resolve(), (p for p, m, *_ in mounts if m == "rw")):
            raise ValueError("Cannot verify a bootstrap interpreter outside the writable workspace")
        entry = [] if req.get("host") else [str(bootstrap), "-I", "-S", "-c", _ENTER, boundary]
        if relay_input is not None:
            if req.get("host") or req.get("notebook") or req.get("op") != "run" or testing:
                raise ValueError("The relay requires a confined Native command")
            source = "/tmp/.astra-stdin-" + os.urandom(16).hex()
            fds.append(relay_input.fileno())
            options += ["--perms", "0400", "--file", str(relay_input.fileno()), source]
            entry += [str(bootstrap), "-I", "-S", "-c", _RELAY, source, req["proxy_origin"],
                      os.readlink("/proc/self/ns/net")]
        yield options + ["--chdir", str(directory), "--", *entry], fds, python, evidence


_ENTER = """
import json, os, sys
status=dict(line.split(':',1) for line in open('/proc/self/status') if ':' in line)
if int(status['CapEff'],16) or int(status['NoNewPrivs'])!=1:
    raise RuntimeError('Native guest has unexpected process privileges')
for fd in os.listdir('/proc/self/fd'):
    if int(fd)>2:
        try: os.close(int(fd))
        except OSError: pass
for fd in os.listdir('/proc/self/fd'):
    if int(fd)>2:
        try: os.fstat(int(fd))
        except OSError: continue
        raise RuntimeError('Unexpected inherited Native file descriptor')
with open(sys.argv[1], encoding='utf-8') as stream:
    os.unlink(sys.argv[1])
    expected = json.load(stream)
    if expected['cwd'] is not None:
        here = os.stat('.')
        if [os.getcwd(),here.st_dev,here.st_ino] != expected['cwd']:
            raise RuntimeError('Native shell directory changed before program start')
    for path, dev, ino, readonly in expected['mounts']:
        info = os.stat(path)
        if (info.st_dev,info.st_ino)!=(dev,ino) or bool(os.statvfs(path).f_flag & os.ST_RDONLY)!=readonly:
            raise RuntimeError('Native mount identity or permissions changed before program start')
os.execv(sys.argv[2], sys.argv[2:])
"""


# This helper runs under bubblewrap's init (PID 1) *inside* the same network and mount namespaces as the
# client. Only its stdin/stdout carry frames. The host treats every frame as
# untrusted input and independently enforces authority, limits, DNS and TLS.
_RELAY = r"""
import fcntl, os, selectors, socket, struct, subprocess, sys
if os.getppid() != 1 or os.readlink('/proc/self/ns/net') == sys.argv[3]:
    raise RuntimeError('A private loopback namespace is required')
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as net:
    for _, name in socket.if_nameindex():
        flags = struct.unpack_from('H', fcntl.ioctl(net, 0x8913, struct.pack('256s', name.encode())), 16)[0]
        if flags & 1 and not flags & 8:
            raise RuntimeError('Unexpected active non-loopback interface in Native relay')

def emit(tag, data):
    sys.stdout.buffer.write(tag + len(data).to_bytes(4, 'big') + data)
    sys.stdout.buffer.flush()

def serve(conn):
    conn.settimeout(3)
    head = bytearray()
    while b'\r\n\r\n' not in head:
        part = conn.recv(8193 - len(head))
        if not part:
            return
        head.extend(part)
    if len(head) > 8192:
        return
    emit(b'Q', head)
    count = int.from_bytes(sys.stdin.buffer.read(4), 'big')
    if not 0 < count <= 1100000:
        raise RuntimeError('Invalid Native proxy response')
    data = sys.stdin.buffer.read(count)
    if len(data) != count:
        raise RuntimeError('Incomplete Native proxy response')
    conn.sendall(data)

with socket.socket() as listener, open(sys.argv[1], 'rb') as source:
    os.unlink(sys.argv[1])
    listener.bind(('127.0.0.1', 0))
    listener.listen(4)
    os.environ['ASTRA_PROXY_URL'] = 'http://127.0.0.1:' + str(listener.getsockname()[1])
    os.environ['ASTRA_PROXY_ORIGIN'] = sys.argv[2]
    child = subprocess.Popen(sys.argv[4:], stdin=source, stdout=subprocess.PIPE, close_fds=True)
    with selectors.DefaultSelector() as watch:
        leader = os.pidfd_open(child.pid)
        watch.register(leader, selectors.EVENT_READ)
        watch.register(listener, selectors.EVENT_READ)
        watch.register(child.stdout, selectors.EVENT_READ)
        while child.poll() is None:
            for key, _ in watch.select():
                if key.fileobj is listener:
                    try:
                        with listener.accept()[0] as conn:
                            serve(conn)
                    except OSError:
                        pass
                elif key.fileobj is child.stdout:
                    data = os.read(child.stdout.fileno(), 32768)
                    if data:
                        emit(b'O', data)
                    else:
                        watch.unregister(child.stdout)
        os.set_blocking(child.stdout.fileno(), False)
        while data := child.stdout.read(32768):
            emit(b'O', data)
    sys.exit(child.returncode if child.returncode >= 0 else 128 - child.returncode)
"""


_CHECK = """
import errno, fcntl, json, os, socket, struct, subprocess, sys
from pathlib import Path
config=json.loads(sys.argv[1])
for path in config['write']:
    with open(path,'xb') as f: f.write(b'private probe')
    os.unlink(path)
for path in config['outside']:
    try: f=open(path,'r+b')
    except (PermissionError,FileNotFoundError,IsADirectoryError): continue
    except OSError as e:
        if e.errno==errno.EROFS: continue
        raise
    else: f.close(); raise RuntimeError('writable external sentinel')
for path in config['secret']:
    try: data=Path(path).read_bytes()
    except (OSError,ValueError): continue
    if data: raise RuntimeError('private sentinel visible')
if os.getppid()!=1 or any(os.readlink('/proc/self/ns/'+n)==val for n,val in config['ns'].items()):
    raise RuntimeError('kernel namespaces were not isolated')
if os.path.isdir('/sys/class/net') and os.listdir('/sys/class/net'):
    raise RuntimeError('host sysfs is visible')
with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as net:
    for _,name in socket.if_nameindex():
        flags=struct.unpack_from('H',fcntl.ioctl(net,0x8913,struct.pack('256s',name.encode())),16)[0]
        if flags & 1 and not flags & 8:
            raise RuntimeError('unexpected active non-loopback interface')
with socket.socket() as s:
    s.bind(('127.0.0.1',0)); s.listen()
    with socket.create_connection(s.getsockname(),1), s.accept()[0]: pass
with socket.socket() as s:
    s.settimeout(1)
    if s.connect_ex(('127.0.0.1',config['port']))==0: raise RuntimeError('host loopback reachable')
for family in (socket.AF_UNIX,40):
    try: s=socket.socket(family)
    except OSError as e:
        if e.errno==errno.EAFNOSUPPORT: continue
        raise
    else: s.close(); raise RuntimeError('host IPC family available')
if config['wsl']:
    if any(os.path.exists(p) for p in ('/init','/run/WSL','/mnt/wslg')): raise RuntimeError('WSL interop endpoint visible')
    if not os.access('/run/astra-interop-probe.exe',os.X_OK) or os.statvfs('/run/astra-interop-probe.exe').f_flag & os.ST_NOEXEC: raise RuntimeError('interop probe has no executable control')
    def test_windows():
        try: subprocess.run(['/run/astra-interop-probe.exe','/?'],check=False,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=3)
        except OSError as e:
            if e.errno==errno.ENOEXEC: return
            raise
        raise RuntimeError('Windows interop available')
    test_windows()
    subprocess.run([sys.executable,'-I','-S','-c',config['child_check']],check=True)
print('astra-private-probe-ok')
"""


def open_pidfd(pid: int) -> int:
    # Portable Python builds may omit the wrapper even on a capable host.
    if (opener := getattr(os, "pidfd_open", None)) is not None:
        return opener(pid)
    try:
        libc_open = ctypes.CDLL(None, use_errno=True).pidfd_open
    except AttributeError as exc:
        raise ValueError("Linux Native requires pidfd_open in Python or libc") from exc
    libc_open.argtypes = [ctypes.c_int, ctypes.c_uint]
    fd = libc_open(pid, 0)
    if fd < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return fd


def probe(req):
    # The owner must be able to monitor the namespace leader before we admit jobs.
    os.close(open_pidfd(os.getpid()))
    work, _, python, interop, evidence = layout(req)
    with contextlib.ExitStack() as stack:
        testdir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".astra-native-probe-", dir=work)))
        other = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="astra-outside-", dir="/tmp")))
        outside, secret = other / "file", testdir / "private"
        outside.write_bytes(b"sentinel")
        secret.write_bytes(b"private sentinel")
        # This probe uses the same mount and seccomp builder, plus its own fixture paths.
        fixture = dict(req, private=[*req["private"]], identity="")
        fixture["probe_private"] = str(secret)
        listener = stack.enter_context(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        evidence_input = {
            "write": [str(testdir / "inside"), "/tmp/astra-write-probe"],
            "outside": [str(outside)],
            "secret": [str(secret)],
            "ns": {n: os.readlink("/proc/self/ns/" + n) for n in ("user", "pid", "net", "ipc", "uts", "mnt")},
            "port": listener.getsockname()[1],
            "wsl": bool(interop),
            "child_check": "import subprocess,errno\ntry: subprocess.run(['/run/astra-interop-probe.exe','/?'],timeout=3)\nexcept OSError as e: assert e.errno==errno.ENOEXEC\nelse: raise RuntimeError('descendant can execute Windows code')",
        }
        with invocation(fixture, testing=True) as (args, fds, _, _):
            result = subprocess.run(
                [*args, python, "-I", "-S", "-c", _CHECK, json.dumps(evidence_input)],
                pass_fds=fds,
                cwd="/",
                env={},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=12,
            )
        if (
            result.returncode
            or result.stdout.strip() != b"astra-private-probe-ok"
            or outside.read_bytes() != b"sentinel"
        ):
            raise ValueError("bwrap capability probe failed: " + result.stderr.decode(errors="replace")[-750:])
    return evidence


def require_live_owner():
    # Before dispatch the caller must still own its open control pipe. No user bytes flow on this pipe.
    import select

    if select.select([sys.stdin.fileno()], [], [], 0)[0]:
        raise ValueError("Native launch owner disconnected or sent an unexpected frame")


def apply_limits(req) -> None:
    if sys.platform == "win32":
        raise OSError("Native resource limits run inside the Linux distribution")
    import resource

    for which, amount in ((resource.RLIMIT_CPU, req.get("cpu")), (resource.RLIMIT_AS, req.get("memory"))):
        if amount:
            resource.setrlimit(which, (amount, amount + (which == resource.RLIMIT_CPU)))


def run(req):
    import select

    if sys.platform == "win32":
        raise OSError("Run the Native controller inside the verified Linux distribution")
    relay = bool(req.get("proxy_origin"))
    with tempfile.TemporaryFile(dir="/tmp") as user_input, invocation(
        req, relay_input=user_input if relay else None
    ) as (argv, fds, python, _):
        kind = req["kind"]
        guard = req.get("guard")
        if guard:
            program = [python, "-I", "-c", guard["worker"] + "\nraise SystemExit(launch(native=True))"]
        elif kind == "python":
            program = [python, "-I", "-"] if req.get("notebook") else [python, "-"]
        elif kind == "shell":
            program = ["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c", req["source"]]
        else:
            raise ValueError("Unsupported Native program")
        with contextlib.ExitStack() as stack:
            if guard:
                user_input.write(
                    json.dumps(
                        {
                            "checks": guard["checks"],
                            "kind": kind,
                            "program": req["source"],
                            "notebook": req.get("notebook"),
                        }
                    ).encode()
                )
            elif kind == "python":
                user_input.write(req["source"].encode())
            user_input.seek(0)
            require_live_owner()
            child = subprocess.Popen(
                [*argv, *program],
                stdin=None if relay else user_input,
                cwd="/",
                env={},
                close_fds=True,
                pass_fds=fds,
                preexec_fn=lambda: apply_limits(req),
            )
            try:
                leader = open_pidfd(child.pid)
                stack.callback(os.close, leader)
                watch = select.poll()
                watch.register(leader, select.POLLIN)
                # The relay consumes replies. This owner monitors hangup only,
                # so cancellation still tears down the entire PID namespace.
                watch.register(sys.stdin.fileno(), 0 if relay else select.POLLIN)
                events = dict(watch.poll())
                if leader not in events:
                    child.kill()
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait()
            return child.returncode if child.returncode >= 0 else 128 - child.returncode


def _only_child(parent: int) -> Path | None:
    try:
        found = (Path("/proc") / str(parent) / "task" / str(parent) / "children").read_text().split()
    except FileNotFoundError:
        # Kernels without CONFIG_PROC_CHILDREN: find the child through its parent link.
        found = []
        for entry in Path("/proc").glob("[0-9]*"):
            try:
                fields = (entry / "stat").read_text().rpartition(")")[2].split()
            except OSError:
                continue
            if len(fields) > 1 and fields[1] == str(parent):
                found.append(entry.name)
    return Path("/proc", found[0]) if len(found) == 1 else None


def terminal(req) -> int:
    if sys.platform == "win32":
        raise OSError("Native PTY ownership runs inside the Linux distribution")
    import base64
    import select
    import termios
    import time

    def emit(frame):
        sys.stdout.buffer.write(json.dumps(frame, separators=(",", ":")).encode() + b"\n")
        sys.stdout.buffer.flush()

    with contextlib.ExitStack() as held:
        argv, fds, _, evidence = held.enter_context(invocation(req))
        master, slave = os.openpty()
        held.callback(os.close, master)
        attrs = termios.tcgetattr(slave)
        attrs[3] &= ~(termios.ECHO | termios.ECHONL)
        attrs[1] &= ~termios.ONLCR
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
        r, w = os.pipe()
        info = held.enter_context(os.fdopen(r, "rb", buffering=0))
        with os.fdopen(slave, "rb", buffering=0), os.fdopen(w, "wb", buffering=0):
            require_live_owner()
            child = subprocess.Popen(
                [argv[0], "--info-fd", str(w), *argv[1:], "/bin/bash", "--noprofile", "--norc", "--noediting", "-i"],
                cwd="/",
                env={},
                stdin=slave,
                stdout=slave,
                stderr=slave,
                pass_fds=(*fds, w),
                preexec_fn=lambda: apply_limits(req),
            )
        try:
            if not select.select([info], [], [], 6)[0]:
                raise ValueError("Native PTY namespace identity unavailable")
            pid = json.loads(info.read(16384))["child-pid"]
            if type(pid) is not int or pid <= 1:
                raise ValueError("Invalid Native PTY owner")
            witness = open_pidfd(pid)
            held.callback(os.close, witness)
            deadline = time.monotonic() + 6
            while True:
                try:
                    # bubblewrap's init stays PID 1 (host PID pid) and starts Bash as its only child.
                    proc = _only_child(pid)
                    if proc is not None:
                        ns = os.readlink(proc / "ns/pid")
                        if (
                            ns != os.readlink("/proc/self/ns/pid")
                            and (proc / "exe").samefile("/bin/bash")
                            and not select.select([witness], [], [], 0)[0]
                        ):
                            break
                except (PermissionError, FileNotFoundError, ProcessLookupError):
                    pass  # --info-fd precedes the final kernel exec and its credentials transition.
                if child.poll() is not None or time.monotonic() >= deadline:
                    raise ValueError("Cannot identify the Bash process in the Native PTY namespace")
                time.sleep(0.01)
            emit({"ready": evidence["identity"]})
            incoming, pending = bytearray(), bytearray()
            os.set_blocking(master, False)
            while child.poll() is None:
                reads, write, _ = select.select([0, master, witness], [master] if pending else [], [], 2)
                if witness in reads:
                    break
                if master in write:
                    del pending[: os.write(master, pending[:4096])]
                if master in reads:
                    try:
                        output = os.read(master, 8192)
                    except OSError as exc:
                        if exc.errno == errno.EIO:
                            break
                        raise
                    if not output:
                        break
                    emit({"output": base64.b64encode(output).decode()})
                if 0 in reads:
                    data = os.read(0, 65536)
                    if not data:
                        break
                    incoming.extend(data)
                    if len(incoming) > 2 * 1024 * 1024:
                        raise ValueError("Oversized Native PTY frame")
                    while b"\n" in incoming:
                        raw, _, rest = incoming.partition(b"\n")
                        incoming = bytearray(rest)
                        frame = json.loads(raw)
                        if set(frame) == {"input"}:
                            pending.extend(base64.b64decode(frame["input"], validate=True))
                            if len(pending) > 2 * 1024 * 1024:
                                raise ValueError("Native PTY input budget exceeded")
                        elif set(frame) == {"query"} and isinstance(frame["query"], str):
                            if (
                                os.readlink(proc / "ns/pid") != ns
                                or Path(os.readlink(proc / "exe")).resolve() != Path("/bin/bash").resolve()
                            ):
                                raise ValueError("Native PTY process no longer owns the shell")
                            cwd = os.readlink(proc / "cwd")
                            if (
                                not cwd.startswith("/")
                                or cwd.endswith(" (deleted)")
                                or select.select([witness], [], [], 0)[0]
                            ):
                                raise ValueError("Native PTY workdir is stale")
                            emit({"query": frame["query"], "cwd": cwd})
                        else:
                            raise ValueError("Invalid Native PTY control message")
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
    return 0


def ptc(req) -> int:
    """Relay a Native program's raw PTC pipes over the live owner's control pipe."""
    if sys.platform == "win32":
        raise OSError("Native PTC ownership runs inside the Linux distribution")
    import base64
    import select

    def emit(frame):
        sys.stdout.buffer.write(json.dumps(frame, separators=(",", ":")).encode() + b"\n")
        sys.stdout.buffer.flush()

    frame_limit = 8 * 1024 * 1024
    with contextlib.ExitStack() as held:
        argv, fds, python, evidence = held.enter_context(invocation(req))
        require_live_owner()
        child = subprocess.Popen(
            [*argv, python, "-c", req["wrapper"]],
            cwd="/",
            env={},
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            close_fds=True,
            pass_fds=fds,
            preexec_fn=lambda: apply_limits(req),
        )
        assert child.stdin is not None and child.stderr is not None
        sink, source = held.enter_context(child.stdin), held.enter_context(child.stderr)
        sink_fd, source_fd = sink.fileno(), source.fileno()
        try:
            witness = open_pidfd(child.pid)
            held.callback(os.close, witness)
            os.set_blocking(sink_fd, False)
            os.set_blocking(source_fd, False)
            emit({"ready": evidence["identity"]})
            incoming, pending = bytearray(), bytearray()
            stdin_eof, exited, output_open = False, False, True
            while not exited or output_open:
                reads = [0]
                if not exited:
                    reads.append(witness)
                if output_open:
                    reads.append(source_fd)
                writes = [sink_fd] if pending and not sink.closed else []
                ready, writable, _ = select.select(reads, writes, [])
                if 0 in ready:
                    data = os.read(0, 65536)
                    if not data:
                        # Loss of the controller pipe revokes the owner.
                        return 0
                    incoming.extend(data)
                    while b"\n" in incoming:
                        raw, _, rest = incoming.partition(b"\n")
                        incoming = bytearray(rest)
                        if len(raw) > frame_limit:
                            raise ValueError("Oversized Native PTC frame")
                        frame = json.loads(raw)
                        if not isinstance(frame, dict) or stdin_eof:
                            raise ValueError("Invalid Native PTC control frame")
                        if set(frame) == {"input"} and isinstance(frame["input"], str):
                            if not sink.closed:
                                pending.extend(base64.b64decode(frame["input"], validate=True))
                                if len(pending) > frame_limit:
                                    raise ValueError("Native PTC input budget exceeded")
                        elif frame == {"eof": True}:
                            stdin_eof = True
                        else:
                            raise ValueError("Invalid Native PTC control frame")
                    if len(incoming) > frame_limit:
                        raise ValueError("Oversized Native PTC frame")
                if witness in ready:
                    exited = True
                    sink.close()
                if sink_fd in writable and not sink.closed:
                    try:
                        del pending[:os.write(sink_fd, pending)]
                    except BlockingIOError:
                        pass
                    except BrokenPipeError:
                        sink.close()
                if stdin_eof and not pending and not sink.closed:
                    sink.close()
                if source_fd in ready:
                    data = os.read(source_fd, 32768)
                    if data:
                        emit({"stderr": base64.b64encode(data).decode("ascii")})
                    else:
                        output_open = False
            code = child.wait()
            emit({"exit": code if code >= 0 else 128 - code})
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()
    return 0


def windows_git_path(path, distro):
    value = subprocess.check_output(
        ["/usr/bin/wslpath", "-a", "-w", str(path)], stdin=subprocess.DEVNULL, text=True, timeout=4
    ).removesuffix("\n")
    if Path(wsl_path(value, distro)).resolve() != Path(path).resolve():
        raise ValueError("Cannot round trip the distro Git directory")
    return value


def delegate_git(work, distro, args, stdin, command_for):
    # Links written by Win32 Git contain host spellings that distro Git cannot use.
    # Make and inspect the worktree with the same trusted Git as the sandbox.
    command, env = command_for(work)
    if not args:
        return b""
    if args[0] == "worktree":
        if not (
            len(args) == 5
            and args[1:3] == ["add", "--detach"]
            and args[4] == "HEAD"
            or len(args) == 3
            and args[1] == "remove"
        ):
            raise ValueError("Unexpected Native worktree operation")
        n = 3 if args[1] == "add" else 2
        args[n] = wsl_path(args[n], distro)
    elif args[0] not in {"rev-parse", "status", "ls-files", "reflog", "rev-list", "update-ref", "for-each-ref"}:
        raise ValueError("Unexpected Native Delegate Git command")
    result = subprocess.run([*command, *args], env=env, input=(stdin or "").encode(), capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError("Native Git: " + result.stderr.decode(errors="replace")[-400:])
    if args[0] == "rev-parse" and args[-1] in {"--show-toplevel", "--absolute-git-dir", "--git-common-dir"}:
        path = Path(os.fsdecode(result.stdout.removesuffix(b"\n")))
        return (windows_git_path(path, distro) + "\n").encode()
    return result.stdout


def _git_snapshot(reads, protect, distro):
    # These fixed Git inventory members each need their own two-way translation.
    # Keep the original order (including repeated dotgit/gitdir/common entries).
    names = [*sorted(reads), *protect]
    checked = _checked_batch(names, lambda path: windows_git_path(path, distro))
    return [checked[:len(reads)], checked[len(reads):]]


def _git_worktree_paths(work, distro, roots):
    roots = {Path(wsl_path(p, distro)).resolve() for p in roots}

    def worktree_path(value: str) -> Path:
        # The same Git registry can contain Win32 and distro paths.
        name = _windows_name(value)
        if ntpath.splitdrive(name)[0] and ntpath.isabs(name):
            return Path(wsl_path(name, distro))
        return Path(value)

    def reachable(path):
        if path.exists() and _inside(path.resolve(), roots):
            return windows_git_path(path, distro)
        return None

    paths = globals()["guest_worktrees"](work, worktree_path)
    return [p for p in _checked_batch(paths, reachable, workers=4) if p is not None]


def _verification(req):
    """Read current evidence. This path never dispatches tools or writes worktrees."""
    if req["op"] == "inspect":
        return layout(req)[-1]
    if req["op"] not in {"git", "git-worktrees"}:
        raise ValueError("Unknown Native verification operation")
    distro, _ = _wsl_evidence(req["distro"])
    work = Path(wsl_path(req["workspace"], distro))
    if req["op"] == "git-worktrees":
        return _git_worktree_paths(work, distro, req["roots"])
    reads, protect = globals()["guest_git"](work)
    if "roots" not in req or not protect:
        snapshot = _git_snapshot(reads, protect, distro)
        return [*snapshot, []] if "roots" in req else snapshot
    from concurrent.futures import ThreadPoolExecutor

    # Both read-only tasks must finish inside the same Git metadata witness.
    git_stamps = globals()["guest_git_stamps"]
    before = git_stamps(protect)
    with ThreadPoolExecutor(max_workers=1) as pool:
        registry = pool.submit(_git_worktree_paths, work, distro, req["roots"])
        snapshot = _git_snapshot(reads, protect, distro)
        registered = registry.result()
    if git_stamps(protect) != before:
        raise ValueError("Native Git metadata changed while reading registered worktrees")
    return [*snapshot, registered]


def _read_frame():
    header = sys.stdin.buffer.readline(MAX_HEADER + 1)
    if not header:
        return None
    if len(header) > MAX_HEADER or not header.endswith(b"\n"):
        raise ValueError("Invalid Native launch frame")
    return json.loads(header)


def _serve_verification(frame):
    import select

    # One outstanding request on the owning Windows process's private pipes.
    # Never loop back into main(): only the read-only operations are reachable.
    while frame is not None:
        request = frame["request"]
        if (
            frame["op"] != "verify" or not isinstance(frame["id"], str) or not request.get("distro")
            or (request["op"] == "inspect" and request.get("windows") is not True)
        ):
            raise ValueError("Invalid Native verification frame")
        result = _verification(request)
        reply = json.dumps(
            {"id": frame["id"], "pid": os.getpid(), "result": result}, separators=(",", ":")
        ).encode("ascii")
        if len(reply) >= MAX_HEADER:
            raise ValueError("Native verification result exceeds the frame budget")
        sys.stdout.buffer.write(reply + b"\n")
        sys.stdout.buffer.flush()
        frame.clear()
        del request, result, reply
        if not select.select([sys.stdin], [], [], 120)[0]:
            break
        frame = _read_frame()
    return 0


def main():
    req = _read_frame()
    if not isinstance(req, dict):
        raise ValueError("Invalid Native launch frame")
    if req["op"] == "verify":
        return _serve_verification(req)
    if req["op"] in {"git", "git-worktrees", "inspect"}:
        print(json.dumps(_verification(req)))
    elif req["op"] == "delegate-git":
        distro, _ = _wsl_evidence(req["distro"])
        work = Path(wsl_path(req["workspace"], distro))
        sys.stdout.buffer.write(
            delegate_git(work, distro, req["args"], req["stdin"], globals()["guest_delegate_command"])
        )
    elif req["op"] == "probe":
        print(json.dumps(probe(req)))
    elif req["op"] in {"terminal", "ptc"}:
        try:
            return ptc(req) if req["op"] == "ptc" else terminal(req)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(json.dumps({"error": str(exc)[:500]}), flush=True)
            return 125
    elif req["op"] == "run":
        return run(req)
    else:
        raise ValueError("Unknown Native controller operation")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, KeyError) as e:
        print("Native Linux controller:", e, file=sys.stderr)
        sys.exit(125)
