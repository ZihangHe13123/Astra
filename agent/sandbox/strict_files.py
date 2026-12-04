"""Bounded file interchange for strict transactions. Also runs in the trusted image using only stdlib."""

from __future__ import annotations

import base64
import contextlib
import difflib
import hashlib
import json
import os
import stat
import sys
import unicodedata
from pathlib import Path
from typing import TypedDict

MAX_FILES = 256
MAX_FILE = 1024 * 1024
MAX_TOTAL = 8 * MAX_FILE
MAX_ENTRIES = 1024
MAX_WIRE = MAX_TOTAL * 2
MAX_PREVIEW = 16_384


class File(TypedDict):
    data: str
    mode: int


Snapshot = dict[str, File]


def within_directory(path: Path, directory: Path) -> bool:
    """Recognize both a project-controlled name and a target reached through filesystem aliases."""
    absolute = Path(os.path.abspath(path))
    resolved = absolute.resolve()
    if absolute.is_relative_to(directory) or resolved.is_relative_to(directory):
        return True
    try:
        root = directory.stat()
    except FileNotFoundError:
        return False
    # realpath does not canonicalize spelling on case-insensitive APFS. Checking the
    # original ancestors also covers a link situated in the project that points out of it.
    for ancestor in dict.fromkeys((absolute, *absolute.parents, resolved, *resolved.parents)):
        try:
            if os.path.samestat(root, ancestor.stat()):
                return True
        except (FileNotFoundError, NotADirectoryError):
            continue
    return False


def relative_name(value: str, *, source: bool = False) -> str:
    parts = value.split("/")
    if (
        not value
        or len(value.encode()) > 512
        or len(parts) > 16
        or unicodedata.normalize("NFC", value) != value
        or any(c in '\\:<>"|?*' or unicodedata.category(c).startswith("C") for c in value)
    ):
        raise ValueError("unsupported workspace path")
    for part in parts:
        key = part.casefold()
        if (
            key
            in {
                "",
                ".",
                "..",
                ".git",
                ".astra",
                ".ssh",
                ".gnupg",
                ".aws",
                ".sessions",
                "credentials",
                "secrets",
                "id_rsa",
                "id_dsa",
                "id_ecdsa",
                "id_ed25519",
            }
            or key.startswith((".env", "credentials.", "secrets.", "id_rsa.", "id_ed25519."))
            or key.endswith((".pem", ".key", ".p12", ".pfx", ".log"))
            or part.endswith((" ", "."))
            or (source and part.startswith("."))
        ):
            raise ValueError("reserved or sensitive workspace path")
    return value


def _read_at(directory: int, name: str, remaining: int) -> File:
    if sys.platform == "win32":
        raise ValueError("strict snapshot admission requires POSIX no-follow directory handles")
    selected = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(selected.st_mode) or selected.st_nlink != 1 or stat.S_IMODE(selected.st_mode) & ~0o777:
        raise ValueError("only ordinary, unlinked files with standard permissions are supported")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
        initial = os.fstat(stream.fileno())
        if (
            not os.path.samestat(selected, initial)
            or selected.st_ctime_ns != initial.st_ctime_ns
            or selected.st_mode != initial.st_mode
            or initial.st_nlink != 1
        ):
            raise ValueError("file changed before capture")
        limit = min(MAX_FILE, remaining)
        if initial.st_size > limit:
            raise ValueError("snapshot byte limit exceeded")
        data = stream.read(limit + 1)
        end = os.fstat(stream.fileno())
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (
            len(data) != initial.st_size
            or initial.st_mtime_ns != end.st_mtime_ns
            or initial.st_ctime_ns != end.st_ctime_ns
            or initial.st_mode != end.st_mode
            or end.st_nlink != 1
            or not os.path.samestat(end, named)
            or end.st_ctime_ns != named.st_ctime_ns
        ):
            raise ValueError("file changed during capture")
        return {"data": base64.b64encode(data).decode("ascii"), "mode": stat.S_IMODE(initial.st_mode)}


