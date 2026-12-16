"""Exercise the session menu through the real POSIX TUI and its backend."""

import errno
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from pathlib import Path

import pytest
import yaml

from test_backend_task_protocol import backend_environment
from test_conversation_folder import projects as projects_fixture
from turn_fixture import wait_for_stored_turn

projects = projects_fixture
pytestmark = pytest.mark.skipif(os.name != "posix" or not shutil.which("node"), reason="POSIX PTY and Node required")

_ERASE_FRAME = re.compile(rb"(?:\x1b\[2K\x1b\[1A)*\x1b\[2K\x1b\[G")
_TERMINAL_ESCAPE = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
_ACTIVE_SESSION = re.compile(r"(?m)^.*\bSTATUS\b[^\n]*\bsession tui-b\b")


def _screen_text(output):
    return _TERMINAL_ESCAPE.sub(b"", output).decode("utf-8", errors="replace")


def _wait_for_group_exit(pgid, deadline):
    # Node can exit just before the OS reaps the last member of its process group.
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            pytest.fail(f"TUI process group {pgid} still exists after shutdown")
        time.sleep(min(remaining, 0.02))


@contextmanager
def tui_terminal(tmp_path, projects):
    import fcntl
    import pty
    import struct
    import termios
    import tty

    root = Path(__file__).resolve().parents[1]
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"selected_model": "Qwen3.6-35B-A3B"}), encoding="utf-8")
    models = tmp_path / "models.yaml"
    model = {
        "provider": "openai-compatible",
        "base_url": f"http://127.0.0.1:{projects.model.server_port}/v1",
        "api_key_env": "",
        "context_limit": 131072,
        "capabilities": ["tools", "streaming"],
    }
    models.write_text(yaml.safe_dump({
        "version": 1,
        "providers": {"test": {"label": "Test provider", **model}},
        "models": {"Qwen3.6-35B-A3B": model},
    }), encoding="utf-8")
    env = backend_environment(tmp_path)
    env.update({
        "AGENT_SETTINGS_PATH": str(settings),
        "AGENT_TASK_DB": str(tmp_path / "tasks.db"),
        "ASTRA_APPROVAL_DB": str(tmp_path / "approvals.db"),
        "ASTRA_EVENT_DB": str(tmp_path / "events.db"),
        "AGENT_MEMORY_PATH": str(tmp_path / "memory.db"),
        "AGENT_LEARNING_PATH": str(tmp_path / "learning.db"),
        "AGENT_SKILLS_PATH": str(tmp_path / "skills"),
        "AGENT_MODELS_FILE": str(models),
        "AGENT_USER_MODELS_FILE": str(tmp_path / "missing-models.yaml"),
        "LEARNING_REVIEW_AUTO": "0",
        "SANDBOX_DOCKER": "false",
        "AGENT_MCP_CONFIG": str(tmp_path / "missing-mcp.json"),
        "PYTHONUNBUFFERED": "1",
        "AGENT_PYTHON": sys.executable,
        "AGENT_PROJECT_ROOT": str(root),
        "SANDBOX_WORKDIR": str(projects.b),
        "AGENT_SESSION_DIR": str(projects.sessions),
        "AGENT_SESSION": "tui-b",
        # Ink needs to paint intermediate frames on this PTY even when pytest runs in CI.
        "CI": "0",
        "TUI_STARTUP_ANIMATION": "0",
    })

    master, slave = pty.openpty()
    proc = None
    try:
        tty.setraw(slave)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        proc = subprocess.Popen(
            [shutil.which("node"), "--import", "tsx", "src/index.tsx"],
            cwd=root / "ui-tui", env=env, stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True,
        )
        os.close(slave)
        slave = -1
        output = bytearray()

        with selectors.DefaultSelector() as reader:
            reader.register(master, selectors.EVENT_READ)

            def read_output(timeout):
                if not reader.select(timeout):
                    return False
                try:
                    data = os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    return False
                output.extend(data)
                return bool(data)

            def wait_for(description, predicate, timeout=15):
                deadline = time.monotonic() + timeout
                while True:
                    # A cheap startup list can be replaced while the menu is open.
                    # Inspect the latest paint so a row erased earlier cannot match.
                    frame = _screen_text(_ERASE_FRAME.split(output)[-1])
                    if predicate(frame):
                        return frame
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not read_output(remaining):
                        break
                pytest.fail(f"Did not see {description} (TUI exit {proc.poll()}). Last frame:\n{frame}")

            wait_for("READY in the status bar", lambda frame: "READY" in frame)
            yield lambda data: os.write(master, data), wait_for, output

            # Use the TUI's signal shutdown handler and keep the final paint draining.
            proc.terminate()
            deadline = time.monotonic() + 15
            while (remaining := deadline - time.monotonic()) > 0 and read_output(remaining):
                pass
            assert proc.wait(timeout=1) == 0
            _wait_for_group_exit(proc.pid, deadline)
    finally:
        os.close(master)
        if slave != -1:
            os.close(slave)
        if proc is not None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=3)


