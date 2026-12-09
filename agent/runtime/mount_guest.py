"""Standard-library checks run inside the very container executing the request."""

import ast
import hashlib
import json
import os
import re
import runpy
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


def tree_snapshot(root, *, git, exclude=()):
    """Bound names and file bytes on both sides of Docker Desktop's inode boundary."""
    portable, local = hashlib.sha256(), hashlib.sha256()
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
                    if os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
                        raise ValueError("Tree changed while checking files")
                portable.update(b"F" + content.digest() + bytes([bool(info.st_mode & 0o111)]))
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
    for claimed in roots:
        exact = [flags for p, flags in rows if p == claimed]
        if len(exact) != 1 or ("rw" in exact[0]) != spec["writable"]:
            raise RuntimeError("Guest mount point or access mode differs from approval")
        if any(
            p != claimed and p.is_relative_to(claimed) and (not native or p not in roots and "ro" not in flags)
            for p, flags in rows
        ):
            raise RuntimeError("Unexpected nested mount in the approved guest workspace")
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


def launch(*, native=False):
    request = json.load(sys.stdin)
    with tempfile.TemporaryDirectory(prefix="astra-exec-", dir="/tmp") as directory, ExitStack() as pins:
        prepare_mount(request["checks"], directory, pins, native=native)
        if request["kind"] == "shell":
            command = ["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c"] if native else ["sh", "-c"]
            result = subprocess.run([*command, request["program"]], stdin=subprocess.DEVNULL)
        else:
            argv = [sys.executable, "-I", "-"] if native and request.get("notebook") else [sys.executable, "-"]
            result = subprocess.run(argv, input=request["program"].encode("utf-8"))
        return result.returncode
