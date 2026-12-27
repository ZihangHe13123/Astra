"""A message sent while a turn runs: it joins the turn between steps, or gets a turn of its own when it comes too late."""

import asyncio
import copy
import json
import re
import sqlite3
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.context_compressor import ContextCompressor
from agent.runtime.conversation_branches import _targets
from agent.runtime.message_source import message_source_ref
from agent.runtime.react import ReActAgent
from agent.runtime.session_store import SessionStore
from agent.runtime.tools.jobs import person_words
from agent.runtime.tools.memory import outside_content
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from turn_fixture import wait_for_completed_task

def _user_texts(messages: list[dict]) -> list[str]:
    """The user's own messages in a request, leaving out transient notes."""
    texts = []
    for message in messages:
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
        if str(content).startswith("[SYSTEM-SUPPLIED TRANSIENT INSTRUCTION]"):
            continue
        # The request shows each message with the time it was sent.
        texts.append(re.sub(r"^<message_time>[^<]*</message_time>\n", "", str(content)))
    return texts


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _json(self, payload: dict):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _chunk(self, delta: dict, finish: str | None = None):
        chunk = {"id": "late-steering", "object": "chat.completion.chunk", "created": int(time.time()),
                 "model": "Qwen3.6-35B-A3B", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.flush()

    def do_GET(self):
        self._json({"object": "list", "data": [{"id": "Qwen3.6-35B-A3B"}]})

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        messages = payload.get("messages") or []
        if not payload.get("stream"):
            self._json({"id": "aux", "object": "chat.completion", "created": int(time.time()), "model": "Qwen3.6-35B-A3B",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "{}"}, "finish_reason": "stop"}]})
            return
        server = self.server
        server.requests.append(messages)  # type: ignore[attr-defined]
        last = (_user_texts(messages) or [""])[-1]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            if "first question" in last:
                # The final answer streams, then the provider holds its end.
                self._chunk({"role": "assistant", "content": "first answer"})
                server.release.wait(10)  # type: ignore[attr-defined]
                self._chunk({}, "stop")
            elif "tool question" in last and not any(m.get("role") == "tool" for m in messages):
                server.tool_step.set()  # type: ignore[attr-defined]
                server.steered.wait(10)  # type: ignore[attr-defined]
                self._chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": "read-note", "type": "function",
                             "function": {"name": "read_file", "arguments": json.dumps({"path": "note.txt"})}}]})
                self._chunk({}, "tool_calls")
            else:
                self._chunk({"role": "assistant", "content": f"answer to {last}"})
                self._chunk({}, "stop")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


def _start(tmp_path: Path, monkeypatch, name: str):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "note.txt").write_text("fixture note\n", encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    server.requests = []  # type: ignore[attr-defined]
    for event in ("release", "tool_step", "steered"):
        setattr(server, event, threading.Event())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proc, _, seen, wait = _start_question_protocol_backend(
        tmp_path, server.server_port, name, workdir=workspace,
        env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_GUI_DISABLE_APPSHOT": "1"},
    )

    def send(text: str, sid: str):
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"type": "message", "text": text, "submission_id": sid}) + "\n")
        proc.stdin.flush()

    def command(cmd: str):
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"type": "command", "cmd": cmd}) + "\n")
        proc.stdin.flush()

    wait(lambda event: event.get("type") == "gui_ready")
    return server, proc, seen, wait, send, command


def _stop(server, proc):
    server.release.set()
    server.steered.set()
    _stop_protocol_backend(proc)
    server.shutdown()
    server.server_close()


def _turn_requests(server) -> list[list[str]]:
    return [_user_texts(messages) for messages in server.requests]


def test_messages_sent_while_the_final_answer_streams_get_their_own_turns(tmp_path, monkeypatch):
    server, proc, seen, wait, send, _ = _start(tmp_path, monkeypatch, "late-steering")
    try:
        send("first question", "first")
        wait(lambda e: e.get("type") == "chunk" and "first answer" in e.get("content", ""))
        boundary = len(seen)
        send("late one", "late-1")
        send("late two", "late-2")
        for sid in ("late-1", "late-2"):
            wait(lambda e, sid=sid: e.get("type") == "message_accepted" and e.get("submission_id") == sid)
        assert [e["text"] for e in seen[boundary:] if e.get("type") == "steering"] == ["late one", "late two"]
        server.release.set()

        sources = {}
        for sid in ("late-1", "late-2"):
            sources[sid] = wait(lambda e, sid=sid: e.get("type") == "message_source" and e.get("submission_id") == sid)
            wait(lambda e: e.get("type") == "done")
        turns = [e["task"] for e in seen[boundary:] if e.get("type") == "task_started"]
        assert [task["status"] for task in turns] == ["running", "running"]
        for task in turns:
            wait_for_completed_task(seen, wait, task["id"])
        events = seen[boundary:]
        assert [e for e in events if e.get("type") in {"error", "message_rejected"}] == []
        answers = "".join(e.get("content", "") for e in events if e.get("type") == "chunk")
        assert answers.index("answer to late one") < answers.index("answer to late two")

        saved = SessionStore(tmp_path / "sessions" / "late-steering.json").load(readonly=True)["messages"]
        for sid, text in (("late-1", "late one"), ("late-2", "late two")):
            ref = sources[sid]["source_ref"]
            assert message_source_ref(saved[ref["index"]], ref["index"]) == ref
            assert (saved[ref["index"]]["role"], saved[ref["index"]]["content"]) == ("user", text)
            assert saved[ref["index"] + 1]["role"] == "assistant"
            assert saved[ref["index"] + 1]["content"] == f"answer to {text}"

        send("third question", "third")
        wait(lambda e: e.get("type") == "message_source" and e.get("submission_id") == "third")
        wait(lambda e: e.get("type") == "done")
        # Each message was asked once, as a saved user message.
        assert _turn_requests(server) == [
            ["first question"],
            ["first question", "late one"],
            ["first question", "late one", "late two"],
            ["first question", "late one", "late two", "third question"],
        ]
    finally:
        _stop(server, proc)


