"""Session ownership and history preservation through real backend processes."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from agent.channels.base import ChannelMessage
from agent.channels.router import channel_session_name
from agent.channels.weixin import WeixinAccount, WeixinStore
from agent.cli import sessions
from agent.runtime.session_store import SessionStore, SessionWriteConflict
from agent.runtime.task_store import TERMINAL_TASK_STATUSES
from agent.ui.session_ownership import claim_session
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from test_session_lifecycle_protocol import send
from test_weixin_backend_protocol import ModelHandler
from weixin_fixture import BOT_ID, BOT_TOKEN, OWNER, FakeIlink, wait_for_weixin_turn

CHANNEL = channel_session_name(ChannelMessage("weixin", OWNER, OWNER, "", local_tools=True))
ANSWER = "收到，现在是测试时间。"
READ_ONLY = "channel_session_read_only"
LEASE_BUSY = "这个对话正在别的 Astra 窗口里打开，请关掉后再发一次"

SANDBOX_SWITCH_BOOTSTRAP = """
from agent.cli import backend
from agent.sandbox.router import SandboxRouter

def switch(router, mode):
    router._sandboxes.setdefault(mode, router.current)
    router._mode = mode
    return mode

SandboxRouter.switch = switch
raise SystemExit(backend.run())
"""


@pytest.fixture
def channels(tmp_path):
    model = ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    ilink = FakeIlink()
    home = tmp_path / "home"
    channels_config = tmp_path / "channels.json"
    channels_config.write_text(json.dumps({"weixin": {"enabled": True, "keep_awake": False}}))
    WeixinStore(home / "channels" / "weixin").save_account(WeixinAccount(BOT_ID, BOT_TOKEN, ilink.base, OWNER))
    sessions = tmp_path / "shared-sessions"
    sessions.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = sessions / f"{CHANNEL}.json"
    processes = []

    def start(label, *, name="desktop", weixin=True, priority=False, bootstrap=None, extra_env=None):
        root = tmp_path / label
        root.mkdir()
        env = {
            "ASTRA_HOME": str(home if weixin else root / "state"),
            "AGENT_SESSION_DIR": str(sessions),
            "ASTRA_CHANNEL_CONFIG": str(channels_config if weixin else root / "disabled-channels.json"),
            "ASTRA_WEIXIN_BASE_URL": ilink.base, "ASTRA_WEIXIN_CDN_URL": ilink.cdn,
            "ASTRA_CONTEXT_INDEX_EMBEDDING": "off",
            "ASTRA_LOCAL_MODE_FILE": str(Path(__file__).parent / "fixtures/local_mode.py"),
        }
        if priority:
            env["ASTRA_CHANNEL_HOST"] = "1"
        env.update(extra_env or {})
        proc, events, seen, wait = _start_question_protocol_backend(
            root, model.server_port, name, workdir=workspace, env_overrides=env, bootstrap_code=bootstrap,
        )
        processes.append(proc)
        return proc, events, seen, wait

    def say(text, response=ANSWER, *, host=None):
        count = len(ilink.replies_to(OWNER))
        ilink.inbound.put(ilink.text_message(text))
        deadline = time.monotonic() + 15
        while len(ilink.replies_to(OWNER)) == count and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ilink.replies_to(OWNER)[count:] == [response]
        if host is not None:
            wait_for_weixin_turn(tmp_path / host / "tasks.db", path.stem, text)
            messages = SessionStore(path).load(readonly=True)["messages"]
            assert [(m["role"], m["content"]) for m in messages[-2:]] == [("user", text), ("assistant", response)]

    try:
        yield start, say, path
    finally:
        for proc in reversed(processes):
            _stop_protocol_backend(proc)
        model.shutdown()
        model.server_close()
        ilink.close()


def _saved_users(path):
    return [m["content"] for m in SessionStore(path).load(readonly=True)["messages"] if m["role"] == "user"]


def _session_bytes(path):
    return {
        p.name: p.read_bytes()
        for p in path.parent.glob(f"{path.stem}.*")
        if p.suffix != ".tmp" and p.is_file()
    }


def _online(wait):
    wait(lambda e: e.get("type") == "weixin_status" and e.get("state") == "online", timeout=25)


@pytest.mark.parametrize("surface", ["gui", "tui"])
def test_busy_qq_listener_keeps_wechat_receiving_in_the_backend(channels, tmp_path, surface):
    start, say, path = channels
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        config = tmp_path / "channels.json"
        settings = json.loads(config.read_text())
        settings["qq"] = {"port": occupied.getsockname()[1], "allow_users": ["123"]}
        config.write_text(json.dumps(settings))
        _, _, _, wait = start("receiver", priority=surface == "gui",
                              extra_env={"ASTRA_UI_SURFACE": surface, "ASTRA_QQ_ENABLED": "1"})
        online = wait(lambda e: e.get("type") == "weixin_status" and e.get("state") == "online", timeout=25)
        assert online["owner"] and not online.get("error")
        say("only QQ is unavailable", host="receiver")
        assert _saved_users(path) == ["only QQ is unavailable"]


def test_desktop_startup_refuses_the_channel_hosts_conversation(channels):
    start, say, path = channels
    _, _, _, wait = start("host", name="personal")
    _online(wait)
    say("channel turn before desktop startup", host="host")
    assert _saved_users(path) == ["channel turn before desktop startup"]
    before = _session_bytes(path)
    proc, events, _, _ = start("window", name=CHANNEL, weixin=False)
    while True:
        event = events.get(timeout=15)
        if event.get("type") in {"error", "session_info"}:
            break
    assert (event["type"], event.get("code")) == ("error", READ_ONLY)
    assert "只读查看历史" in event["message"]
    assert proc.wait(timeout=10) != 0
    assert _session_bytes(path) == before


def test_session_command_refuses_channels_and_keeps_current_session(channels):
    start, say, path = channels
    _, _, _, host_wait = start("host", name="personal")
    _online(host_wait)
    say("channel turn before switch", host="host")
    assert _saved_users(path) == ["channel turn before switch"]
    before = _session_bytes(path)
    proc, _, seen, wait = start("window", weixin=False)
    wait(lambda e: e.get("type") == "session_info" and e["name"] == "desktop")
    sequence = len(seen)
    send(proc, {"type": "command", "cmd": f"/session {CHANNEL}"})
    wait(lambda e: e.get("type") == "done")
    events = seen[sequence:]
    assert any(e.get("type") == "error" and e.get("code") == READ_ONLY for e in events)
    assert not any(e.get("type") == "session_info" and e["name"] == CHANNEL for e in events)
    send(proc, {"type": "message", "text": "still in the desktop conversation"})
    wait(lambda e: e.get("type") == "done")
    assert _saved_users(path.with_name("desktop.json"))[-1] == "still in the desktop conversation"
    assert _session_bytes(path) == before


def test_weixin_reports_each_turn_blocked_by_another_process_lease(channels):
    start, say, path = channels
    SessionStore(path).save({"messages": [{"role": "user", "content": "kept history"}]})
    lease = claim_session(path)
    try:
        before = _session_bytes(path)
        _, _, _, wait = start("back-office", name="personal")
        _online(wait)
        say("first blocked turn", LEASE_BUSY)
        say("second blocked turn", LEASE_BUSY)
        assert _session_bytes(path) == before
        assert _saved_users(path) == ["kept history"]
    finally:
        del lease


def test_weixin_handover_releases_the_previous_hosts_session_lease(channels):
    start, say, path = channels
    terminal, _, _, wait_terminal = start("terminal", name="terminal")
    _online(wait_terminal)
    say("turn before handover", host="terminal")
    assert _saved_users(path) == ["turn before handover"]
    with pytest.raises(OSError, match="another Astra instance"):
        claim_session(path)
    _, _, _, wait_host = start("host", name="personal", priority=True)
    _online(wait_host)
    wait_terminal(lambda e: e.get("type") == "weixin_status" and e.get("state") == "standby")
    assert terminal.poll() is None
    say("turn after handover", host="host")
    assert _saved_users(path) == ["turn before handover", "turn after handover"]
    with pytest.raises(OSError, match="another Astra instance"):
        claim_session(path)


def _append_from_another_process(path, *, legacy=False):
    script = """
