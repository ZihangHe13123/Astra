"""Exercise conversation commands through the real JSON backend, with a local LLM."""

from __future__ import annotations

import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from agent.cli import backend
from agent.runtime.context import AgentContext
from agent.runtime.memory import MemoryStore
from agent.runtime.session_store import SessionStore
from agent.runtime.task_store import TaskStore
from test_backend_task_protocol import (
    ThreadingHTTPServer,
    _ApprovalOpenAIHandler,
    _QuestionOpenAIHandler,
    _SlowOpenAIHandler,
    _start_question_protocol_backend,
    _stop_protocol_backend,
)


@pytest.fixture
def protocol(tmp_path, request, monkeypatch):
    if getattr(request, "param", "") != "public":
        monkeypatch.setenv("ASTRA_LOCAL_MODE_FILE", str(Path(__file__).parent / "fixtures/local_mode.py"))
    if getattr(request, "param", "") == "no-task-db":
        (tmp_path / "tasks.db").mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ApprovalOpenAIHandler)
    server.call_number = 1  # Plain replies only, never execute a tool.
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proc = None
    try:
        bootstrap = None
        if getattr(request, "param", "") == "block-header":
            bootstrap = """
from agent.runtime.session_store import SessionStore
publish = SessionStore._publish_header
def checked(store, header):
    if (store.header_path.parent / 'block-header').exists():
        raise PermissionError('injected failure publishing the header')
    publish(store, header)
SessionStore._publish_header = checked
runpy.run_module('agent.cli.backend', run_name='__main__')
"""
        proc, _, seen, wait_for = _start_question_protocol_backend(
            tmp_path, server.server_port, "work", bootstrap_code=bootstrap)

        def send(payload):
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()

        # Cold imports/startup may exceed the ordinary command-event budget on
        # busy Windows runners. Keep startup bounded and clean up even on failure.
        wait_for(lambda e: e.get("type") == "model_info", timeout=30)
        yield SimpleNamespace(send=send, wait=wait_for, seen=seen, server=server)
    finally:
        try:
            if proc is not None:
                _stop_protocol_backend(proc)
        finally:
            server.shutdown()
            server.server_close()


@pytest.mark.parametrize("failure_phase", ["spawn", "ready"])
def test_protocol_setup_failure_cleans_up_owned_resources(tmp_path, monkeypatch, failure_phase):
    cleaned = []
    proc = object()
    server = SimpleNamespace(
        server_port=12345,
        serve_forever=lambda: None,
        shutdown=lambda: cleaned.append("server_shutdown"),
        server_close=lambda: cleaned.append("server_close"),
    )

    def failed_ready(*_args, **_kwargs):
        raise AssertionError("fixture startup failed")

    def start(*_args, **_kwargs):
        if failure_phase == "spawn":
            raise AssertionError("fixture startup failed")
        return proc, None, [], failed_ready

    def stop(actual):
        assert actual is proc
        cleaned.append("backend_stop")

    monkeypatch.setattr(f"{__name__}.ThreadingHTTPServer", lambda *_args: server)
    monkeypatch.setattr(f"{__name__}._start_question_protocol_backend", start)
    monkeypatch.setattr(f"{__name__}._stop_protocol_backend", stop)
    setup = protocol.__wrapped__(tmp_path, SimpleNamespace(param="public"), monkeypatch)
    with pytest.raises(AssertionError, match="fixture startup failed"):
        next(setup)
    assert cleaned == (["backend_stop"] if failure_phase == "ready" else []) + ["server_shutdown", "server_close"]


def _command(protocol, command):
    protocol.send({"type": "command", "cmd": command})
    protocol.wait(lambda e: e.get("type") == "done")


def _completed_turn(protocol):
    start = protocol.wait(lambda e: e.get("type") == "task_started")
    protocol.wait(lambda e: e.get("type") == "done")
    protocol.wait(lambda e: e.get("type") == "task_status" and e["task"]["id"] == start["task"]["id"])
    protocol.wait(lambda e: e.get("type") == "startup_banner")
    return start["task"]["id"]