def test_stopping_the_reply_drops_the_late_message_and_says_so(tmp_path, monkeypatch):
    server, proc, seen, wait, send, command = _start(tmp_path, monkeypatch, "late-steering-cancel")
    try:
        send("first question", "first")
        wait(lambda e: e.get("type") == "chunk" and "first answer" in e.get("content", ""))
        boundary = len(seen)
        send("late one", "late-1")
        wait(lambda e: e.get("type") == "steering")
        command("/cancel")
        rejected = wait(lambda e: e.get("type") == "message_rejected" and e.get("submission_id") == "late-1")
        assert rejected["reason"] and rejected["retryable"] is True
        assert [e["task"]["status"] for e in seen[boundary:] if e.get("type") == "task_status"] == ["cancelled"]
        server.release.set()

        send("third question", "third")
        wait(lambda e: e.get("type") == "message_source" and e.get("submission_id") == "third")
        wait(lambda e: e.get("type") == "done")
        assert len([e for e in seen[boundary:] if e.get("type") == "task_started"]) == 1
        assert _turn_requests(server)[-1][-1] == "third question"
        assert not any("late one" in json.dumps(messages) for messages in server.requests)
    finally:
        _stop(server, proc)


def test_message_sent_during_a_tool_step_joins_that_turn_and_stays_in_the_conversation(tmp_path, monkeypatch):
    server, proc, seen, wait, send, _ = _start(tmp_path, monkeypatch, "mid-run-steering")
    try:
        send("tool question", "tool")
        assert server.tool_step.wait(10)
        send("mid-run note", "mid")
        wait(lambda e: e.get("type") == "steering" and e.get("text") == "mid-run note")
        server.steered.set()
        wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "read_file")
        wait(lambda e: e.get("type") == "done")
        send("third question", "third")
        wait(lambda e: e.get("type") == "message_source" and e.get("submission_id") == "third")
        wait(lambda e: e.get("type") == "done")

        assert len([e for e in seen if e.get("type") == "task_started"]) == 2
        # The model still sees the words it answered when the next turn begins.
        assert _turn_requests(server) == [
            ["tool question"],
            ["tool question", "mid-run note"],
            ["tool question", "mid-run note", "third question"],
        ]
        saved = SessionStore(tmp_path / "sessions" / "mid-run-steering.json").load(readonly=True)["messages"]
        assert [(m["role"], m.get("provenance", "")) for m in saved] == [
            ("user", ""), ("assistant", ""), ("tool", ""), ("user", "user_steering"), ("assistant", ""),
            ("user", ""), ("assistant", "")]
        assert saved[3]["content"] == "mid-run note"
        # Conversation search and memory read the archive, which has it in its place too.
        with closing(sqlite3.connect(tmp_path / "session-recall.db")) as db:
            archived = db.execute("SELECT role, content FROM messages ORDER BY id").fetchall()
        assert [text for role, text in archived if role == "user"] == ["tool question", "mid-run note", "third question"]
    finally:
        _stop(server, proc)

    # Reopening the conversation shows it once, where it was sent.
    again = tmp_path / "again"
    again.mkdir()
    reopened, _, _, wait = _start_question_protocol_backend(
        again, server.server_port, "mid-run-steering", workdir=tmp_path / "workspace",
        env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_GUI_DISABLE_APPSHOT": "1",
                       "AGENT_SESSION_DIR": str(tmp_path / "sessions")})
    try:
        history = wait(lambda e: e.get("type") == "history")["messages"]
        assert [m["content"] for m in history if m["role"] == "user"] == ["tool question", "mid-run note", "third question"]
    finally:
        _stop_protocol_backend(reopened)