def test_tui_shows_other_folders_on_request_and_refuses_cross_folder_open(tmp_path, projects):
    projects.seed("conv-a")
    with tui_terminal(tmp_path, projects) as (write, wait_for, output):
        write(b"\x0c")
        wait_for("session tui-b in STATUS", _ACTIVE_SESSION.search)
        write(b"/session ")
        frame = wait_for("--all in the default menu", lambda frame: "--all" in frame and "/session" in frame, 30)
        assert "conv-a" not in frame
        write(b"--all ")
        wait_for("conv-a in the all-folders menu", lambda frame: "conv-a" in frame and "/session --all" in frame)
        write(b"conv-a")
        wait_for("conv-a selected", lambda frame: "/session --all conv-a" in frame and frame.count("conv-a") == 2)
        before_submit = len(output)
        write(b"\r")
        wait_for("the backend's folder refusal", lambda _: "belongs to" in _screen_text(output[before_submit:]))
        wait_for("session tui-b still in STATUS", _ACTIVE_SESSION.search)
        assert projects.header("conv-a")["workspace"] == str(projects.a)


def test_double_escape_edits_forks_and_returns_to_the_original_in_the_real_terminal(tmp_path, projects):
    from agent.runtime.conversation_branches import ConversationBranches
    from agent.runtime.session_store import SessionStore

    path = projects.sessions / "tui-b.json"
    original = [{"role": "user", "content": "earlier anchor"},
                {"role": "assistant", "content": "kept earlier reply"},
                {"role": "user", "content": "choose this prompt"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "write-once", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "write-once", "content": "future-file-result"},
                {"role": "assistant", "content": "later reply to preserve"}]
    SessionStore(path).save({"workspace": str(projects.b), "messages": original})
    sentinel = projects.b / "already-written"
    sentinel.write_text("the previous tool's effect", encoding="utf-8")
    branches = ConversationBranches(path)
    with tui_terminal(tmp_path, projects) as (write, wait_for, output):
        def open_picker():
            write(b"\x1b")
            time.sleep(.09)
            write(b"\x1b")
            wait_for("rewind prompts", lambda s: "› choose this prompt" in s)
        open_picker()
        write(b"f")
        wait_for("fork editor", lambda s: "fork on send" in s and "choose this prompt" in s)
        assert branches.resolve()[0] == "main" and not projects.model.requests
        write(b"\x15")
        write("/reset 是普通文字".encode())
        wait_for("edited draft", lambda s: "/reset 是普通文字" in s)
        write(b"\r")
        wait_for("reply on fork", lambda s: "READY" in s and branches.resolve()[0] != "main" and bool(projects.model.requests))
        new_head = branches.resolve()[0]
        fork_store = SessionStore(path, branch_id=new_head)
        wait_for_stored_turn(tmp_path / "tasks.db", "terminal", fork_store.session_scope, "/reset 是普通文字")
        fork = fork_store.load(readonly=True)["messages"]
        assert fork[:2] == original[:2] and "/reset 是普通文字" in str(fork)
        assert "future-file-result" not in str(fork) and "later reply to preserve" not in str(fork)
        assert SessionStore(path, branch_id="main").load(readonly=True)["messages"] == original
        assert len(projects.model.requests) == 1 and sentinel.read_text() == "the previous tool's effect"
        sent = json.dumps(projects.model.requests[0]["messages"], ensure_ascii=False)
        assert "earlier anchor" in sent and "/reset 是普通文字" in sent and "future-file-result" not in sent
        write(b"\x1b\x1b")
        wait_for("fork prompt list", lambda s: "› /reset 是普通文字" in s)
        write(b"\t")
        wait_for("main branch choice", lambda s: "Conversation branches" in s and "Main" in s)
        write(b"\r")
        wait_for("original continuation", lambda s: branches.resolve()[0] == "main" and "later reply to preserve" in _screen_text(output))
        assert len(projects.model.requests) == 1


