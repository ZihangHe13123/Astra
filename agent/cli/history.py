"""Restore terminal tool details from the active conversation and saved results."""

import math
import re
from collections import defaultdict, deque


# Any status other than "error" belongs to a call that returned its text
# normally: success, or an execution state such as failed, timed_out or running.
_RESULT_HEADER = re.compile(r"^\[Tool result: ([^\n|]+) \| status: ([a-z_]+)\]\n")
_RESULT_END = "\n[End tool result. Continue the current user request from this result; do not restart from assumptions made before the tool call.]"
# Model-facing notices the result envelope may add after the tool's own text.
_RESULT_NOTICES = re.compile(r"(?:\n(?:Repeated call|Repeat limit|Result completeness): [^\n]*)+\Z")


def history_tool_results(messages: list[dict], saved_results: list[dict], limit: int = 100,
                         shown: dict[int, str] | None = None, *, include_batches: bool = False) -> list[dict]:
    """Use durable timing/output when available, or a known saved result envelope.

    Only calls still belonging to this conversation are included. This avoids
    reviving cleared activity or displaying another session's tool results.

    A result carries the arguments its call was saved with, the same text the
    live ``tool_calls`` event sent. ``shown`` gives, by ``id()``, the restored
    conversation's id for each message it shows; with it a result also says
    where it goes: ``after_message`` is the last message shown before it, or ""
    when none is, as a live call takes the place of the last message then.
    For the GUI, keep calls from one assistant response together even when
    several wordless responses share that same display position.
    """
    saved_by_id: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    for order, result in enumerate(saved_results):
        if result.get("id"):
            saved_by_id[str(result["id"])].append((order, result))
    # Each result is answered by the latest call with its id, and follows the last message shown.
    calls: dict[str, tuple[dict, int]] = {}
    asked: dict[int, tuple[dict, int | None]] = {}
    places: dict[int, str] = {}
    place = ""
    for index, message in enumerate(messages):
        if shown is not None and id(message) in shown:
            place = shown[id(message)]
        if message.get("role") == "assistant":
            calls.update((str(call.get("id")), (call["function"], index)) for call in message.get("tool_calls") or []
                         if isinstance(call, dict) and isinstance(call.get("function"), dict))
        elif message.get("role") == "tool":
            asked[id(message)] = calls.get(str(message.get("tool_call_id") or ""), ({}, None))
            places[id(message)] = place
    recent = deque((m for m in messages if m.get("role") == "tool"), maxlen=max(1, limit))
    restored = []
    for message in reversed(recent):
        call_id = str(message.get("tool_call_id") or "")
        content = str(message.get("content") or "")
        header = _RESULT_HEADER.match(content)
        call, batch = asked[id(message)]
        candidates = saved_by_id.get(call_id, [])
        saved_order, saved = candidates.pop() if candidates else (None, None)
        if saved is not None:
            result: dict[str, object] = {key: str(saved.get(key) or "") for key in ("name", "output", "error")}
            duration = saved.get("duration_ms")
            if isinstance(duration, (int, float)) and not isinstance(duration, bool) and math.isfinite(duration) and duration >= 0:
                result["duration_ms"] = duration
            if saved.get("artifact_path"):
                result["artifact_path"] = str(saved["artifact_path"])
            if saved.get("output_truncated"):
                result["output_truncated"] = True
        elif header:
            body = _RESULT_NOTICES.sub("", content[header.end():].removesuffix(_RESULT_END))
            failed = header[2] == "error"
            result = {"name": header[1], "output": "" if failed else body, "error": body if failed else ""}
        elif content == "[Atomic interaction committed successfully.]" and call.get("name"):
            result = {"name": call["name"], "output": content, "error": ""}
        else:
            # Older arbitrary tool text has no reliable completion status.
            continue
        if result["name"]:
            if call_id:
                result["call_id"] = call_id
            arguments = call.get("arguments")
            if isinstance(arguments, (str, dict)) and arguments:
                result["arguments"] = arguments
            if shown is not None:
                result["after_message"] = places[id(message)]
            if include_batches and batch is not None:
                result["batch_id"] = f"history:{batch}"
            restored.append((saved_order, result))
    # Parallel calls are appended to conversation history in call order, while
    # LAST follows their actual completion order whenever the journal has it.
    if all(order is not None for order, _ in restored):
        restored.sort(key=lambda item: item[0])
    else:
        restored.reverse()
    return [result for _, result in restored]