def _command_output(protocol, command, *, error=False):
    boundary = len(protocol.seen)
    _command(protocol, command)
    events = [e for e in protocol.seen[boundary:] if e["type"] in {"tool_result", "done", "error"}]
    assert [e["type"] for e in events] == ["tool_result", "done"], command
    result = events[0]
    assert bool(result["error"]) is error, (command, result)
    if not error:
        assert result["name"] == command.split()[0][1:].lower()
    return result["output"]


def test_permissions_command_keeps_policy_on_invalid_input(protocol):
    _command_output(protocol, '/permissions\tMODE "Locked"')
    assert _command_output(protocol, '/PERMISSIONS allow "MyTool"').endswith("MyTool")
    assert _command_output(protocol, "/permissions DENY 'MyTool'").endswith("MyTool")
    for command in (
        "/permissionsXYZ mode safe", "/permissions\u3000oops mode safe", "/permissions mode safe extra",
        '/permissions mode "safe',
        "/permissions mode bogus", "/permissions unknown MyTool", "/permissions allow", '/permissions deny ""',
    ):
        _command_output(protocol, command, error=True)
    assert "locked" in _command_output(protocol, "/permissions").splitlines()[0]


def test_search_command_keeps_provider_on_invalid_input_or_save_failure(protocol, tmp_path):
    settings = tmp_path / "settings.json"
    original = json.loads(settings.read_text(encoding="utf-8"))
    _command_output(protocol, '/search\t"EXA"')
    saved = settings.read_bytes()
    assert json.loads(saved) == {**original, "search_provider": "exa"}
    for command in ("/searching auto", "/search\u3000oops auto", "/search auto extra",
                    '/search "auto', "/search bogus", '/search ""'):
        _command_output(protocol, command, error=True)
    assert "exa" in _command_output(protocol, "/SEARCH").splitlines()[0]

    lock = tmp_path / "settings.json.lock"
    lock.unlink(missing_ok=True)
    lock.mkdir()  # Cause an I/O error even when the tests run as a privileged user.
    _command_output(protocol, "/search auto", error=True)
    lock.rmdir()
    assert "exa" in _command_output(protocol, "/search").splitlines()[0]
    assert settings.read_bytes() == saved


@pytest.mark.parametrize(("mode", "undo"), [("/minimal", "/undo"), ("/fixture", "/fixture undo")])
def test_undo_defaults_to_a_whole_exchange_in_the_active_mode(protocol, mode, undo):
    _command(protocol, mode + " new")
    for text in ("retained question", "latest question"):
        protocol.send({"type": "message", "text": text})
        _completed_turn(protocol)
    boundary = len(protocol.seen)
    _command(protocol, undo)
    events = protocol.seen[boundary:]
    history = next(e for e in events if e["type"] == "history")
    assert history["replaces_tail"]
    assert [m["content"] for m in history["messages"] if m["role"] == "user"] == ["retained question"]
    assert not any(e["type"] == "task_started" for e in events)
    _command(protocol, undo + " 2")
    assert next(e for e in reversed(protocol.seen) if e["type"] == "history")["messages"] == []


def test_fixture_turns_and_retry_stay_out_of_shared_tasks(protocol, tmp_path):
    _command(protocol, "/fixture private_test")
    protocol.send({"type": "message", "text": "PRIVATE_LOCAL_SENTINEL"})
    _completed_turn(protocol)
    store = TaskStore(tmp_path / "tasks.db")
    assert store.list_tasks() == []

    for command in ("/retry", "/fixture retry"):
        protocol.send({"type": "command", "cmd": command})
        _completed_turn(protocol)
        assert store.list_tasks() == []
    fixture = SessionStore(tmp_path / "sessions/fixture/private_test.json").load()
    assert [m["content"] for m in fixture["messages"] if m["role"] == "user"] == ["PRIVATE_LOCAL_SENTINEL"]

    _command(protocol, "/fixture leave")
    protocol.send({"type": "message", "text": "public work request"})
    task_id = _completed_turn(protocol)
    assert store.get_task(task_id)["input_text"] == "public work request"
    assert len(store.list_tasks()) == 1


