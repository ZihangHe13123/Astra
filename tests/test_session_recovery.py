"""Recover complete conversation records without rewriting damaged source bytes."""

import asyncio
import copy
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


@pytest.mark.parametrize("threaded", [False, True])
@pytest.mark.parametrize("checkpointed", [False, True])
def test_saving_partial_tool_batch_preserves_live_calls_and_replaces_recovery_copy(tmp_path, threaded, checkpointed):
    ctx = AgentContext()
    ctx.set_session(str(tmp_path / "batch.json"))
    ctx.add_user("collect both results")
    ctx.save()
    prefix = ctx.saved_prefix()
    ctx.add_assistant("checking", [
        {"id": key, "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
        for key in ("a", "b")
    ])
    if checkpointed:
        assert ctx.tool_batch_checkpoint()["saved_prefix"] == prefix
    ctx.add_tool("a", "first receipt")
    pending = copy.deepcopy(ctx.messages)
    cost = ctx.estimate_prompt_tokens()
    if threaded:
        asyncio.run(ctx.save_async())
    else:
        ctx.save()

    # A crash here must leave a valid replay, never half of a call/result batch.
    interim = ctx.stage_session(ctx.session_path).messages
    assert not any(m.get("tool_calls") or m["role"] == "tool" for m in interim)
    if checkpointed:
        assert interim == pending[:prefix["count"]]
    else:
        # Without a task journal there is no way to reconstruct this prose.
        assert "checking" in interim[-1]["content"]
    assert ctx.messages == pending
    assert ctx.estimate_prompt_tokens() == cost
    assert ctx.saved_prefix() == prefix
    assert ctx.has_unsaved_messages

    ctx.add_tool("b", "second receipt")
    asyncio.run(ctx.save_async())
    assert not ctx.has_unsaved_messages
    ctx.add_assistant("finished")
    ctx.save()
    assert ctx.stage_session(ctx.session_path).messages == ctx.messages
    assert [m["content"] for m in ctx.messages if m["role"] == "tool"] == ["first receipt", "second receipt"]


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


def test_summary_published_while_settings_are_saving_is_kept_on_next_append(tmp_path, monkeypatch):
    from agent.runtime import context

    class Summary:
        async def compress(self, messages, max_prompt_tokens, force=False):
            return [messages[0], {"role": "assistant", "content": "saved summary"}, messages[-1]]

    async def run():
        ctx = AgentContext(system_prompt="system")
        ctx.set_session(str(tmp_path / "compacting.json"))
        ctx.add_user("first")
        ctx.add_assistant("answer")
        ctx.add_user("next")
        ctx.save()
        ctx.compressor = Summary()
        write = context.durable_io

        async def compact_during_save(fn):
            await ctx.compress_if_needed(force=True)
            return await write(fn)

        with monkeypatch.context() as patch:
            patch.setattr(context, "durable_io", compact_during_save)
            ctx.show_reasoning = not ctx.show_reasoning
            await ctx.save_async()
        ctx.add_assistant("done")
        await ctx.save_async()
        assert ctx.messages[0]["content"] == "saved summary"
        assert ctx.stage_session(ctx.session_path).messages == ctx.messages

    asyncio.run(run())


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


@pytest.mark.parametrize("ownership", ["none", "other", "same", "legacy", "unleased"])
def test_only_current_session_lease_overrides_a_reused_pending_pid(tmp_path, monkeypatch, ownership):
    from agent.ui.session_ownership import claim_session

    writer, saved = saved_conversation(tmp_path, False)
    offset = writer.jsonl_path.stat().st_size
    info = writer.jsonl_path.stat()
    # Let the real writer prepare its marker, then simulate the PID being reused.
    failed = dict(saved, messages=[*saved["messages"], {"role": "user", "content": "unpublished"}])
    prior = None if ownership == "unleased" else claim_session(writer.logical_path)
    with monkeypatch.context() as patch:
        def interrupt(_header):
            raise OSError("interrupted")
        patch.setattr(writer, "_write_header", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            writer.save(failed, append_from=2, lease=prior)
    tail = writer.jsonl_path.read_bytes()[offset:]
    assert b"unpublished" in tail
    pending = writer._header()
    marker = pending["_pending_journal_append"]
    marker[3] = 987654321
    if ownership == "legacy":
        # A five-integer marker from before lease evidence was recorded.
        pending = {"_pending_journal_append": [info.st_dev, info.st_ino, offset, marker[3], 1]}
    writer._publish_header(pending)
    store = SessionStore(writer.logical_path)
    data = store.load()
    assert data["messages"] == saved["messages"]
    data["messages"].append({"role": "user", "content": "after recovery"})
    monkeypatch.setattr(store, "_process_alive", lambda pid: True)
    lease = None if ownership == "none" else claim_session(
        writer.logical_path if ownership != "other" else tmp_path / "other.json")
    if ownership != "same":
        with pytest.raises(OSError, match="in progress"):
            store.save(data, append_from=2, lease=lease)
        assert store.jsonl_path.read_bytes().endswith(tail)
        assert SessionStore(writer.logical_path).load(readonly=True)["messages"] == saved["messages"]
        return
    store.save(data, append_from=2, lease=lease)
    assert SessionStore(writer.logical_path).load(readonly=True)["messages"] == data["messages"]
    assert [p.read_bytes() for p in (tmp_path / ".conflicts").glob("*.uncommitted")] == [tail]


@pytest.mark.parametrize("how", ["sync", "async"])
def test_local_context_save_failure_has_a_distinct_safe_message(tmp_path, monkeypatch, how):
    from agent.cli.backend import _stream_error_message

    context = AgentContext()
    context.set_session(str(tmp_path / "session.json"))
    context.add_user("test message")

    def fail(*args, **kwargs):
        raise PermissionError("private-path-sentinel")

    with monkeypatch.context() as patch:
        patch.setattr(context._session_store, "_write_header", fail)
        with pytest.raises(OSError) as caught:
            if how == "sync":
                context.save()
            else:
                asyncio.run(context.save_async())
    message = _stream_error_message(caught.value)
    assert "本地" in message and "保存" in message and "private-path-sentinel" not in message
    assert "Provider" not in message
    assert "Provider" in _stream_error_message(ConnectionResetError("test transport error"))
    context.save()
    assert [m["content"] for m in SessionStore(context.session_path).load()["messages"]] == ["test message"]


@pytest.mark.parametrize("winerror", [5, 32])
def test_session_json_replace_waits_for_windows_reader_and_uses_own_temporary(tmp_path, monkeypatch, winerror):
    import os

    store, saved = saved_conversation(tmp_path, False)
    targets = [store.snapshot_path, store.header_path, store.hindsight_sync_path]
    for path in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_suffix(".tmp").write_text("unrelated")
    real_replace = os.replace
    attempts = {}

    def busy_once(src, dst):
        if dst in targets:
            attempts[dst] = attempts.get(dst, 0) + 1
            if attempts[dst] == 1:
                busy = PermissionError("file in use")
                busy.winerror = winerror
                raise busy
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", busy_once)
    saved["system_prompt"] = "updated"
    store.save(saved, append_from=2, snapshot=True)
    store.save_hindsight_sync_state({"cursor": 3})
    assert attempts == dict.fromkeys(targets, 2)
    assert [p.with_suffix(".tmp").read_text() for p in targets] == ["unrelated"] * 3
    assert json.loads(store.snapshot_path.read_text())["system_prompt"] == "updated"
    assert SessionStore(store.logical_path).load()["system_prompt"] == "updated"
    assert store.load_hindsight_sync_state() == {"cursor": 3}


def test_snapshot_permanent_failure_preserves_previous_bytes_and_cleans_temporary(tmp_path, monkeypatch):
    import os

    store, _ = saved_conversation(tmp_path, False)
    before = store.snapshot_path.read_bytes()
    files = set(tmp_path.iterdir())
    attempts = []

    def fail(src, dst):
        attempts.append(src)
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(PermissionError, match="read-only"):
        store.save_snapshot({"messages": []})
    assert len(attempts) == 1 and set(tmp_path.iterdir()) == files
    assert store.snapshot_path.read_bytes() == before


def _exit_before_replace(store, kind):
    import os
    import subprocess
    from pathlib import Path
    from agent.runtime.process_env import direct_python_executable

    child = """
import os, sys
from agent.runtime.session_store import SessionStore
store = SessionStore(sys.argv[1], branch_id=sys.argv[2])
sync = sys.argv[3] == "sync"
replace = os.replace
def stop(src, dst):
    if dst == (store.hindsight_sync_path if sync else store.snapshot_path):
        os._exit(77)
    replace(src, dst)
os.replace = stop
if sync:
    store.save_hindsight_sync_state({"cursor": "fixture-only-marker"})
else:
    store.save({"messages": [{"role":"user", "content":"fixture-only-marker"}]}, snapshot=True)
"""
    env = os.environ.copy()
    result = subprocess.run([direct_python_executable(env), "-c", child, str(store.logical_path), store.branch_id, kind],
                            env=env,
                            cwd=Path(__file__).resolve().parents[1], timeout=20)
    assert result.returncode == 77


@pytest.mark.parametrize("recover_first", [True, False])
def test_crash_before_snapshot_publish_leaves_no_private_copy_after_delete(tmp_path, monkeypatch, recover_first):
    from agent.cli import sessions

    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENT_TASK_DB", str(tmp_path / "tasks.db"))
    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path)
    path = sessions.session_path("fixture")
    _exit_before_replace(SessionStore(path), "snapshot")
    [leftover] = [p for p in tmp_path.glob("*.tmp") if b"fixture-only-marker" in p.read_bytes()]
    unrelated = tmp_path / ".session-unattributed.tmp"
    unrelated.write_text("other")
    store = SessionStore(path)
    assert store.load(readonly=True)["messages"][0]["content"] == "fixture-only-marker"
    assert leftover.exists()
    if recover_first:
        restored = store.load()
        store.save(restored, append_from=1, snapshot=True)
        assert not leftover.exists()
    sessions.delete_session("fixture")
    assert not leftover.exists() and unrelated.read_text() == "other"


def test_cleanup_does_not_touch_a_live_snapshot_or_another_session(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    store, saved = saved_conversation(tmp_path, False)
    other = SessionStore(tmp_path / "conversation2.json")
    other.save(saved)
    replace = os.replace

    def check(src, dst):
        if dst == store.snapshot_path:
            with monkeypatch.context() as patch:
                patch.setattr(other, "_process_alive", lambda _pid: False)
                other.load()
                assert Path(src).exists()
            store.load()
            assert Path(src).exists()
        replace(src, dst)

    monkeypatch.setattr(os, "replace", check)
    store.save_snapshot(saved)


def test_snapshot_name_does_not_grow_with_long_session_name(tmp_path):
    name = "长" * 74
    store = SessionStore(tmp_path / (name + ".json"))
    store.save({"messages": [{"role": "user", "content": "saved"}]})
    assert store.load()["messages"][0]["content"] == "saved"


def test_leased_process_cannot_discard_an_unleased_writers_live_append(tmp_path, monkeypatch):
    import os
    import subprocess
    from pathlib import Path

    from agent.runtime.process_env import direct_python_executable

    writer, saved = saved_conversation(tmp_path, False)
    publish = writer._write_header
    probe = """
import sys
from agent.runtime.context import AgentContext, SessionSaveError

reader = AgentContext(enforce_session_ownership=True)
reader.set_session(sys.argv[1])
assert reader.load()
reader.add_user("competing write")
try:
    reader.save()
except SessionSaveError as exc:
    assert "still in progress" in str(exc.__cause__)
else:
    raise AssertionError("took over a live journal")
"""
    attempted = []

    def paused(header):
        env = os.environ.copy()
        subprocess.run([direct_python_executable(env), "-c", probe, str(writer.logical_path)], env=env,
                       cwd=Path(__file__).resolve().parents[1], timeout=20, check=True)
        attempted.append(True)
        publish(header)

    monkeypatch.setattr(writer, "_write_header", paused)
    saved["messages"].append({"role": "user", "content": "live append"})
    writer.save(saved, append_from=2)
    assert attempted == [True]
    assert SessionStore(writer.logical_path).load(readonly=True)["messages"] == saved["messages"]
    assert not list((tmp_path / ".conflicts").glob("*.uncommitted"))


def test_delete_finds_interrupted_first_sync_on_an_inactive_branch(tmp_path, monkeypatch):
    from agent.cli import sessions

    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    candidate, _ = saved_conversation(tmp_path, True)
    branches = ConversationBranches(candidate.logical_path)
    branches.select_head("main", branch_id=candidate.branch_id,
                         expected_revision=branches.state(candidate.branch_id)["revision"])
    _exit_before_replace(candidate, "sync")
    [staged] = candidate.hindsight_sync_path.parent.glob("*.tmp")
    assert not candidate.hindsight_sync_path.exists()
    sessions.delete_session(candidate.logical_path.stem)
    assert not staged.exists()


def _interrupted_journal(tmp_path, monkeypatch, case):
    import shutil

    directory = tmp_path / "original"
    directory.mkdir()
    path = directory / "sample.json"
    store = SessionStore(path)
    messages = [{"role": "user", "content": "第一问", "timestamp": 100},
                {"role": "assistant", "content": "第一答", "timestamp": 110}]
    store.save({"messages": messages})
    # Keep a two-message snapshot by default, or publish a full snapshot for the control case.
    messages.append({"role": "user", "content": "第二问", "timestamp": 120})
    store.save({"messages": messages}, append_from=2, snapshot=case == "full_snapshot")
    published = store.jsonl_path.read_bytes()

    def refuse_header(_):
        raise OSError("stop before publication")

    monkeypatch.setattr(store, "_write_header", refuse_header)
    unpublished = [
        {"role": "assistant", "content": "not-published", "timestamp": 130,
         "tool_calls": [{"id": "one", "type": "function", "function": {"name": "probe", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "one", "content": "not-published 尾部", "timestamp": 140},
    ]
    with pytest.raises(OSError, match="stop before publication"):
        store.save({"messages": messages + unpublished}, append_from=3)

    if case.startswith("copy"):
        path = shutil.copytree(directory, tmp_path / "copy") / path.name
    store = SessionStore(path)
    raw = store.jsonl_path.read_bytes()
    assert raw.startswith(published) and raw.count(b"not-published") == 2
    if case.endswith("partial"):
        store.jsonl_path.write_bytes(raw[:raw.index("尾部".encode()) + 1])
    elif case in {"empty", "empty_no_snapshot"}:
        store.jsonl_path.write_bytes(b"")
        if case == "empty_no_snapshot":
            store.snapshot_path.unlink()
    elif case in {"lost_record", "full_snapshot"}:
        store.jsonl_path.write_bytes(published[:published.rfind(b"\n", 0, -1) + 1])
    elif case == "torn_record":
        store.jsonl_path.write_bytes(published[:published.index("第二问".encode()) + 1])
    elif case == "lost_newline":
        store.jsonl_path.write_bytes(published.rstrip(b"\n"))
    return store, messages, published


@pytest.mark.parametrize("case", ["copy", "copy_partial", "lost_record", "torn_record", "lost_newline"])
@pytest.mark.parametrize("mmap", [False, True])
def test_incomplete_save_allows_only_a_bounded_readonly_preview(tmp_path, monkeypatch, case, mmap, caplog):
    from agent.cli import sessions
    from agent.cli.channel_archive_backfill import _read_journal
    from agent.ui.queries import history

    monkeypatch.setenv("ASTRA_GUI_HISTORY_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(SessionStore, "_MMAP_MIN_BYTES", 0 if mmap else 1_000_000)
    store, committed, _ = _interrupted_journal(tmp_path, monkeypatch, case)
    monkeypatch.setattr(sessions, "SESSION_DIR", store.logical_path.parent)
    expected = committed[:2] if case in {"lost_record", "torn_record"} else committed
    originals = {file: file.read_bytes() for file in (store.jsonl_path, store.header_path, store.snapshot_path)}
    assert store.load(readonly=True)["messages"] == expected
    assert "incomplete save" in caplog.text and "not-published" not in caplog.text
    first = history("sample", limit=1)
    earlier = history("sample", before=first["before"], branch_id=first["branch_id"])
    assert first["warning"] and earlier["warning"] == first["warning"]
    assert [r["content"] for r in earlier["messages"] + first["messages"]] == [m["content"] for m in expected]
    rows, stats = _read_journal(store.jsonl_path)
    assert [row.text for row in rows] == [m["content"] for m in expected]
    assert not stats.bad_lines
    assert not (store.logical_path.parent / ".conflicts").exists()
    with pytest.raises(OSError):
        AgentContext().stage_session(str(store.logical_path))
    with pytest.raises(OSError):
        SessionStore(store.logical_path).load()
    with pytest.raises(OSError):
        store.save({"messages": expected})
    with pytest.raises(OSError):
        store.export_markdown("sample", tmp_path / "out.md")
    assert not (tmp_path / "out.md").exists()
    assert all(file.read_bytes() == before for file, before in originals.items())


@pytest.mark.parametrize("case", ["same", "same_partial"])
def test_valid_pending_marker_never_exposes_a_complete_uncommitted_tool_record(tmp_path, monkeypatch, case):
    from agent.ui.history_index import history_page

    monkeypatch.setenv("ASTRA_GUI_HISTORY_CACHE", str(tmp_path / "cache"))
    store, expected, published = _interrupted_journal(tmp_path, monkeypatch, case)
    before = store.jsonl_path.read_bytes()
    assert store.load(readonly=True)["messages"] == expected
    page = history_page(store)
    assert "warning" not in page and page["total"] == len(expected)
    assert store.jsonl_path.read_bytes() == before
    saved = store.load()
    saved["messages"].append({"role": "assistant", "content": "replacement"})
    store.save(saved, append_from=len(expected))
    [backup] = (store.logical_path.parent / ".conflicts").glob("*.uncommitted")
    assert backup.read_bytes() == before[len(published):]
    assert SessionStore(store.logical_path).load(readonly=True)["messages"] == saved["messages"]


def test_partial_preview_rechecks_publication_after_the_file_is_replaced(tmp_path, monkeypatch):
    store, committed, published = _interrupted_journal(tmp_path, monkeypatch, "copy")
    previous = store._replay_jsonl_with_lifecycle
    prefix = published[:published.rfind(b"\n", 0, -1) + 1]
    hidden = b'{"type":"message","message":{"role":"user","content":"new"}}\n'
    assert len(prefix + hidden) <= len(published)

    def replace_before_replay(*args, **kwargs):
        monkeypatch.setattr(store, "_replay_jsonl_with_lifecycle", previous)
        other = tmp_path / "other"
        other.write_bytes(prefix + hidden)
        other.replace(store.jsonl_path)
        info = store.jsonl_path.stat()
        header = store._header()
        header["_pending_journal_append"][:3] = [info.st_dev, info.st_ino, len(prefix)]
        store._publish_header(header)
        return previous(*args, **kwargs)

    monkeypatch.setattr(store, "_replay_jsonl_with_lifecycle", replace_before_replay)
    assert store.load(readonly=True)["messages"] == committed[:2]


def test_pending_preview_cannot_seed_a_branch_or_an_archive_write(tmp_path, monkeypatch):
    from agent.cli.channel_archive_backfill import _read_journal

    store, committed, _ = _interrupted_journal(tmp_path, monkeypatch, "copy")
    before = store.jsonl_path.read_bytes()
    assert store.load(readonly=True)["messages"] == committed
    with pytest.raises(OSError):
        ConversationBranches(store.logical_path).prepare_retry(
            message_source_ref(committed[1], 1), branch_id="main", expected_revision=0)
    with pytest.raises(OSError):
        _read_journal(store.jsonl_path, preview=False)
    assert store.jsonl_path.read_bytes() == before


@pytest.mark.parametrize("case", ["same", "copy"])
@pytest.mark.parametrize("index", [None, 0, 1, 2, 3, 4])
def test_preview_rejects_invalid_publication_boundaries(tmp_path, monkeypatch, case, index):
    store, _, _ = _interrupted_journal(tmp_path, monkeypatch, case)
    header = store._header()
    if index is None:
        header["_pending_journal_append"] = [1]
    else:
        header["_pending_journal_append"][index] = -1
    store._publish_header(header)
    with pytest.raises(OSError):
        store.load(readonly=True)
    with pytest.raises(OSError):
        SessionStore(store.logical_path).save({"messages": []})


@pytest.mark.parametrize(("case", "shown", "archived"), [
    ("empty", 2, 0), ("empty_no_snapshot", 0, 0), ("full_snapshot", 3, 2),
])
def test_preview_preserves_valid_snapshot_without_inventing_archive_rows(tmp_path, monkeypatch, case, shown, archived):
    from agent.cli.channel_archive_backfill import _read_journal
    from agent.ui.history_index import history_page

    monkeypatch.setenv("ASTRA_GUI_HISTORY_CACHE", str(tmp_path / "cache"))
    store, committed, _ = _interrupted_journal(tmp_path, monkeypatch, case)
    assert store.load(readonly=True)["messages"] == committed[:shown]
    page = history_page(store)
    assert page["warning"] and page["total"] == shown
    assert [row["content"] for row in page["messages"]] == [m["content"] for m in committed[:shown]]
    rows, stats = _read_journal(store.jsonl_path)
    assert [row.text for row in rows] == [m["content"] for m in committed[:archived]]
    assert not stats.bad_lines
    with pytest.raises(OSError):
        store.load(readonly=True, allow_partial=False)
    with pytest.raises(OSError):
        SessionStore(store.logical_path).save({"messages": committed[:shown]})


@pytest.mark.parametrize("case", ["lost_record", "full_snapshot"])
def test_pending_save_without_a_journal_only_previews_the_surviving_snapshot(tmp_path, monkeypatch, case):
    from agent.cli import sessions
    from agent.ui.queries import history

    monkeypatch.setenv("ASTRA_GUI_HISTORY_CACHE", str(tmp_path / "cache"))
    store, committed, published = _interrupted_journal(tmp_path, monkeypatch, case)
    monkeypatch.setattr(sessions, "SESSION_DIR", store.logical_path.parent)
    store.jsonl_path.unlink()
    saved = {path: path.read_bytes() for path in (store.header_path, store.snapshot_path)}
    expected = committed if case == "full_snapshot" else committed[:2]

    for _ in range(2):
        page = history("sample")
        assert page.get("warning") and "只读" in page["warning"]
        assert [item["content"] for item in page["messages"]] == [m["content"] for m in expected]
        assert store.load(readonly=True)["messages"] == expected
    with pytest.raises(OSError):
        store.observe_staged_load()
    with pytest.raises(OSError):
        store.load(readonly=True, allow_partial=False)
    with pytest.raises(OSError):
        SessionStore(store.logical_path).save({"messages": committed})
    with pytest.raises(OSError):
        store.export_markdown("sample", tmp_path / "out.md")
    assert not store.jsonl_path.exists() and not (tmp_path / "out.md").exists()
    assert all(path.read_bytes() == data for path, data in saved.items())

    # A restored, published journal should no longer carry a warning or stale rows.
    store.jsonl_path.write_bytes(published)
    store.header_path.write_text("{}", encoding="utf-8")
    page = history("sample")
    assert not page.get("warning")
    assert [item["content"] for item in page["messages"]] == [m["content"] for m in committed]


def test_missing_journal_still_requires_a_valid_pending_marker(tmp_path, monkeypatch):
    from agent.ui.history_index import history_page

    monkeypatch.setenv("ASTRA_GUI_HISTORY_CACHE", str(tmp_path / "cache"))
    store, _, _ = _interrupted_journal(tmp_path, monkeypatch, "copy")
    store.jsonl_path.unlink()
    store._publish_header({"_pending_journal_append": [1, 2, -1, 3, 4]})
    with pytest.raises(OSError):
        history_page(store)
    with pytest.raises(OSError):
        store.load(readonly=True)
