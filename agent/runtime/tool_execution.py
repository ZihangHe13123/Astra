"""Execution outcome metadata, independent of text rendering or tool RPC success."""

from __future__ import annotations

import re
from typing import Any


# Match the host's first line only. The following text can itself quote
# an approval receipt and must never supply a decision.
TOOL_RESULT_HEADER = re.compile(
    r"^\[Tool result: (?P<name>[^\n|]+) \| status: (?P<status>[a-z_]+)"
    r"(?P<upstream> \| upstream: unverified)?\]"
    r"(?: \[Approval source: (?P<sources>[a-z_]+(?:, [a-z_]+)*)\])?\n"
)
_APPROVAL_SOURCES = frozenset({
    "human", "auto_model", "auto_rule", "policy", "yolo", "unknown",
    "task_grant", "session_grant", "always_grant", "project_grant",
})


def result_failed(content: object) -> bool:
    """Whether the host recorded that this call failed, was cut short or ended unknown.

    Only its own header line counts. A file that mentions an exception, or a log that quotes
    "error:", is an ordinary result, and so is a look at a process that was still running.
    """
    header = TOOL_RESULT_HEADER.match(content) if isinstance(content, str) else None
    return header is not None and header["status"] not in {"success", "completed", "running"}


def approval_sources(value: object) -> list[str]:
    """Validate the same closed vocabulary in live results and saved receipts."""
    if not isinstance(value, list) or not 0 < len(value) <= len(_APPROVAL_SOURCES):
        return []
    if not all(isinstance(item, str) and item in _APPROVAL_SOURCES for item in value):
        return []
    return list(dict.fromkeys(value))


def execution_metadata(result: dict[str, Any]) -> dict[str, Any]:
    code = result.get("exit_code")
    code = code if type(code) is int else None
    state = result.get("status")
    if result.get("shell_reset") or result.get("stop_outcome") == "unknown":
        state = "unknown"
    elif state in {"starting", "running"}:
        state, code = "running", None
    elif state not in {"cancelled", "interrupted", "timed_out", "unknown"}:
        state = "completed" if code is not None else "unknown"
    metadata = {"status": state, "exit_code": code}
    if result.get("process_id"):
        metadata["process_id"] = str(result["process_id"])
    details = result.get("metadata")
    if isinstance(details, dict) and details.get("pipeline_upstream") == "unverified":
        metadata["pipeline_upstream"] = "unverified"
    return metadata


class ExecutionResult(str):
    """String-compatible result for existing tool and notebook consumers."""

    execution: dict[str, Any]

    def __new__(cls, text: str, result: dict[str, Any] | None = None):
        value = super().__new__(cls, text)
        value.execution = execution_metadata(result or {})
        return value


class ExecutionFailure(RuntimeError):
    def __init__(self, text: str, result: dict[str, Any]):
        super().__init__(text)
        self.execution = execution_metadata(result)


class StateChanged(str):
    """Successful text of a call that visibly changed what it acts on.

    The same call sent again is then a new action on a new state (the next
    click on "load more"), not a stuck repeat, so it does not count toward
    the identical-call limit. A call that changed nothing still counts.
    """

    state_changed = True


class PartialResult(str):
    """Successful text that the tool itself cut short.

    Use it when a tool returns one bounded page, a capped list or a clipped
    view and its text already says how to get the rest. The result envelope
    then stops describing the result as complete.
    """

    partial = True


class OutsideContentResult(str):
    """Tool text with a local receipt used by the same-turn memory approval gate."""

    outside_content: str
    partial: bool

    def __new__(cls, text: str, source: str):
        result = super().__new__(cls, text)
        result.outside_content = source
        result.partial = isinstance(text, PartialResult)
        return result
