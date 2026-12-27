"""Close a checkpointed tool batch on a writable session without dispatching anything."""
from __future__ import annotations

from typing import TYPE_CHECKING

from agent.ui.session_ownership import SessionLeaseUnavailable, claim_session

if TYPE_CHECKING:
    from .context import AgentContext
    from .task_store import TaskStore


def recover_tool_batch(context: AgentContext, tasks: TaskStore | None, *, mark: bool = False) -> bool:
    """Repair only the opened branch, while holding its session writer lease."""
    if tasks is None or not context.session_path:
        return False
    try:
        lease = claim_session(context.session_path)
    except SessionLeaseUnavailable:
        return False
    if not lease.owns(context.session_path):
        return False
    scope = context.session_scope
    if mark:
        tasks.recover_interrupted(session_id=scope, session_path=context.session_path)
    if not context.messages:
        return False
    run_id = tasks.last_started_task_id(scope)
    task = tasks.get_task(run_id) if run_id else None
    if not task or task["session_id"] != scope or task["status"] != "interrupted":
        return False
    checkpoint = task["checkpoint"]
    if checkpoint.get("phase") != "after_llm":
        return False
    assistant = checkpoint.get("assistant")
    if not isinstance(assistant, dict) or assistant.get("role") != "assistant" or "api_content" in assistant:
        return False
    anchor = context.saved_prefix()
    if anchor["count"] != len(context.messages) or anchor != checkpoint.get("saved_prefix"):
        return False
    calls = assistant.get("tool_calls")
    if not isinstance(calls, list) or not calls:
        return False
    ordered = {}
    for call in calls:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            return False
        key, name = call.get("id"), call["function"].get("name")
        if not isinstance(key, str) or not key or key in ordered or not isinstance(name, str) or not name:
            return False
        ordered[key] = name

    from .react import DIRECT_TOOL_RESULT, ReActAgent

    # Call IDs may be reused in another model response. Never associate a
    # previous batch's steps by name, argument equality or completion order.
    steps = task["steps"]
    last_llm = max((s["ordinal"] for s in steps if s["kind"] == "llm"), default=0)
    current = [s for s in steps if s["kind"] == "tool" and s["ordinal"] > last_llm]
    by_call = {s["model_call_id"]: s for s in current if s["model_call_id"]}
    legacy = {s["name"] for s in current if not s["model_call_id"]}
    results = []
    for key, name in ordered.items():
        step = by_call.get(key)
        receipt = {}
        if step and step["status"] in ("completed", "failed") and isinstance(step["output"], dict):
            event = step["output"]
        else:
            # No claim means no dispatch. An old random claim with no model
            # ID cannot prove that any particular call was safe to repeat.
            started = step["status"] != "not_started" if step else name in legacy
            event = ReActAgent._interrupted_tool_event(
                {"name": name, "id": key}, started=started, reason="Astra was closed",
            )
        if event.get("_return_direct") and not event.get("error"):
            text = DIRECT_TOOL_RESULT
        else:
            text = ReActAgent._tool_result_context(event, receipt=receipt)
        results.append((key, text, receipt))

    context.add_assistant_raw(assistant)
    for key, text, receipt in results:
        context.add_tool(key, text)
        if receipt:
            context.messages[-1]["_tool_receipt"] = receipt
    context.save()
    return True
