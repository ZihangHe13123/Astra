"""Temporary desktop backend with a scripted tool request, real history and task storage."""
import json
import os
from contextlib import contextmanager

import pytest

from agent.runtime.session_store import SessionStore
from agent.runtime.tools.user_questions import normalize_questions
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from test_backend_workspace import _model
from test_session_lifecycle_protocol import send


def proposal(target):
    return [{"id": "where", "question": "Change project?", "multi_select": False,
             "options": [{"label": "go", "move_to": str(target)}, {"label": "stay"}]}]


@contextmanager
def desktop(root, *, env=None, repeat=False, bootstrap=None):
    # Windows drops a trailing space from a folder name.
    current, target = root / "source", root / ("new  project" if os.name == "nt" else "new  project ")
    current.mkdir()
    target.mkdir()
    script = [("ask_user_question", {"questions": proposal(target)})]
    if repeat:
        script.append(("ask_user_question", {"questions": [dict(proposal(target)[0], id="again")]}))
    server = _model(script)
    try:
        proc, _, seen, wait = _start_question_protocol_backend(
            root, server.server_port, "move_fixture", workdir=current, bootstrap_code=bootstrap,
            env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_CONVERSATION_MOVABLE": "1",
                           "SANDBOX_WORKDIR": str(current), **(env or {})},
        )
        try:
            wait(lambda e: e["type"] == "model_info")
            gui = (env or {}).get("ASTRA_UI_SURFACE", "gui") == "gui"
            send(proc, {"type": "message", "text": "Choose the project", **({"submission_id": "input_1"} if gui else {})})
            yield proc, seen, wait, target
        finally:
            _stop_protocol_backend(proc)
    finally:
        server.shutdown()
        server.server_close()


def card(wait):
    request = wait(lambda e: e["type"] in {"user_question_request", "done", "error"})
    assert request["type"] == "user_question_request", request
    return request


def answer(proc, request, **value):
    send(proc, {"type": "user_question_response", "request_id": request["request_id"],
                "answers": [{"id": "where", **value}]})


def test_move_follows_saved_turn_and_explicit_choice_only(tmp_path):
    with desktop(tmp_path, repeat=True) as (proc, seen, wait, target):
        request = card(wait)
        assert request["questions"] == proposal(target)
        assert request["from_workspace"] == str(tmp_path / "source")
        send(proc, {"type": "user_question_response", "request_id": request["request_id"], "move_to": str(tmp_path),
                    "answers": [{"id": "where", "selected": ["go"]}]})
        assert wait(lambda e: e["type"] == "user_question_response_rejected")["retryable"]
        answer(proc, request, selected=["go"], move_to=str(tmp_path))
        assert wait(lambda e: e["type"] == "user_question_response_rejected")["retryable"]
        answer(proc, request, selected=["go"])
        answer(proc, request, selected=["go"])
        event = wait(lambda e: e["type"] == "conversation_move")
        assert event["workspace"] == str(target)
        assert event["session"] == request["session_id"] == "move_fixture"
        for key in ("request_id", "move_id", "task_id", "from_workspace", "branch_id"):
            assert event[key] == request[key]
        assert [e["type"] for e in seen if e["type"] in {"user_question_request", "done", "conversation_move"}] == [
            "user_question_request", "done", "conversation_move"]
        assert any(e["type"] == "task_status" and e["task"]["status"] == "completed" for e in seen)
        saved = SessionStore(tmp_path / "sessions/move_fixture.json").load(readonly=True)
        assert saved["workspace"] == request["from_workspace"]
        replies = [m["content"] for m in saved["messages"] if m["role"] == "tool"]
        assert len(replies) == 2 and "after_turn" in replies[0] and "already" in replies[1]
        assert saved["messages"][-1]["role"] == "assistant"
    assert sum(e["type"] == "conversation_move" for e in seen) == 1


def test_path_text_is_preserved(tmp_path):
    path = tmp_path / "two  spaces "
    path.mkdir()
    assert normalize_questions(proposal(path)) == proposal(path)


