"""A backend archives the user's request before its model calls session_search."""

import asyncio
import json
import sqlite3
import threading
import time
from contextlib import closing
from http.server import ThreadingHTTPServer
from queue import Queue
from types import SimpleNamespace

import pytest

from agent.channels.base import ChannelMessage
from agent.channels.router import channel_session_name
from agent.channels.weixin import WeixinAccount, WeixinStore
from agent.cli import api_server
from agent.cli import sessions as session_helpers
from agent.runtime.session_recall import SessionRecall
from agent.runtime.task_store import TERMINAL_TASK_STATUSES
from agent.runtime.tools import session_recall as recall_tool
from agent.runtime.tools.registry import ToolRegistry
from test_api_session_recording import FakeAgent
from test_approval_lifecycle import wait_chat
from test_backend_task_protocol import (
    _SlowOpenAIHandler, _start_question_protocol_backend, _stop_protocol_backend,
)
from weixin_fixture import BOT_ID, BOT_TOKEN, OWNER, FakeIlink

REQUEST = "Where did I put the orchid fertilizer last time?"
OTHER = "The orchid fertilizer is in the blue cabinet under the sink."
EARLIER = "I bought orchid fertilizer at the market today."
QUERY = "orchid fertilizer"
REPLY = "checked"


class _SearchingHandler(_SlowOpenAIHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = "Qwen3.6-35B-A3B"
        if not request.get("stream") or not request.get("tools"):
            self._json({
                "id": "echo-aux", "object": "chat.completion", "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "{}"},
                             "finish_reason": "stop"}],
            })
            return
        tool_messages = [message for message in request["messages"] if message["role"] == "tool"]
        if tool_messages:
            self.server.tool_outputs.put(tool_messages[-1]["content"])
            delta, finish = {"content": REPLY}, "stop"
        else:
            delta, finish = {"role": "assistant", "tool_calls": [{
                "index": 0, "id": "search-echo", "type": "function",
                "function": {"name": "session_search", "arguments": json.dumps({"query": QUERY})},
            }]}, "tool_calls"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        chunk = {
            "id": "echo", "object": "chat.completion.chunk", "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        try:
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode())
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


@pytest.fixture
def searching_model():
    with ThreadingHTTPServer(("127.0.0.1", 0), _SearchingHandler) as server:
        server.tool_outputs = Queue()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def _tool_output(server):
    content = server.tool_outputs.get(timeout=5)
    if isinstance(content, list):
        content = "".join(part["text"] for part in content if part.get("type") == "text")
    return json.JSONDecoder().raw_decode(content[content.index("{"):])[0]


def _seed(archive, **messages):
    with closing(SessionRecall(archive)) as recall:
        recall.init_db()
        return [
            recall.log_message(recall.get_or_create_session(key, title=key), "user", text,
                               timestamp=1700000000.0)
            for key, text in messages.items()
        ]


def _request_id(archive, source_key):
    with closing(sqlite3.connect(archive)) as db:
        row, = db.execute(
            "SELECT m.id FROM messages m JOIN sessions s ON m.session_id = s.id "
            "WHERE s.source_session_key = ? AND m.role = 'user' AND m.content = ?",
            (source_key, REQUEST),
        ).fetchall()
    return row[0]


def _assert_discovery(found, expected_ids, current_id):
    hits = {row["message_id"] for row in found["results"]}
    windows = {message["id"] for row in found["results"] for message in row["window_context"]}
    assert current_id not in expected_ids
    assert (hits, windows, found["total_matches"]) == (
        expected_ids, expected_ids, len(expected_ids),
    ), f"this turn's archived user message has id {current_id}"


def test_desktop_turn_search_keeps_older_messages(searching_model, tmp_path):
    archive = tmp_path / "recall.db"
    other, earlier = _seed(archive, garden_notes=OTHER, echo_turn=EARLIER)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    proc, _, _, wait = _start_question_protocol_backend(
        tmp_path, searching_model.server_port, "echo_turn", workdir=workspace,
        env_overrides={
            "ASTRA_HOME": str(tmp_path / "state"),
            "ASTRA_UI_SURFACE": "gui",
            "ASTRA_GUI_DISABLE_APPSHOT": "1",
            "ASTRA_SESSION_RECALL_DB": str(archive),
            "ASTRA_CONTEXT_INDEX_SESSIONS_DB": str(archive),
        },
    )
    try:
        wait(lambda event: event.get("type") == "gui_ready")
        proc.stdin.write(json.dumps({"type": "message", "text": REQUEST, "submission_id": "search"}) + "\n")
        proc.stdin.flush()
        wait(lambda event: event.get("type") == "done")
        found = _tool_output(searching_model)
    finally:
        _stop_protocol_backend(proc)

    _assert_discovery(found, {other, earlier}, _request_id(archive, "echo_turn"))