import json, sys
from pathlib import Path
from agent.runtime.session_store import SessionStore
path, legacy = Path(sys.argv[1]), sys.argv[2] == "True"
store = SessionStore(path)
data = store.load()
count = len(data["messages"])
data["messages"].append({"role": "user", "content": "turn in the other process"})
if legacy:
    path.write_text(json.dumps(data), encoding="utf-8")
else:
    store.save(data, append_from=count)
"""
    subprocess.run([sys.executable, "-c", script, str(path), str(legacy)], check=True,
                   cwd=Path(__file__).resolve().parents[1], env=os.environ.copy())


@pytest.mark.parametrize("observer", ["direct", "message-count"])
def test_readonly_observation_preserves_foreign_write_conflict(tmp_path, monkeypatch, observer):
    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path)
    path = tmp_path / "conversation.json"
    writer = SessionStore(path)
    first_turn = [{"role": "user", "content": "existing turn"}]
    writer.save({"messages": first_turn})
    _append_from_another_process(path)

    if observer == "direct":
        assert _saved_users(path) == ["existing turn", "turn in the other process"]
    else:
        assert sessions.session_msg_count("conversation") == 2

    before = path.with_suffix(".jsonl").read_bytes()
    pending = first_turn + [{"role": "user", "content": "turn in this process"}]
    with pytest.raises(SessionWriteConflict):
        writer.save({"messages": pending}, append_from=len(first_turn))
    assert path.with_suffix(".jsonl").read_bytes() == before
    assert _saved_users(path) == ["existing turn", "turn in the other process"]


@pytest.mark.parametrize(("mode", "legacy"), [
    ("work", False),
    ("work", True),
    ("bar", False),
    ("minimal", False),
    ("fixture", False),
], ids=["work-jsonl", "work-legacy-json", "bar", "minimal", "fixture"])
def test_foreign_writer_preserves_both_transcripts(tmp_path, monkeypatch, mode, legacy):
    from agent.runtime.local_mode import load_local_mode

    monkeypatch.setenv("ASTRA_LOCAL_MODE_FILE", str(Path(__file__).parent / "fixtures/local_mode.py"))
    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(sessions, "SESSION_DEFAULT", tmp_path / "default.json")
    root = tmp_path if mode == "work" else tmp_path / mode
    path = root / "conversation.json"
    initial = [{"role": "user", "content": "existing turn"}]
    if legacy:
        root.mkdir(exist_ok=True)
        path.write_text(json.dumps({"messages": initial}), encoding="utf-8")
    else:
        SessionStore(path).save({"messages": initial})
    pending = SessionStore(path)
    transcript = pending.load()
    transcript["messages"].append({"role": "user", "content": "turn in this process"})
    _append_from_another_process(path, legacy=legacy)
    before = _session_bytes(path)
    with pytest.raises(SessionWriteConflict) as error:
        pending.save(transcript, append_from=len(initial))
    conflict = error.value.path
    assert str(conflict) in str(error.value)
    assert json.loads(conflict.read_text(encoding="utf-8"))["messages"] == transcript["messages"]
    assert _saved_users(path) == ["existing turn", "turn in the other process"]
    listed = {
        "work": sessions.list_sessions(),
        "bar": sessions.list_bar_sessions(),
        "minimal": sessions.list_minimal_sessions(),
        "fixture": load_local_mode(None).list_sessions(),
    }
    assert (conflict.parent, listed) == (
        root / ".conflicts",
        {key: ["conversation"] if key == mode else [] for key in listed},
    )
    assert list(conflict.parent.glob(f"conversation-*-{os.getpid()}.json")) == [conflict]
    assert _session_bytes(path) == before


def test_conflict_copies_with_the_same_timestamp_are_preserved(tmp_path, monkeypatch):
    monkeypatch.setattr("agent.runtime.session_journal.time.time_ns", lambda: 123)
    path = tmp_path / "conversation.json"
    first = {"messages": [{"role": "user", "content": "first conflict"}]}
    second = {"messages": [{"role": "user", "content": "second conflict"}]}

    first_copy = SessionWriteConflict(path, first).path
    second_copy = SessionWriteConflict(path, second).path

    assert first_copy.name == f"conversation-123-{os.getpid()}.json"
    assert second_copy.name == f"conversation-123.1-{os.getpid()}.json"
    assert json.loads(first_copy.read_text(encoding="utf-8")) == first
    assert json.loads(second_copy.read_text(encoding="utf-8")) == second


@pytest.fixture
def desktop_window(channels):
    start, _, path = channels
    proc, _, seen, wait = start("window", weixin=False, bootstrap=SANDBOX_SWITCH_BOOTSTRAP)
    wait(lambda e: e.get("type") == "session_info" and e["name"] == "desktop")
    send(proc, {"type": "message", "text": "first turn"})
    wait(lambda e: e.get("type") == "task_status" and e["task"]["status"] == "completed")
    desktop = path.with_name("desktop.json")
    assert _saved_users(desktop) == ["first turn"]
    return proc, seen, wait, desktop


def _send_conflicting_turn(proc, wait, path):
    _append_from_another_process(path)
    send(proc, {"type": "message", "text": "second turn"})
    wait(lambda e: e.get("type") == "error" and e.get("code") == SessionWriteConflict.code)
    wait(lambda e: e.get("type") == "task_status" and e["task"]["status"] == "failed")


def test_session_command_reloads_desktop_after_a_write_conflict(desktop_window):
    proc, seen, wait, path = desktop_window
    _send_conflicting_turn(proc, wait, path)

    sequence = len(seen)
    send(proc, {"type": "command", "cmd": "/session desktop"})
    wait(lambda e: e.get("type") == "done")
    switch_events = seen[sequence:]
    assert not [e for e in switch_events if e.get("type") == "error"]
    [result] = [e for e in switch_events if e.get("type") == "tool_result" and e["name"] == "session"]
    assert result["output"].startswith("Switched to session 'desktop'\n")
    copies = (path.parent / ".conflicts").glob("desktop-*.json")
    [conflict] = [copy for copy in copies if str(copy) in result["output"]]
    messages = json.loads(conflict.read_text(encoding="utf-8"))["messages"]
    assert any(m["role"] == "user" and m["content"] == "second turn" for m in messages)

    send(proc, {"type": "message", "text": "third turn"})
    wait(lambda e: e.get("type") == "task_status" and e["task"]["status"] in TERMINAL_TASK_STATUSES)
    assert not [e for e in seen[sequence:] if e.get("type") == "error"]
    assert _saved_users(path) == ["first turn", "turn in the other process", "third turn"]


def test_reset_preserves_desktop_state_on_a_write_conflict(desktop_window):
    proc, seen, wait, path = desktop_window
    send(proc, {"type": "command", "cmd": "/memory working turn_notes Keep this note"})
    memory = wait(lambda e: e.get("type") == "working_memory" and e["memory"].get("turn_notes") == "Keep this note")
    wait(lambda e: e.get("type") == "done")
    send(proc, {"type": "command", "cmd": "/wakeup every 1200 Check later"})
    scheduled = wait(lambda e: e.get("type") == "wakeup_status")
    assert scheduled["plan"]["state"] == "scheduled", scheduled["message"]
    _send_conflicting_turn(proc, wait, path)
    before = _session_bytes(path)

    sequence = len(seen)
    send(proc, {"type": "command", "cmd": "/reset"})
    error = wait(lambda e: e.get("type") == "error" and e.get("code") == SessionWriteConflict.code)
    wait(lambda e: e.get("type") == "done")
    reset_events = seen[sequence:]

    send(proc, {"type": "command", "cmd": "/wakeup"})
    status = wait(lambda e: e.get("type") == "wakeup_status")
    assert (status["plan"]["id"], status["plan"]["state"]) == (scheduled["plan"]["id"], "scheduled")
    assert error["message"].endswith("\n用 /session <会话名> 重新载入当前会话，或切换到其他会话。")
    history_events = [e for e in reset_events if e.get("type") == "history"]
    assert len(history_events) == 1
    history = history_events[0]
    assert [message["content"] for message in history["messages"] if message["role"] == "user"] == [
        "first turn", "second turn",
    ]
    assert reset_events.index(history) < reset_events.index(error)
    assert not [e for e in reset_events if e.get("type") in {"wakeup_status", "session_info"}]
    assert _session_bytes(path) == before

    send(proc, {"type": "command", "cmd": "/memory"})
    after = wait(lambda e: e.get("type") == "working_memory")
    assert (after["session_id"], after["memory"]) == (memory["session_id"], memory["memory"])


@pytest.mark.parametrize("mode", ["work", "minimal"])
def test_same_process_session_reopen_and_minimal_reset_still_save(channels, mode, monkeypatch):
    start, _, path = channels
    # The second reply is durable at done. Hold the subsequent bookkeeping
    # save until the other process has sampled the previous header.
    barrier = """