def test_old_applied_question_schema_refuses_new_field(tmp_path):
    import asyncio
    import copy

    from agent.runtime.react import ReActAgent
    from agent.runtime.tools.registry import ToolRegistry
    from agent.runtime.tools.user_questions import register_user_question_tools

    calls = []

    async def ask(questions):
        calls.append(questions)
        return {"answers": [{"id": "where", "selected": []}]}

    tools = ToolRegistry()
    register_user_question_tools(tools, ask)
    agent = ReActAgent("fixture", object(), tools, system_prompt="test")
    agent.context.guidance_snapshot = {"version": 1}
    agent._available_tool_schemas("", set(), {}, set())
    frozen = agent.context.guidance_snapshot["tools"]["schemas"]
    params = next(t["function"]["parameters"] for t in frozen if t["function"]["name"] == "ask_user_question")
    params["properties"]["questions"]["items"]["properties"]["options"]["items"]["properties"].pop("move_to")
    before = copy.deepcopy(frozen)
    call = {"id": "q", "name": "ask_user_question", "arguments": json.dumps({"questions": proposal(tmp_path)})}
    denied = asyncio.run(agent._execute_tool_call(call))
    assert denied["code"] == "invalid_arguments" and "refresh" in denied["error"] and not calls
    assert agent._available_tool_schemas("", set(), {}, set()) == before
    ordinary = proposal(tmp_path)
    del ordinary[0]["options"][0]["move_to"]
    call["arguments"] = json.dumps({"questions": ordinary})
    assert not asyncio.run(agent._execute_tool_call(call))["error"] and calls == [ordinary]


@pytest.mark.parametrize("variant", ["empty", "relative", "file", "absent", "control", "alias", "repeat", "loop",
                                     "all-move", "multi", "batch", "timed", "optional", "number", "unreadable"])
def test_invalid_project_choices_do_not_open_a_card(tmp_path, variant, monkeypatch):
    import asyncio
    from agent.runtime.conversation_move import Directory, MoveTurn, active_move
    from agent.runtime.tools.registry import ToolRegistry
    from agent.runtime.tools.user_questions import register_user_question_tools
    from agent.runtime.user_questions import UserQuestionBroker

    source, target = tmp_path / "source", tmp_path / "two  spaces"
    source.mkdir()
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(link if variant == "loop" else source if variant == "alias" else target, target_is_directory=True)
    file = tmp_path / "file"
    file.touch()
    offered = proposal(target)
    options = offered[0]["options"]
    args = {"questions": offered}
    if variant == "all-move":
        options[1]["move_to"] = str(tmp_path)
    elif variant == "repeat":
        options.append({"label": "two", "move_to": str(link)})
    elif variant == "batch":
        offered.append({"question": "why?", "id": "second"})
    elif variant == "multi":
        offered[0]["multi_select"] = True
    elif variant in {"timed", "optional"}:
        args["optional"] = True
        if variant == "timed":
            args["mode"] = "timed"
    elif variant != "unreadable":
        options[0]["move_to"] = {"empty": "", "file": str(file), "relative": "./project", "control": str(target)+"\n",
                                 "absent": str(tmp_path/"missing"), "alias": str(link), "loop": str(link), "number": 1}[variant]
    events = []
    broker = UserQuestionBroker(events.append, lambda: True, identity=lambda: {"session_id": "s", "task_id": "t"})
    registry = ToolRegistry()
    register_user_question_tools(registry, broker.ask)
    move = MoveTurn(tmp_path / "s.json", "main", "t", "input", Directory.read(str(source)), lambda: True)
    if variant == "unreadable":
        monkeypatch.setattr("os.access", lambda path, mode: str(path) != str(target))
    token = active_move.set(move)
    try:
        result = asyncio.run(asyncio.wait_for(registry.execute("ask_user_question", args), 2))
        assert result["error"] and not events and not move.decision
    finally:
        active_move.reset(token)


@pytest.mark.parametrize("choice", ["stay", "empty", "custom", "dismiss", "replace"])
def test_no_move_without_live_explicit_choice(tmp_path, choice):
    with desktop(tmp_path) as (proc, seen, wait, target):
        request = card(wait)
        if choice == "dismiss":
            send(proc, {"type": "user_question_cancel", "request_id": request["request_id"]})
        elif choice == "custom":
            answer(proc, request, custom=str(target))
        else:
            if choice == "replace":
                target.rename(tmp_path / "previous")
                target.mkdir()
            answer(proc, request, selected=[] if choice == "empty" else ["go" if choice == "replace" else "stay"])
        wait(lambda e: e["type"] == "task_status" and e["task"]["status"] == "completed")
        send(proc, {"type": "message", "text": "A later task", "submission_id": "later"})
        wait(lambda e: e["type"] == "task_status" and e["task"]["status"] == "completed")
        assert not any(e["type"] == "conversation_move" for e in seen)


@pytest.mark.parametrize("env", [{"ASTRA_PERSONAL_THREAD": "1"}, {"ASTRA_UI_SURFACE": "tui"},
                                 {"ASTRA_UI_SURFACE": "cli"}, {"ASTRA_CONVERSATION_MOVABLE": ""}])
