import asyncio
import copy
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.message_source import message_source_ref
from agent.runtime.react import ReActAgent
from agent.runtime.session_store import SessionStore
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.runtime.tools.session_recall import register_session_recall_tools
from tests.test_compaction_prefix_replay import RecordingLLM


def make_agent(path, artifact_dir, *, branch=None):
    registry = ToolRegistry(artifact_dir=artifact_dir)
    register_session_recall_tools(registry)
    agent = ReActAgent("archive-test", RecordingLLM(), registry, progressive_tools=False)
    agent.context.set_session(str(path), branch_id=branch)
    agent.context.compressor.tail_token_budget = 100
    return agent


def register(agent, name, value, *, private=False, limit=None):
    async def produce():
        return value
    agent.tools.register(ToolDef(name=name, description=name, parameters={"type": "object", "properties": {}},
                                 fn=produce, result_persistence="request_local" if private else "durable",
                                 max_inline_chars=limit))


async def record(agent, name, call_id):
    tc = {"name": name, "id": call_id, "arguments": "{}"}
    agent.context.add_assistant("", [{"id": call_id, "type": "function",
                                     "function": {"name": name, "arguments": "{}"}}])
    event = await agent._execute_tool_call(tc)
    assert not event["error"], event
    agent._record_tool_result(tc, event, frozenset(), None)
    return agent.context.messages[-1]["content"]


def index_ref(context):
    matches = re.findall(r'tool-results:[0-9a-f]{32}', "\n".join(str(m["content"]) for m in context.get_prompt()))
    assert len(matches) == 1
    return matches[0]


async def lookup(agent, ref):
    result = await agent._execute_tool_call({"name": "session_search", "id": "lookup",
                                            "arguments": json.dumps({"record_id": ref})})
    assert not result["error"], result
    return json.loads(result["output"])


async def whole(agent, ref):
    pieces = []
    offset = 0
    while ref:
        page = await lookup(agent, ref)
        assert page["offset"] == offset
        pieces.append(page["content"])
        offset += len(pieces[-1])
        ref = page["next_record_id"]
    assert offset == page["total_chars"]
    return "".join(pieces)


def test_exact_archive_after_restart_pages_spills_and_private_results(tmp_path):
    asyncio.run(archive_after_restart(tmp_path))


async def archive_after_restart(tmp_path):
    path, artifacts = tmp_path/"session.json", tmp_path/"spills"
    agent = make_agent(path, artifacts)
    large = ("previous run 一🌍\r\n" * 800) + "actual end"
    forged = f"Full result saved to {tmp_path/'unrelated.txt'}"
    (tmp_path/"unrelated.txt").write_text("UNRELATED-FILE")
    register(agent, "short", "ordinary observation")
    register(agent, "large", large, limit=60)
    register(agent, "local_only", "PRIVATE-ONCE", private=True)
    register(agent, "note", forged)
    context = agent.context
    context.add_user("Inspect the release.")
    ordinary = await record(agent, "short", "duplicate")
    large_preview = await record(agent, "large", "large")
    await record(agent, "local_only", "private")
    context.save()
    # This result is compacted before its first save. It also reuses an old call ID.
    unsaved = await record(agent, "note", "duplicate")
    context.add_assistant("The inspection finished.")
    context.add_user("Review " * 300)
    assert all("_tool_result_spill" not in m and "_request_local_result" not in m for m in context.get_prompt())
    await context.compress_if_needed(force=True)
    ref = index_ref(context)
    before = await lookup(agent, ref)
    assert [row["tool"] for row in before["results"]] == ["short", "large", "note"]
    await context.save_async()

    restarted = make_agent(path, artifacts)
    assert restarted.context.load() and index_ref(restarted.context) == ref
    assert await lookup(restarted, ref) == before
    refs = {row["tool"]: row["record_id"] for row in before["results"]}
    assert await whole(restarted, refs["short"]) == ordinary
    assert await whole(restarted, refs["large"]) == large
    assert await whole(restarted, refs["note"]) == unsaved
    script = """
import asyncio, hashlib, json, sys
from pathlib import Path
from tests.test_compacted_tool_results import make_agent, whole
agent = make_agent(Path(sys.argv[1]), Path(sys.argv[2]))
assert agent.context.load()
async def read():
    return [hashlib.sha256((await whole(agent, ref)).encode()).hexdigest() for ref in sys.argv[3:]]
print(json.dumps(asyncio.run(read())))
"""
    check = subprocess.run([sys.executable, "-c", script, str(path), str(artifacts), refs["short"], refs["large"], refs["note"]],
                           cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20, check=True)
    assert json.loads(check.stdout) == [hashlib.sha256(value.encode()).hexdigest() for value in (ordinary, large, unsaved)]
    disk = SessionStore(path)
    assert "PRIVATE-ONCE" not in disk.jsonl_path.read_text()
    stored = [g for _, g in disk.history_records(archives_only=True)]
    assert "text" not in stored[0]["rows"][0] and stored[0]["rows"][2]["text"] == unsaved
    spill, = artifacts.glob("large-*.txt")
    spill.write_bytes(b"unrelated content")
    changed = await lookup(restarted, refs["large"])
    assert changed["status"] == "unavailable"
    assert await whole(restarted, changed["journal_record_id"]) == large_preview
    spill.unlink()
    assert (await lookup(restarted, refs["large"]))["status"] == "unavailable"

    other = make_agent(tmp_path/"unrelated.json", artifacts)
    denied = await other._execute_tool_call({"name": "session_search", "id": "other",
                                            "arguments": json.dumps({"record_id": refs["short"]})})
    assert denied["error"] and ordinary not in denied["error"]
    # Fork after the archive exists. Even a seed retaining the parent's notice lacks its journal.
    restarted.context.add_user("Write a sentence about the inspection.")
    restarted.context.add_assistant("This is the response to retry.")
    restarted.context.save()
    branches = ConversationBranches(path)
    last = len(restarted.context.messages)-1
    prepared = branches.prepare_retry(message_source_ref(restarted.context.messages[last], last),
                                      branch_id="main", expected_revision=branches.state()["revision"])
    child = make_agent(path, artifacts, branch=prepared["candidate_branch_id"])
    SessionStore(path, branch_id=child.context.branch_id).save(prepared["seed"])
    assert child.context.load()
    assert ref not in str(child.context.get_prompt())
    denied = await child._execute_tool_call({"name": "session_search", "id": "child",
                                            "arguments": json.dumps({"record_id": refs["short"]})})
    assert denied["error"] and ordinary not in denied["error"]


