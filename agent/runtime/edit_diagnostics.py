"""Turn-local type feedback for successful, checkpointed source edits."""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import os
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .project_trust import ProjectTrust
from .type_checkers import Diagnostic, FileEdit, check_versions
from .workspace_file import open_regular_file

logger = logging.getLogger(__name__)
MAX_BYTES = 256 * 1024
CHECK_SECONDS = 10
_LANGUAGES = {".py": "python", ".pyi": "python", ".pyw": "python", ".ts": "typescript", ".tsx": "typescript",
              ".mts": "typescript", ".cts": "typescript"}


def new_errors(edit: FileEdit, before: list[Diagnostic], after: list[Diagnostic]) -> list[Diagnostic]:
    if not before:
        return after
    # Align old error locations, including unchanged lines shifted by an insertion.
    # Use counts so a second occurrence of the same error is still new.
    old_lines, new_lines = edit.before.splitlines(), edit.after.splitlines()
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
    mapped = {}
    for tag, i, j, k, l in matcher.get_opcodes():
        if tag == "equal" or (tag == "replace" and j - i == l - k):
            mapped.update((n + 1, k + n - i + 1) for n in range(i, j))
    old = Counter()
    for issue in before:
        line = mapped.get(issue.line)
        if line is None:
            continue
        column = issue.column
        left, right = old_lines[issue.line - 1], new_lines[line - 1]
        if left != right:
            # Protocol offsets count UTF-16 code units. Retain the diagnostic only if its
            # original span start still corresponds to the same text on the edited line.
            start = len(left.encode("utf-16-le")[:2 * (column - 1)].decode("utf-16-le", errors="ignore"))
            blocks = difflib.SequenceMatcher(None, left, right).get_matching_blocks()
            match = next((b for b in blocks if b.a <= start < b.a + b.size), None)
            if match is None:
                continue
            column = len(right[:match.b + start - match.a].encode("utf-16-le")) // 2 + 1
        old[line, column, issue.code, issue.message] += 1
    result = []
    for issue in after:
        key = (issue.line, issue.column, issue.code, issue.message)
        if old[key]:
            old[key] -= 1
        else:
            result.append(issue)
    return result


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verified_versions(edits: list[FileEdit]) -> dict | None:
    versions = {}
    try:
        for edit in edits:
            if edit.digest is None:
                if os.path.lexists(edit.path):
                    return None
                versions[str(edit.path)] = None
                continue
            with open_regular_file(edit.path) as source:
                before = os.fstat(source.fileno())
                if (before.st_size > MAX_BYTES or hashlib.sha256(source.read(MAX_BYTES + 1)).hexdigest() != edit.digest
                        or _stamp(before) != _stamp(os.fstat(source.fileno()))):
                    return None
                versions[str(edit.path)] = _stamp(before)
    except (ValueError, OSError, RuntimeError):
        return None
    return versions


def current_notes(messages: list[dict] | None) -> dict[str, str]:
    """Recheck identity at prompt projection, including rebuilds after asynchronous compaction."""
    notes = {}
    for message in messages or []:
        if message.get("role") != "tool" or not message.get("file_versions"):
            continue
        try:
            if all((not os.path.lexists(path)) if stamp is None else _stamp(os.lstat(path)) == stamp
                   for path, stamp in message["file_versions"].items()):
                notes[message["tool_call_id"]] = message["content"]
        except OSError:
            continue
    return notes


def _project(path: Path, workspace: Path, language: str) -> Path:
    markers = ("pyrightconfig.json", "pyproject.toml") if language == "python" else ("tsconfig.json", "jsconfig.json")
    for directory in path.parents:
        if directory == workspace or not directory.is_relative_to(workspace):
            break
        if any((directory / name).is_file() for name in markers):
            return directory
    return workspace


