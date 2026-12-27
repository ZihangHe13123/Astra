"""Standard-library checks run inside the very container executing the request."""

import ast
import hashlib
import json
import os
import re
import runpy
import shlex
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path


def _file_lib():
    return runpy.run_path(str(Path(os.environ["ASTRA_MOUNT_HELPER"]).with_name("approved.py")))


def _manifest():
    return json.loads(Path(os.environ["ASTRA_MOUNT_HELPER"]).with_name("bindings.json").read_text())


def write_checked(key, actual, value, append, result):
    lib = _file_lib()
    expected = ast.literal_eval(_manifest()["files"][key])
    if str(Path(actual).resolve()) != expected[1]:
        raise ValueError("Actual statement targets a different mounted file")
    return lib["apply_execution_write"](expected, key, value, append, result)


def transfer_checked(left, right, action):
    files = _manifest()["files"]
    return _file_lib()["apply_execution_transfer"](
        ast.literal_eval(files[left]), ast.literal_eval(files[right]), left, right, action
    )


def script_checked(key, filename, body=None):
    lib = _file_lib()
    target, identity, checksum = _manifest()["scripts"][key]
    if body is None:
        return lib["verify_execution_script"](filename, target, tuple(identity), checksum)
    return lib["run_execution_script"](body, target, tuple(identity), checksum)


@contextmanager
def _directory(path, parent):
    if os.name == "nt":
        # Only the host-side scanner runs on Windows. The guest runs on Linux.
        from agent.runtime.approved_file_write import _windows_directory

        with _windows_directory(path):
            yield None
    else:
        name = path if parent is None else path.name
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            yield fd
        finally:
            os.close(fd)


def _windows_guest_mode(fd):
    """Read WSL's $LXMOD on the very file being hashed, before the closing fstat."""
    if sys.platform != "win32":
        raise OSError("Mounted WSL file metadata requires a Windows host")
    import ctypes
    import msvcrt
    import struct

    # Ask only for $LXMOD. For an absent attribute NTFS returns that name
    # with an empty value. An unreadable or malformed attribute is not absence.
    query = struct.pack("<IB7s", 0, 6, b"$LXMOD")
    result = ctypes.create_string_buffer(19)
    status = (ctypes.c_size_t * 2)()
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
    code = ctypes.windll.ntdll.NtQueryEaFile(handle, status, result, len(result), 1, query, len(query), None, 1)
    if code or status[1] not in (15, 19):
        raise ValueError("Cannot read mounted file mode")
    data = result.raw[:status[1]]
    if data[:15] != struct.pack("<IBBH7s", 0, 0, 6, len(data) - 15, b"$LXMOD"):
        raise ValueError("Invalid mounted file mode")
    if len(data) == 15:
        # With no Linux metadata the default drive mount projects execute.
        # The guest still checks the actual bit and rejects other projections.
        return None
    mode = int.from_bytes(data[15:], "little")
    if not stat.S_ISREG(mode):
        raise ValueError("Mounted file type differs from Windows")
    return mode


def tree_snapshot(root, *, git, exclude=()):
    """Bound names and file bytes on both sides of Docker Desktop's inode boundary."""
    portable, local = hashlib.sha256(), hashlib.sha256()
    windows_drive = os.name == "nt" and root.drive.endswith(":")
    names = []
    count = size = 0

    def walk(folder, directory):
        nonlocal count, size
        with os.scandir(folder if directory is None else directory) as it:
            entries = []
            for entry in it:
                count += 1
                if count > 8192:
                    raise ValueError("Tree exceeds the 8,192-entry approval limit")
                entries.append(entry)
        for entry in sorted(entries, key=lambda e: e.name):
            path = folder / entry.name
            at = path if directory is None else entry.name
            name = path.relative_to(root).as_posix()
            if name in exclude:
                continue
            if git and (
                name.startswith(".git/")
                and name
                not in {
                    ".git/HEAD",
                    ".git/config",
                    ".git/index",
                    ".git/packed-refs",
                    ".git/refs",
                    ".git/info",
                    ".git/info/exclude",
                    ".git/info/sparse-checkout",
                }
                and not name.startswith(".git/sharedindex.")
                and not name.startswith(".git/refs/")
            ):
                continue
            info = os.stat(at, dir_fd=directory, follow_symlinks=False)
            portable.update(os.fsencode(name) + b"\0")
            local.update(repr((name, info.st_dev, info.st_ino)).encode("utf-8", "surrogatepass"))
            if stat.S_ISDIR(info.st_mode):
                portable.update(b"D")
                with _directory(path, directory) as child:
                    if child is not None and not os.path.samestat(os.fstat(child), info):
                        raise ValueError("Directory changed while checking the tree")
                    walk(path, child)
            elif stat.S_ISLNK(info.st_mode):
                portable.update(b"L" + os.fsencode(os.readlink(at, dir_fd=directory)) + b"\0")
                names.append(name)
            elif stat.S_ISREG(info.st_mode):
                size += info.st_size
                if size > 32 * 1024 * 1024:
                    raise ValueError("Tree exceeds the 32 MiB approval limit")
                fd = os.open(
                    at, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=directory
                )
                with os.fdopen(fd, "rb") as f:
                    opened = os.fstat(fd)
                    if (opened.st_dev, opened.st_ino, opened.st_size) != (info.st_dev, info.st_ino, info.st_size):
                        raise ValueError("Tree changed while checking files")
                    content = hashlib.sha256()
                    remaining = info.st_size
                    while remaining:
                        block = f.read(min(65536, remaining))
                        if not block:
                            raise ValueError("Tree file changed")
                        remaining -= len(block)
                        content.update(block)
                    mode = _windows_guest_mode(fd) if windows_drive else info.st_mode
                    after = os.fstat(fd)
                    if os.name == "nt":
                        from agent.runtime.approved_file_write import _windows_read_stable

                        if not _windows_read_stable(at, info, opened, after):
                            raise ValueError("Tree changed while checking files")
                        local.update(repr((opened.st_ctime_ns, opened.st_mtime_ns, mode)).encode())
                    elif after.st_ctime_ns != opened.st_ctime_ns or opened.st_ctime_ns != info.st_ctime_ns:
                        raise ValueError("Tree changed while checking files")
                executable = mode is None or bool(mode & 0o111)
                portable.update(b"F" + content.digest() + bytes([executable]))
                local.update(repr((info.st_ctime_ns, info.st_mode)).encode())
                names.append(name)
            else:
                raise ValueError("Cannot bind a special file in a bulk operation")

    with ExitStack() as handles:
        directory = None
        for component in (*reversed(root.parents), root):
            directory = handles.enter_context(_directory(component, directory))
        walk(root, directory)
    return portable.hexdigest(), local.hexdigest(), names