def test_fixture_continue_ignores_old_durable_checkpoints(protocol, tmp_path):
    _command(protocol, "/fixture private_test")
    store = TaskStore(tmp_path / "tasks.db")
    old = store.start_run("legacy-fixture", "LEGACY_TASK_TEXT", session_id="private_test")
    store.checkpoint(old["id"], {"resume_kind": "iteration_budget", "phase": "after_llm"})
    store.finish_run(old["id"], "interrupted")
    before = store.get_task(old["id"])

    protocol.send({"type": "message", "text": "continue"})
    _completed_turn(protocol)

    assert store.get_task(old["id"]) == before
    assert len(store.list_tasks()) == 1
    fixture = SessionStore(tmp_path / "sessions/fixture/private_test.json").load()
    assert fixture["messages"][0]["content"] == "continue"


@pytest.mark.parametrize("command", ["/retry", "/fixture retry"])
def test_retry_has_one_continuous_start_to_done_lifecycle(protocol, command):
    if command.startswith("/fixture"):
        _command(protocol, "/fixture new")
    protocol.send({"type": "message", "text": "short request"})
    _completed_turn(protocol)
    boundary = len(protocol.seen)

    protocol.send({"type": "command", "cmd": command})
    _completed_turn(protocol)

    turn = protocol.seen[boundary:]
    types = [event["type"] for event in turn]
    assert types.index("task_started") < types.index("done")
    assert types.count("task_started") == types.count("done") == 1


@pytest.mark.parametrize("command", ["/retry", "/fixture retry"])
def test_empty_retry_finishes_without_starting_a_turn(protocol, command):
    if command.startswith("/fixture"):
        _command(protocol, "/fixture new")
    boundary = len(protocol.seen)
    _command(protocol, command)
    turn = protocol.seen[boundary:]
    assert any(e.get("error") == "No request to retry." for e in turn)
    assert not any(e["type"] == "task_started" for e in turn)


def test_cancel_retires_only_the_work_plan(protocol, tmp_path):
    working = protocol.wait(lambda e: e.get("type") == "working_memory")
    scope = working["session_id"]
    assert working["session_name"] == scope and working["branch_id"] == "main"
    store = MemoryStore(tmp_path / "memory.db")
    store.update_working(scope, "notes", "keep")
    store.set_working_plan(scope, ["collect", "verify"], goal="cancel this")
    protocol.server.RequestHandlerClass = _SlowOpenAIHandler
    protocol.send({"type": "message", "text": "continue"})
    protocol.wait(lambda e: e.get("type") == "chunk")
    protocol.send({"type": "command", "cmd": "/cancel"})
    cleared = protocol.wait(lambda e: e.get("type") == "working_memory")
    assert cleared["session_id"] == scope
    assert cleared["memory"] == store.get_working(scope) == {"notes": "keep"}


@pytest.mark.parametrize("command", ["/resume", "continue"])
def test_resume_recovers_interrupted_plan_in_actual_model_request(protocol, tmp_path, command):
    scope = protocol.wait(lambda e: e.get("type") == "working_memory")["session_id"]
    tasks = TaskStore(tmp_path / "tasks.db")
    run = tasks.start_run("resume-checklist", "finish work", session_id=scope)
    tasks.checkpoint(run["id"], {"resume_kind": "iteration_budget", "phase": "after_tools"})
    tasks.finish_run(run["id"], "interrupted")
    store = MemoryStore(tmp_path / "memory.db")
    expected = store.set_working_plan(scope, ["inspect inputs", "check outputs"], goal="resume goal")
    protocol.server.RequestHandlerClass = _QuestionOpenAIHandler
    protocol.server.requests = [{}]  # Use the fixture's plain follow-up response.
    if command == "/resume":
        protocol.send({"type": "command", "cmd": f"/resume {run['id']}"})
    else:
        protocol.send({"type": "message", "text": command})
    assert _completed_turn(protocol) == run["id"]
    messages = protocol.server.requests[-1]["messages"]
    snapshots = [m["content"] for m in messages if str(m.get("content")).startswith("[SESSION PLAN —")]
    assert len(snapshots) == 1
    assert json.loads(snapshots[0].splitlines()[1]) == expected
    assert store.get_working(scope) == expected


