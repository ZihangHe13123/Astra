"""The tools a session uses with the other Astra sessions on this computer (agent/runtime/peer_link.py).

The personal thread can do more with them than other sessions: open a conversation in a project, open a
closed one again, tie a task to a work item, and give work to a coding agent outside Astra
(agent/runtime/external_agents.py). Only it is told so.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import wraps

from agent.runtime.external_agents import AGENTS
from agent.runtime.peer_link import PERSONAL_NAME
from agent.runtime.tools.registry import ToolDef, ToolRegistry

_SEND = (
    "Hand work to another Astra session on this computer, or continue a task you share with one. "
    "Without task_id this opens a task for the session named in `to` (name or peer_id from peer_list) "
    "and returns its task_id; that session works on it with its own tools and context, and its replies "
    "arrive here as a new turn. With task_id it sends a follow-up, answers the task's input-required "
    "question, or sends back a result that is not right yet, saying what is missing. "
    "For a task with a version, use that entire version as task_id, including # and the suffix. "
    "Replies can only arrive after this turn ends, so after sending, finish the turn and tell "
    "the user what you asked; do not wait, sleep or poll for the reply. Use it when another session's "
    "work or context helps the user's request; never for thanks or acknowledgements. ")
_SEND_LIMITS = (
    "Limits: at most 8 calls per turn (a further call is not run), 20 messages "
    "per task counting both directions, and 20 new tasks per hour from this session.")
# The personal thread is one conversation with one turn at a time: what it works on itself is what the user waits for.
_SEND_PERSONAL = (
    "This is the user's personal thread, and their next message waits while you work. Keep talk, lookups and small "
    "things of a few steps here. Work in a project belongs to a conversation in that project: changing code, long or "
    "many-step work, or anything the user may want to watch or step into. Give `workspace` instead of `to` to open a "
    "new conversation there for the task, or use `to` or task_id to go on in one that already knows the matter; a "
    "closed one is opened again with its history. Parallel lookups nobody needs to keep suit subagents better. The other "
    "session sees nothing of this thread: say what the goal is, what you already know, what must not be touched, and "
    "how the result will be checked. ")
_PERSONAL_PARAMETERS = {
    "workspace": {"type": "string", "maxLength": 1000,
                  "description": "A project folder (path, or project name as the desktop lists it) to open a new "
                                 "conversation in for this task. Leave `to` and task_id empty."},
    "isolated": {"type": "boolean",
                 "description": "With workspace: work in a separate copy of the project (a Git worktree on its own new "
                                "branch, made from the last commit), so the work does not touch the user's checkout or "
                                "another conversation's. Uncommitted changes are not in the copy, and nothing is merged "
                                "for you. Use it when several conversations change one project, or the user is working in it."},
    "model": {"type": "string", "maxLength": 200,
              "description": "With workspace: the model for the new conversation, as provider::model or a model name; "
                             "with agent, that agent's own name for it, such as opus. Omit to use the user's current choice."},
    "agent": {"type": "string", "enum": list(AGENTS),
              "description": "With workspace: give the task to this coding agent outside Astra (cc: Claude Code, "
                             "antigravity: Google Antigravity, codex: OpenAI Codex CLI), in a separate copy of the project. "
                             "Use this for Codex dispatch, not a shell command. Its provider receives "
                             "the task text and the project's code, and it uses the user's own allowance. Before a new "
                             "task, tell the user its main points and get their agreement; sending work back needs none. "
                             "Leave out anything from mail, chats or memory that the work does not need."},
    "read_only": {"type": "boolean",
                  "description": "For new Codex work only: set true for a read-only review. Otherwise Codex may edit "
                                 "its separate project copy. All follow-ups keep the same access."},
    "item_id": {"type": "string", "maxLength": 40,
                "description": "The work item (work_items) this new task belongs to."},
}


def _outside_channel() -> bool:
    from agent.channels.router import active_channel, active_channel_message
    return not active_channel.get() and active_channel_message.get() is None


def register_handoff_tool(tools: ToolRegistry, tool: ToolDef) -> None:
    """A channel borrows the host's agent but never its mailbox or work items."""
    run = tool.fn
    refusal = f"这件事请到侧栏最上面的 {PERSONAL_NAME} 里说，桌面或手机网页都可以。"

    @wraps(run)
    async def local_only(*args, **kwargs):
        # Existing conversations keep the tool list they were first sent.
        if not _outside_channel():
            raise ValueError(refusal)
        return await run(*args, **kwargs)

    tool.fn = local_only
    tool.discover_when = _outside_channel
    tool.hidden_reason = refusal
    tools.register(tool)