def test_unavailable_entry_points(tmp_path, env):
    with desktop(tmp_path, env=env) as (_, seen, wait, _):
        wait(lambda e: e["type"] == "done")
        assert not any(e["type"] in {"user_question_request", "conversation_move"} for e in seen)
        results = [str(e) for e in seen if e["type"] == "tool_result"]
        hint = "/session move_fixture --here" if env.get("ASTRA_UI_SURFACE") == "tui" else "new work conversation"
        assert any(hint in value for value in results), results


FAIL_TURN = """
import asyncio, os
import agent.cli.backend as backend
from agent.runtime.context import AgentContext
from agent.runtime.react import ReActAgent
from agent.runtime.session_journal import SessionWriteConflict
kind = os.environ['MOVE_FAILURE']
original = ReActAgent._run_react_loop
async def reply(self, *args, **kwargs):
    async for e in original(self, *args, **kwargs):
        if e['type'] == 'done':
            if kind == 'cancel':
                raise asyncio.CancelledError
            if kind == 'exception':
                raise ValueError('test interrupted')
            if kind == 'budget':
                yield {'type':'error','message':'test budget','code':'turn_budget_exhausted'}
        yield e
ReActAgent._run_react_loop = reply
send = backend._send
done = False
def mark(e):
    global done
    if e['type']=='done':
        done = True
    send(e)
backend._send = mark
save = AgentContext.save_async
async def final(self,*args,**kw):
    if done and kind=='conflict':
        from pathlib import Path
        raise SessionWriteConflict(Path(self.session_path), {'messages':[]})
    return await save(self,*args,**kw)
AgentContext.save_async = final
raise SystemExit(backend.run())
"""


@pytest.mark.parametrize(("kind", "status"), [("cancel", "cancelled"), ("exception", "failed"),
                                              ("budget", "interrupted"), ("conflict", "failed")])
def test_done_is_insufficient_for_a_move(tmp_path, kind, status):
    with desktop(tmp_path, env={"MOVE_FAILURE": kind}, bootstrap=FAIL_TURN) as (proc, seen, wait, _):
        request = card(wait)
        answer(proc, request, selected=["go"])
        final = wait(lambda e: e["type"] == "task_status" and e["task"].get("status") != "running")
        assert final["task"]["status"] == status
        if kind == "conflict":
            assert any(e.get("code") == "session_write_conflict" for e in seen)
        assert any(e["type"] == "done" for e in seen)
        send(proc, {"type": "user_question_cancel", "request_id": request["request_id"]})
        wait(lambda e: e["type"] == "user_question_response_rejected")
        assert not any(e["type"] == "conversation_move" for e in seen)


def test_reply_versions_and_history_survive_guarded_startup(tmp_path):
    from agent.runtime.conversation_branches import ConversationBranches
    from agent.runtime.conversation_move import Directory, saved_history
    from agent.runtime.message_source import message_source_ref

    projects = [tmp_path / name for name in ("first", "second")]
    source, target = map(str, projects)
    for folder in projects:
        folder.mkdir()
    path = tmp_path / "sessions" / "versions.json"
    messages = [{"role": "user", "content": "question"}, {"role": "assistant", "content": "first answer"}]
    SessionStore(path).save({"workspace": source, "messages": messages})
    versions = ConversationBranches(path)
    ticket = versions.prepare_retry(message_source_ref(messages[1], 1), branch_id="main", expected_revision=0)
    branch = ticket["candidate_branch_id"]
    alternate = ticket["seed"]
    alternate["messages"].append({"role": "assistant", "content": "alternate answer"})
    SessionStore(path, branch_id=branch).save(alternate)
    versions.finish_candidate(branch)
    before = versions.state()
    stamp = saved_history(path, branch, source)
    guard = {"move_id": "first", "session": "versions", "from_workspace": source, "workspace": target,
             "branch_id": branch, "directory_id": Directory.read(target).identity,
             "source_id": Directory.read(source).identity, "history_id": stamp, "requested": target}
    for index, action in enumerate(("wrong branch", "wrong history", "normal", "repeat", "recover")):
        root = tmp_path / str(index)
        root.mkdir()
        check = dict(guard)
        if action == "wrong branch":
            check["branch_id"] = "main"
        if action == "wrong history":
            check["history_id"] = "0"*64
        if action == "recover":
            check["recover"] = True
        proc, events, seen, wait = _start_question_protocol_backend(root, 9, "versions", workdir=projects[1],
            env_overrides={"ASTRA_UI_SURFACE": "gui", "SANDBOX_WORKDIR": target,
                           "ASTRA_CONVERSATION_MOVABLE": "1", "AGENT_SESSION_DIR": str(path.parent),
                           "ASTRA_CONVERSATION_MOVE_FROM": source if action != "recover" else "",
                           "ASTRA_CONVERSATION_MOVE_GUARD": json.dumps(check)})
        try:
            if action in {"normal", "recover"}:
                assert wait(lambda e: e["type"] == "gui_ready")["move_id"] == "first"
                assert any(e["type"] == "history" and e["branch_id"] == branch for e in seen)
                assert saved_history(path, branch, target) == stamp
                assert versions.state() == before
            else:
                refusal = events.get(timeout=15)
                while refusal["type"] not in {"error", "gui_ready"}:
                    refusal = events.get(timeout=15)
                assert refusal["code"] == "move_expired"
                assert proc.wait(timeout=10) == 1
                assert saved_history(path, branch, target if action == "repeat" else source) == stamp
        finally:
            _stop_protocol_backend(proc)
    assert SessionStore(path, branch_id="main").load(readonly=True)["messages"] == messages


