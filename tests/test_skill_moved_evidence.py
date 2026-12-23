"""The moved conversation keeps its history. Skill evidence stays with its source project."""

import asyncio
import json
import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent.cli.response_versions import ResponseVersions
from agent.runtime import conversation_folder
from agent.runtime.context import AgentContext
from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.session_store import SessionStore
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.skills import register_skill_tools
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from test_backend_workspace import _model
from test_conversation_branches import complete, prepare
from test_conversation_move import answer, card, proposal
from test_session_lifecycle_protocol import send
from test_skill_platform import FILE, NAME, PATCH, call, learn, save, shared as shared

OLD_USER = "private-request-741"
OLD_TOOL = "private-file-496"
NEW_USER = "local-request-842"


@contextmanager
def backend(root, h, stage, folder, script, name="travel", **extra):
    state = root / stage
    state.mkdir()
    env = {
        "ASTRA_UI_SURFACE": "gui", "ASTRA_CONVERSATION_MOVABLE": "1",
        "ASTRA_HOME": str(root / "home"), "AGENT_SESSION_DIR": str(root / "sessions"),
        "AGENT_LEARNING_PATH": str(root / "home-x/learning.db"), "AGENT_SKILLS_PATH": str(h.store.root),
        "ASTRA_TRUSTED_PROJECTS": os.pathsep.join(map(str, (h.x, h.y))),
        "ASTRA_PROJECT_TRUST": "1", "LEARNING_REVIEW_MODE": "review", "AGENT_TOOL_POLICY": "permissive",
        "SANDBOX_WORKDIR": str(folder), **extra,
    }
    model = _model(script)
    try:
        proc, _, seen, wait = _start_question_protocol_backend(
            state, model.server_port, name, workdir=folder, env_overrides=env,
        )
        try:
            event = "gui_ready" if env["ASTRA_UI_SURFACE"] == "gui" else "model_info"
            ready = wait(lambda e: e["type"] in {event, "error"})
            assert ready["type"] == event, ready
            yield proc, seen, wait, ready
        finally:
            _stop_protocol_backend(proc)
    finally:
        model.shutdown()
        model.server_close()


def finish(proc, wait):
    while True:
        event = wait(lambda e: e["type"] in {"tool_approval_request", "error", "done", "message_rejected"})
        if event["type"] != "tool_approval_request":
            assert event["type"] == "done", event
            break
        send(proc, {"type": "tool_approval_response", "request_id": event["request_id"], "decision": "once"})
    status = wait(lambda e: e["type"] == "task_status" and e["task"]["status"] != "running")
    assert status["task"]["status"] == "completed"


