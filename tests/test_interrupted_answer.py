"""Only answer text published to the user survives an interrupted generation."""
import asyncio
import json

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.llm import LLMIdleTimeout, LLMOverallTimeout, LLMResponseError
from agent.runtime.react import ReActAgent
from agent.runtime.session_store import SessionStore
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from tests.test_llm_stream_semantics import chunk, provider


def ask(text="write"):
    return Msg(content=[ContentBlock.text(text)])


def build(model, path):
    agent = ReActAgent("test", model, ToolRegistry(), timing_log_enabled=False, query_profile_enabled=False)
    agent.context.set_session(str(path))
    agent.context.show_reasoning = True
    return agent


def assert_saved(path, visible):
    history = SessionStore(path).load(readonly=True)["messages"]
    final = history[-1]
    assert final["role"] == "assistant", history
    assert final["content"].startswith(visible)
    assert "interrupted" in final["content"][len(visible):].lower()
    assert not (final.keys() & {"tool_calls", "reasoning_content", "_provider_state"})
    assert "draft-" not in json.dumps(final)
    return final["content"]


@pytest.mark.parametrize("last", [None, "length"])
@pytest.mark.parametrize("reload", [False, True])
def test_truncated_or_disconnected_real_provider_replays_only_shown_text(tmp_path, last, reload):
    path = tmp_path / "work.json"
    model, _, calls = provider(
        [chunk(reasoning="draft-thinking"), chunk("前半段  "), chunk("第 1 行\n", finish=last)],
        [chunk("continued", finish="stop")],
    )
    model._estimate_calibration = 1.0

    async def run():
        agent = build(model, path)
        events = [e async for e in agent.reply_stream(ask())]
        assert [e["code"] for e in events if e["type"] == "error"] == [
            "response_truncated" if last else "stream_closed"]
        shown = "".join(e["content"] for e in events if e["type"] == "chunk")
        assert shown == "前半段  第 1 行\n"
        partial = assert_saved(path, shown)
        if reload:
            agent = build(model, path)
            assert agent.context.load()
        assert not [e async for e in agent.reply_stream(ask("继续")) if e["type"] == "error"]
        assert len(calls) == 2
        messages = calls[1]["messages"]
        assert [m["content"] for m in messages if m["role"] == "assistant"] == [partial]
        assert "draft-thinking" not in json.dumps(messages)
        assert [m["role"] for m in SessionStore(path).load(readonly=True)["messages"]] == [
            "user", "assistant", "user", "assistant"]

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["cancel", "close", "idle", "overall", "transport", "budget"])
def test_stop_and_consumer_close_do_not_publish_tool_previews(tmp_path, mode):
    path = tmp_path / "work.json"
    visible = asyncio.Event()

    class Interrupted:
        async def chat_stream(self, messages, **kwargs):
            yield {"type": "chunk", "content": "ready "}
            yield {"type": "tool_preparing", "state": "preparing", "calls": [
                {"name": "write_file", "summary": "draft-args"}]}
            if mode in {"cancel", "close", "budget"}:
                await asyncio.Event().wait()
            if mode == "idle":
                raise LLMIdleTimeout("idle")
            if mode == "overall":
                raise LLMOverallTimeout("overall")
            raise ConnectionResetError("disconnected")

    async def run():
        agent = build(Interrupted(), path)
        if mode == "budget":
            agent.turn_timeout_seconds = 0.35

        async def consume():
            stream = agent.reply_stream(ask())
            async for event in stream:
                if event["type"] == "tool_preparing":
                    visible.set()
                    if mode == "close":
                        await stream.aclose()
                        return

        task = asyncio.create_task(consume())
        await asyncio.wait_for(visible.wait(), timeout=4)
        if mode == "cancel":
            task.cancel()
        if mode == "transport":
            with pytest.raises(ConnectionResetError):
                await task
        else:
            await asyncio.wait_for(task, timeout=5)
        assert_saved(path, "ready ")

    asyncio.run(run())