def test_mode_switch_then_return_to_work(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    server = _model([("ask_user_question", {"questions": proposal(target)})])
    try:
        proc, _, seen, wait = _start_question_protocol_backend(
            tmp_path, server.server_port, "work", workdir=source,
            env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_CONVERSATION_MOVABLE": "1",
                           "ASTRA_HOME": str(tmp_path / "state"), "SANDBOX_WORKDIR": str(source)},
        )
        try:
            wait(lambda e: e["type"] == "gui_ready")
            send(proc, {"type": "command", "cmd": "/minimal"})
            wait(lambda e: e["type"] == "mode_info" and e["mode"] == "minimal")
            wait(lambda e: e["type"] == "done")
            send(proc, {"type": "message", "text": "minimal turn", "submission_id": "first"})
            wait(lambda e: e["type"] in {"user_question_request", "done"})
            assert not any(e["type"] == "user_question_request" for e in seen)
            send(proc, {"type": "command", "cmd": "/minimal leave"})
            wait(lambda e: e["type"] == "mode_info" and e["mode"] == "work")
            wait(lambda e: e["type"] == "done")
            send(proc, {"type": "message", "text": "work turn", "submission_id": "second"})
            request = card(wait)
            assert request["session_id"] == "work" and request["submission_id"] == "second"
            answer(proc, request, selected=["go"])
            assert wait(lambda e: e["type"] == "conversation_move")["workspace"] == str(target)
        finally:
            _stop_protocol_backend(proc)
    finally:
        server.shutdown()
        server.server_close()


def test_new_input_while_the_question_waits_expires_the_selection(tmp_path):
    with desktop(tmp_path) as (proc, seen, wait, _):
        request = card(wait)
        send(proc, {"type": "message", "text": "different task", "submission_id": "new_input"})
        wait(lambda e: e["type"] == "message_accepted" and e["submission_id"] == "new_input")
        # A new submission must wake the waiting tool without requiring a reply to a stale card.
        expired = wait(lambda e: e["type"] == "user_question_resolved", timeout=5)
        assert expired["state"] == "expired" and expired["request_id"] == request["request_id"]
        wait(lambda e: e["type"] == "task_status" and e["task"]["status"] == "completed")
        answer(proc, request, selected=["go"])
        assert not wait(lambda e: e["type"] == "user_question_response_rejected")["retryable"]
        assert sum(e["type"] == "user_question_resolved" for e in seen) == 1
        assert not any(e["type"] == "conversation_move" for e in seen)


