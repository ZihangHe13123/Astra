"""The personal thread's tool for its work items (agent/runtime/work_items.py)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from agent.runtime.async_io import durable_io
from agent.runtime.tools.peers import register_handoff_tool
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.runtime.work_items import OPEN, WorkItemError, WorkItems


def register_work_items_tool(tools: ToolRegistry, items: WorkItems, *, requester: Callable[[], str],
                             changed: Callable[[], Awaitable[None]]) -> None:
    """``requester`` is this thread's peer_id; ``changed`` runs after each change, to refresh what the window shows."""

    async def work_items(action: str, item_id: str = "", title: str = "", goal: str = "", progress: str = "",
                         waiting: str | None = None, deliverables: list[str] | None = None, outcome: str = "") -> str:
        try:
            if action == "list":
                # An ended item's id goes on from there. The result says so when there is more: the schema stays as it
                # is, so a conversation that began before this can do it too.
                past = item_id and (await durable_io(items.get, item_id))["state"] != OPEN
                view = await durable_io(items.closed, item_id) if past else await durable_io(items.overview, requester())
                if view["earlier"]:
                    view["note"] = (f"{view['earlier']} more ended before these. To see them, list with item_id="
                                    f"{view['closed'][-1]['item_id']}, which goes on from that one back.")
                return json.dumps(view, ensure_ascii=False)
            if action == "save":
                # An empty field means it was not given; only waiting is something to clear.
                item = await durable_io(items.save, item_id, title=title or None, goal=goal or None, progress=progress or None,
                                        waiting=waiting, deliverables=deliverables or None)
            elif action == "close":
                item = await durable_io(items.close, item_id, outcome, progress)
            else:
                raise WorkItemError("action must be list, save or close.")
        except WorkItemError as exc:
            raise ValueError(str(exc)) from None
        await changed()
        return json.dumps(item, ensure_ascii=False)

    register_handoff_tool(tools, ToolDef(
        name="work_items",
        description=(
            "The list of what is being pursued for the user, kept across restarts and fresh starts of this thread; the user "
            "sees it beside the conversation. Save an item for a matter that outlives this turn: handed to another "
            "conversation, done over several days, waiting for the user, or done elsewhere (Codex, Claude Code, a person) and "
            "to be followed up. One item per matter, not per step; nothing for what is answered right away, for a reminder "
            "(jobs) or for a fact to remember (memory). A task sent with peer_send and the item's id shows its live state "
            "here. List them when the user asks how things stand or comes back to a matter. Keep an item true: when "
            "something changes, save it; close it as done once its goal is met and checked, or as dropped."),
        parameters={"type": "object", "additionalProperties": False, "properties": {
            "action": {"type": "string", "enum": ["list", "save", "close"],
                       "description": "save starts an item (title needed), or with item_id changes the fields you give."},
            "item_id": {"type": "string", "maxLength": 40},
            "title": {"type": "string", "maxLength": 120, "description": "The matter in a few words, in the user's language."},
            "goal": {"type": "string", "maxLength": 4000, "description": "What done means, so that it can be checked."},
            "progress": {"type": "string", "maxLength": 4000,
                         "description": "Where it stands, in a sentence or two. Replaces the earlier text."},
            "waiting": {"type": "string", "maxLength": 4000,
                        "description": "What is needed from the user before it can go on. Empty when nothing is, which clears it."},
            "deliverables": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 500},
                             "description": "What came out: file paths, branches, links. Replaces the earlier list."},
            "outcome": {"type": "string", "enum": ["done", "dropped"], "description": "For close."},
        }, "required": ["action"]},
        fn=work_items, risk="write", approval="never", cache_results=False,
    ))
