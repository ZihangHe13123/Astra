from __future__ import annotations

import json
from collections.abc import Callable

from ..memory import MemoryStore
from .registry import ToolDef, ToolPrivateResult, ToolRegistry


def register_plan_tools(
    registry: ToolRegistry,
    store: MemoryStore,
    *,
    session_id: Callable[[], str],
) -> None:
    def _plan_update(goal: str, steps: list[dict[str, str]]) -> ToolPrivateResult:
        scope = session_id() or "default"
        if goal == "" and steps == []:
            store.clear_working_plan(scope)
            return ToolPrivateResult(json.dumps({"goal": "", "steps": []}), {"working_plan": {}})
        data = store.replace_working_plan(scope, goal, steps)
        counts = {
            "pending": sum(item["status"] == "pending" for item in data["steps"]),
            "in_progress": sum(item["status"] == "in_progress" for item in data["steps"]),
            "completed": sum(item["status"] == "completed" for item in data["steps"]),
        }
        plan = {"goal": data["goal"], "steps": data["steps"]}
        return ToolPrivateResult(
            json.dumps({**plan, "counts": counts}, ensure_ascii=False),
            {"working_plan": plan if counts["in_progress"] else {}},
        )

    registry.register(ToolDef(
        name="plan_update",
        description=(
            "Replace the complete lightweight implementation plan for this session. "
            "Use 2-12 unique concrete steps. Keep exactly one step in_progress while work remains, "
            "and resend the whole list whenever progress changes. Skip trivial one-step work. "
            "For cancellation or an unrelated task, clear only the plan with goal='' and steps=[]. "
            "Keep the plan when paused."
        ),
        parameters={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "goal": {"type": "string"},
                "steps": {
                    "type": "array", "maxItems": 12,
                    "items": {
                        "type": "object", "additionalProperties": False,
                        "properties": {
                            "text": {"type": "string"},
                            "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                        },
                        "required": ["text", "status"],
                    },
                },
            },
            "required": ["goal", "steps"],
        },
        fn=_plan_update,
        risk="write",
        approval="never",
        group="core",
    ))