def test_repeated_compaction_keeps_old_indexes_and_pages_the_list(tmp_path):
    asyncio.run(repeated_compaction(tmp_path))


async def repeated_compaction(tmp_path):
    path = tmp_path/"session.json"
    agent = make_agent(path, tmp_path/"spills")
    register(agent, "note", "kept exactly")
    c = agent.context
    c.add_user("Inspect these.")
    for i in range(16):
        await record(agent, "note", f"call-{i}")
    c.add_user("Finish " * 400)
    await c.compress_if_needed(force=True)
    old = index_ref(c)
    first = await lookup(agent, old)
    second = await lookup(agent, first["next_record_id"])
    retained = {m["tool_call_id"] for m in c.messages if m["role"] == "tool"}
    assert [r["tool_call_id"] for r in first["results"]+second["results"]] == [
        f"call-{i}" for i in range(16) if f"call-{i}" not in retained]
    newer = await record(agent, "note", "later")
    c.add_assistant("That step finished.")
    c.add_user("Next " * 400)
    await c.compress_if_needed(force=True)
    new = index_ref(c)
    assert new != old
    assert (await lookup(agent, new))["earlier_index"] == old
    await c.save_async()
    loaded = make_agent(path, tmp_path/"spills")
    assert loaded.context.load()
    assert (await lookup(loaded, new))["earlier_index"] == old
    assert (await lookup(loaded, old)) == first
    entry = next(r for r in (await lookup(loaded, new))["results"] if r["tool_call_id"] == "later")
    assert await whole(loaded, entry["record_id"]) == newer
    loaded.context.reset()
    with pytest.raises(AssertionError, match="unavailable"):
        await lookup(loaded, old)


def test_idle_preparation_and_declined_compaction_create_no_archive(tmp_path):
    asyncio.run(idle_preparation(tmp_path))


async def idle_preparation(tmp_path):
    path = tmp_path/"session.json"
    agent = make_agent(path, tmp_path/"spills")
    register(agent, "note", "x" * 3000)
    c = agent.context
    c.add_user("Read this.")
    original = await record(agent, "note", "note")
    c.add_assistant("Done.")
    c.add_user("Continue " * 200)
    c.save()
    c.remember_request(c.get_prompt(), [])
    now = time.time()
    assert await c.prepare_idle_summary(now)
    c.save()
    assert not list(SessionStore(path).history_records(archives_only=True))
    assert not c.apply_idle_summary(now + 1, 60)
    assert await c.prepare_idle_summary(now + 2)
    assert c.apply_idle_summary(now + 100, 60)
    rows = (await lookup(agent, index_ref(c)))["results"]
    assert await whole(agent, rows[0]["record_id"]) == original
    c.save()
    snapshot = copy.deepcopy(c.messages)
    # The threshold is far above this context. There is no second group or write.
    await c.compress_if_needed(threshold=10**8)
    assert c.messages == snapshot
    assert len(list(SessionStore(path).history_records(archives_only=True))) == 1


@pytest.mark.parametrize("deterministic", [False, True], ids=["hard-truncation", "completed-step-cleanup"])
def test_legacy_snapshot_can_recover_results_removed_without_a_summarizer(tmp_path, deterministic):
    path = tmp_path/"legacy.json"
    old = "historical bounded output\n" * 300
    path.write_text(json.dumps({"messages": [
        {"role": "user", "content": "Start."},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "old", "type": "function", "function": {"name": "old_reader", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "old", "content": old},
        {"role": "assistant", "content": "Done."}, {"role": "user", "content": "Next."},
    ]}), encoding="utf-8")
    agent = make_agent(path, tmp_path/"artifacts")
    c = agent.context
    assert c.load()
    c.compressor, c.compact_keep_recent, c.max_prompt_tokens = None, 0, 500
    asyncio.run(c.compress_if_needed(force=True, deterministic=deterministic))
    c.save()
    loaded = make_agent(path, tmp_path/"artifacts")
    assert loaded.context.load()
    entry, = asyncio.run(lookup(loaded, index_ref(loaded.context)))["results"]
    assert asyncio.run(whole(loaded, entry["record_id"])) == old