@pytest.mark.parametrize("side", ["source", "destination"])
def test_recovery_checks_recorded_directory_under_lease(tmp_path, side):
    from agent.runtime.conversation_move import Directory, saved_history

    source, target = tmp_path / "A", tmp_path / "B"
    source.mkdir()
    target.mkdir()
    recorded, unused = (source, target) if side == "source" else (target, source)
    session = tmp_path / "sessions" / "recover.json"
    history = [{"role": "user", "content": "keep"}, {"role": "assistant", "content": "original"}]
    SessionStore(session).save({"workspace": str(recorded), "messages": history})
    guard = {"session": "recover", "move_id": "test", "recover": True, "branch_id": "main",
             "from_workspace": str(source), "workspace": str(recorded), "requested": str(target),
             "source_id": Directory.read(str(source)).identity, "directory_id": Directory.read(str(target)).identity,
             "history_id": saved_history(session, "main", str(recorded))}
    unused.rmdir()  # Recovery only depends on the side actually saved.
    for phase in ("replaced", "restored"):
        if phase == "replaced":
            recorded.rename(tmp_path / "original")
            recorded.mkdir()
        else:
            recorded.rename(tmp_path / "replacement")
            (tmp_path / "original").rename(recorded)
        root = tmp_path / phase
        root.mkdir()
        proc, events, _, wait = _start_question_protocol_backend(
            root, 9, "recover", workdir=recorded,
            env_overrides={"ASTRA_UI_SURFACE": "gui", "SANDBOX_WORKDIR": str(recorded),
                           "ASTRA_CONVERSATION_MOVABLE": "1", "AGENT_SESSION_DIR": str(session.parent),
                           "ASTRA_CONVERSATION_MOVE_GUARD": json.dumps(guard)})
        try:
            if phase == "replaced":
                event = events.get(timeout=15)
                while event["type"] not in {"error", "gui_ready", "history", "session_info"}:
                    event = events.get(timeout=15)
                assert event.get("code") == "move_expired"
                assert proc.wait(timeout=10) == 1
            else:
                assert wait(lambda e: e["type"] == "gui_ready")["move_id"] == "test"
            assert SessionStore(session).load(readonly=True)["messages"] == history
        finally:
            _stop_protocol_backend(proc)


@pytest.mark.parametrize("selected", ["go", "stay"])
def test_move_option_labels_are_not_scheduling_instructions(tmp_path, selected):
    from agent.runtime.tools.jobs import person_words

    arguments = {"questions": proposal(tmp_path)}
    arguments["questions"][0]["options"][0]["label"] = "every day at nine"
    messages = [{"role": "user", "content": "change project"},
                {"role": "assistant", "tool_calls": [{"id": "q", "function": {
                    "name": "ask_user_question", "arguments": json.dumps(arguments)}}]},
                {"role": "tool", "tool_call_id": "q", "content": json.dumps({
                    "answers": [{"id": "where", "selected": ["every day at nine" if selected == "go" else selected]}]})}]
    assert person_words(messages) == "change project"

# Give the scripted request a desktop submission ID even for synthetic sources.
# Such a receipt on its own must never confer a project's move capability.
@pytest.mark.parametrize("source", ["session_wakeup", "background_completion", "user_question_answer", "goal_round", "peer"])
def test_noninteractive_source_cannot_request_a_move(tmp_path, source):
    bootstrap = """
import os
import agent.cli.backend as backend
original = backend.Msg
def message(*args, **kwargs):
    msg = original(*args, **kwargs)
    if msg.sender == "user" and msg.get_text() == "Choose the project":
        kind = os.environ["TEST_SOURCE"]
        if kind == "goal_round":
            msg.metadata["goal_round"] = 1
        elif kind == "peer":
            msg.sender = "peer"
        else:
            msg.metadata["source"] = kind
    return msg
backend.Msg = message
raise SystemExit(backend.run())
"""
    with desktop(tmp_path, env={"TEST_SOURCE": source}, bootstrap=bootstrap) as (_, seen, wait, _):
        assert wait(lambda e: e["type"] in {"done", "user_question_request"})["type"] == "done"
        assert any(e["type"] == "tool_result" and "new work conversation" in str(e) for e in seen)


def test_channel_cannot_ask_a_move_even_inside_desktop_context(tmp_path):
    import asyncio
    from agent.channels.router import active_channel
    from agent.runtime.conversation_move import Directory, MoveTurn, active_move
    from agent.runtime.tools.registry import ToolRegistry
    from agent.runtime.tools.user_questions import register_user_question_tools
    from agent.runtime.user_questions import UserQuestionBroker

    events = []
    broker = UserQuestionBroker(events.append, lambda: not active_channel.get(),
                                identity=lambda: {"session_id": "chat", "task_id": "one"})
    registry = ToolRegistry()
    register_user_question_tools(registry, broker.ask)
    target = tmp_path / "other"
    target.mkdir()
    move = MoveTurn(tmp_path / "chat.json", "main", "one", "input", Directory.read(str(tmp_path)), lambda: True)
    token = active_move.set(move)
    channel = active_channel.set("weixin")
    try:
        result = asyncio.run(asyncio.wait_for(registry.execute("ask_user_question", {"questions": proposal(target)}), 2))
        assert "unavailable on this channel" in result["error"] and not events and not move.decision
    finally:
        active_channel.reset(channel)
        active_move.reset(token)
