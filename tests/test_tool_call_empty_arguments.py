"""A blank arguments field can encode a complete argumentless invocation."""

import asyncio
import json

import pytest

from agent.runtime.session_store import SessionStore
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from test_delegate_conversation_resume import Harness, RecordingLLM
from test_llm_network_resilience import SequenceStream, collect, provider_with_streams, tool_call_chunk
from test_tool_disclosure import ScriptedLLM, agent_with, calls, reply


def _run(entry, tmp_path, monkeypatch, registry, response):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", "full")
    if entry == "main":
        scripted = ScriptedLLM([response])
        agent = agent_with(registry, scripted)
        session = tmp_path / "session.json"
        agent.context.set_session(str(session))
        reply(agent)
        return [scripted.calls[-1][0], SessionStore(session).load(readonly=True)["messages"]]

    llm = RecordingLLM([
        {"content": "", "finish_reason": response["finish_reason"], "tool_calls": response["calls"]},
        {"content": "done", "tool_calls": []},
    ])

    async def worker():
        harness = Harness(tmp_path, monkeypatch, llm, registry=registry, persist=entry == "saved")
        await harness.call("delegate_task", mode="worker", goal="check the time", timeout=30)

    asyncio.run(worker())
    return [llm.requests[-1]]


def _registry(seen, optional=False):
    registry = ToolRegistry()

    def clock(**kwargs):
        seen.append(kwargs)
        return "09:15"

    properties = {"timezone": {"type": "string"}} if optional else {}
    registry.register(ToolDef("current_time", "clock", {"type": "object", "properties": properties}, clock))
    return registry


@pytest.mark.parametrize("entry", ["main", "worker", "saved"])
@pytest.mark.parametrize(("arguments", "optional"), [("{}", False), ("", False), (" \t\n", True)])
def test_argumentless_tool_runs_once_and_replays_as_an_object(tmp_path, monkeypatch, entry, arguments, optional):
    seen = []
    event = calls(("clock", "current_time", {}))
    event["finish_reason"] = "tool_calls"
    event["calls"][0]["arguments"] = arguments
    histories = _run(entry, tmp_path, monkeypatch, _registry(seen, optional), event)
    assert seen == [{}]
    assert event["calls"][0]["arguments"] == arguments
    for history in histories:
        call, = [tool for m in history for tool in m.get("tool_calls", []) if tool["id"] == "clock"]
        assert json.loads(call["function"]["arguments"]) == {}
        result, = [m for m in history if m.get("tool_call_id") == "clock"]
        assert "09:15" in result["content"]


@pytest.mark.parametrize("entry", ["main", "saved"])
@pytest.mark.parametrize("fault", ["missing", "null", "unfinished", "required", "signature", "unknown", "truncated"])
def test_blank_arguments_must_not_allow_part_of_an_invalid_batch(tmp_path, monkeypatch, entry, fault):
    seen = []
    registry = _registry(seen)
    registry.register(ToolDef("write_file", "save", {
        "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
    }, lambda **kwargs: seen.append(kwargs)))
    registry.register(ToolDef("read_file", "read", {"type": "object"}, lambda path: seen.append(path)))
    event = calls(("first", "current_time", {}), ("second", "current_time", {}))
    event["finish_reason"] = "length" if fault == "truncated" else "tool_calls"
    second = event["calls"][1]
    second["arguments"] = " "
    if fault == "missing":
        del second["arguments"]
    elif fault == "null":
        second["arguments"] = None
    elif fault == "unfinished":
        second["arguments"] = " {"
    elif fault == "required":
        second["name"] = "write_file"
    elif fault == "signature":
        second["name"] = "read_file"
    elif fault == "unknown":
        second["name"] = "unregistered_clock"
    histories = _run(entry, tmp_path, monkeypatch, registry, event)
    assert seen == []
    assert all(not any(m.get("tool_call_id") in {"first", "second"} for m in h) for h in histories)


@pytest.mark.parametrize(("parts", "runs"), [
    ([None], False), ([None, None], False), ([""], True), ([None, ""], True),
    (["", "{", None, "}"], True), ([None, "{"], False),
])
def test_streamed_tool_must_explicitly_send_an_argument_string(tmp_path, monkeypatch, parts, runs):
    chunks = []
    for part in parts:
        chunk = tool_call_chunk()
        fn = chunk.choices[0].delta.tool_calls[0].function
        fn.name, fn.arguments = "current_time", part
        chunks.append(chunk)
    chunks[-1].choices[0].finish_reason = "tool_calls"
    provider, _ = provider_with_streams([SequenceStream(chunks)])
    event = asyncio.run(collect(provider.chat_stream([])))[-1]
    seen = []
    _run("main", tmp_path, monkeypatch, _registry(seen), event)
    assert seen == ([{}] if runs else [])