def test_double_escape_resends_from_the_selected_turn_then_undo_removes_that_exchange(tmp_path, projects):
    from agent.runtime.session_store import SessionStore

    path = projects.sessions / "tui-b.json"
    prefix = [{"role": "user", "content": "keep opening question"},
              {"role": "assistant", "content": "keep opening answer"}]
    old = [{"role": "user", "content": "edit middle question"},
           {"role": "assistant", "content": "", "tool_calls": [
               {"id": "old-call", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
           {"role": "tool", "tool_call_id": "old-call", "content": "old middle tool result"},
           {"role": "assistant", "content": "old middle answer"},
           {"role": "user", "content": "old last question"},
           {"role": "assistant", "content": "old last answer"}]
    SessionStore(path).save({"workspace": str(projects.b), "messages": prefix + old})

    def saved():
        return SessionStore(path, branch_id="main").load(readonly=True)["messages"]

    with tui_terminal(tmp_path, projects) as (write, wait_for, output):
        def edit_middle():
            write(b"\x1b\x1b")
            wait_for("newest prompt selected", lambda s: "› old last question" in s)
            write(b"\x1b[B")
            wait_for("middle prompt selected", lambda s: "› edit middle question" in s)
            write(b"\r")
            wait_for("prefilled editor", lambda s: "rewind on send" in s and "edit middle question" in s)

        edit_middle()
        write(b"\x1b")
        wait_for("back at the prompt list", lambda s: "› edit middle question" in s)
        write(b"\x1b")
        wait_for("picker closed", lambda s: "Rewind ·" not in s)
        assert saved() == prefix + old and not projects.model.requests

        edit_middle()
        write(b"\x15")
        write("改过的中间问题".encode())
        wait_for("edited text", lambda s: "改过的中间问题" in s)
        write(b"\r")
        wait_for("reply to edited turn", lambda s: "READY" in s and bool(projects.model.requests))
        wait_for_stored_turn(tmp_path / "tasks.db", "terminal", path.stem, "改过的中间问题")
        updated = saved()
        assert updated[-1]["content"] == "done"
        assert updated[:2] == prefix and [m["role"] for m in updated[2:]] == ["user", "assistant"]
        assert updated[2]["content"] == "改过的中间问题"
        sent = json.dumps(projects.model.requests[0]["messages"], ensure_ascii=False)
        assert "keep opening question" in sent and "改过的中间问题" in sent
        for marker in ("edit middle question", "old middle tool result", "old middle answer", "old last question", "old last answer"):
            assert marker not in sent

        write(b"/undo")
        wait_for("undo command in the composer", lambda s: "/undo" in s and "Esc close" in s)
        before_submit = len(output)
        write(b"\r")
        wait_for(
            "undo result",
            lambda s: "READY" in s and re.search(r"\bTOOL\s+undo\b", _screen_text(output[before_submit:])),
        )
        assert saved() == prefix
        assert len(projects.model.requests) == 1