import threading
from agent.cli import backend
from agent.runtime.session_store import SessionStore

emit = backend._send
publish = SessionStore._write_header
normalize = backend.normalize_direct_command
release = threading.Event()
turns = 0

def observe(event):
    global turns
    if event.get("type") == "done" and "request_id" in event:
        turns += 1
    emit(event)

def held(store, header):
    if turns != 2 or release.is_set():
        return publish(store, header)
    emit({"type": "fixture_before_publish"})
    assert release.wait(10)
    publish(store, header)
    emit({"type": "fixture_after_publish"})

def received(command):
    if command == "/help":
        release.set()
    return normalize(command)

backend._send = observe
backend.normalize_direct_command = received
SessionStore._write_header = held
"""
    proc, _, seen, wait = start("window", weixin=False, bootstrap=barrier + SANDBOX_SWITCH_BOOTSTRAP)
    wait(lambda e: e.get("type") == "session_info")
    if mode == "minimal":
        send(proc, {"type": "command", "cmd": "/minimal scratch"})
        wait(lambda e: e.get("type") == "done")
    send(proc, {"type": "message", "text": "first turn"})
    wait(lambda e: e.get("type") == "done")
    send(proc, {"type": "command", "cmd": "/session desktop" if mode == "work" else "/reset"})
    wait(lambda e: e.get("type") == "done")
    send(proc, {"type": "message", "text": "next turn"})
    wait(lambda e: e.get("type") == "done")
    wait(lambda e: e.get("type") == "fixture_before_publish")
    read = SessionStore._header
    observed = []

    def overlapping_read(store):
        header = read(store)
        observed.append(header)
        if len(observed) == 1:
            send(proc, {"type": "command", "cmd": "/help"})
            wait(lambda e: e.get("type") == "fixture_after_publish")
        return header

    monkeypatch.setattr(SessionStore, "_header", overlapping_read)
    assert not [e for e in seen if e.get("type") == "error"]
    saved = path.with_name("desktop.json") if mode == "work" else path.parent / "minimal" / "scratch.json"
    assert _saved_users(saved) == (["first turn", "next turn"] if mode == "work" else ["next turn"])
    assert len(observed) >= 2


def test_minimal_reset_waits_for_the_save_of_a_finished_reply(channels):
    start, _, path = channels
    # Hold completion of the real disk write until the event loop receives
    # /reset. The previous turn still owns its saved-message cursor.
    hold_save = """