def test_cancel_stored_run_leaves_a_newer_plan_alone(protocol, tmp_path):
    scope = protocol.wait(lambda e: e.get("type") == "working_memory")["session_id"]
    tasks = TaskStore(tmp_path / "tasks.db")
    store = MemoryStore(tmp_path / "memory.db")
    old = tasks.start_run("old", "old task", session_id=scope)
    tasks.finish_run(old["id"], "interrupted")
    current = tasks.start_run("current", "current task", session_id=scope)
    tasks.finish_run(current["id"], "interrupted")
    plan = store.set_working_plan(scope, ["check", "verify"], goal="current task")
    _command(protocol, f"/cancel {old['id']}")
    assert store.get_working(scope) == plan
    _command(protocol, f"/cancel {current['id']}")
    assert not store.get_working(scope)


def test_explicit_resume_of_another_run_does_not_adopt_a_newer_plan(protocol, tmp_path):
    scope = protocol.wait(lambda e: e.get("type") == "working_memory")["session_id"]
    tasks = TaskStore(tmp_path / "tasks.db")
    old = tasks.start_run("old", "earlier job", session_id=scope)
    tasks.finish_run(old["id"], "interrupted")
    tasks.start_run("new", "newer job", session_id=scope)
    store = MemoryStore(tmp_path / "memory.db")
    store.set_working_plan(scope, ["unrelated step", "verify"], goal="newer job")
    protocol.server.RequestHandlerClass = _QuestionOpenAIHandler
    protocol.server.requests = [{}]
    protocol.send({"type": "command", "cmd": f"/resume {old['id']}"})
    assert _completed_turn(protocol) == old["id"]
    assert "unrelated step" not in str(protocol.server.requests[-1]["messages"])
    assert not store.active_working_plan(scope)


def test_fixture_stream_is_cancellable_without_durable_task(protocol, tmp_path):
    _command(protocol, "/fixture new")
    protocol.server.RequestHandlerClass = _SlowOpenAIHandler
    protocol.send({"type": "message", "text": "PRIVATE_CANCEL_SENTINEL"})
    start = protocol.wait(lambda e: e.get("type") == "task_started")
    protocol.wait(lambda e: e.get("type") == "chunk")
    protocol.send({"type": "command", "cmd": "/cancel"})
    terminal = protocol.wait(lambda e: e.get("type") == "task_status" and e["task"]["status"] == "cancelled")
    assert terminal["task"]["id"] == start["task"]["id"]
    assert TaskStore(tmp_path / "tasks.db").list_tasks() == []


@pytest.mark.parametrize("protocol", ["no-task-db"], indirect=True)
def test_active_turn_can_cancel_when_task_database_is_unavailable(protocol):
    protocol.server.RequestHandlerClass = _SlowOpenAIHandler
    protocol.send({"type": "message", "text": "cancellable without persistence"})
    start = protocol.wait(lambda e: e.get("type") == "task_started")
    protocol.wait(lambda e: e.get("type") == "chunk")
    protocol.send({"type": "command", "cmd": "/cancel"})
    terminal = protocol.wait(lambda e: e.get("type") == "task_status" and e["task"]["status"] == "cancelled")
    assert terminal["task"]["id"] == start["task"]["id"]


