"""Parse and apply a small, deterministic multi-file patch protocol."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tempfile
import uuid
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import Callable


class PatchError(ValueError):
    pass


class PatchFormatError(PatchError):
    """The patch text itself is malformed; no file was consulted."""


@dataclass(frozen=True)
class PatchHunk:
    lines: tuple[str, ...]


@dataclass(frozen=True)
class PatchOperation:
    kind: str
    path: str
    content: str = ""
    hunks: tuple[PatchHunk, ...] = field(default_factory=tuple)


def _safe_relative_path(raw: str) -> str:
    value = raw.strip().replace("\\", "/")
    candidate = Path(value)
    if not value or candidate.is_absolute() or any(part == ".." for part in candidate.parts):
        raise PatchError(f"patch paths must be workspace-relative without '..': {raw}")
    return value


def _normalize_patch_format(patch: str) -> str:
    """Validate the single patch protocol exposed by the tool.

    A previous best-effort unified-diff converter silently misparsed
    ``diff --git`` headers and ``/dev/null`` add/delete operations. Failing
    early is safer than applying a different operation than the caller asked
    for. The public tool schema documents the supported ``***`` protocol.
    """
    if patch.startswith("*** Begin Patch"):
        return patch
    raise PatchFormatError(
        "apply_patch accepts the Codex-style '*** Begin Patch' protocol, "
        "not standard unified diff; convert ---/+++ headers to "
        "*** Add File, *** Update File, or *** Delete File directives"
    )


def parse_patch(patch: str) -> list[PatchOperation]:
    patch = _normalize_patch_format(patch)
    lines = patch.replace("\r\n", "\n").split("\n")
    if not lines or lines[0] != "*** Begin Patch":
        raise PatchFormatError("patch must start with '*** Begin Patch'")
    if lines[-1] == "":
        lines.pop()
    if not lines or lines[-1] != "*** End Patch":
        raise PatchFormatError("patch must end with '*** End Patch'")

    operations: list[PatchOperation] = []
    index = 1
    while index < len(lines) - 1:
        header = lines[index]
        index += 1
        if header.startswith("*** Add File: "):
            path = _safe_relative_path(header[len("*** Add File: "):])
            added: list[str] = []
            while index < len(lines) - 1 and not lines[index].startswith("*** "):
                line = lines[index]
                if not line.startswith("+"):
                    raise PatchFormatError(f"add-file lines must start with '+': {path}")
                added.append(line[1:])
                index += 1
            operations.append(PatchOperation("add", path, "\n".join(added) + "\n"))
            continue

        if header.startswith("*** Delete File: "):
            path = _safe_relative_path(header[len("*** Delete File: "):])
            operations.append(PatchOperation("delete", path))
            continue

        if header.startswith("*** Update File: "):
            path = _safe_relative_path(header[len("*** Update File: "):])
            hunks: list[PatchHunk] = []
            current: list[str] | None = None
            while index < len(lines) - 1 and not lines[index].startswith("*** "):
                line = lines[index]
                if line.startswith("@@"):
                    if current is not None:
                        hunks.append(PatchHunk(tuple(current)))
                    current = []
                elif line == r"\ No newline at end of file":
                    pass
                elif current is None:
                    raise PatchFormatError(f"update-file content must start with '@@': {path}")
                elif line[:1] in {" ", "+", "-"}:
                    current.append(line)
                else:
                    raise PatchFormatError(f"invalid hunk line for {path}: {line}")
                index += 1
            if current is not None:
                hunks.append(PatchHunk(tuple(current)))
            if not hunks:
                raise PatchFormatError(f"update file has no hunks: {path}")
            operations.append(PatchOperation("update", path, hunks=tuple(hunks)))
            continue

        raise PatchFormatError(f"unknown patch directive: {header}")

    if not operations:
        raise PatchFormatError("patch contains no operations")
    paths = [operation.path for operation in operations]
    if len(paths) != len(set(paths)):
        raise PatchFormatError("each path may appear only once per patch")
    return operations


def patch_summary(operations: list[PatchOperation]) -> dict:
    additions = 0
    deletions = 0
    for operation in operations:
        if operation.kind == "add":
            additions += len(operation.content.splitlines())
        elif operation.kind == "delete":
            deletions += 1
        else:
            for hunk in operation.hunks:
                additions += sum(1 for line in hunk.lines if line.startswith("+"))
                deletions += sum(1 for line in hunk.lines if line.startswith("-"))
    return {
        "files": len(operations),
        "additions": additions,
        "deletions": deletions,
        "paths": [operation.path for operation in operations],
        "operations": [operation.kind for operation in operations],
    }


def _decode_utf8(path: Path) -> tuple[str, bool, str]:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise PatchError(f"file is not valid UTF-8: {path}") from exc
    return text, has_bom, digest


def _match_lines(path: Path, number: int, lines: list[tuple[str, str]], old: list[str]) -> int:
    if not old:
        raise PatchFormatError(f"hunk {number} has no context or removed text: {path}")
    # Pad both ends so the first and last line have the same boundaries as interior lines.
    # Searching again from the next character also finds overlapping copies of the block.
    for tolerant in (False, True):
        haystack = "\n" + "\n".join(body.rstrip() if tolerant else body for body, _ in lines) + "\n"
        needle = "\n" + "\n".join(body.rstrip() if tolerant else body for body in old) + "\n"
        start = haystack.find(needle)
        if not lines or start < 0:
            continue
        if haystack.find(needle, start + 1) >= 0:
            mode = " (whitespace-tolerant)" if tolerant else ""
            raise PatchError(f"hunk {number} matched 2 places or more{mode} in {path}; add more context")
        return haystack.count("\n", 0, start)
    raise PatchError(f"hunk {number} did not match {path}; read the file and regenerate the patch")


def _apply_hunks(path: Path, content: str, hunks: tuple[PatchHunk, ...]) -> str:
    # Only LF and CRLF delimit patch lines. A U+2028 or form feed is ordinary content.
    lines: list[tuple[str, str]] = []
    for row in io.StringIO(content):
        ending = "\r\n" if row.endswith("\r\n") else "\n" if row.endswith("\n") else ""
        lines.append((row.removesuffix(ending), ending))

    for number, hunk in enumerate(hunks, start=1):
        old = [row[1:] for row in hunk.lines if not row.startswith("+")]
        start = cursor = _match_lines(path, number, lines, old)
        end = start + len(old)
        replacement: list[tuple[str, str]] = []
        for context, group in groupby(hunk.lines, key=lambda row: row.startswith(" ")):
            if context:
                for row in group:
                    replacement.append((row[1:], lines[cursor][1]))
                    cursor += 1
                continue

            # Replacements inherit the removed lines' separators. An insertion takes
            # the adjacent style. Context after an insertion retains its own ending.
            changed = list(group)
            added = [row[1:] for row in changed if row.startswith("+")]
            removed = len(changed) - len(added)
            endings = [ending for _, ending in lines[cursor:cursor + removed]]
            nearby = lines[cursor - 1][1] if cursor else lines[0][1]
            if not nearby and cursor > 1:
                nearby = lines[cursor - 2][1]
            default = next((e for e in reversed(endings) if e), nearby or "\n")
            if added and replacement and not replacement[-1][1]:
                # Appending after an unterminated context line moves EOF to the last addition.
                replacement[-1] = (replacement[-1][0], default)
            for i, body in enumerate(added):
                ending = endings[i] if i < len(endings) else default
                replacement.append((body, ending or default))
            cursor += removed
            if added and cursor == len(lines) and not lines[-1][1]:
                replacement[-1] = (replacement[-1][0], "")
        lines[start:end] = replacement
    return "".join(body + ending for body, ending in lines)


def plan_patch(operations: list[PatchOperation], resolve: Callable[[str], Path]) -> list[dict]:
    planned: list[dict] = []
    for operation in operations:
        target = resolve(operation.path)
        if operation.kind == "add":
            if target.exists():
                raise PatchError(f"add target already exists: {target}")
            payload = operation.content.encode("utf-8")
            planned.append({
                "operation": operation,
                "target": target,
                "payload": payload,
                "before_sha256": "",
                "before_mode": None,
            })
            continue
        if not target.exists() or not target.is_file():
            raise PatchError(f"patch target is not a file: {target}")
        content, has_bom, before_sha256 = _decode_utf8(target)
        before_mode = stat.S_IMODE(target.stat().st_mode)
        if operation.kind == "delete":
            planned.append({
                "operation": operation,
                "target": target,
                "payload": None,
                "before_sha256": before_sha256,
                "before_mode": before_mode,
            })
            continue
        updated = _apply_hunks(target, content, operation.hunks)
        payload = updated.encode("utf-8")
        if has_bom:
            payload = b"\xef\xbb\xbf" + payload
        planned.append({
            "operation": operation,
            "target": target,
            "payload": payload,
            "before_sha256": before_sha256,
            "before_mode": before_mode,
        })

    return planned


def apply_patch(
    patch: str,
    resolve: Callable[[str], Path],
    *,
    dry_run: bool = False,
    publish_checked: Callable[[list[dict]], None] | None = None,
) -> str:
    operations = parse_patch(patch)
    planned = plan_patch(operations, resolve)
    summary = patch_summary(operations)
    if dry_run:
        return json.dumps({**summary, "status": "dry_run"}, ensure_ascii=False)

    if publish_checked is None:
        _publish_patch(planned)
    else:
        publish_checked(planned)

    results = []
    for item in planned:
        target = item["target"]
        payload = item["payload"]
        results.append({
            "path": str(target),
            "operation": item["operation"].kind,
            "before_sha256": item["before_sha256"],
            "after_sha256": hashlib.sha256(payload).hexdigest() if payload is not None else "",
            "bytes": len(payload) if payload is not None else 0,
        })
    return json.dumps({**summary, "status": "applied", "results": results}, ensure_ascii=False)


def _publish_patch(planned: list[dict]) -> None:
    for item in planned:
        target = item["target"]
        operation = item["operation"]
        if operation.kind == "add":
            if target.exists():
                raise PatchError(f"add target appeared after preflight: {target}")
            continue
        current_sha256 = hashlib.sha256(target.read_bytes()).hexdigest()
        if (current_sha256 != item["before_sha256"]
                or stat.S_IMODE(target.stat().st_mode) != item["before_mode"]):
            raise PatchError(f"target changed after preflight: {target}")

    staged: list[tuple[dict, Path]] = []
    backups: list[tuple[Path, Path]] = []
    committed_targets: list[Path] = []
    try:
        for item in planned:
            payload = item["payload"]
            if payload is None:
                continue
            target = item["target"]
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target.parent,
                prefix=f".{target.name}.agent-patch-",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            staged.append((item, temporary))
            if item["before_mode"] is not None:
                temporary.chmod(item["before_mode"])

        for item in planned:
            target = item["target"]
            if item["operation"].kind == "add":
                if target.exists():
                    raise PatchError(f"add target appeared after preflight: {target}")
                continue
            if (not target.is_file()
                    or hashlib.sha256(target.read_bytes()).hexdigest() != item["before_sha256"]
                    or stat.S_IMODE(target.stat().st_mode) != item["before_mode"]):
                raise PatchError(f"target changed after preflight: {target}")
            if not target.exists():
                continue
            backup = target.with_name(f".{target.name}.agent-backup-{uuid.uuid4().hex}.tmp")
            os.replace(target, backup)
            backups.append((target, backup))

        for item, temporary in staged:
            target = item["target"]
            os.replace(temporary, target)
            committed_targets.append(target)
    except Exception:
        for target in committed_targets:
            target.unlink(missing_ok=True)
        for target, backup in reversed(backups):
            if backup.exists():
                os.replace(backup, target)
        raise
    finally:
        for _, temporary in staged:
            temporary.unlink(missing_ok=True)

    for _, backup in backups:
        backup.unlink(missing_ok=True)