def verify_trees(trees, keys):
    for directory in keys:
        git, stamp, exclude = trees[directory]
        if tree_snapshot(Path(directory), git=git, exclude=exclude)[0] != stamp:
            raise ValueError("Mounted tree changed before the bulk operation")


def recheck_trees(keys):
    verify_trees(_manifest()["trees"], keys)


def _verify_mounts(roots, writable, rows, *, native, readonly_git=False):
    # The Native launcher starts from --clearenv and verifies its bound
    # descriptors before the worker starts. Never accept pins from the tool
    # request, and never promote these ancestors to approved path or Git roots.
    expected = os.environ.pop("ASTRA_NATIVE_PARENT_MOUNTS", None) if native else None
    for claimed in roots:
        exact = [flags for p, flags in rows if p == claimed]
        if len(exact) != 1 or ("rw" in exact[0]) != writable:
            raise RuntimeError("Guest mount point or access mode differs from approval")
    # A writable Docker workspace can have exactly one host-declared
    # read-only Git overlay. It is never an extra approved workspace.
    if readonly_git and (native or not writable or len(roots) != 1):
        raise RuntimeError("Unexpected Git mount declaration")
    metadata = roots[0] / ".git" if readonly_git else None
    parents = []
    seen = set()
    for path, flags in rows:
        if path in roots or not any(path.is_relative_to(root) for root in roots):
            continue
        if path in seen:
            raise RuntimeError("Nested mounts differ from the verified layout")
        seen.add(path)
        if path == metadata and "ro" in flags and "rw" not in flags:
            continue
        if native and "ro" in flags:
            continue
        if not expected or not writable or "rw" not in flags:
            raise RuntimeError("Unexpected nested mount in the approved guest workspace")
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path:
            raise RuntimeError("Native parent mount changed")
        parents.append((str(path), info.st_dev, info.st_ino))
    if metadata is not None and metadata not in seen:
        raise RuntimeError("Missing read-only Git metadata mount")
    if expected is not None and hashlib.sha256(json.dumps(sorted(parents)).encode()).hexdigest() != expected:
        raise RuntimeError("Native parent mounts differ from the verified layout")