import asyncio
from agent.cli import backend
from agent.runtime import context

emit = backend._send
write = context.durable_io
normalize = backend.normalize_direct_command
release = asyncio.Event()
reply_done = held = False

def observe(event):
    global reply_done
    if event["type"] == "done" and "request_id" in event:
        reply_done = True
    emit(event)

async def finish_write(*args, **kwargs):
    global held
    result = await write(*args, **kwargs)
    if reply_done and not held:
        held = True
        emit({"type": "fixture_save_held"})
        await asyncio.wait_for(release.wait(), 10)
    return result

def received(command):
    if command == "/reset":
        asyncio.get_running_loop().call_soon(release.set)
    return normalize(command)

backend._send = observe
context.durable_io = finish_write
backend.normalize_direct_command = received
"""
    proc, _, _, wait = start("window", weixin=False, bootstrap=hold_save + SANDBOX_SWITCH_BOOTSTRAP)
    wait(lambda e: e.get("type") == "session_info")
    send(proc, {"type": "command", "cmd": "/minimal scratch"})
    wait(lambda e: e.get("type") == "done")
    send(proc, {"type": "message", "text": "first turn"})
    wait(lambda e: e.get("type") == "fixture_save_held")
    send(proc, {"type": "command", "cmd": "/reset"})
    wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "minimal")
    wait(lambda e: e.get("type") == "done")
    send(proc, {"type": "message", "text": "next turn"})
    wait(lambda e: e.get("type") == "done")
    _stop_protocol_backend(proc)
    assert _saved_users(path.parent / "minimal" / "scratch.json") == ["next turn"]


def _mode_command_result(proc, seen, wait, command, name):
    sequence = len(seen)
    send(proc, {"type": "command", "cmd": command})
    wait(lambda e: e.get("type") == "done")
    events = seen[sequence:]
    result = next(e for e in reversed(events) if e.get("type") == "tool_result" and e.get("name") == name)
    return result, events


@pytest.mark.parametrize("command, opened", [
    ("/bar", "Night bar opened"),
    ("/minimal", "Minimal mode opened"),
    ("/fixture", "Fixture mode opened"),
])
def test_mode_entry_refuses_a_conflicted_work_session_without_changes(desktop_window, command, opened):
    proc, seen, wait, path = desktop_window
    sandbox, _ = _mode_command_result(proc, seen, wait, "/sandbox", "sandbox")
    _send_conflicting_turn(proc, wait, path)

    name = command[1:]
    refused, events = _mode_command_result(proc, seen, wait, command, name)
    assert refused["code"] == SessionWriteConflict.code
    assert refused["error"].endswith("\n用 /session <会话名> 重新载入当前会话，或切换到其他会话。")
    assert any(str(copy) in refused["error"] for copy in (path.parent / ".conflicts").glob("desktop-*.json"))
    assert not any(event.get("type") == "history" for event in events)
    status, _ = _mode_command_result(proc, seen, wait, f"{command} status", name)
    assert ": closed" in status["output"]
    after, _ = _mode_command_result(proc, seen, wait, "/sandbox", "sandbox")
    assert after["output"] == sandbox["output"]

    reloaded, _ = _mode_command_result(proc, seen, wait, "/session desktop", "session")
    assert reloaded["error"] == ""
    send(proc, {"type": "message", "text": "third turn"})
    wait(lambda e: e.get("type") == "task_status" and e["task"]["status"] == "completed")
    assert _saved_users(path) == ["first turn", "turn in the other process", "third turn"]

    retried, _ = _mode_command_result(proc, seen, wait, command, name)
    assert retried["output"].startswith(opened)


@pytest.mark.parametrize("command", ["/bar shared_shift", "/minimal shared_min", "/fixture shared_session"])
def test_mode_session_open_in_another_window_is_refused_without_changes(channels, command):
    start, _, _ = channels
    name = command.split()[0][1:]
    first, _, seen_first, wait_first = start("first", weixin=False, bootstrap=SANDBOX_SWITCH_BOOTSTRAP)
    wait_first(lambda e: e.get("type") == "session_info")
    opened, _ = _mode_command_result(first, seen_first, wait_first, command, name)
    assert opened["error"] == ""

    second, _, seen, wait = start("second", name="other", weixin=False, bootstrap=SANDBOX_SWITCH_BOOTSTRAP)
    wait(lambda e: e.get("type") == "session_info")
    sandbox, _ = _mode_command_result(second, seen, wait, "/sandbox", "sandbox")
    refused, events = _mode_command_result(second, seen, wait, command, name)
    assert "is in use by another Astra instance" in refused["error"]
    assert refused["code"] == ""
    assert not any(event.get("type") == "history" for event in events)
    if name == "bar":
        # A bare /bar resolves to the most recent shift held by the first window.
        refused, events = _mode_command_result(second, seen, wait, "/bar", "bar")
        assert refused["error"].startswith("Night bar could not open: Session 'shared_shift'")
        assert "is in use by another Astra instance" in refused["error"]
        assert refused["code"] == ""
        assert not any(event.get("type") == "history" for event in events)
    status, _ = _mode_command_result(second, seen, wait, f"/{name} status", name)
    assert ": closed" in status["output"]
    after, _ = _mode_command_result(second, seen, wait, "/sandbox", "sandbox")
    assert after["output"] == sandbox["output"]
