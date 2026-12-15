"""Recover complete conversation records without rewriting damaged source bytes."""

import asyncio
import json

import pytest

from agent.runtime.context import AgentContext
from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.message_source import message_source_ref
from agent.runtime.session_store import SessionStore


def saved_conversation(tmp_path, branched):
    path = tmp_path / "conversation.json"
    data = {"messages": [{"role": "user", "content": "original request"},
                         {"role": "assistant", "content": "original answer"}]}
    store = SessionStore(path)
    store.save(data)
    if branched:
        branches = ConversationBranches(path)
        ticket = branches.prepare_retry(message_source_ref(data["messages"][-1], 1),
                                        branch_id="main", expected_revision=0)
        data = ticket["seed"]
        data["messages"].append({"role": "assistant", "content": "alternate answer"})
        store = SessionStore(path, branch_id=ticket["candidate_branch_id"])
        store.save(data)
        branches.finish_candidate(store.branch_id)
    return store, data


@pytest.mark.parametrize("branched", [False, True])
@pytest.mark.parametrize("tail", [b'{"type":"message","index":2',
                                  b'{"type":"message","message":{"content":"\xe4\xb8'])
def test_damaged_tail_loads_readonly_then_recovers_and_saves_without_swallowing_records(tmp_path, monkeypatch, branched, tail):
    store, data = saved_conversation(tmp_path, branched)
    store.record_end("fixture")
    dead_start = {"type": "session_started", "run_id": "dead-owner", "pid": 999999999}
    with store.jsonl_path.open("ab") as handle:
        handle.write(json.dumps(dead_start).encode() + b"\n" + tail)
    damaged = store.jsonl_path.read_bytes()
    sources = {file: (file.read_bytes(), file.stat().st_mtime_ns)
               for file in store.related_paths() if file.is_file()}
    monkeypatch.setattr(SessionStore, "_process_alive", staticmethod(lambda pid: pid != 999999999))

    reader = SessionStore(store.logical_path)
    assert reader.load(readonly=True)["messages"] == data["messages"]
    assert {file: (file.read_bytes(), file.stat().st_mtime_ns) for file in sources} == sources

    resumed = AgentContext()
    resumed.set_session(str(store.logical_path))
    assert resumed.load()
    assert resumed.messages == data["messages"]
    resumed.add_user("request after recovery")
    resumed.add_assistant("answer after recovery")
    asyncio.run(resumed.save_async())
    resumed.record_session_end("shutdown")

    after = SessionStore(store.logical_path)
    assert after.branch_id == store.branch_id
    assert after.load()["messages"] == resumed.messages
    events = after.lifecycle_events()
    assert [event["type"] for event in events[-4:]] == [
        "session_started", "session_interrupted", "session_started", "session_ended",
    ]
    assert events[-3]["run_id"] == "dead-owner"
    assert after.jsonl_path.read_bytes().startswith(damaged + b"\n")


@pytest.mark.parametrize("tail", [b'{"type":"message","index":2', b'\xe4\xb8'])
def test_existing_writer_preserves_new_message_after_damaged_tail(tmp_path, tail):
    store, data = saved_conversation(tmp_path, False)
    with store.jsonl_path.open("ab") as handle:
        handle.write(tail)
    before = store.jsonl_path.read_bytes()
    assert store.load()["messages"] == data["messages"]
    data["messages"].append({"role": "user", "content": "new complete message"})
    store.save(data, append_from=2)
    assert SessionStore(store.logical_path).load(readonly=True)["messages"] == data["messages"]
    assert store.jsonl_path.read_bytes().startswith(before + b"\n")


def test_complete_final_record_without_newline_is_preserved_before_append(tmp_path):
    store, data = saved_conversation(tmp_path, False)
    store.jsonl_path.write_bytes(store.jsonl_path.read_bytes().rstrip(b"\n"))
    before = store.jsonl_path.read_bytes()
    assert store.load()["messages"] == data["messages"]
    data["messages"].append({"role": "user", "content": "new complete message"})
    store.save(data, append_from=2)
    assert SessionStore(store.logical_path).load()["messages"] == data["messages"]
    assert store.jsonl_path.read_bytes().startswith(before + b"\n")


def test_cleared_guidance_does_not_reappear_from_old_snapshot(tmp_path):
    store = SessionStore(tmp_path / "guidance.json")
    data = {"messages": [{"role": "user", "content": "hello"}],
            "guidance_snapshot": {"version": 1, "catalog": "old guidance"}}
    store.save(data)
    data.pop("guidance_snapshot")
    store.save(data, append_from=1)
    assert SessionStore(store.logical_path).load(readonly=True).get("guidance_snapshot") == {}


