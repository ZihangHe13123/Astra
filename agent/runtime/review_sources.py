"""Host-only evidence for the tool returns in one review snapshot."""

from __future__ import annotations

from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import islice
import hashlib
import os
from pathlib import Path
from typing import Protocol


FILE_READ_TOOLS = frozenset({
    "read_file", "search_files", "search_text", "stat_file", "read_image",
    "read_image_tiles", "inspect_image_metadata",
})


def is_file_read(tool: str, args: dict) -> bool:
    return tool in FILE_READ_TOOLS or (tool == "str_replace_editor" and args.get("command") == "view")


def file_origin(target: Path) -> str:
    """Fingerprint the canonical target attested by the file owner, without storing a new private path."""
    return hashlib.sha256(os.fsencode(target)).hexdigest()


class History(Protocol):
    workspace: str
    messages: list[dict]
    _review_returns: ReturnIndex

    @property
    def session_path(self) -> str: ...

    @property
    def branch_id(self) -> str: ...


@dataclass
class WorkerHistory:
    workspace: str
    messages: list[dict]
    session_path: str
    branch_id: str
    _review_returns: ReturnIndex


@dataclass(frozen=True)
class LocalFact:
    tool: str
    operation: str
    workspace: Path
    target: Path
    exit_code: int | None = None

    def text(self) -> str:
        # Only host-defined categories and the OS exit status are in the disclosure.
        text = f"{self.tool}: {self.operation}"
        return text if self.exit_code is None else f"{text}, exit_code={self.exit_code}"


@dataclass
class Dispatch:
    context: History
    scope: tuple[str, str]
    tool: str
    call_id: str
    fact: LocalFact | None = None
    file_stat: os.stat_result | None = None
    file_page: tuple[int, int, bytes] | None = None
    skill_read: dict | None = None
    skill_task: tuple | None = None


_current: ContextVar[Dispatch | None] = ContextVar("review_dispatch", default=None)
_owner: ContextVar[Dispatch | None] = ContextVar("review_result_owner", default=None)


@contextmanager
def dispatch(context: History, tool: str, call_id: str):
    call = Dispatch(context, (context.session_path, context.branch_id), tool, call_id)
    token = _current.set(call)
    try:
        yield call
    finally:
        _current.reset(token)


def current_context() -> History | None:
    call = _current.get()
    return call.context if call is not None else None


@contextmanager
def executing(tool: str, call_id: str):
    # An inner programmatic tool call cannot certify its caller's stdout.
    call = _current.get()
    owner = call if call and (tool, call_id) == (call.tool, call.call_id) and _owner.get() is not call else None
    token = _owner.set(owner)
    try:
        if owner is not None:
            owner.fact = None
            owner.file_stat = None
            owner.file_page = None
            owner.skill_read = None
        yield
    finally:
        _owner.reset(token)


def skill_dispatch() -> Dispatch | None:
    """Only the real tool owner can bind a skill receipt to a running task."""
    call = _owner.get()
    return call if call and call.skill_task else None


def file_operation(tool: str, operation: str, workspace: Path, target: Path, handle=None) -> None:
    call = _owner.get()
    if not call or call.tool != tool or not target.is_relative_to(workspace):
        return
    try:
        if target.resolve(strict=True) != target:
            return
        if handle is not None:
            observed = os.fstat(handle.fileno())
            if not os.path.samestat(observed, target.stat()):
                return
            call.file_stat = observed
    except (OSError, RuntimeError):
        return
    call.fact = LocalFact(tool, operation, workspace, target)


def record_page(offset: int, data: bytearray) -> None:
    """Pin bytes before line metadata or tool output limits change their representation."""
    call = _owner.get()
    if call and call.tool == "read_file" and call.file_stat and call.call_id.startswith("code:"):
        call.file_page = (offset, len(data), hashlib.sha256(data).digest())


def local_exit(context, result: dict) -> None:
    call = _owner.get()
    code = result.get("exit_code")
    if call and call.tool in {"execute_shell", "execute_python", "notebook_execute"} and type(code) is int:
        namespace = context.namespace()
        if namespace and namespace.cwd and namespace.cwd.is_relative_to(namespace.visible_root):
            call.fact = LocalFact(call.tool, "workspace process", namespace.host_root,
                                  namespace.host_root.joinpath(*namespace.cwd.relative_to(namespace.visible_root).parts), code)


class ReturnIndex:
    """Live message identities only. Saturation or a repeated ID loses eligibility."""

    def __init__(self, messages=()):
        self.recent: deque[tuple[dict, LocalFact]] = deque(maxlen=16)
        self.seen: set[str] = set()
        self.ambiguous: set[str] = set()
        for message in messages:
            if message.get("role") == "tool":
                self.note(message, None)

    def note(self, message: dict, fact: LocalFact | None) -> None:
        identity = message.get("tool_call_id")
        if not isinstance(identity, str) or not 0 < len(identity) <= 256:
            return
        if identity in self.seen:
            self.ambiguous.add(identity)
        elif len(self.seen) < 8192:
            self.seen.add(identity)
            if fact is not None:
                self.recent.append((message, fact))

    def project(self, messages: list[dict], workspace: Path) -> tuple[list[tuple[int, LocalFact]], int]:
        # Filter by source only after fixing the return window. Never read message content.
        recent = ((step, m) for step, m in zip(range(len(messages), 0, -1), reversed(messages))
                  if m.get("role") == "tool")
        window = list(islice(recent, 16))
        counts = Counter(m["tool_call_id"] for _, m in window if isinstance(m.get("tool_call_id"), str))
        facts = {id(message): fact for message, fact in self.recent}
        selected, omitted = [], 0
        for step, message in window:
            fact = facts.get(id(message))
            key = message.get("tool_call_id")
            if (fact is None or fact.workspace != workspace or not isinstance(key, str)
                    or key in self.ambiguous or counts[key] != 1):
                omitted += 1
            elif len(selected) < 4:
                selected.append((step, fact))
        return selected, omitted