class EditDiagnostics:
    def __init__(self):
        self.pending: dict[asyncio.Task, tuple[str, list[FileEdit]]] = {}
        self.latest: dict[Path, FileEdit] = {}
        self.slots = asyncio.Semaphore(2)

    def schedule(self, workspace: Path, edits: list[FileEdit]) -> None:
        if not edits:
            return
        for edit in edits:
            self.latest[edit.path] = edit
        for task, (_, older) in self.pending.items():
            if all(self.latest[e.path] is not e for e in older):
                task.cancel()
        groups: dict[tuple[str, Path], list[FileEdit]] = {}
        for edit in edits:
            language = _LANGUAGES[edit.path.suffix.lower()]
            groups.setdefault((language, _project(edit.path, workspace, language)), []).append(edit)
        for (language, root), group in groups.items():
            running = sum(not t.done() and not t.cancelling() for t in self.pending)
            if len(group) > 12 or running >= 16 or not any(e.digest for e in group):
                continue
            task = asyncio.create_task(self._run(language, root, workspace, group))
            self.pending[task] = (_CALL.get(), group)

    async def _run(self, language: str, root: Path, workspace: Path, edits: list[FileEdit]) -> list[dict]:
        try:
            async with asyncio.timeout(CHECK_SECONDS), self.slots:
                checked = await check_versions(language, root, workspace, edits)
                if checked is None:
                    return []
                before, after = checked
                findings = []
                for edit in edits:
                    if edit.digest:
                        introduced = await asyncio.to_thread(new_errors, edit, before[edit.path], after[edit.path])
                        for d in introduced[:12]:
                            findings.append({"path": edit.path.relative_to(workspace).as_posix(), "line": d.line,
                                             "column": d.column, "code": d.code, "message": d.message[:400]})
                return findings
        except Exception as exc:
            logger.debug("Edit type diagnostics unavailable for %s (%s)", language, type(exc).__name__)
            return []

    async def feedback(self) -> list[dict]:
        if not self.pending:
            return []
        done, _ = await asyncio.wait(tuple(self.pending), timeout=CHECK_SECONDS)
        findings: dict[str, list[dict]] = {}
        guards: dict[str, dict] = {}
        for task in list(self.pending):
            if task not in done:
                continue
            call_id, edits = self.pending.pop(task)
            if task.cancelled() or not (result := task.result()):
                continue
            # A result can depend on every overlay in its multi-file patch.
            if (all(self.latest[e.path] is e for e in edits)
                    and (versions := await asyncio.to_thread(_verified_versions, edits)) is not None
                    and all(self.latest[e.path] is e for e in edits)):
                findings.setdefault(call_id, []).extend(result)
                guards.setdefault(call_id, {}).update(versions)
        if not self.pending:
            self.latest.clear()
        if not findings:
            return []
        return [{"role": "tool", "tool_call_id": call_id, "file_versions": guards[call_id], "content": "[New type errors in this edit]\n"
                 + json.dumps(items[:16], ensure_ascii=False)} for call_id, items in findings.items()]

    async def close(self) -> None:
        for task in self.pending:
            task.cancel()
        if self.pending:
            await asyncio.gather(*self.pending, return_exceptions=True)
        self.pending.clear()
        self.latest.clear()


_CURRENT: ContextVar[EditDiagnostics | None] = ContextVar("astra_edit_diagnostics", default=None)
_CALL: ContextVar[str] = ContextVar("astra_edit_diagnostic_call", default="")


@contextmanager
def edit_scope(feedback: EditDiagnostics | None, call_id: str) -> Iterator[None]:
    token = _CURRENT.set(feedback)
    call = _CALL.set(call_id)
    try:
        yield
    finally:
        _CALL.reset(call)
        _CURRENT.reset(token)


def active_feedback(workspace: Path) -> EditDiagnostics | None:
    feedback = _CURRENT.get()
    if feedback is None or os.getenv("ASTRA_EDIT_DIAGNOSTICS", "").lower() in {"0", "false", "off"}:
        return None
    try:
        return feedback if ProjectTrust.for_path(workspace).trusted else None
    except (OSError, RuntimeError):
        return None


def snapshot(path: Path, before: bytes, after: bytes, digest: str) -> FileEdit | None:
    if path.suffix.lower() not in _LANGUAGES or max(len(before), len(after)) > MAX_BYTES or before == after:
        return None
    try:
        return FileEdit(path, before.decode("utf-8-sig"), after.decode("utf-8-sig"), digest or None)
    except UnicodeError:
        return None
