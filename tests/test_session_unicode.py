"""Invalid filename bytes and incomplete UTF-16 must not poison subsequent turns."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.context import AgentContext
from agent.runtime.event_writer import OrderedEventWriter
from agent.runtime.react import ReActAgent
from agent.runtime.session_store import SessionStore
from agent.runtime.subagent_conversation import SubagentConversation
from agent.runtime.task_store import TaskStore
from agent.runtime.tool_failure import ToolFailure
from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.runtime.turn_change_store import TurnChangeStore


BROKEN = "中文😀 " + b"\xd6\xd0".decode("utf-8", "surrogateescape") + ".txt \ud83d"
VISIBLE = "中文😀 " + r"\udcd6\udcd0.txt \ud83d"
CALL = {"id": "c", "type": "function", "function": {"name": "search_files", "arguments": "{}"}}


def test_tool_and_multipart_text_remain_utf8_through_save_and_reopen(tmp_path):
    path = str(tmp_path / "session.json")
    context = AgentContext()
    context.set_session(path)
    context.add_user("list")
    context.add_assistant("", [CALL])
    context.add_tool("c", BROKEN)
    context.add_assistant("result")
    context.save()
    assert context.messages[2]["content"] == VISIBLE
    context.add_user([{"type": "text", "text": BROKEN}])
    context.add_assistant("partial reply")
    context.replace_message_content(len(context.messages) - 1, BROKEN)
    asyncio.run(context.save_async())

    other = AgentContext()
    other.set_session(path)
    assert other.load()
    assert other.saved_prefix() == context.saved_prefix()
    assert other.messages[2]["content"] == VISIBLE
    assert other.messages[-2]["content"][0]["text"] == VISIBLE
    assert other.messages[-1]["content"] == VISIBLE
    other.add_user("continue")
    other.add_assistant("new answer")
    other.save()
    fresh = SessionStore(path).load(readonly=True)["messages"]
    assert fresh == other.messages
    assert [m for m in other.get_prompt() if m["role"] == "tool"][0]["content"] == VISIBLE
    json.dumps(other.get_prompt(), ensure_ascii=False).encode("utf-8")


def test_legacy_surrogate_and_unclean_snapshot_do_not_prevent_future_writes(tmp_path):
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"messages": [{"role": "user", "content": BROKEN}]}), encoding="ascii")
    context = AgentContext()
    context.set_session(str(legacy))
    assert context.load()
    assert context.messages[0]["content"] == VISIBLE
    context.add_assistant("next answer")
    context.save()
    assert SessionStore(legacy).load(readonly=True)["messages"] == context.messages

    # A direct store writer has no live AgentContext to repair the incoming record.
    data = {"messages": [{"role": "user", "content": BROKEN}], "system_prompt": BROKEN}
    store = SessionStore(tmp_path / "raw.json")
    store.save(data)
    for path in (store.snapshot_path, store.header_path, store.jsonl_path):
        path.read_text("utf-8")
    loaded = store.load(readonly=True)
    assert loaded["messages"][0]["content"] == loaded["system_prompt"] == VISIBLE
    assert data["messages"][0]["content"] == BROKEN


def test_react_persists_tool_observation_and_receipt_and_returns_it_to_model(tmp_path):
    class Model:
        class config:
            model = "fake"
            capabilities = frozenset({"tools"})

        def __init__(self):
            self.requests = []

        async def chat_stream(self, messages, **kwargs):
            json.dumps(messages, ensure_ascii=False).encode("utf-8")
            self.requests.append(messages)
            if len(self.requests) == 1:
                yield {"type": "tool_calls", "calls": [{"id": "c", "name": "listing", "arguments": "{}"}],
                       "content": "", "usage": None}
            else:
                yield {"type": "done", "content": "ok", "usage": None}

    async def scenario():
        model = Model()
        store = TaskStore(tmp_path / "tasks.db")
        path = tmp_path / "conversation.json"
        task = store.start_run("first", "show files", session_id="conversation")
        tools = ToolRegistry(artifact_dir=tmp_path / "artifacts")
        tools.register(ToolDef("listing", "list", {"type": "object", "properties": {}}, lambda: BROKEN, risk="read"))
        agent = ReActAgent("test", model, tools, task_store=store)
        agent.context.set_session(str(path))
        sent = []
        writer = OrderedEventWriter(None, sent.append)
        try:
            msg = Msg(content=[ContentBlock.text("show files")], metadata={"task_id": task["id"]})
            async for event in agent.reply_stream(msg):
                if event["type"] in {"tool_result", "error", "done"}:
                    await writer.send_async(event)
        finally:
            await writer.close()
        assert not [event for event in sent if event["type"] == "error"]
        assert [event["output"] for event in sent if event["type"] == "tool_result"] == [VISIBLE]
        assert len(model.requests) == 2
        assert any(row["role"] == "tool" and VISIBLE in row["content"] for row in model.requests[-1])
        assert any(row["role"] == "tool" and VISIBLE in row["content"] for row in SessionStore(path).load()["messages"])
        assert any(step["status"] == "completed" and (step["output"] or {}).get("output") == VISIBLE
                   for step in store.get_task(task["id"])["steps"])

    asyncio.run(scenario())


@pytest.mark.parametrize("surface", ["gui", "tui"])
def test_incomplete_text_is_accepted_by_task_journal_before_the_model_request(tmp_path, surface):
    from http.server import ThreadingHTTPServer
    import threading

    from test_backend_task_protocol import (
        _OneToolCallHandler,
        _start_question_protocol_backend,
        _stop_protocol_backend,
    )
    from test_session_lifecycle_protocol import send
    from agent.runtime.message_time import strip_leading_message_time_marker

    server = ThreadingHTTPServer(("127.0.0.1", 0), _OneToolCallHandler)
    server.call = None
    server.prompts = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proc, _, seen, wait = _start_question_protocol_backend(
        tmp_path, server.server_port, "unicode", workdir=tmp_path,
        env_overrides={"ASTRA_UI_SURFACE": surface, "ASTRA_WORKSPACE": str(tmp_path),
                       "SANDBOX_WORKDIR": str(tmp_path), "ASTRA_HOME": str(tmp_path / "state"),
                       "ASTRA_ENV_FILE": str(tmp_path / "no.env")},
    )
    try:
        wait(lambda e: e["type"] == "startup_banner")
        following = "next\u2028line\u2029😀"
        for index, text in enumerate((BROKEN, following)):
            before = len(seen)
            sid = {"submission_id": f"turn-{index}"} if surface == "gui" else {}
            send(proc, {"type": "message", "text": text, **sid})
            wait(lambda e: e["type"] in {"done", "message_rejected"})
            assert not [e for e in seen[before:] if e["type"] in {"error", "message_rejected"}]
            if sid:
                assert any(e["type"] == "message_accepted" for e in seen[before:])
        assert len(server.prompts) == 2
        assert [strip_leading_message_time_marker(m["content"]) for m in server.prompts[-1]
                if m["role"] == "user"] == [VISIBLE, following]
    finally:
        _stop_protocol_backend(proc)
        server.shutdown()
        server.server_close()
    saved = SessionStore(tmp_path / "sessions/unicode.json").load(readonly=True)["messages"]
    assert [m["content"] for m in saved if m["role"] == "user"] == [VISIBLE, following]
    tasks = TaskStore(tmp_path / "tasks.db").list_tasks()
    assert {run["input_text"] for run in tasks} == {VISIBLE, following}


@pytest.mark.parametrize("is_error", [False, True])
def test_large_tool_result_spills_to_a_valid_utf8_artifact(tmp_path, is_error):
    value = BROKEN * 500
    registry = ToolRegistry(artifact_dir=tmp_path / "results", max_inline_chars=100)

    async def listing():
        return ToolFailure("fixture_error", value, False) if is_error else value

    registry.register(ToolDef("listing", "list", {"type": "object", "properties": {}}, listing, risk="read"))
    result = asyncio.run(registry.execute("listing", {}))
    assert bool(result["error"]) is is_error
    data = Path(result["artifact_path"]).read_bytes()
    assert data == (VISIBLE * 500).encode()
    assert result["artifact_bytes"] == len(data)
    assert result["artifact_sha256"] == hashlib.sha256(data).hexdigest()


def test_worker_checkpoint_survives_surrogate_tool_output(tmp_path):
    store = SessionStore.for_subagent(tmp_path / "main.json", "worker")
    worker = SubagentConversation(store)
    worker.acquire()
    try:
        worker.save([{"role": "tool", "tool_call_id": "c", "content": BROKEN}], {"phase": "after_tools"})
    finally:
        worker.close()
    worker.acquire()
    try:
        assert worker.load()["messages"][0]["content"] == VISIBLE
    finally:
        worker.close()


@pytest.mark.skipif(sys.platform != "linux", reason="raw non-UTF-8 directory entries require a byte-oriented filesystem")
def test_gbk_filename_goes_through_the_real_file_search_tool(tmp_path):
    name = "中.txt".encode("gbk")
    with open(os.path.join(os.fsencode(tmp_path), name), "wb") as stream:
        stream.write(b"data")
    registry = ToolRegistry()
    register_file_tools(registry, str(tmp_path))
    result = asyncio.run(registry.execute("search_files", {"pattern": "*.txt"}))
    assert not result["error"]
    assert r"\udcd6\udcd0.txt" in result["output"]


def test_change_manifest_preserves_the_actual_filename_and_other_entries(tmp_path):
    changes = TurnChangeStore(tmp_path, "unicode")
    (tmp_path / "valid.txt").write_bytes(b"final")
    changes.begin_turn("fixture")
    raw_name = "prefix\udcff.txt"
    changes.note_tracked(raw_name, "file:old", "file:new")
    changes.note_capture("valid.txt", b"before")
    changes.seal()
    manifest = changes.manifest(0)
    assert manifest is not None
    assert {change.path for change in manifest.files} == {raw_name, "valid.txt"}
    sides = changes.load_sides(0, "valid.txt")
    assert (sides.before, sides.after) == (b"before", b"final")


def test_history_index_and_session_use_same_source_references_for_legacy_text(tmp_path, monkeypatch):
    from agent.runtime.message_source import message_source_ref
    from agent.ui.history_index import history_page

    monkeypatch.setenv("ASTRA_GUI_HISTORY_CACHE", str(tmp_path / "cache"))
    store = SessionStore(tmp_path / "session.json")
    store.legacy_path.write_text(json.dumps({"messages": [{"role": "user", "content": BROKEN}]}), "ascii")
    loaded = store.load(readonly=True)["messages"][0]
    history = history_page(store)
    assert history["messages"][0]["content"] == VISIBLE
    assert history["messages"][0]["source_ref"] == message_source_ref(loaded, 0)


def test_event_queue_allows_invalid_text_without_changing_private_settings():
    async def scenario():
        output = []
        writer = OrderedEventWriter(None, output.append)
        try:
            writer.send({"type": "chunk", "content": BROKEN})
            await writer.send_async({"type": "tool_result", "output": BROKEN})
            await writer.send_async({"type": "desktop_permissions_result", "value": BROKEN}, private=True)
            writer.send({"type": "done"})
        finally:
            await writer.close()
        assert [row["type"] for row in output] == ["chunk", "tool_result", "desktop_permissions_result", "done"]
        assert output[0]["content"] == output[1]["output"] == VISIBLE
        assert output[2]["value"] == BROKEN

    asyncio.run(scenario())


@pytest.mark.parametrize("async_writer", [False, True])
def test_structured_tool_results_keep_all_names_including_escaped_key_collisions(async_writer):
    # A path can be a lookup key, not only a piece of text in a listing.
    paths = {BROKEN: ("first", BROKEN), VISIBLE: ("literal", "safe")}
    failure = ToolFailure("cannot_open", "read failed", False, details={"files": paths})

    async def scenario():
        tools = ToolRegistry()
        tools.register(ToolDef("listing", "list", {"type": "object", "properties": {}}, lambda: failure, risk="read"))
        result = await tools.execute("listing", {})
        sent = []
        writer = OrderedEventWriter(None, sent.append)
        try:
            event = {"type": "tool_result", **result}
            for item in (event, failure.to_event(), {"type": "done"}):
                if async_writer:
                    await writer.send_async(item)
                else:
                    writer.send(item)
        finally:
            await writer.close()
        assert [item["type"] for item in sent] == ["tool_result", "error", "done"]
        for row in sent[:2]:
            files = row["details"]["files"]
            assert len(files) == 2 and files[VISIBLE] == ["literal", "safe"]
            assert ["first", VISIBLE] in files.values()
            json.dumps(row, ensure_ascii=False).encode("utf-8")
        assert sent[0]["details"] == sent[1]["details"]
        assert paths[BROKEN] == ("first", BROKEN) and paths[VISIBLE] == ("literal", "safe")

    asyncio.run(scenario())


def test_assistant_source_uses_the_canonical_text_after_normalization(tmp_path):
    from agent.runtime.message_source import message_source_ref

    class Model:
        class config:
            model = "fake"
            capabilities = frozenset({"tools", "reasoning"})

        async def chat_stream(self, messages, **_):
            yield {"type": "chunk", "content": BROKEN}
            yield {"type": "done", "content": BROKEN, "reasoning_content": BROKEN}

    async def scenario():
        path = tmp_path / "conversation.json"
        agent = ReActAgent("test", Model(), ToolRegistry(), timing_log_enabled=False, query_profile_enabled=False)
        agent.context.set_session(str(path))
        events = [event async for event in agent.reply_stream(Msg(content=[ContentBlock.text("show")]))]
        assert not [e for e in events if e["type"] == "error"]
        chunk, = (e for e in events if e["type"] == "chunk")
        assert chunk["content"] == VISIBLE
        source, = (e for e in events if e["type"] == "message_source" and e.get("stream_id") == chunk["stream_id"])
        saved = SessionStore(path).load(readonly=True)["messages"]
        assert saved[-1]["content"] == saved[-1]["reasoning_content"] == VISIBLE
        assert source["source_ref"] == message_source_ref(saved[-1], len(saved) - 1)

    asyncio.run(scenario())


def test_tool_ledger_distinguishes_filename_bytes_from_a_literal_escape_after_restart(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    run = store.start_run("path-test", "list", session_id="work")
    first = store.claim_tool(run["id"], "listing", {"path": BROKEN}, "read")
    assert first.action == "execute"
    store.finish_step(first.step_id, output={"output": "original"})
    reopened = TaskStore(tmp_path / "tasks.db")
    replay = reopened.claim_tool(run["id"], "listing", {"path": BROKEN}, "read")
    assert replay.action == "cached" and replay.step_id == first.step_id
    literal = reopened.claim_tool(run["id"], "listing", {"path": VISIBLE}, "read")
    assert literal.action == "execute" and literal.step_id != first.step_id
    assert [step["input"]["path"] for step in reopened.get_task(run["id"])["steps"]] == [BROKEN, VISIBLE]


def test_incomplete_diagnostic_text_does_not_leave_an_active_task(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    run = store.start_run("error-test", "list", session_id="work")
    step = store.start_step(run["id"], "first", "llm")
    store.finish_step(step["id"], status="failed", error=BROKEN)
    store.finish_run(run["id"], "failed", error=BROKEN)
    restored = TaskStore(tmp_path / "tasks.db").get_task(run["id"])
    assert restored["status"] == restored["steps"][0]["status"] == "failed"
    assert restored["error"] == restored["steps"][0]["error"] == VISIBLE


def test_registry_keeps_the_original_tool_argument_when_it_contains_a_filename_byte():
    from agent.runtime.tools.policy import policy_call_scope

    seen = []

    def observe(path):
        seen.append(path)
        return "observed"

    async def scenario():
        registry = ToolRegistry()
        registry.register(ToolDef("listing", "list", {"type": "object", "properties": {"path": {"type": "string"}}},
                                  observe, risk="read"))
        for path in (BROKEN, VISIBLE):
            result = await registry.execute("listing", {"path": path})
            assert not result["error"], result
        assert seen == [BROKEN, VISIBLE]
        assert policy_call_scope("listing", {"path": BROKEN}) != policy_call_scope("listing", {"path": VISIBLE})

    asyncio.run(scenario())