@pytest.mark.parametrize("show_second", [True, False])
def test_interruption_never_duplicates_completed_phases_or_persists_reasoning_alone(tmp_path, show_second):
    path = tmp_path / "work.json"

    class TwoSteps:
        calls = 0

        async def chat_stream(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield {"type": "chunk", "content": "before"}
                yield {"type": "tool_calls", "content": "before", "calls": [
                    {"id": "a", "name": "observed", "arguments": "{}"}]}
                return
            yield {"type": "reasoning", "content": "draft-thinking"}
            if show_second:
                yield {"type": "chunk", "content": "after"}
            raise LLMResponseError("stream_closed", "stop")

    async def run():
        agent = build(TwoSteps(), path)
        agent.tools.register(ToolDef("observed", "read", {"type": "object"}, lambda: "result"))
        events = [e async for e in agent.reply_stream(ask())]
        assert any(e["type"] == "tool_result" and "result" in e["output"] for e in events)
        history = SessionStore(path).load(readonly=True)["messages"]
        assert [m["role"] for m in history] == ["user", "assistant", "tool"] + (["assistant"] if show_second else [])
        assert history[1]["content"] == "before"
        assert history[1]["tool_calls"][0]["id"] == history[2]["tool_call_id"]
        if show_second:
            assert_saved(path, "after")

    asyncio.run(run())


def test_closing_at_a_return_direct_chunk_does_not_repeat_the_saved_answer(tmp_path):
    path = tmp_path / "work.json"

    class Direct:
        async def chat_stream(self, messages, **kwargs):
            yield {"type": "tool_calls", "calls": [{"id": "a", "name": "direct", "arguments": "{}"}]}

    async def run():
        agent = build(Direct(), path)
        agent.tools.register(ToolDef("direct", "Direct answer", {"type": "object"}, lambda: "already saved",
                                     return_direct=True))
        stream = agent.reply_stream(ask())
        async for event in stream:
            if event["type"] == "chunk":
                assert event["content"] == "already saved"
                await stream.aclose()
                break
        saved = SessionStore(path).load(readonly=True)["messages"]
        assert [m["content"] for m in saved if m["role"] == "assistant" and not m.get("tool_calls")] == ["already saved"]

    asyncio.run(run())


@pytest.mark.parametrize("surface", ["gui", "tui"])
def test_cli_backend_continues_a_partial_answer_after_restart(tmp_path, surface):
    import threading
    from http.server import ThreadingHTTPServer

    from test_backend_late_steering import Provider
    from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
    from test_session_lifecycle_protocol import send

    prompts = []

    class Endpoint(Provider):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "messages" not in body or not body.get("stream"):
                self._json({})
                return
            prompts.append(body["messages"])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self._chunk({"role": "assistant", "content": "unfini" if len(prompts) == 1 else "finished"})
            self._chunk({}, "length" if len(prompts) == 1 else "stop")
            self.wfile.write(b"data: [DONE]\n\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for n, text in enumerate(["write", "continue"], start=1):
            launch = tmp_path / f'launch-{n}'
            launch.mkdir()
            proc, _, events, wait = _start_question_protocol_backend(
                launch, server.server_port, "interrupted", workdir=tmp_path,
                env_overrides={"ASTRA_UI_SURFACE": surface, "ASTRA_HOME": str(tmp_path / "state"),
                               "ASTRA_ENV_FILE": str(tmp_path / "none"), "AGENT_SESSION_DIR": str(tmp_path / "saved")})
            try:
                wait(lambda e: e["type"] == "model_info")
                send(proc, {"type": "message", "text": text,
                            **({"submission_id": f"user-message-{n}"} if surface == "gui" else {})})
                wait(lambda e: e["type"] == "done" and "request_id" in e)
                if n == 1:
                    assert any(e["type"] == "chunk" and e["content"] == "unfini" for e in events)
            finally:
                _stop_protocol_backend(proc)
        assert len(prompts) == 2
        partial, = [m for m in prompts[-1] if m["role"] == "assistant" and "unfini" in m["content"]]
        assert "interrupted" in partial["content"].lower()
    finally:
        server.shutdown()
        server.server_close()


def test_closing_at_truncated_tool_warning_preserves_only_marked_prose(tmp_path):
    from tests.test_llm_stream_semantics import call

    path = tmp_path / "session.json"
    raw = call(0, "write", "discarded", '{"body":"draft-args')
    model, _, calls = provider(
        [chunk("visible", reasoning="draft-secret"), chunk(calls=[raw], finish="length")],
        [chunk("continued", finish="stop")],
    )
    model._estimate_calibration = 1.0

    async def run():
        agent = build(model, path)
        agent.tools.register(ToolDef("write", "write", {"type": "object"}, lambda: pytest.fail("not executable")))
        stream = agent.reply_stream(ask())
        async for event in stream:
            if event["type"] == "error":
                assert event["code"] == "tool_call_truncated"
                await stream.aclose()
                break
        assert len(calls) == 1
        partial = assert_saved(path, "visible")
        continued = build(model, path)
        assert continued.context.load()
        assert not [e async for e in continued.reply_stream(ask("continue")) if e["type"] == "error"]
        sent = calls[1]["messages"]
        assert [m["content"] for m in sent if m["role"] == "assistant"] == [partial]
        assert "draft-" not in json.dumps(sent)

    asyncio.run(run())
