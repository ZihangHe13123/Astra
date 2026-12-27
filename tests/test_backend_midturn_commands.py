"""A real backend, a local model fixture, and a command held inside an actual tool."""

import json
import sys
import threading
import time
from http.server import ThreadingHTTPServer

import pytest
from test_backend_task_protocol import (
    _OneToolCallHandler,
    _start_question_protocol_backend,
    _stop_protocol_backend,
)
from test_session_lifecycle_protocol import send

from agent.runtime.session_store import SessionStore


@pytest.fixture
def window(tmp_path):
    work = tmp_path / "project"
    work.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OneToolCallHandler)
    server.call = None
    server.prompts = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proc, _, seen, wait = _start_question_protocol_backend(
        tmp_path, server.server_port, "original", workdir=work,
        env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_WORKSPACE": str(work),
                       "SANDBOX_WORKDIR": str(work), "ASTRA_HOME": str(tmp_path / "home"),
                       "ASTRA_ENV_FILE": str(tmp_path / "no.env"), "ASTRA_TOOL_DISCLOSURE": "full"},
    )
    try:
        wait(lambda e: e["type"] == "startup_banner")
        send(proc, {"type": "message", "text": "first question"})
        wait(lambda e: e["type"] == "done" and "request_id" in e)
        yield proc, seen, wait, server, work
    finally:
        (work / "release").touch()
        _stop_protocol_backend(proc)
        server.shutdown()
        server.server_close()


def saved(tmp_path, name):
    return SessionStore(tmp_path / "sessions" / f"{name}.json").load(readonly=True)


@pytest.mark.parametrize("failure", ["offline", "length", "content_filter"])
def test_manual_compress_offline_reports_failure_and_keeps_saved_history(tmp_path, failure):
    history = [{"role": role, "content": f"turn-{n}-{role}"} for n in range(30) for role in ("user", "assistant")]
    work = tmp_path / "project"
    work.mkdir()
    store = SessionStore(tmp_path / "seed" / "offline.json")
    store.save({"workspace": str(work), "messages": history})
    attempted = threading.Event()

    class Unavailable(_OneToolCallHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            if "messages" not in request:
                self._json({"total_tokens": 100})
                return
            attempted.set()
            if failure == "offline":
                self.send_error(400, "Summary unavailable")
                return
            self._json({"id": "fixture", "object": "chat.completion", "model": "Qwen3.6-35B-A3B",
                        "choices": [{"index": 0, "finish_reason": failure,
                                     "message": {"role": "assistant", "content": "## Active Task\nPartial..."}}]})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Unavailable)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proc, _, _, wait = _start_question_protocol_backend(
        tmp_path, server.server_port, "offline", workdir=work,
        env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_WORKSPACE": str(work),
                       "SANDBOX_WORKDIR": str(work), "ASTRA_HOME": str(tmp_path / "home"),
                       "AGENT_SESSION_DIR": str(tmp_path / "seed"), "ASTRA_ENV_FILE": str(tmp_path / "no.env")},
    )
    try:
        wait(lambda event: event["type"] == "startup_banner")
        send(proc, {"type": "command", "cmd": "/compress"})
        reply = wait(lambda event: event["type"] == "tool_result" and event.get("name") == "compress")
        wait(lambda event: event["type"] == "done")
    finally:
        _stop_protocol_backend(proc)
        server.shutdown()
        server.server_close()
    assert attempted.is_set()
    assert reply["code"] == "summary_unavailable" and "unchanged" in reply["error"].lower()
    assert [(m["role"], m["content"]) for m in store.load(readonly=True)["messages"]] == [
        (m["role"], m["content"]) for m in history
    ]