@pytest.mark.parametrize("branched", [False, True])
@pytest.mark.parametrize("failure", ["before", "partial", "after_append", "snapshot"])
def test_session_save_publishes_only_matching_header_and_history(tmp_path, monkeypatch, branched, failure):
    from agent.ui.history_index import history_page

    monkeypatch.setenv("ASTRA_GUI_HISTORY_CACHE", str(tmp_path / "cache"))
    store, saved = saved_conversation(tmp_path, branched)
    saved.update(system_prompt="old", total_prompt_tokens=11)
    store.save(saved, append_from=len(saved["messages"]))
    history_page(store)
    updated = dict(saved, system_prompt="new", total_prompt_tokens=27,
                   messages=[*saved["messages"], {"role": "user", "content": "next question"},
                             {"role": "assistant", "content": "next answer"}])
    append = store._append_jsonl

    def fail(*args, **kwargs):
        raise OSError("injected save interruption")

    def interrupt(records, **kwargs):
        if failure == "partial":
            append([next(iter(records))], **kwargs)
        elif failure == "after_append":
            append(records, **kwargs)
        fail()

    with monkeypatch.context() as patch:
        if failure == "snapshot":
            patch.setattr(store, "save_snapshot", fail)
        else:
            patch.setattr(store, "_append_jsonl", interrupt)
        with pytest.raises(OSError, match="injected"):
            store.save(updated, append_from=len(saved["messages"]), snapshot=True)

    expected = updated if failure == "snapshot" else saved
    reader = SessionStore(store.logical_path)
    before = store.jsonl_path.read_bytes()
    loaded = reader.load(readonly=True)
    for key in ("system_prompt", "total_prompt_tokens", "messages"):
        assert loaded[key] == expected[key]
    assert [m["content"] for m in history_page(reader)["messages"]] == [m["content"] for m in expected["messages"]]
    assert store.jsonl_path.read_bytes() == before
    recovered = reader.load()
    recovered["messages"].append({"role": "user", "content": "after recovery"})
    reader.save(recovered, append_from=len(expected["messages"]))
    assert SessionStore(store.logical_path).load(readonly=True)["messages"] == recovered["messages"]
    assert [m["content"] for m in history_page(reader)["messages"]] == [m["content"] for m in recovered["messages"]]


def test_replaced_saved_message_survives_append_and_reopen(tmp_path):
    ctx = AgentContext()
    ctx.set_session(str(tmp_path / "conversation.json"))
    ctx.add_user("old")
    ctx.add_assistant("answer")
    ctx.save()
    ctx.replace_message_content(0, "edited")
    ctx.add_user("next")
    asyncio.run(ctx.save_async())
    assert ctx.stage_session(ctx.session_path).messages == ctx.messages


@pytest.mark.parametrize("changes", [1, 2])
def test_readonly_load_resamples_header_and_journal_together(tmp_path, monkeypatch, changes):
    writer, data = saved_conversation(tmp_path, False)
    reader = SessionStore(writer.logical_path)
    read = reader._header
    publications = []

    def publish_after_read():
        header = read()
        if len(publications) < changes:
            text = f"batch {len(publications)}"
            data["messages"].append({"role": "user", "content": text})
            data["system_prompt"] = text
            writer.save(data, append_from=len(data["messages"]) - 1)
            publications.append(text)
        return header

    monkeypatch.setattr(reader, "_header", publish_after_read)
    actual = reader.load(readonly=True)
    assert len(publications) == changes
    assert actual["messages"] == data["messages"]
    assert actual["system_prompt"] == publications[-1]


@pytest.mark.parametrize("readonly, attempts", [(True, 3), (False, 1)])
def test_load_refuses_persistent_publication_conflict(tmp_path, monkeypatch, readonly, attempts):
    writer, _ = saved_conversation(tmp_path, False)
    reader = SessionStore(writer.logical_path)
    read = reader._header
    calls = []

    def always_publish():
        header = read()
        calls.append(header)
        writer._write_header({"system_prompt": "a" * len(calls)})
        return header

    monkeypatch.setattr(reader, "_header", always_publish)
    with pytest.raises(OSError, match="Session changed during load"):
        reader.load(readonly=readonly)
    assert len(calls) == attempts


def test_readonly_load_propagates_unrelated_io_error_immediately(tmp_path, monkeypatch):
    store, _ = saved_conversation(tmp_path, False)
    calls = []

    def unavailable():
        calls.append(1)
        raise PermissionError("header unavailable")

    monkeypatch.setattr(store, "_header", unavailable)
    with pytest.raises(PermissionError, match="header unavailable"):
        store.load(readonly=True)
    assert len(calls) == 1