def capture_selected(root: Path, names: list[str], *, identities: dict | None = None) -> Snapshot:
    if sys.platform == "win32":
        raise ValueError("strict snapshot admission requires POSIX no-follow directory handles")
    if not (
        hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
        and {os.open, os.stat} <= os.supports_dir_fd
        and os.stat in os.supports_follow_symlinks
    ):
        raise ValueError("strict snapshot admission requires POSIX no-follow directory handles")
    if len(names) > MAX_FILES:
        raise ValueError("too many input files")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    files: Snapshot = {}
    remaining = MAX_TOTAL
    seen: set[str] = set()
    with contextlib.ExitStack() as root_handles:
        anchor = os.open(root, flags)
        root_handles.callback(os.close, anchor)
        for raw in sorted(names):
            name = relative_name(raw, source=True)
            if name.casefold() in seen:
                raise ValueError("duplicate input path")
            seen.add(name.casefold())
            parts = name.split("/")
            with contextlib.ExitStack() as parents:
                parent = anchor
                anchors = []
                for component in parts[:-1]:
                    child = os.open(component, flags, dir_fd=parent)
                    parents.callback(os.close, child)
                    anchors.append((parent, component, child))
                    parent = child
                identity = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                entry = _read_at(parent, parts[-1], remaining)
                final = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                if (
                    not os.path.samestat(identity, final)
                    or identity.st_ctime_ns != final.st_ctime_ns
                    or any(
                        not os.path.samestat(os.stat(part, dir_fd=fd, follow_symlinks=False), os.fstat(child))
                        for fd, part, child in anchors
                    )
                ):
                    raise ValueError("source path changed during capture")
                if identities is not None:
                    identities[name] = [final.st_dev, final.st_ino, final.st_ctime_ns]
                remaining -= len(base64.b64decode(entry["data"]))
                files[name] = entry
        if not os.path.samestat(os.fstat(anchor), root.stat(follow_symlinks=False)):
            raise ValueError("source workspace changed during capture")
    return files


def _walk(root: Path):
    stack = [root]
    count = 0
    while stack:
        for path in sorted(stack.pop().iterdir()):
            count += 1
            if count > MAX_ENTRIES:
                raise ValueError("workspace entry limit exceeded")
            name = relative_name(path.relative_to(root).as_posix())
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                stack.append(path)
            elif stat.S_ISREG(mode):
                yield name, path
            else:
                raise ValueError("unsupported link or special entry in candidate")


def capture_tree(root: Path) -> Snapshot:
    if sys.platform == "win32":
        raise ValueError("strict snapshot admission requires POSIX no-follow directory handles")
    # The host holds the lease and has verified that no task worker exists.
    files: Snapshot = {}
    remaining = MAX_TOTAL
    for name, path in _walk(root):
        if len(files) >= MAX_FILES:
            raise ValueError("candidate file limit exceeded")
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            entry = _read_at(parent, path.name, remaining)
        finally:
            os.close(parent)
        remaining -= len(base64.b64decode(entry["data"]))
        files[name] = entry
    return files