@pytest.mark.parametrize("cmd", ["/think on", "/think off", "/compress", "/reset"])
def test_command_while_tool_runs_preserves_next_request_and_reopened_session(tmp_path, window, cmd):
    proc, seen, wait, server, work = window
    (work / "receipt.py").write_text("""
from pathlib import Path
import time
Path("running").touch()
deadline = time.monotonic() + 20
while not Path("release").exists():
    assert time.monotonic() < deadline
    time.sleep(0.02)
print("receipt-4191")
""", encoding="utf-8")
    command = f'"{sys.executable}" receipt.py'
    server.call = ("execute_shell", {"command": command})
    send(proc, {"type": "message", "text": "collect a receipt"})
    request = wait(lambda e: e["type"] == "tool_approval_request")
    assert request["tool_name"] == "execute_shell" and request["arguments"]["command"] == command
    send(proc, {"type": "tool_approval_response", "request_id": request["request_id"], "decision": "once"})
    deadline = time.monotonic() + 10
    while not (work / "running").exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    server.call = None  # even a broken history must not make the fixture execute the command twice
    start = len(seen)
    send(proc, {"type": "command", "cmd": cmd})
    name = cmd.split()[0][1:]
    reply = wait(lambda e: (e["type"] == "tool_result" and e.get("name") == name)
                 or e["type"] == "startup_banner")
    (work / "release").touch()
    result = wait(lambda e: e["type"] == "tool_result" and e.get("name") == "execute_shell")
    assert "receipt-4191" in result["output"]
    wait(lambda e: e["type"] == "done" and "request_id" in e)
    _stop_protocol_backend(proc)
    session = saved(tmp_path, "original")
    for messages in (server.prompts[2], session["messages"]):
        assert any(m["role"] == "user" and "first question" in str(m["content"]) for m in messages)
        [tool] = [m for m in messages if m["role"] == "tool"]
        assert "receipt-4191" in tool["content"]
        assert messages[messages.index(tool) - 1]["tool_calls"][0]["id"] == tool["tool_call_id"]
    assert not any(e["type"] in {"history", "done"} for e in seen[start:seen.index(result)])
    if name == "think":
        assert not reply["error"]
        assert session["show_reasoning"] == (cmd == "/think on")
    else:
        assert reply["code"] == "busy" and reply["error"]


@pytest.fixture
def held_reply(tmp_path, window):
    proc, seen, wait, server, work = window
    entered, release = threading.Event(), threading.Event()

    class WaitingForModel(list):
        # The fixture server records streaming model calls here, excluding
        # unrelated maintenance requests that can arrive during this turn.
        def append(self, messages):
            super().append(messages)
            entered.set()
            assert release.wait(20)

    other = SessionStore(tmp_path / "sessions" / "other.json")
    other.save({"workspace": str(work), "messages": [{"role": "user", "content": "only in other"}]})
    server.prompts = WaitingForModel()
    send(proc, {"type": "message", "text": "question in progress"})
    try:
        assert entered.wait(15)
        yield proc, seen, wait, release
    finally:
        release.set()


@pytest.mark.parametrize("command", [
    "/session other", "/session other --here", "/session original", "/session rename original renamed",
])
def test_live_reply_cannot_be_retargeted_to_another_session(tmp_path, held_reply, command):
    proc, seen, wait, release = held_reply
    start = len(seen)
    send(proc, {"type": "command", "cmd": command})
    result = wait(lambda e: e["type"] == "tool_result" and e.get("name") == "session")
    release.set()
    wait(lambda e: e["type"] == "done" and "request_id" in e)
    _stop_protocol_backend(proc)
    assert saved(tmp_path, "other")["messages"] == [{"role": "user", "content": "only in other"}]
    assert not SessionStore(tmp_path / "sessions" / "renamed.json").exists
    assert [(m["role"], m["content"]) for m in saved(tmp_path, "original")["messages"]][-2:] == [
        ("user", "question in progress"), ("assistant", "checked"),
    ]
    assert result["code"] == "busy" and result["error"]
    assert not any(e["type"] in {"history", "done"} for e in seen[start:-1])


def test_other_session_operations_still_work_while_a_reply_is_running(tmp_path, held_reply):
    proc, seen, wait, release = held_reply
    start = len(seen)
    for cmd in ("/session", "/session --all", "/session export other", "/session rename other moved"):
        send(proc, {"type": "command", "cmd": cmd})
        result = wait(lambda e: e["type"] == "tool_result" and e.get("name") == "session")
        assert result["output"] and not result["error"]
    release.set()
    wait(lambda e: e["type"] == "done" and "request_id" in e)
    _stop_protocol_backend(proc)
    assert "only in other" in (tmp_path / "sessions" / "exports" / "other.md").read_text(encoding="utf-8")
    assert saved(tmp_path, "moved")["messages"] == [{"role": "user", "content": "only in other"}]
    assert saved(tmp_path, "original")["messages"][-1]["content"] == "checked"
    assert not any(e["type"] in {"history", "done"} for e in seen[start:-1])


def test_idle_reset_keeps_named_conversation_available_for_reopen(tmp_path, window):
    proc, _, wait, server, _ = window
    send(proc, {"type": "command", "cmd": "/reset"})
    fresh = wait(lambda e: e["type"] == "session_info")
    send(proc, {"type": "message", "text": "new conversation"})
    wait(lambda e: e["type"] == "done" and "request_id" in e)
    send(proc, {"type": "command", "cmd": "/session original"})
    restored = wait(lambda e: e["type"] == "history")
    assert [m["content"] for m in restored["messages"] if m["role"] == "user"] == ["first question"]
    assert fresh["name"] != "original" and fresh["messages"] == 0
    assert "first question" not in str(server.prompts[-1])
    assert [m["content"] for m in saved(tmp_path, fresh["name"])["messages"] if m["role"] == "user"] == [
        "new conversation",
    ]