def prepare_mount(spec, directory, pins, *, native=False):
    if sys.platform == "win32":
        raise RuntimeError("Mount verification must run inside the Linux guest")
    root = Path(spec["mount"])
    if spec.get("git") and any(
        os.environ.get(k) for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    ):
        raise ValueError("Cannot bind a Git worktree overridden by the container environment")
    roots = [Path(p) for p in spec.get("mounts", [str(root)])] if native else [root]
    # mountinfo escapes whitespace even though the actual mounted path contains literal spaces.
    with open("/proc/self/mountinfo", encoding="utf-8") as stream:
        rows = [
            (Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), parts[4])), parts[5].split(","))
            for line in stream
            if (parts := line.split())
        ]
    _verify_mounts(roots, spec["writable"], rows, native=native, readonly_git=spec.get("readonly_git") is True)
    for raw, (expected, recursive) in spec["paths"].items():
        dest = Path(raw).resolve()
        if expected is not None:
            matches = str(dest) == expected
        else:
            matches = not any(dest.is_relative_to(r) or recursive and r.is_relative_to(dest) for r in roots)
        if not matches:
            raise RuntimeError("Container target or mount coverage differs from approval")
    for cwd, expected in spec["git_roots"].items():
        try:
            repo = subprocess.run(
                [
                    "/usr/bin/git" if native else "git",
                    "--no-optional-locks",
                    "-c",
                    "core.fsmonitor=false",
                    "-C",
                    cwd,
                    "rev-parse",
                    "--show-toplevel",
                ],
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                timeout=3,
            )
        except FileNotFoundError:
            if native and expected is not None:
                raise ValueError("The approved Git worktree cannot be verified") from None
            continue
        if native and expected is not None and repo.returncode != 0:
            raise ValueError("The approved Git worktree is unavailable in the guest")
        if repo.returncode == 0:
            located = Path(os.fsdecode(repo.stdout.removesuffix(b"\n"))).resolve()
            if (expected is not None or any(located.is_relative_to(r) for r in roots)) and str(located) != expected:
                raise ValueError("Git worktree differs from the approved mount coverage")
    verify_trees(spec["trees"], spec["trees"])
    if not spec["files"] and not spec["scripts"] and not spec["trees"]:
        return
    helper = Path(directory) / "guard.py"
    helper.write_text(spec["helper"])
    helper.with_name("approved.py").write_text(spec["file_library"])
    os.environ["ASTRA_MOUNT_HELPER"] = str(helper)
    lib = _file_lib()
    frozen = {"files": {}, "scripts": {}, "trees": spec["trees"]}
    # Pin the guest descriptors, since inode numbers need not match the host's,
    # and VirtioFS need not preserve an unreferenced guest inode across opens.
    for target in {pair[0] for group in ("files", "scripts") for pair in spec[group].values()}:
        path = Path(target)
        pins.callback(os.close, os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        pins.callback(os.close, fd)
    for raw, (target, checksum) in spec["files"].items():
        name = Path(raw)
        if str(name.resolve()) != target:
            raise ValueError("Mounted target changed")
        bound = lib["BoundFile"].capture(raw, name, Path(target))
        if (bound.before.digest if bound.before else None) != checksum:
            raise ValueError("Mounted file contents changed")
        frozen["files"][raw] = repr(lib["execution_file_version"](bound))
    for raw, (target, checksum) in spec["scripts"].items():
        p = Path(raw)
        if str(p.resolve()) != target:
            raise ValueError("Mounted script target changed")
        info = p.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
            raise ValueError("Cannot verify mounted script")
        identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        lib["verify_execution_script"](raw, target, identity, checksum)
        frozen["scripts"][raw] = [target, identity, checksum]
    helper.with_name("bindings.json").write_text(json.dumps(frozen))


def _linux_executable(path: Path) -> bool:
    if not os.access(path, os.X_OK):
        return False
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK")), "rb") as stream:
            return stat.S_ISREG(os.fstat(stream.fileno()).st_mode) and stream.read(4) == b"\x7fELF"
    except OSError:
        return False


def _wsl_shell_environment(workspace: Path, scratch: Path):
    # Only the user shell gets these aliases. Project executables must not
    # replace the distro Python or Git used by the mount verifier.
    env = os.environ.copy()
    python = Path(sys.executable)
    for name in (".venv-wsl", ".venv"):
        venv = workspace / name
        candidate = venv / "bin" / "python"
        if (venv / "pyvenv.cfg").is_file() and _linux_executable(candidate):
            python = candidate
            env["VIRTUAL_ENV"] = str(venv)
            break
    # Using the original venv executable preserves sys.prefix and packages
    # without putting unrelated, project-controlled programs ahead of /usr/bin.
    # /tmp is private to this invocation. Give command -v a repeatable path
    # unless a granted workspace already occupies that name.
    aliases = Path("/tmp/astra-shell-bin")
    try:
        aliases.mkdir(mode=0o700)
    except FileExistsError:
        aliases = scratch
    for name in ("python", "python3"):
        launcher = aliases / name
        launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(str(python))} "$@"\n', encoding="utf-8")
        launcher.chmod(0o700)
    env["PATH"] = str(aliases) + os.pathsep + env["PATH"]
    return env


def launch(*, native=False):
    request = json.load(sys.stdin)
    with tempfile.TemporaryDirectory(prefix="astra-exec-", dir="/tmp") as directory, ExitStack() as pins:
        prepare_mount(request["checks"], directory, pins, native=native)
        if request["kind"] == "shell":
            command = ["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c"] if native else ["sh", "-c"]
            env = _wsl_shell_environment(Path(request["checks"]["mount"]), Path(directory)) if native else None
            result = subprocess.run([*command, request["program"]], stdin=subprocess.DEVNULL, env=env)
        else:
            argv = [sys.executable, "-I", "-"] if native and request.get("notebook") else [sys.executable, "-"]
            result = subprocess.run(argv, input=request["program"].encode("utf-8"))
        return result.returncode
