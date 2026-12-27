"""The v4 display cache can consume only byte intervals attested by the session writer."""

import asyncio
import json
import os
import sqlite3
import threading
from contextlib import closing, suppress
from pathlib import Path

import pytest

from agent.cli import sessions
from agent.runtime import history_receipts as receipts
from agent.runtime.context import AgentContext
from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.message_source import message_source_ref
from agent.runtime.session_store import SessionStore
from agent.ui import history_index as index, queries
from agent.ui.session_ownership import claim_session


@pytest.fixture
def session(tmp_path, monkeypatch):
    folder = tmp_path / "sessions"
    folder.mkdir()
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AGENT_SESSION_DIR", str(folder))
    monkeypatch.setenv("ASTRA_GUI_HISTORY_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(sessions, "SESSION_DIR", folder)
    ctx = AgentContext(enforce_session_ownership=True)
    ctx.set_session(str(folder / "sample.json"))
    ctx.add_user("initial question")
    ctx.save()
    ctx.add_assistant("initial answer")
    ctx.save()
    assert queries.history("sample")["total"] == 2
    return ctx


@pytest.fixture
def rebuilds(monkeypatch, session):
    calls = []
    original = index._rebuild

    def observed(store, db):
        calls.append(store.branch_id)
        return original(store, db)

    monkeypatch.setattr(index, "_rebuild", observed)
    return calls


def projection(store):
    with closing(sqlite3.connect(index._cache_path(store))) as db:
        return [
            db.execute(f"SELECT * FROM {table} ORDER BY 1,2").fetchall()
            for table in ("messages", "raw_messages", "calls_messages", "metadata")
        ]


def oracle(store, page, tmp_path, monkeypatch):
    stored = projection(store)
    with monkeypatch.context() as patch:
        patch.setenv("ASTRA_GUI_HISTORY_CACHE", str(tmp_path / "full"))
        full = queries.history("sample")
        assert full == page
        assert projection(store) == stored


def test_multiple_saves_empty_header_intervals_and_hidden_projection(session, rebuilds, tmp_path, monkeypatch):
    ctx, store = session, session._session_store
    ctx.add_user("hidden wakeup", provenance="session_wakeup")
    ctx.save()
    offset = store.jsonl_path.stat().st_size
    ctx.total_prompt_tokens += 12
    asyncio.run(ctx.save_async())
    ctx.show_reasoning = not ctx.show_reasoning
    ctx.save()
    assert store.jsonl_path.stat().st_size == offset
    page = queries.history("sample")
    assert [m["content"] for m in page["messages"]] == ["initial question", "initial answer"]
    ctx.add_assistant("hidden completion")
    ctx.save()
    ctx.add_user("visible again")
    ctx.add_assistant(
        "tool call", tool_calls=[{"id": "call", "type": "function", "function": {"name": "time", "arguments": "{}"}}]
    )
    ctx.add_tool("call", "observed")
    ctx.save()
    page = queries.history("sample")
    assert page["messages"][-2]["content"] == "visible again"
    assert page["messages"][-1]["content"] == "tool call"
    assert not rebuilds
    oracle(store, page, tmp_path, monkeypatch)


def test_sync_and_threaded_save_publish_in_journal_order(session, rebuilds, monkeypatch):
    ctx, store = session, session._session_store
    entered, release, contender = threading.Event(), threading.Event(), threading.Event()
    original = receipts._publish

    def pause_first(*args):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        return original(*args)

    monkeypatch.setattr(receipts, "_publish", pause_first)
    ctx.add_user("async message")
    # Two valid independently prepared snapshots, as when an owner is copied
    # or staged, sharing the same kernel lease and process-local journal lock.
    later = store.load(readonly=True)
    later["messages"] += [{"role": "user", "content": "async message"}, {"role": "assistant", "content": "later"}]

    def sync_save():
        contender.set()
        store.save(later, append_from=3, lease=ctx._session_lease)

    async def exercise():
        first = asyncio.create_task(ctx.save_async())
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            second = asyncio.create_task(asyncio.to_thread(sync_save))
            assert await asyncio.to_thread(contender.wait, 10)
        finally:
            release.set()
        await asyncio.gather(first, second)

    asyncio.run(exercise())
    assert queries.history("sample")["messages"][-1]["content"] == "later"
    assert not rebuilds


@pytest.mark.parametrize("where", ["begin", "publish"])
@pytest.mark.parametrize("threaded", [False, True])
def test_optional_receipt_failure_preserves_canonical_success(session, rebuilds, monkeypatch, where, threaded):
    ctx, store = session, session._session_store

    def failed(*args):
        raise OSError("private cache unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(receipts.AppendCapture, where, failed)
        ctx.add_user("survives")
        if threaded:
            asyncio.run(ctx.save_async())
        else:
            ctx.save()
    assert ctx._saved_message_count == 3 and not store.write_conflicted
    assert queries.history("sample")["messages"][-1]["content"] == "survives"
    assert len(rebuilds) == 1
    ctx.add_assistant("next")
    ctx.save()
    assert [m["content"] for m in queries.history("sample")["messages"]][-2:] == ["survives", "next"]
    assert len(rebuilds) == 1


def test_receipt_directory_releases_handles_and_history_recovers(session, rebuilds):
    store = session._session_store
    receipt = receipts.cache_file(store.legacy_path, receipts.VERSION, "receipts.json")
    receipt.unlink()
    receipt.mkdir()
    for content in ("first save", "second save"):
        session.add_user(content)
        session.save()
        assert queries.history("sample")["messages"][-1]["content"] == content
    assert len(rebuilds) == 2

    fd_directory = Path("/dev/fd")
    if fd_directory.is_dir():
        identity = receipt.stat()
        for entry in fd_directory.iterdir():
            with suppress(OSError):  # The directory enumeration can close its own descriptor.
                assert not os.path.samestat(os.fstat(int(entry.name)), identity), "receipt directory still open"

    receipt.rmdir()
    session.add_user("healthy cache")
    session.save()
    assert queries.history("sample")["messages"][-1]["content"] == "healthy cache"
    assert len(rebuilds) == 2


@pytest.mark.parametrize("operation", ["rename", "delete"])
@pytest.mark.parametrize("temporary", [False, True], ids=["receipt", "staging"])
def test_cleanup_preserves_directory_at_receipt_path(session, operation, temporary):
    from agent.ui.session_actions import act

    store = session._session_store
    cache = index._cache_path(store)
    receipt = receipts.cache_file(store.legacy_path, receipts.VERSION, "receipts.json")
    occupied = receipt.with_suffix(".tmp") if temporary else receipt
    occupied.unlink(missing_ok=True)
    occupied.mkdir()
    marker = occupied / "keep"
    marker.write_bytes(b"unrelated")

    if operation == "rename":
        sessions.rename_session("sample", "moved")
        assert queries.history("moved")["total"] == 2
    else:
        assert act({"action": "delete", "name": "sample"})["deleted"]
    assert not store.exists and not cache.exists()
    assert marker.read_bytes() == b"unrelated"
    if temporary:
        assert not receipt.exists()


@pytest.mark.parametrize("region", ["existing", "appended"])
def test_changed_bytes_inside_writer_interval_roll_back_then_rebuild(session, rebuilds, monkeypatch, region):
    ctx, store = session, session._session_store
    original = receipts.AppendCapture.publish
    old_signature = index._signature(store)

    def changed(capture, target):
        # Ordinary equal-length edits occurring before the final source stat.
        with target.jsonl_path.open("r+b") as stream:
            data = stream.read()
            needle = b"initial answer" if region == "existing" else b"fresh item"
            stream.seek(data.index(needle))
            stream.write(b"edited answer!" if region == "existing" else b"other item")
        original(capture, target)

    monkeypatch.setattr(receipts.AppendCapture, "publish", changed)
    ctx.add_user("fresh item")
    ctx.save()
    assert receipts.matching_chain(store, old_signature, index._signature(store))
    page = queries.history("sample")
    texts = [m["content"] for m in page["messages"]]
    assert texts == [
        "initial question",
        "edited answer!" if region == "existing" else "initial answer",
        "fresh item" if region == "existing" else "other item",
    ]
    assert len(rebuilds) == 1


def test_lifecycle_store_without_lease_and_direct_external_append_fall_back(session, rebuilds):
    ctx, store = session, session._session_store
    ctx.record_session_end("closed")
    queries.history("sample")
    reopened = AgentContext(enforce_session_ownership=True)
    reopened.set_session(ctx.session_path)
    assert reopened.load()
    reopened.add_user("first after reopen")
    reopened.save()
    queries.history("sample")
    reopened.add_user("ordinary")
    reopened.save()
    queries.history("sample")
    assert len(rebuilds) == 2
    data = store.load(readonly=True)
    data["messages"].append({"role": "user", "content": "no lease"})
    store.save(data, append_from=4)
    queries.history("sample")
    with store.jsonl_path.open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps({"type": "message", "index": 5, "message": {"role": "user", "content": "external"}}) + "\n"
        )
    assert queries.history("sample")["messages"][-1]["content"] == "external"
    assert len(rebuilds) == 4


def test_torn_boundary_old_and_new_overriding_headers(session, rebuilds):
    ctx, store = session, session._session_store
    store.jsonl_path.write_bytes(store.jsonl_path.read_bytes().rstrip(b"\n"))
    assert queries.history("sample")["total"] == 2
    assert ctx.load()
    end = store.jsonl_path.stat().st_size
    ctx.save()
    assert store.jsonl_path.read_bytes()[end:] == b"\n"
    queries.history("sample")
    store.header_path.write_text('{"messages":[{"role":"user","content":"override"}]}')
    assert queries.history("sample")["messages"][0]["content"] == "override"
    ctx.add_user("after override")
    ctx.save()
    assert queries.history("sample")["total"] == 3
    assert len(rebuilds) == 4


@pytest.mark.parametrize("value", [False, True, 0, 99, "3", None])
def test_even_receipted_irregular_index_uses_full_replay(session, rebuilds, monkeypatch, tmp_path, value):
    ctx, store = session, session._session_store
    append = store._append_jsonl

    def unconventional(records, *, capture=None):
        def changed():
            for line in records:
                event = json.loads(line)
                if value is None:
                    del event["index"]
                else:
                    event["index"] = value
                yield json.dumps(event)

        return append(changed(), capture=capture)

    monkeypatch.setattr(store, "_append_jsonl", unconventional)
    ctx.add_user("irregular")
    ctx.save()
    page = queries.history("sample")
    assert len(rebuilds) == 1
    oracle(store, page, tmp_path, monkeypatch)


def test_previous_image_labels_are_rebuilt_even_if_the_files_have_not_changed(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_GUI_HISTORY_CACHE", str(tmp_path / "cache"))
    store = SessionStore(tmp_path / "report.json")
    source = "https://example.invalid/photos/chart.png?key=old-url-parameter"
    store.save({"messages": [{"role": "user", "content": [
        {"type": "text", "text": "Keep the chart"},
        {"type": "image_url", "image_url": {"url": source}},
    ]}]})
    original = receipts.sources(store)
    old = index._cache_path(store, version=6)
    with monkeypatch.context() as patch:
        patch.setattr(index, "_cache_path", lambda _: old)
        patch.setattr(index, "message_display_text", lambda _: "Keep the chart\n[Image: chart.png?key=old-url-parameter]")
        assert "old-url-parameter" in index.history_page(store)["messages"][0]["content"]

    for _ in range(2):
        page = index.history_page(store)
        assert page["messages"][0]["content"] == "Keep the chart\n[Image: chart.png]"
    assert receipts.sources(store) == original
    current = index._cache_path(store)
    index.discard_history_index(store)
    assert not old.exists() and not current.exists()


def test_version_upgrade_and_rename_dispose_only_old_name(session, tmp_path, monkeypatch):
    ctx, store = session, session._session_store
    v3 = index._cache_path(store, version=3)
    with closing(sqlite3.connect(v3)) as db:
        db.execute("CREATE TABLE metadata(id INTEGER PRIMARY KEY, signature TEXT, total INTEGER)")
        db.execute("INSERT INTO metadata VALUES(1,'obsolete',10000)")
        db.commit()
    index._cache_path(store).unlink()
    assert queries.history("sample")["total"] == 2
    ctx.add_user("v4")
    ctx.save()
    assert queries.history("sample")["total"] == 3
    old = [v3, index._cache_path(store), receipts.cache_file(store.legacy_path, receipts.VERSION, "receipts.json")]
    assert all(p.is_file() for p in old)
    other = tmp_path / "cache" / "unrelated"
    other.write_text("keep")
    sessions.rename_session("sample", "moved")
    assert all(not p.exists() for p in old) and other.read_text() == "keep"
    assert queries.history("moved")["total"] == 3
    moved = SessionStore(sessions.session_path("moved"))
    new_cache = index._cache_path(moved)

    def failed_cleanup(*args, **kwargs):
        raise PermissionError("cache busy")

    monkeypatch.setattr(index, "discard_history_index", failed_cleanup)
    sessions.rename_session("moved", "final")
    assert new_cache.exists() and queries.history("final")["total"] == 3


def test_lease_matches_logical_path_and_captured_branch(session, tmp_path):
    ctx, store = session, session._session_store
    other = claim_session(tmp_path / "other.json")
    assert not other.owns(store.logical_path)
    wrong = store.load(readonly=True)
    wrong["messages"].append({"role": "user", "content": "unattested"})
    before = index._signature(store)
    store.save(wrong, append_from=2, lease=other)
    assert not receipts.matching_chain(store, before, index._signature(store))
    assert ctx.load()
    ctx.add_assistant("answer")
    ctx.save()
    branches = ConversationBranches(store.logical_path)
    state = branches.state()
    msg = ctx.messages[-1]
    ticket = branches.prepare_retry(
        message_source_ref(msg, len(ctx.messages) - 1), branch_id="main", expected_revision=state["revision"]
    )
    new_id = ticket["candidate_branch_id"]
    seed = ticket["seed"]
    seed["messages"].append({"role": "assistant", "content": "branch answer"})
    SessionStore(store.logical_path, branch_id=new_id).save(seed)
    branches.finish_candidate(new_id)
    candidate = ctx.stage_session(ctx.session_path, branch_id=new_id)
    assert candidate._session_lease is ctx._session_lease
    assert candidate._session_store.legacy_path != store.legacy_path
    assert ctx._session_lease.owns(store.logical_path)
    assert not ctx._session_lease.owns(candidate._session_store.legacy_path)
    ctx.adopt_session(candidate)
    ctx.add_user("start this run")
    ctx.save()
    queries.history("sample")
    ctx.add_user("on this head")
    ctx.save()
    assert queries.history("sample")["messages"][-1]["content"] == "on this head"
    assert receipts.cache_file(candidate._session_store.legacy_path, receipts.VERSION, "receipts.json").exists()


@pytest.mark.parametrize(("initial", "boolean"), [(0, False), (1, True)])
def test_boolean_equal_to_next_raw_position_is_not_a_json_integer(session, monkeypatch, initial, boolean):
    ctx = AgentContext(enforce_session_ownership=True)
    ctx.set_session(str(sessions.session_path("bool")))
    if initial:
        ctx.add_user("first")
    ctx.save(allow_empty=True)
    assert queries.history("bool")["total"] == initial
    store = ctx._session_store
    original, append = index._rebuild, store._append_jsonl
    rebuilt = []

    def observe(*args):
        rebuilt.append(True)
        return original(*args)

    def write(records, **kwargs):
        return append((json.dumps({**json.loads(r), "index": boolean}) for r in records), **kwargs)

    monkeypatch.setattr(index, "_rebuild", observe)
    monkeypatch.setattr(store, "_append_jsonl", write)
    ctx.add_user("legacy boolean index")
    ctx.save()
    assert queries.history("bool")["total"] == initial + 1
    assert rebuilt == [True]


def test_inflight_async_save_keeps_original_branch_and_lease(session, monkeypatch):
    ctx, old_store = session, session._session_store
    branches = ConversationBranches(old_store.logical_path)
    ticket = branches.prepare_retry(message_source_ref(ctx.messages[-1], 1), branch_id="main", expected_revision=0)
    branch_id = ticket["candidate_branch_id"]
    seed = ticket["seed"]
    seed["messages"].append({"role": "assistant", "content": "alternate"})
    SessionStore(old_store.logical_path, branch_id=branch_id).save(seed)
    branches.finish_candidate(branch_id)
    staged = ctx.stage_session(ctx.session_path, branch_id=branch_id)
    started, release = threading.Event(), threading.Event()
    save = old_store.save
    old_signature = index._signature(old_store)

    def pause(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return save(*args, **kwargs)

    monkeypatch.setattr(old_store, "save", pause)

    async def switch():
        ctx.add_user("old only")
        task = asyncio.create_task(ctx.save_async())
        try:
            assert await asyncio.to_thread(started.wait, 10)
            ctx.adopt_session(staged)
            ctx.add_user("new only")
            ctx.add_assistant("new result")
            ctx.save()
        finally:
            release.set()
        await task

    asyncio.run(switch())
    assert ctx._saved_message_count == 4
    assert old_store.load(readonly=True)["messages"][-1]["content"] == "old only"
    assert receipts.matching_chain(old_store, old_signature, index._signature(old_store))
    page = queries.history("sample", branch_id=branch_id)
    assert [m["content"] for m in page["messages"]] == ["initial question", "alternate", "new only", "new result"]


def test_lost_writer_after_commit_is_replayed_once(session, rebuilds):
    import subprocess
    import sys

    child = """
import os
from agent.cli.sessions import session_path
from agent.runtime import history_receipts
from agent.runtime.context import AgentContext
from agent.ui.queries import history
ctx = AgentContext(enforce_session_ownership=True)
ctx.set_session(str(session_path("crash")))
ctx.add_user("first")
ctx.save()
history("crash")
def stop_after_commit(*args):
    os._exit(72)
history_receipts.AppendCapture.publish = stop_after_commit
ctx.add_assistant("saved before exit")
ctx.save()
"""
    repo = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-c", child], cwd=repo, env={**os.environ, "PYTHONPATH": str(repo)}, timeout=30
    )
    assert proc.returncode == 72
    assert [m["content"] for m in queries.history("crash")["messages"]] == ["first", "saved before exit"]
    assert len(rebuilds) == 1
    ctx = AgentContext(enforce_session_ownership=True)
    ctx.set_session(str(sessions.session_path("crash")))
    assert ctx.load()
    assert list(ctx._session_store.history_records())[-1][1]["type"] == "session_interrupted"
    ctx.add_user("after recovery")
    ctx.save()
    assert queries.history("crash")["total"] == 3 and len(rebuilds) == 2
    ctx.add_assistant("steady")
    ctx.save()
    assert queries.history("crash")["total"] == 4 and len(rebuilds) == 2


def test_foreign_source_ranges_eviction_and_receipt_cleanup(session, rebuilds):
    from agent.ui.session_actions import act

    ctx, store = session, session._session_store
    base = index._signature(store)
    for i in range(receipts._MAX_SEGMENTS + 1):
        ctx.add_user(f"saved-{i}")
        ctx.save()
    assert not receipts.matching_chain(store, base, index._signature(store))
    assert queries.history("sample")["total"] == ctx._saved_message_count and len(rebuilds) == 1
    ctx.add_user("visible")
    ctx.save()
    assert queries.history("sample")["messages"][-1]["content"] == "visible"
    assert len(rebuilds) == 1
    cache = index._cache_path(store)
    sidecar = receipts.cache_file(store.legacy_path, receipts.VERSION, "receipts.json")
    old = sidecar.read_bytes()
    staged = sidecar.with_suffix(".tmp")
    staged.write_bytes(b"incomplete cache hint")
    conflict = SessionStore(sessions.session_path("occupied"))
    conflict.save({"messages": [{"role": "user", "content": "another"}]})
    with pytest.raises(FileExistsError):
        sessions.rename_session("sample", "occupied")
    assert sidecar.read_bytes() == old and cache.exists()
    assert act({"action": "delete", "name": "sample"})["deleted"]
    assert not sidecar.exists() and not staged.exists() and not cache.exists()
    assert conflict.exists


def test_metadata_save_repairs_old_eof_but_never_counts_as_empty_interval(session, rebuilds):
    ctx, store = session, session._session_store
    store.jsonl_path.write_bytes(store.jsonl_path.read_bytes().rstrip(b"\n"))
    ctx.load()
    before = index._signature(store)
    queries.history("sample")
    at = store.jsonl_path.stat().st_size
    ctx.show_reasoning = not ctx.show_reasoning
    ctx.save()
    assert store.jsonl_path.read_bytes()[at:] == b"\n"
    chain = receipts.matching_chain(store, before, index._signature(store))
    assert len(chain) == 1 and (chain[0].start, chain[0].end) == (at, at + 1)
    assert queries.history("sample")["total"] == 2 and len(rebuilds) == 2


@pytest.mark.parametrize("operation", ["snapshot", "replace"])
def test_leased_snapshot_or_replacement_breaks_the_chain(session, rebuilds, operation):
    ctx, store = session, session._session_store
    before = index._signature(store)
    data = store.load(readonly=True)
    if operation == "replace":
        data["messages"] = [{"role": "user", "content": "replacement"}]
        store.save(data, append_from=0, lease=ctx._session_lease)
    else:
        store.save(data, append_from=len(data["messages"]), snapshot=True, lease=ctx._session_lease)
    assert not receipts.matching_chain(store, before, index._signature(store))
    assert queries.history("sample")["total"] == len(data["messages"]) and len(rebuilds) == 1


def test_raw_crlf_prefix_can_continue_after_full_replay(session, rebuilds, tmp_path, monkeypatch):
    ctx, store = session, session._session_store
    store.jsonl_path.write_bytes(store.jsonl_path.read_bytes().replace(b"\n", b"\r\n"))
    assert ctx.load()
    assert queries.history("sample")["total"] == 2
    ctx.add_user("after CRLF")
    ctx.save()
    page = queries.history("sample")
    assert page["total"] == 3 and len(rebuilds) == 1
    oracle(store, page, tmp_path, monkeypatch)


@pytest.mark.parametrize("large", ["header", "message"])
def test_oversize_optional_input_preserves_full_history(session, rebuilds, large, tmp_path, monkeypatch):
    ctx, store = session, session._session_store
    text = "x" * (1024 * 1024 + 1)
    if large == "header":
        ctx.system_prompt = text
    ctx.add_user(text if large == "message" else "with large header")
    ctx.save()
    page = queries.history("sample")
    assert len(rebuilds) == 1 and page["total"] == 3
    oracle(store, page, tmp_path, monkeypatch)


def test_journal_removed_between_stat_and_open_replays_surviving_snapshot(session, monkeypatch):
    store = session._session_store
    index._cache_path(store).unlink()
    original = index.io.FileIO

    def remove_before_open(path, *args, **kwargs):
        if path == store.jsonl_path:
            store.jsonl_path.unlink()
        return original(path, *args, **kwargs)

    monkeypatch.setattr(index.io, "FileIO", remove_before_open)
    page = queries.history("sample")
    assert [m["content"] for m in page["messages"]] == ["initial question"]


@pytest.mark.parametrize("copied", [False, True])
def test_matching_receipt_cannot_override_pending_publication(session, rebuilds, copied):
    store = session._session_store
    previous = index._signature(store)
    session.add_user("unpublished")
    session.save()
    [segment] = receipts.matching_chain(store, previous, index._signature(store))
    # Even a receipt whose bytes and signature match must yield to the commit boundary.
    info = store.jsonl_path.stat()
    header = store._header()
    header["_pending_journal_append"] = [info.st_dev, info.st_ino + int(copied), segment.start, os.getpid(), 1]
    store._publish_header(header)
    receipts._publish(store, segment._replace(after=index._signature(store)))
    assert receipts.matching_chain(store, previous, index._signature(store))
    for _ in range(2):
        page = queries.history("sample")
        assert [m["content"] for m in page["messages"]] == ["initial question", "initial answer"]
        assert bool(page.get("warning")) == copied
    assert len(rebuilds) == (2 if copied else 1)