@pytest.mark.parametrize("route", ["desktop", "restart", "manual"])
def test_moved_conversation_cannot_relabel_old_sources(shared, tmp_path, route):
    h = shared
    # Exercise both possible ledgers. The desktop question itself takes one of three excerpt slots.
    original, target = (h.x, h.y) if route == "desktop" else (h.y, h.x)
    (original / "private.txt").write_text(OLD_TOOL)
    first = [] if route == "desktop" else [("read_file", {"path": "private.txt"})]
    if route != "manual":
        first.append(("ask_user_question", {"questions": proposal(target)}))
    transfer = {"ASTRA_CONVERSATION_MOVE_FROM": str(original)}
    with backend(tmp_path, h, "initial", original, first) as (proc, _, wait, _):
        send(proc, {"type": "message", "text": OLD_USER, "submission_id": "source"})
        if route != "manual":
            answer(proc, card(wait), selected=["go"])
        finish(proc, wait)
        if route != "manual":
            move = wait(lambda e: e["type"] == "conversation_move")
            transfer["ASTRA_CONVERSATION_MOVE_GUARD"] = json.dumps(move)
    path = tmp_path / "sessions/travel.json"
    old = SessionStore(path).load(readonly=True)["messages"]
    assert OLD_USER in str(old)
    if route != "desktop":
        assert OLD_TOOL in str(old)
    if route == "restart":
        with backend(tmp_path, h, "move", target, first, **transfer) as (_, _, _, ready):
            assert ready["move_id"] == move["move_id"]
        transfer = {}
    # The scripted endpoint indexes by the number of tool results already in the canonical history.
    second = first + [("skill_view", {"name": NAME}), ("skill_manage", dict(PATCH, name=NAME, origin="auto"))]
    with backend(tmp_path, h, "edit", target, second, **transfer) as (proc, seen, wait, ready):
        if route == "desktop":
            assert ready["move_id"] == move["move_id"]
        send(proc, {"type": "message", "text": NEW_USER, "submission_id": "target"})
        finish(proc, wait)
        result, = [e for e in seen if e["type"] == "tool_result" and e["name"] == "skill_manage"]
        assert not result["error"]
        run_id = json.loads(result["output"])["run_id"]
    moved = SessionStore(path).load(readonly=True)
    assert moved["workspace"] == str(target) and moved["messages"][:len(old)] == old
    assert "Revised." in h.store.view(NAME, workspace=target)
    record, = h.learned.history(run_id, workspace=target)
    assert record["source"]["excerpts"] == [{"role": "user", "excerpt": NEW_USER}]
    for text in (learn(h, target, "history"), learn(h, target, "history", run_id)):
        assert NEW_USER in text and OLD_USER not in text and OLD_TOOL not in text
    assert NEW_USER not in learn(h, original, "history", run_id)
    snapshot = call(h.a, "skill_review_snapshot")
    assert OLD_USER not in snapshot and OLD_TOOL not in snapshot
    assert (NEW_USER in snapshot) == (target == h.x)
    h.learned.undo(run_id, workspace=original)
    assert "Step one." in h.store.view(NAME, workspace=target)


@pytest.mark.parametrize("command", ["/retry", "/resume", "continue"])
def test_work_command_does_not_make_an_old_request_new_evidence(shared, tmp_path, command):
    from agent.runtime.task_store import TaskStore
    from test_conversation_folder import _session_command

    h = shared
    with backend(tmp_path, h, "before", h.y, []) as (proc, _, wait, _):
        send(proc, {"type": "message", "text": OLD_USER, "submission_id": "source"})
        finish(proc, wait)
    actions = [("skill_view", {"name": NAME}), ("skill_manage", dict(PATCH, name=NAME, origin="auto"))]
    with backend(tmp_path, h, "after", h.x, actions, name="empty", ASTRA_UI_SURFACE="tui") as (proc, seen, wait, _):
        result = _session_command((proc, None, seen, wait), "/session travel --here")
        assert not result["error"] and "Moved session" in result["output"]
        if command != "/retry":
            scope = SessionStore(tmp_path / "sessions/travel.json").session_scope
            tasks = TaskStore(tmp_path / "after/tasks.db")
            task = tasks.start_run("interrupted", OLD_USER, session_id=scope)
            tasks.checkpoint(task["id"], {"resume_kind": "iteration_budget", "phase": "after_tools"})
            tasks.finish_run(task["id"], "interrupted")
            if command == "/resume":
                command += " " + task["id"]
        if command == "continue":
            send(proc, {"type": "message", "text": command})
        else:
            send(proc, {"type": "command", "cmd": command})
        finish(proc, wait)
    assert "Revised." in h.store.view(NAME, workspace=h.x)
    assert OLD_USER in str(SessionStore(tmp_path / "sessions/travel.json").load(readonly=True)["messages"])
    assert OLD_USER not in learn(h, h.x, "history") + call(h.a, "skill_review_snapshot")


def saved_excerpts(h, context, project, text):
    tools = ToolRegistry()
    register_skill_tools(tools, h.store, workspace=project.resolve, context_getter=lambda: context,
                         session_id=lambda: context.session_scope, learning_getter=lambda: h.learning)
    run_id = save(tools, action="write_file", file_path=FILE, content=text)
    entry, = h.learned.history(run_id, workspace=project)
    return [item["excerpt"] for item in entry["source"]["excerpts"]]


def reopen(path, project, monkeypatch):
    monkeypatch.setenv("SANDBOX_WORKDIR", str(project))
    context = AgentContext()
    context.set_session(str(path))
    assert context.load()
    decision = conversation_folder.decide(path, str(project), here=True)
    conversation_folder.apply_decision(context, decision)
    return context


