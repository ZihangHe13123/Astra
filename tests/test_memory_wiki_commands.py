"""Run a user-only wiki command through the actual backend stdin/stdout protocol."""

import json

from agent.runtime.session_store import SessionStore
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from wiki_p2_support import wiki_home as wiki_home


_BOOTSTRAP = """
import socket
import sys
import httpx

def no_network(event, args):
    if event == "socket.connect" and args[0].family in (socket.AF_INET, socket.AF_INET6):
        # Windows asyncio's wakeup socketpair is implemented with two loopback sockets.
        if (sys.platform == "win32" and args[1][0] in ("127.0.0.1", "::1")
                and sys._getframe(1).f_code is getattr(socket.socketpair, "__code__", None)):
            return
        raise AssertionError("unexpected socket connection")
sys.addaudithook(no_network)

def catalog_reply(request):
    assert request.method == "GET"
    return httpx.Response(200, json={"data": [{"id": "Qwen3.6-35B-A3B"}]})
peer = httpx.MockTransport(catalog_reply)
httpx.Client._transport_for_url = lambda self, url: peer
httpx.AsyncClient._transport_for_url = lambda self, url: peer
{hooks}
runpy.run_module("agent.cli.backend", run_name="__main__")
"""


def _start_window(h, backend, hooks=""):
    return _start_question_protocol_backend(
        backend,
        1,
        "wiki-window",
        bootstrap_code=_BOOTSTRAP.replace("{hooks}", hooks),
        workdir=backend,
        settings_overrides={"memory_wiki": "off", "memory_consolidation": "off"},
        env_overrides={
            "ASTRA_HOME": str(backend / "state"),
            "HOME": str(backend),
            "USERPROFILE": str(backend),
            "ASTRA_ENV_FILE": str(backend / "missing.env"),
            "AGENT_MEMORY_PATH": str(h.memory.path),
            "AGENT_SESSION_DIR": str(h.directory),
            "ASTRA_SESSION_RECALL_DB": str(h.archive),
            "ASTRA_CONTEXT_INDEX_EMBEDDING": "off",
            "AGENT_CONNECTIONS_DIR": str(backend / "connections"),
        },
    )


def test_backend_pages_and_show_do_not_enter_canonical_messages(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    h.run()
    (page,) = h.writer.storage.pages()
    backend = h.root / "window"
    backend.mkdir()
    window = h.session("wiki-window", ws=str(backend))
    before = window.load(readonly=True)["messages"]
    proc, _, _, wait = _start_window(h, backend)
    try:
        for command, expected in (
            ("status", "Wiki: off"),
            ("recover --dry-run", "可恢复 0"),
            ("recover status", "暂无历史恢复任务"),
            ("pages", page.metadata["title"]),
            ("show p1", page.content.strip()),
        ):
            proc.stdin.write(json.dumps({"type": "command", "cmd": "/memory wiki " + command}) + "\n")
            proc.stdin.flush()
            event = wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "memory")
            assert not event["error"] and expected in event["output"]
            wait(lambda e: e.get("type") == "done")
    finally:
        _stop_protocol_backend(proc)
    assert SessionStore(window.logical_path).load(readonly=True)["messages"] == before


def test_approval_response_overtakes_held_wiki_status_during_stream(wiki_home):
    h = wiki_home
    backend = h.root / "window"
    backend.mkdir()
    h.session("wiki-window", ws=str(backend))
    hooks = """
import json
import time
from pathlib import Path
from agent.runtime.llm import LLMClient, estimate_messages_tokens

# The foreground peer streams in memory. Exercise real approvals and frame dispatch without a model server.
async def chat(self, messages, tools=None, **kwargs):
    if any(m.get("tool_call_id") == "wiki-ipc-call" for m in messages):
        yield {"type": "done", "content": "final text", "usage": None}
        return
    yield {"type": "chunk", "content": "streaming prefix"}
    args = {"path": str(Path.cwd().parent / "approval-target.txt"), "content": "example"}
    yield {
        "type": "tool_calls",
        "calls": [{"id": "wiki-ipc-call", "name": "write_file", "arguments": json.dumps(args)}],
        "content": "streaming prefix", "reasoning_content": "", "usage": None,
    }

LLMClient.chat_stream = chat
# The loopback provider normally calls /tokenize. Keep token counting in process as well.
LLMClient.estimate_tokens = lambda self, messages: estimate_messages_tokens(messages)
from agent.runtime.wiki import commands

original = commands.status
def delayed(writer):
    print(json.dumps({"type": "fixture_status_started"}), flush=True)
    deadline = time.monotonic() + 8
    while not (Path.cwd() / "release-status").exists():
        if time.monotonic() > deadline:
            raise RuntimeError("unreleased test status")
        time.sleep(.02)
    return original(writer)
commands.status = delayed
"""
    proc, _, seen, wait = _start_window(h, backend, hooks)

    def send(**event):
        proc.stdin.write(json.dumps(event) + "\n")
        proc.stdin.flush()

    try:
        wait(lambda e: e.get("type") == "model_info")
        send(type="message", text="Write the example file.")
        wait(lambda e: e.get("type") == "chunk" and "streaming prefix" in e.get("content", ""))
        approval = wait(lambda e: e.get("type") == "tool_approval_request")
        assert approval["call_id"] == "wiki-ipc-call"
        send(type="command", cmd="/memory wiki status")
        wait(lambda e: e.get("type") == "fixture_status_started")
        send(type="tool_approval_response", request_id=approval["request_id"], decision="deny")
        resolved = wait(
            lambda e: e.get("type") == "approval_resolved" and e.get("request_id") == approval["request_id"], timeout=4
        )
        assert resolved and not (h.root / "approval-target.txt").exists()
        (backend / "release-status").touch()
        notice = wait(lambda e: e.get("type") == "memory_notice" and e.get("event") == "wiki_command")
        assert "Wiki: off" in notice["message"]
        assert not any(e.get("type") == "tool_result" and e.get("name") == "memory" for e in seen)
    finally:
        (backend / "release-status").touch()
        _stop_protocol_backend(proc)


def test_unexpected_wiki_exception_finishes_the_command_and_leaves_backend_usable(wiki_home):
    h = wiki_home
    backend = h.root / "window"
    backend.mkdir()
    hooks = """
from agent.runtime.wiki import commands
def broken(writer):
    raise KeyError("synthetic-private-detail")
commands.status = broken
"""
    proc, _, _, wait = _start_window(h, backend, hooks)
    try:
        for command in ("status", "pages"):
            proc.stdin.write(json.dumps({"type": "command", "cmd": "/memory wiki " + command}) + "\n")
            proc.stdin.flush()
            event = wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "memory")
            if command == "status":
                assert "KeyError" in event["error"] and "synthetic-private-detail" not in str(event)
            else:
                assert not event["error"] and "暂无" in event["output"]
            wait(lambda e: e.get("type") == "done")
    finally:
        _stop_protocol_backend(proc)