def register_peer_tools(tools: ToolRegistry, *, listing: Callable[..., Awaitable[str]], send: Callable[..., Awaitable[str]],
                        update: Callable[..., Awaitable[str]], personal: bool) -> None:
    register_handoff_tool(tools, ToolDef(
        name="peer_list",
        description=("List the other Astra sessions open on this computer (name, peer_id, idle or busy, workspace), "
                     "this session's open tasks with them, and results you were handed and have not accepted. "
                     "When a version is listed, copy it as task_id for a reply, return or decision. "
                     + ("Also lists conversations closed lately. Give task_id to read a task and its latest report, "
                        "or its version for that specific report. " if personal else "")
                     + "Not a way to wait for a reply: replies arrive as a new turn once this turn ends."),
        parameters={"type": "object", "properties": {
            "task_id": {"type": "string", "maxLength": 200,
                        "description": "A task you gave out, or a specific version to inspect."}
        } if personal else {}}, fn=listing, cache_results=False,
        idempotent=True, parallel_safe=True,
    ))
    register_handoff_tool(tools, ToolDef(
        name="peer_send",
        description=_SEND + (_SEND_PERSONAL if personal else "") + _SEND_LIMITS,
        parameters={"type": "object", "properties": {
            "text": {"type": "string", "maxLength": 20000,
                     "description": "The request, follow-up or answer; at most 20000 characters. Its first line becomes a new task's title."},
            "to": {"type": "string", "maxLength": 200,
                   "description": f"Name or peer_id of {'a' if personal else 'an open'} session from peer_list. "
                                  "Needed to open a task; not read when task_id is given."},
            "task_id": {"type": "string", "maxLength": 200,
                        "description": "A task between this session and another, to continue it. Omit to open a new task."},
            **(_PERSONAL_PARAMETERS if personal else {}),
        }, "required": ["text"]}, fn=send, risk="write", cache_results=False, max_calls_per_turn=8,
    ))
    register_handoff_tool(tools, ToolDef(
        name="peer_task_update",
        description=("Report on a task another Astra session gave this session: working (started, will take a while), "
                     "input-required (text is your question), completed (text is the result), failed (text is the reason) "
                     "or rejected (it should not be done; text says why). The session that asked sets accepted when it has "
                     "checked a result and it holds (text says what was checked and what was not), or canceled to "
                     "withdraw the task. If it has a version, copy the entire version you checked as task_id. "
                     "completed is a claim until it is accepted: the task can still be sent back. "
                     "accepted, failed, rejected and canceled close it. "
                     "Limits: at most 8 calls per turn (a further call is not run), and each "
                     "update counts toward the task's 20 messages."),
        parameters={"type": "object", "properties": {
            "task_id": {"type": "string", "maxLength": 200,
                        "description": "The task's id, from the message that gave it or from peer_list."},
            "state": {"type": "string",
                      "enum": ["working", "input-required", "completed", "failed", "rejected", "accepted", "canceled"],
                      "description": "accepted and canceled can be set only by the session that asked; every other state "
                                     "only by the session given the task."},
            "text": {"type": "string", "maxLength": 20000,
                     "description": "Required for input-required, completed, failed, rejected and accepted; optional for "
                                    "working and canceled. At most 20000 characters."},
        }, "required": ["task_id", "state"]}, fn=update, risk="write", cache_results=False, max_calls_per_turn=8,
    ))