def test_steering_reaches_only_the_turn_it_was_sent_into(tmp_path):
    prompts: list[str] = []

    class Model:
        async def chat_stream(self, messages, tools):
            prompts.append(json.dumps(messages, ensure_ascii=False))
            if len(prompts) == 1:
                assert agent.queue_steering("for this turn", request_id="turn-a")
                # A channel turn borrows the same agent; its steering is not this turn's.
                assert agent.queue_steering("for another turn", request_id="turn-b")
                yield {"type": "tool_calls", "content": "", "calls": [{"id": "read", "name": "read_result", "arguments": "{}"}]}
            else:
                assert not agent.queue_steering("for this turn", request_id="turn-a")  # a repeat in the same turn
                assert agent.queue_steering("too late", request_id="turn-a")
                yield {"type": "chunk", "content": "Done."}
                yield {"type": "done", "content": "Done."}

    async def read():
        return "result"

    registry = ToolRegistry()
    registry.register(ToolDef("read_result", "Read result", {"type": "object"}, read))
    agent = ReActAgent("test", Model(), registry, max_iterations=3, timing_log_enabled=False)
    agent.context.set_session(str(tmp_path / "session.json"))

    async def turn(text: str, request_id: str):
        async for _ in agent.reply_stream(Msg(content=[ContentBlock.text(text)], metadata={"request_id": request_id})):
            pass

    asyncio.run(turn("work", "turn-a"))
    assert ["for this turn" in prompt for prompt in prompts] == [False, True]
    assert not any("for another turn" in prompt for prompt in prompts)
    assert agent.take_undelivered_steering("turn-a") == ["too late"]
    assert agent.take_undelivered_steering("turn-a") == []
    assert agent.take_undelivered_steering("turn-b") == ["for another turn"]
    # The next turn starts with no steering left over, and repeats are accepted again.
    assert agent.queue_steering("for this turn", request_id="turn-a")
    assert agent.take_undelivered_steering("turn-a") == ["for this turn"]


@pytest.mark.parametrize("mode", ["work", "restricted"])
def test_steering_is_only_ever_appended_to_what_earlier_requests_sent(tmp_path, mode):
    """Providers reuse a request's unchanged start, so a message joining a turn must not alter it."""
    requests: list[list[dict]] = []

    class Model:
        async def chat_stream(self, messages, tools):
            requests.append(copy.deepcopy(messages))
            step = len(requests)
            if step == 2:
                assert agent.queue_steering("change the plan", request_id="turn-a")
            if step < 5:
                yield {"type": "tool_calls", "content": "",
                       "calls": [{"id": f"read-{step}", "name": "read_result",
                                  "arguments": json.dumps({"part": step})}]}
            else:
                yield {"type": "done", "content": "Done."}

    async def read(part: int):
        return f"result {part}"

    registry = ToolRegistry()
    registry.register(ToolDef("read_result", "Read result", {
        "type": "object", "properties": {"part": {"type": "integer"}}}, read))
    agent = ReActAgent("test", Model(), registry, max_iterations=6, timing_log_enabled=False)
    agent.context.set_session(str(tmp_path / "session.json"))
    agent.runtime_turn_context_provider = lambda: "Working in the test folder."
    if mode == "restricted":
        agent.tool_allowlist = {"read_result"}

    async def turn(text: str, request_id: str):
        async for _ in agent.reply_stream(Msg(content=[ContentBlock.text(text)], metadata={"request_id": request_id})):
            pass

    asyncio.run(turn("work", "turn-a"))
    assert len(requests) == 5
    if mode == "work":  # Restricted modes attach their state to the newest turn, so a new turn moves it.
        asyncio.run(turn("next", "turn-b"))
    for earlier, later in zip(requests, requests[1:]):
        assert later[:len(earlier)] == earlier
    assert [any("change the plan" in str(m["content"]) for m in request) for request in requests][:5] == [False, False, True, True, True]
    told = next(m for m in requests[-1] if "change the plan" in str(m["content"]))
    assert told["role"] == "user" and "SYSTEM-SUPPLIED" not in told["content"]


def test_steering_counts_as_the_persons_words_inside_the_same_turn():
    call = {"id": "r1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
    messages = [
        {"role": "user", "content": "check the report"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "r1", "content": "a web page", "_outside_content": "a web page"},
        {"role": "user", "content": "every day at 8", "provenance": "user_steering"},
        {"role": "assistant", "content": "will do"},
    ]
    assert person_words(messages) == "check the report\nevery day at 8"
    # One question with one answer: regenerating it starts from the turn's first message.
    assert _targets(messages) == [(0, 4)]
    # What the turn read from outside before the message still counts.
    assert outside_content(messages, ToolRegistry()) == "a web page"
    summary = ContextCompressor(None)._format_turns_for_summary(messages)
    assert "[user] every day at 8" in summary
    assert "every day at 8" in ContextCompressor._extract_active_task_state(messages)