@pytest.mark.parametrize("command", ["/retry", "/fixture retry"])
def test_busy_retry_rejection_does_not_end_the_running_turn(protocol, command):
    if command.startswith("/fixture"):
        _command(protocol, "/fixture new")
    protocol.server.RequestHandlerClass = _SlowOpenAIHandler
    protocol.send({"type": "message", "text": "still running"})
    protocol.wait(lambda e: e.get("type") == "chunk")
    boundary = len(protocol.seen)
    protocol.send({"type": "command", "cmd": command})
    protocol.wait(lambda e: e.get("type") == "tool_result" and "Finish or cancel" in e.get("error", ""))
    protocol.send({"type": "command", "cmd": "/cancel"})
    protocol.wait(lambda e: e.get("type") == "task_status" and e["task"]["status"] == "cancelled")
    assert [e["type"] for e in protocol.seen[boundary:]].count("done") == 1


@pytest.mark.parametrize("protocol", ["block-header"], indirect=True)
def test_failed_fixture_leave_reports_error_and_keeps_backend_usable(protocol, tmp_path):
    _command(protocol, "/fixture private_test")
    protocol.send({"type": "message", "text": "keep this draft"})
    _completed_turn(protocol)
    # Fail publication itself, regardless of the temporary filename.
    blocker = tmp_path / "sessions/fixture/block-header"
    blocker.mkdir()
    try:
        boundary = len(protocol.seen)
        _command(protocol, "/fixture leave")
        turn = protocol.seen[boundary:]
        assert any(e.get("type") == "mode_info" and e.get("mode") == "local" for e in turn)
        assert any(e.get("type") == "tool_result" and e.get("error") for e in turn)
    finally:
        blocker.rmdir()
    _command(protocol, "/fixture leave")
    assert protocol.seen[-1]["type"] == "done"


def test_fixture_context_is_not_exported_to_work_handoff(monkeypatch):
    context = AgentContext("fixture")
    context.add_user("PRIVATE_HANDOFF_SENTINEL")
    agent = SimpleNamespace(local_mode=True, context=context, llm=SimpleNamespace(config=SimpleNamespace(model="test")))
    saved = []
    monkeypatch.setattr(backend, "save_handoff", lambda text, **kwargs: saved.append(text))

    assert backend._save_handoff(agent, None) is None
    assert saved == []


def test_reset_opens_a_fresh_local_session_and_restores_the_parked_work_history(protocol):
    protocol.send({"type": "message", "text": "keep this work turn"})
    _completed_turn(protocol)
    _command(protocol, "/fixture original")
    protocol.send({"type": "message", "text": "local turn"})
    _completed_turn(protocol)

    start = len(protocol.seen)
    _command(protocol, "/reset")
    events = protocol.seen[start:]
    assert next(e for e in events if e["type"] == "history")["messages"] == []
    mode = next(e for e in events if e["type"] == "mode_info")
    assert mode["mode"] == "local" and mode["local_session"] and mode["local_session"] != "original"
    sessions = next(e for e in events if e["type"] == "local_mode_info")["sessions"]
    assert any(s["name"] == "original" and not s["current"] for s in sessions)

    start = len(protocol.seen)
    _command(protocol, "/fixture leave")
    history = next(e for e in protocol.seen[start:] if e["type"] == "history")
    assert [m["content"] for m in history["messages"] if m["role"] == "user"] == ["keep this work turn"]


@pytest.mark.parametrize("protocol", ["public"], indirect=True)
def test_public_backend_has_no_local_mode_command(protocol):
    info = protocol.wait(lambda e: e.get("type") == "local_mode_info")
    assert info["definition"] is None and info["sessions"] == []
    start = len(protocol.seen)
    _command(protocol, "/fixture")
    replies = [e for e in protocol.seen[start:] if e["type"] in {"tool_result", "done"}]
    assert [e["type"] for e in replies] == ["tool_result", "done"]
    assert replies[0]["name"] == "command" and "Unknown command" in replies[0]["error"]
    assert not any(e.get("type") == "mode_info" and e.get("mode") == "local" for e in protocol.seen)