def manifest(files: Snapshot) -> dict:
    if len(files) > MAX_FILES:
        raise ValueError("candidate file limit exceeded")
    result = {}
    total = 0
    seen = set()
    for name, entry in sorted(files.items()):
        relative_name(name)
        if name.casefold() in seen:
            raise ValueError("ambiguous candidate path")
        seen.add(name.casefold())
        data = base64.b64decode(entry["data"], validate=True)
        total += len(data)
        if (
            len(data) > MAX_FILE
            or total > MAX_TOTAL
            or type(entry["mode"]) is not int
            or not 0 <= entry["mode"] <= 0o777
        ):
            raise ValueError("unsupported candidate size or permissions")
        result[name] = {
            "type": "file",
            "bytes": len(data),
            "mode": entry["mode"],
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    return result


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def changes(before: Snapshot, after: Snapshot) -> list[dict]:
    old, new = manifest(before), manifest(after)
    rows = []
    budget = MAX_PREVIEW
    for path in sorted(old.keys() | new.keys()):
        a, b = old.get(path), new.get(path)
        if a == b:
            continue
        row = {"path": path, "before": a, "after": b, "preview_complete": False}
        row["operation"] = (
            "add" if a is None else "delete" if b is None else "mode" if a["sha256"] == b["sha256"] else "modify"
        )
        left = base64.b64decode(before[path]["data"]) if a else b""
        right = base64.b64decode(after[path]["data"]) if b else b""
        if budget and max(len(left), len(right)) <= MAX_PREVIEW and b"\0" not in left + right:
            try:
                lines = [part.decode("utf-8").splitlines(keepends=True) for part in (left, right)]
                if max(map(len, lines)) <= 400:
                    diff = difflib.unified_diff(*lines, fromfile="before/" + path, tofile="after/" + path)
                    preview = "".join(
                        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in diff
                    )
                    row["preview"] = preview[:budget]
                    row["preview_complete"] = len(preview) <= budget
                    budget -= len(row["preview"])
            except UnicodeDecodeError:
                pass
        rows.append(row)
    return rows


def _file_tool(root: Path, action: str, args: dict) -> str:
    if action == "search_files":
        pattern = args["pattern"]
        if not pattern:
            raise ValueError("a nonempty literal search is required")
        matches = []
        for name, path in _walk(root):
            if path.stat().st_size > MAX_FILE:
                continue
            for i, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                if pattern in line:
                    matches.append(f"{name}:{i}: {line[:160]}")
                    if len(matches) == 50:
                        return "\n".join(matches) + "\n[result limit reached]"
        return "\n".join(matches)
    path = root / relative_name(args["path"])
    if path.resolve() != path or (path.exists() and not path.is_file()):
        raise ValueError("file tools require a regular path within the workspace")
    if action == "write_file":
        text = args["content"]
    else:
        if path.stat().st_size > MAX_FILE:
            raise ValueError("file byte limit exceeded")
        text = path.read_bytes().decode("utf-8")
        if action == "read_file":
            return text
        if action != "edit_file":
            raise ValueError("unknown file operation")
        old = args["old"]
        if not old or text.count(old) != 1:
            raise ValueError("old must match exactly once")
        text = text.replace(old, args["new"], 1)
    data = text.encode()
    if len(data) > MAX_FILE:
        raise ValueError("file byte limit exceeded")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return f"wrote {len(data)} bytes"


def _process_limits() -> dict[str, int]:
    # Read the kernel's cgroup controls in the trusted idle container. A daemon can accept
    # resource flags with warnings when a host has disabled a required controller.
    root = Path("/sys/fs/cgroup")

    def number(path: Path) -> int:
        return int(path.read_text(encoding="ascii").strip())

    try:
        if (root / "cgroup.controllers").is_file():
            quota, period = map(int, (root / "cpu.max").read_text(encoding="ascii").split())
            memory = number(root / "memory.max")
            swap = number(root / "memory.swap.max")
            pids = number(root / "pids.max")
        else:
            groups = {}
            for line in Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines():
                _, controllers, path = line.split(":", 2)
                for controller in controllers.split(","):
                    groups[controller] = root / controller / path.lstrip("/")
            quota = number(groups["cpu"] / "cpu.cfs_quota_us")
            period = number(groups["cpu"] / "cpu.cfs_period_us")
            memory = number(groups["memory"] / "memory.limit_in_bytes")
            swap = number(groups["memory"] / "memory.memsw.limit_in_bytes") - memory
            pids = number(groups["pids"] / "pids.max")
    except (OSError, ValueError, KeyError) as exc:
        raise ValueError("strict process limits could not be verified on this engine") from exc
    return {"memory_bytes": memory, "swap_bytes": swap, "pids": pids, "cpu_quota": quota, "cpu_period": period}


def main() -> None:
    if sys.platform == "win32":
        raise ValueError("strict snapshot admission requires POSIX no-follow directory handles")
    action = sys.argv[1]
    root = Path("/workspace")
    if action == "snapshot":
        print(json.dumps(capture_tree(root), ensure_ascii=True))
    elif action == "limits":
        print(json.dumps(_process_limits()))
    elif action == "seed":
        files = json.load(sys.stdin)
        manifest(files)
        for name, entry in files.items():
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output:
                output.write(base64.b64decode(entry["data"]))
            target.chmod(entry["mode"])
        work = os.statvfs(root)
        scratch = os.statvfs("/tmp")
        print(
            json.dumps(
                {
                    **_process_limits(),
                    "workspace_bytes": work.f_frsize * work.f_blocks,
                    "workspace_inodes": work.f_files,
                    "scratch_bytes": scratch.f_frsize * scratch.f_blocks,
                    "scratch_inodes": scratch.f_files,
                    "uid": os.geteuid(),
                    "root_readonly": bool(os.statvfs("/").f_flag & os.ST_RDONLY),
                }
            )
        )
    else:
        sys.stdout.write(_file_tool(root, action, json.load(sys.stdin)))


if __name__ == "__main__":
    main()