def test_reader_of_pending_batch_cannot_overwrite_its_later_commit(tmp_path, monkeypatch):
    from agent.runtime.session_journal import SessionWriteConflict

    writer, initial = saved_conversation(tmp_path, False)
    reader = SessionStore(writer.logical_path)
    pending = {}
    publish = writer._write_header

    def race(header):
        pending.update(reader.load())
        publish(header)

    with monkeypatch.context() as patch:
        patch.setattr(writer, "_write_header", race)
        updated = dict(initial, system_prompt="after",
                       messages=[*initial["messages"], {"role": "user", "content": "writer"}])
        writer.save(updated, append_from=2)
    assert pending["messages"] == initial["messages"]
    pending["messages"].append({"role": "user", "content": "stale"})
    with pytest.raises(SessionWriteConflict):
        reader.save(pending, append_from=2)
    restored = SessionStore(writer.logical_path).load(readonly=True)
    assert restored["system_prompt"] == "after"
    assert restored["messages"] == updated["messages"]


def test_process_exit_before_publication_hides_and_preserves_the_abandoned_tail(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    import subprocess

    from agent.cli.channel_archive_backfill import _read_journal
    from agent.runtime.process_env import direct_python_executable
    from agent.ui.history_index import history_page

    monkeypatch.setenv("ASTRA_GUI_HISTORY_CACHE", str(tmp_path / "cache"))
    path = tmp_path / "channel_weixin_private_fixture.json"
    child = """
import os, sys
from agent.runtime.session_store import SessionStore

store = SessionStore(sys.argv[1])
messages = [{"role": "user", "content": "saved", "timestamp": 100}]
store.save({"messages": messages, "system_prompt": "before"})
store._write_header = lambda header: os._exit(72)
messages.append({"role": "assistant", "content": "pending", "timestamp": 110})
store.save({"messages": messages, "system_prompt": "after"}, append_from=1)
"""
    # Keep the actual writer's handle open through recovery. On Windows its PID can
    # still be queried after exit, even though the writer can no longer publish.
    env = os.environ.copy()
    python = direct_python_executable(env)
    proc = subprocess.Popen([python, "-c", child, str(path)], cwd=Path(__file__).resolve().parents[1], env=env)
    try:
        assert proc.wait(timeout=20) == 72
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    assert not SessionStore._process_alive(proc.pid)
    store = SessionStore(path)
    monkeypatch.setattr(SessionStore, "_MMAP_MIN_BYTES", 0)
    before = store.jsonl_path.read_bytes()
    assert b"pending" in before
    view = store.load(readonly=True)
    assert view["system_prompt"] == "before"
    assert [m["content"] for m in view["messages"]] == ["saved"]
    assert [m["content"] for m in history_page(store)["messages"]] == ["saved"]
    assert [m.text for m in _read_journal(store.jsonl_path)[0]] == ["saved"]
    assert store.jsonl_path.read_bytes() == before
    view = store.load()
    view["messages"].append({"role": "assistant", "content": "replacement"})
    store.save(view, append_from=1)
    backup, = (tmp_path / ".conflicts").glob("*.uncommitted")
    assert b"pending" in backup.read_bytes()
    assert [m["content"] for m in history_page(store)["messages"]] == ["saved", "replacement"]
    assert SessionStore(path).load(readonly=True)["messages"] == view["messages"]


def test_failed_append_can_be_retried_by_its_writer(tmp_path, monkeypatch):
    writer, saved = saved_conversation(tmp_path, False)
    updated = dict(saved, messages=[*saved["messages"], {"role": "user", "content": "edited"},
                                    {"role": "assistant", "content": "added"}])
    append = writer._append_jsonl

    def fail_during_append(records, **kwargs):
        append([next(iter(records))], **kwargs)
        raise OSError("lost space")

    with monkeypatch.context() as patch:
        patch.setattr(writer, "_append_jsonl", fail_during_append)
        with pytest.raises(OSError, match="lost space"):
            writer.save(updated, append_from=2)
    writer.save(updated, append_from=2)
    assert SessionStore(writer.logical_path).load(readonly=True)["messages"] == updated["messages"]


def test_edit_while_snapshot_is_writing_is_saved_on_next_append(tmp_path, monkeypatch):
    from agent.runtime import context

    async def run():
        ctx = AgentContext()
        ctx.set_session(str(tmp_path / "editing.json"))
        ctx.add_user("a")
        original = context.durable_io

        async def edit_then_write(fn):
            ctx.replace_message_content(0, "b")
            return await original(fn)

        with monkeypatch.context() as patch:
            patch.setattr(context, "durable_io", edit_then_write)
            await ctx.save_async()
        assert ctx.stage_session(ctx.session_path).messages[0]["content"] == "a"
        ctx.add_assistant("c")
        await ctx.save_async()
        assert ctx.stage_session(ctx.session_path).messages == ctx.messages

    asyncio.run(run())
