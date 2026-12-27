"""Structured failures shared by the model/tool execution boundary."""

import json
from dataclasses import dataclass, field
from typing import Any


OUTPUT_LIMIT_REASONS = frozenset({"length", "max_tokens", "max_output_tokens"})
COMPLETE_TOOL_REASONS = frozenset({"stop", "end_turn", "tool_calls", "function_call"})


class ToolArgumentError(ValueError):
    pass


def parse_tool_arguments(raw: str) -> dict:
    """Never repair malformed input. strict=False accepts literal newlines in strings."""
    try:
        arguments = json.loads(raw, strict=False)
    except json.JSONDecodeError as exc:
        raise ToolArgumentError(f"invalid JSON arguments: {exc.msg} at character {exc.pos}") from None
    if not isinstance(arguments, dict):
        raise ToolArgumentError("tool arguments must be a JSON object")
    return arguments


def validate_tool_call(call: dict, seen_ids: set[str], *, output_limited: bool) -> dict:
    """Check every call in a response before recording or dispatching any of them."""
    if output_limited:
        raise ToolArgumentError("provider truncated the tool batch")
    name, call_id, raw = call.get("name"), call.get("id"), call.get("arguments")
    if not (isinstance(name, str) and name.strip() and isinstance(call_id, str) and call_id.strip()
            and isinstance(raw, str)):
        raise ToolArgumentError("missing tool name, call id, or JSON arguments")
    if call_id in seen_ids:
        raise ToolArgumentError("duplicate tool call id in one response")
    seen_ids.add(call_id)
    return parse_tool_arguments(raw)


@dataclass(frozen=True)
class ToolFailure:
    """A stable, UI-safe error contract for tool-related failures."""

    code: str
    message: str
    retryable: bool
    recovery_hint: str = ""
    tool_name: str = ""
    call_id: str = ""
    partial: bool = False
    duration_ms: int | None = None
    details: dict[str, Any] = field(default_factory=dict)
    artifact_ref: str = ""

    def to_event(self, *, recoverable: bool = True) -> dict[str, Any]:
        event: dict[str, Any] = {
            "type": "error",
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "recoverable": recoverable,
            "recovery_hint": self.recovery_hint,
            "tool_name": self.tool_name,
            "call_id": self.call_id,
            "partial": self.partial,
            "details": dict(self.details),
        }
        if self.duration_ms is not None:
            event["duration_ms"] = self.duration_ms
        if self.artifact_ref:
            event["artifact_ref"] = self.artifact_ref
        return event
