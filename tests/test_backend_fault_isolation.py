"""Exercise damaged siblings and transient faults through the real backend protocol."""

import json
import time
from pathlib import Path

import pytest

from agent.cli import sessions
from agent.runtime.session_store import SessionStore
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from test_session_lifecycle_protocol import send


@pytest.mark.parametrize("mode", ["", "bar_", "minimal_", "local_"])
@pytest.mark.parametrize("damaged", ["encoding", "shape", "header", "pending"])
def test_counting_one_unreadable_conversation_cannot_abort_a_list(tmp_path, monkeypatch, mode, damaged):
    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path)
    if mode == "local_":
        from agent.runtime.local_mode import load_local_mode

        monkeypatch.setenv("ASTRA_LOCAL_MODE_FILE", str(Path(__file__).parent / "fixtures/local_mode.py"))
        local = load_local_mode(None)
        path, count = local.session_path, local.session_msg_count
    else:
        path = getattr(sessions, mode + "session_path")
        count = getattr(sessions, mode + "session_msg_count")
    store = SessionStore(path("damaged"))
    store.logical_path.parent.mkdir(parents=True, exist_ok=True)
    if damaged == "encoding":
        store.legacy_path.write_bytes("会话".encode("gbk"))
    elif damaged == "shape":
        store.legacy_path.write_text('{"messages": null}', encoding="utf-8")
    else:
        store.jsonl_path.write_bytes(b"{}\n")
        store.header_path.write_bytes(b"\xff" if damaged == "header" else b'{"_pending_journal_append": [1]}')
    healthy = SessionStore(path("healthy"))
    healthy.save({"messages": [{"role": "user", "content": "preserved"}]})
    assert count("damaged") == 0
    assert count("healthy") == 1


def test_real_backend_can_reset_with_damaged_siblings(tmp_path):
    folder = tmp_path / "stored"
    folder.mkdir()
    fixtures = {"encoding.json": "会话".encode("gbk"), "broken.snapshot.json": b'{"messages": 2}',
                "truncated.header.json": b"\xff", "truncated.jsonl": b"{}\n"}
    for name, data in fixtures.items():
        (folder / name).write_bytes(data)
    SessionStore(folder / "good.json").save({"messages": [{"role": "user", "content": "saved"}]})
    proc, _, _, wait = _start_question_protocol_backend(
        tmp_path, 9, "initial", workdir=tmp_path,
        env_overrides={"AGENT_SESSION_DIR": str(folder), "ASTRA_HOME": str(tmp_path / "state")})
    try:
        wait(lambda e: e["type"] == "startup_banner")
        send(proc, {"type": "command", "cmd": "/reset"})
        event = wait(lambda e: e["type"] == "session_list"
                     and any(s["current"] and s["name"] != "initial" for s in e["sessions"]))
        assert next(s for s in event["sessions"] if s["name"] == "good")["messages"] == 1
        send(proc, {"type": "command", "cmd": "/tasks"})
        wait(lambda e: e["type"] == "tool_result" and e["name"] == "tasks")
        assert proc.poll() is None
        assert all((folder / name).read_bytes() == data for name, data in fixtures.items())
    finally:
        _stop_protocol_backend(proc)


def test_unexpected_command_failure_reports_once_and_keeps_serving(tmp_path):
    proc, _, seen, wait = _start_question_protocol_backend(
        tmp_path, 9, "continued", workdir=tmp_path, bootstrap_code="""
from agent.cli import backend_commands
original = backend_commands.task_list
async def fail_once(*args, **kwargs):
    backend_commands.task_list = original
    raise OSError('private content of failed command')
backend_commands.task_list = fail_once
runpy.run_module('agent.cli.backend', run_name='__main__')
""")
    try:
        wait(lambda e: e["type"] == "startup_banner")
        send(proc, {"type": "command", "cmd": "/tasks"})
        wait(lambda e: e.get("code") == "command_failed")
        send(proc, {"type": "command", "cmd": "/tasks"})
        wait(lambda e: e["type"] == "tool_result" and e.get("name") == "tasks" and not e.get("error"))
        assert sum(e.get("code") == "command_failed" for e in seen) == 1
        assert "private content" not in json.dumps(seen)
        assert proc.poll() is None
    finally:
        _stop_protocol_backend(proc)


def test_lifecycle_failures_are_isolated_and_future_ticks_and_shutdown_continue(tmp_path):
    from agent.cli.session_lifecycle import RESTART_EXIT_CODE

    trace = tmp_path / "lifecycle.log"
    proc, _, _, wait = _start_question_protocol_backend(
        tmp_path, 9, "continued", workdir=tmp_path,
        env_overrides={"ASTRA_TUI_RESTART": "1"}, bootstrap_code="""
import sqlite3
from agent.runtime.session_wakeup import SessionWakeups
from agent.runtime.idle_compaction import IdleCompactor
from agent.runtime.memory_proposals import ConsolidationScheduler
claim = SessionWakeups.claim
tick = IdleCompactor.tick
consolidate = ConsolidationScheduler.tick
round = 0
def record(event):
    with open("lifecycle.log", "a") as out:
        print(round, event, file=out)
def noisy(self, **kwargs):
    global round
    round += 1
    record("wakeup")
    if round == 1:
        raise sqlite3.OperationalError("temporary storage failure")
    return claim(self, **kwargs)
def once(self, **kwargs):
    record("memory")
    if round == 2:
        raise RuntimeError("temporary state failure")
    return consolidate(self, **kwargs)
def observe(self, **kwargs):
    record("idle")
    return tick(self, **kwargs)
SessionWakeups.claim = noisy
ConsolidationScheduler.tick = once
IdleCompactor.tick = observe
runpy.run_module('agent.cli.backend', run_name='__main__')
""")
    try:
        wait(lambda e: e["type"] == "startup_banner")
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and (not trace.exists() or "3 idle" not in trace.read_text()):
            time.sleep(0.05)
        lines = trace.read_text().splitlines()
        for n in (1, 2, 3):
            assert [x for x in lines if x.startswith(f"{n} ")] == [
                f"{n} wakeup", f"{n} memory", f"{n} idle"]
        send(proc, {"type": "command", "cmd": "/restart"})
        ready = wait(lambda e: e["type"] == "restart_ready")
        send(proc, {"type": "restart_ack", "request_id": ready["request_id"]})
        assert proc.wait(timeout=15) == RESTART_EXIT_CODE
        assert SessionStore(tmp_path / "sessions/continued.json").lifecycle_events()[-1]["type"] == "session_ended"
    finally:
        _stop_protocol_backend(proc)