class _SearchingApiAgent(FakeAgent):
    def __init__(self, registry):
        super().__init__()
        self.registry = registry
        self.found = None

    async def reply_stream(self, message):
        self.context.add_user(message.get_text())
        result = await self.registry.execute("session_search", {"query": QUERY})
        self.found = json.loads(result["output"])
        self.context.add_assistant(REPLY)
        yield {"type": "chunk", "content": REPLY}


def test_api_turn_search_skips_the_request(tmp_path, monkeypatch):
    archive = tmp_path / "api.db"
    other, = _seed(archive, garden_notes=OTHER)
    registry = ToolRegistry()
    recall_tool.register_session_recall_tools(registry)
    agent = _SearchingApiAgent(registry)
    monkeypatch.setattr(session_helpers, "SESSION_DIR", tmp_path / "sessions")
    monkeypatch.setattr(api_server, "_agent", agent)
    monkeypatch.setattr(api_server, "_agent_lock", asyncio.Lock())
    monkeypatch.setattr(api_server, "_sessions", {})

    async def reply():
        events = [event async for event in api_server._agent_events(REQUEST, "echo-api")]
        assert events == [{"type": "chunk", "content": REPLY}]

    with closing(SessionRecall(archive)) as writer, closing(SessionRecall(archive)) as reader:
        writer.init_db()
        reader.init_db()
        monkeypatch.setattr(api_server, "_session_recall", writer)
        monkeypatch.setattr(recall_tool, "_SR", reader)
        asyncio.run(reply())
        current = _request_id(archive, session_helpers.api_session_path("echo-api").stem)

    _assert_discovery(agent.found, {other}, current)


def _wait_for_weixin_turn(task_db, name):
    deadline = time.monotonic() + 15
    with closing(sqlite3.connect(task_db)) as db:
        while time.monotonic() < deadline:
            row = db.execute(
                "SELECT status FROM task_runs WHERE source = 'weixin' AND session_id = ? AND input_text = ?",
                (name, REQUEST),
            ).fetchone()
            if row is not None and row[0] in TERMINAL_TASK_STATUSES:
                assert row[0] == "completed"
                return
            time.sleep(0.02)
    pytest.fail("the WeChat turn did not reach a terminal task status")


def test_weixin_private_turn_search_skips_the_inbound_message(searching_model, tmp_path):
    archive = tmp_path / "recall.db"
    other, = _seed(archive, garden_notes=OTHER)
    state = tmp_path / "state"
    workspace = tmp_path / "project"
    workspace.mkdir()
    config = tmp_path / "channels.json"
    config.write_text(json.dumps({"weixin": {"enabled": True, "keep_awake": False}}), encoding="utf-8")
    ilink = FakeIlink()
    try:
        WeixinStore(state / "channels" / "weixin").save_account(WeixinAccount(BOT_ID, BOT_TOKEN, ilink.base, OWNER))
        proc, _, _, wait = _start_question_protocol_backend(
            tmp_path, searching_model.server_port, "echo_window", workdir=workspace,
            env_overrides={
                "ASTRA_HOME": str(state), "ASTRA_CHANNEL_CONFIG": str(config),
                "ASTRA_WEIXIN_BASE_URL": ilink.base, "ASTRA_WEIXIN_CDN_URL": ilink.cdn,
                "ASTRA_SESSION_RECALL_DB": str(archive), "ASTRA_CONTEXT_INDEX_SESSIONS_DB": str(archive),
            },
            bootstrap_code=ilink.clock_bootstrap(tmp_path / "ilink-clock")
            + "\nrunpy.run_module('agent.cli.backend', run_name='__main__')\n",
        )
        try:
            wait(lambda event: event.get("type") == "model_info", timeout=35)
            ilink.inbound.put(ilink.text_message(REQUEST, message_id="echo-fixture"))
            wait_chat(SimpleNamespace(ilink=ilink), lambda texts: REPLY in texts, timeout=15)
            name = channel_session_name(ChannelMessage("weixin", OWNER, OWNER, ""))
            _wait_for_weixin_turn(tmp_path / "tasks.db", name)
            found = _tool_output(searching_model)
        finally:
            _stop_protocol_backend(proc)
    finally:
        ilink.close()

    _assert_discovery(found, {other}, _request_id(archive, name))