def test_return_trip_keeps_only_verified_local_sources_including_tools(shared, tmp_path, monkeypatch):
    h = shared
    path = tmp_path / "trip.json"
    subdir = h.x / "src"
    subdir.mkdir()
    monkeypatch.setenv("SANDBOX_WORKDIR", str(subdir))
    context = AgentContext()
    context.set_session(str(path))
    context.add_user(OLD_USER)
    context.add_assistant("", [{"id": "read", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}])
    context.add_tool("read", OLD_TOOL)
    context.add_assistant("Done.")
    context.save()
    original = context.get_prompt()
    assert saved_excerpts(h, reopen(path, h.x, monkeypatch), h.x, "Local") == [OLD_USER, OLD_TOOL]
    away = reopen(path, h.y, monkeypatch)
    assert away.get_prompt() == original
    away.add_user(NEW_USER)
    away.add_assistant("Updated.")
    away.save()
    assert saved_excerpts(h, reopen(path, h.y, monkeypatch), h.y, "Away") == [NEW_USER]
    back = reopen(path, h.x, monkeypatch)
    back.add_user("Back again")
    back.save()
    assert saved_excerpts(h, reopen(path, h.x, monkeypatch), h.x, "Back") == [OLD_TOOL, "Back again"]


@pytest.mark.parametrize("case", ["legacy", "malformed", "rewritten"])
def test_uncertain_sources_never_gain_a_scope_on_read_or_save(shared, tmp_path, monkeypatch, case):
    h = shared
    path = tmp_path / "uncertain.json"
    monkeypatch.setenv("SANDBOX_WORKDIR", str(h.x))
    context = AgentContext()
    context.set_session(str(path))
    context.add_user("First request")
    context.add_assistant("Done.")
    context.save()
    if case == "rewritten":
        context.replace_message_content(0, OLD_USER)
        context.save()
    else:
        header = SessionStore(path).header_path
        data = json.loads(header.read_text())
        if case == "legacy":
            data.pop("skill_evidence", None)
        else:
            data["skill_evidence"] = {"scope": str(h.x)}
        header.write_text(json.dumps(data))
    current = reopen(path, h.x, monkeypatch)
    current.add_user(NEW_USER)
    current.add_user("System notice", provenance="notification")
    for tool in ("session_search", "skill_view", "skill_review_snapshot"):
        current.add_assistant("", [{"id": tool, "type": "function", "function": {"name": tool, "arguments": "{}"}}])
        current.add_tool(tool, "Retrieved history")
    current.save()
    restored = reopen(path, h.x, monkeypatch)
    assert saved_excerpts(h, restored, h.x, "Checked") == [NEW_USER]


def test_sibling_reply_selected_after_move_does_not_inherit_target_scope(shared, tmp_path, monkeypatch):
    h = shared
    path = tmp_path / "siblings.json"
    monkeypatch.setenv("SANDBOX_WORKDIR", str(h.y))
    context = AgentContext()
    context.set_session(str(path))
    context.add_user(OLD_USER)
    context.add_assistant("First reply")
    context.save()
    branches = ConversationBranches(path)
    prepared = prepare(branches, 1)
    original = branches.state()["groups"][0]["selected_version"]
    complete(branches, prepared)
    moved = reopen(path, h.x, monkeypatch)
    moved.save()
    agent = SimpleNamespace(context=moved, reset_conversation=moved.reset)

    async def changed():
        pass

    versions = ResponseVersions(agent, lambda _: None, changed)
    asyncio.run(versions.select({"branch_id": moved.branch_id, "revision": branches.state()["revision"],
                                 "group_id": prepared["group_id"], "version_id": original, "request_id": "choose"}))
    assert moved.workspace == str(h.x) and moved.messages[-1]["content"] == "First reply"
    moved.add_user(NEW_USER)
    moved.save()
    assert OLD_USER in str(moved.messages)
    assert saved_excerpts(h, reopen(path, h.x, monkeypatch), h.x, "Branch update") == [NEW_USER]
