"""Round-two regressions through the scheduled writer and user-facing memory commands."""

import asyncio
import builtins
import io
import os
from contextlib import closing
from datetime import datetime
import json
import re
import sqlite3
import threading
import time

import httpx
import pytest

from agent.channels.approvals import hide_credentials, approval_prompt
from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.memory_records import MemoryRecordRepository
from agent.runtime.message_source import message_source_ref
from agent.runtime.session_store import SessionStore
from agent.runtime.wiki.common import local_day
from agent.runtime.wiki.writer import LIMIT
from wiki_p2_support import call, msg, wiki_home as wiki_home


def branch_answer(h, original, messages):
    handoff = ConversationBranches(original.logical_path)
    draft = handoff.prepare_retry(
        message_source_ref(messages[-1], len(messages) - 1), branch_id="main", expected_revision=0
    )
    stamp = messages[-1]["timestamp"]
    fresh = msg("assistant", "answer unique to branch", stamp + 1)
    seed = draft["seed"]
    seed["messages"].append(fresh)
    branch = draft["candidate_branch_id"]
    SessionStore(original.logical_path, branch_id=branch).save(seed)
    handoff.finish_candidate(branch, expected_revision=draft["revision"])
    h.archive_messages("desktop", [fresh])
    return branch


def test_three_idle_scans_stat_only_and_explicit_run(wiki_home, monkeypatch):
    h = wiki_home
    old = h.now - 30 * 86400
    h.session("old", [msg("user", "old archive text", old)])
    h.session("outbound", [msg("assistant", "delivered notice", h.now - 3000)])
    fresh = h.session()
    h.on()
    scans = []
    original = h.writer.source.candidates

    def scan(now):
        scans.append(now)
        return original(now)

    monkeypatch.setattr(h.writer.source, "candidates", scan)
    asyncio.run(h.writer.run_idle())
    assert sorted((r["session_key"], r["status"]) for r in h.rows("SELECT * FROM wiki_digests")) == [
        ("desktop", "merged"),
        ("old", "empty"),
        ("outbound", "empty"),
    ]
    assert all(r["end_offset"] > 0 for r in h.rows("SELECT end_offset FROM wiki_digests"))
    initial = len(h.sent)
    opens = []
    directory = str(h.directory) + "/"

    def observed(opener):
        def open_file(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and os.fspath(path).startswith(directory):
                opens.append(os.fspath(path))
            return opener(path, *args, **kwargs)

        return open_file

    with monkeypatch.context() as watch:
        for module in (builtins, io, os):
            watch.setattr(module, "open", observed(module.open))
        for _ in range(2):
            h.now += 16
            asyncio.run(h.writer.run_idle())
        assert len(scans) == 1
        for _ in range(2):
            h.now += 601
            asyncio.run(h.writer.run_idle())
            assert "待扫描会话 0" in h.command("status")
        assert len(scans) == 3 and not opens and len(h.sent) == initial
        h.command("run")
        asyncio.run(h.writer.run_idle())
        assert len(scans) == 4 and not opens
    h.session("old", [msg("user", "fresh message after empty cursor", h.now - 2000)], append=True)
    h.run(manual=True)
    assert "fresh message after empty cursor" in h.sent[initial][1] and "old archive text" not in h.sent[initial][1]
    assert fresh.exists


def test_inherited_fingerprints_and_archive_owners_are_shared_but_offsets_are_not(wiki_home):
    h = wiki_home
    stamp = h.now - 4000
    messages = [
        msg("user", "inherited private question", stamp),
        msg("assistant", "first answer", stamp + 1),
        msg("user", "repeated question", stamp + 2),
        msg("assistant", "answer being retried", stamp + 3),
    ]
    store = h.session(messages=messages)
    h.on()
    h.run()
    branch = branch_answer(h, store, messages)
    first = len(h.sent)

    def cite_answer(req, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            cited = re.search(r"(?m)^\[(a\d+) ", text)[1]
            return {"claims": [{"kind": "finding", "subject": "Retry", "text": "Branch evidence", "cites": [cited]}]}
        return h.answer(req, packet)

    h.handler = cite_answer
    h.run()
    text = h.sent[first][1]
    assert "answer unique to branch" in text and all(
        v not in text for v in ["inherited private", "first answer", "repeated question", "answer being retried"]
    )
    rows = h.rows("SELECT * FROM wiki_digests ORDER BY id")
    assert [(r["branch"], r["start_offset"]) for r in rows] == [("main", 0), (branch, 0)]
    assert json.loads(rows[-1]["claims"])[0]["refs"][0]["ref"] == "archive:5"
    assert set(json.loads(rows[-1]["checkpoint"])["archive_users"]) == {1, 3}
    before = len(h.sent)
    h.run()
    assert len(h.sent) == before


@pytest.mark.parametrize("bad", ["manifest", "escaping_link", "split"])
def test_session_quarantine_survives_restart_and_reports_only_types(wiki_home, monkeypatch, bad):
    from agent.runtime.wiki import source
    from agent.runtime.wiki.common import InputError

    h = wiki_home
    key = "private-session-name"
    bad_store = h.session(key)
    manifest = ConversationBranches(bad_store.logical_path).manifest_path
    if bad == "manifest":
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text("not json")
    elif bad == "escaping_link":
        fake = h.root / "outside.json"
        fake.write_text("{}")
        bad_store.jsonl_path.unlink()
        bad_store.jsonl_path.symlink_to(fake)
    else:
        pack = source.parts

        def malformed(sc, title, *args):
            if key in title:
                raise InputError("private-marker-must-not-leak")
            return pack(sc, title, *args)

        monkeypatch.setattr(source, "parts", malformed)
    h.session("healthy")
    h.on()
    h.run()
    assert any("Synthetic healthy" in text for _, text, _ in h.sent)
    assert [r["session_key"] for r in h.rows("SELECT session_key FROM wiki_digests")] == ["healthy"]
    status = h.command()
    error = "OSError" if bad == "manifest" else "InputError"
    assert "暂停会话 1" in status and error in status and key not in status and "private-marker" not in status
    observed = h.rows("SELECT retry_at FROM wiki_session_work WHERE session_key=?", (key,))[0]["retry_at"]
    assert observed == h.now + 86400 and not h.writer.storage.summary(local_day(h.now))["backoff"]
    h.writer = h.new_writer()
    h.now += 601
    h.run()
    assert h.rows("SELECT retry_at FROM wiki_session_work WHERE session_key=?", (key,))[0]["retry_at"] == observed
    if bad == "manifest":
        manifest.unlink()
        h.run(manual=True)
        assert len(h.rows("SELECT * FROM wiki_digests WHERE session_key=?", (key,))) == 1
    else:
        h.now = observed + 1
        h.run(manual=True)
        assert (
            h.rows("SELECT retry_at FROM wiki_session_work WHERE session_key=?", (key,))[0]["retry_at"] == h.now + 86400
        )


def test_credential_block_and_undated_tool_do_not_starve_later_sessions(wiki_home):
    h = wiki_home
    now = h.now - 3000
    h.session("a-old", [msg("user", "my key is fixture-key-value", now)])
    note = [
        msg("user", "inspect", now),
        {"role": "assistant", "content": "", "tool_calls": [call("read_file", {"path": "notes.txt"}, "f")]},
        {"role": "tool", "tool_call_id": "f", "content": "dated through its turn"},
        msg("assistant", "finished", now + 1),
    ]
    h.session("b-note", note)
    h.session("z-good")

    def answer(req, packet):
        text = packet["messages"][-1]["content"]
        if "Synthetic b-note" in text:
            cid = re.search(r"\[(t\d+\.\d+) read_file", text)[1]
            return {"claims": [{"kind": "finding", "subject": "Notes", "text": "Read the notes", "cites": [cid]}]}
        return h.answer(req, packet)

    h.handler = answer
    h.on()
    h.run()
    rows = h.rows("SELECT * FROM wiki_digests ORDER BY session_key")
    assert [(r["session_key"], r["status"]) for r in rows] == [
        ("a-old", "skipped_credential"),
        ("b-note", "merged"),
        ("z-good", "merged"),
    ]
    assert len(h.sent) == 3 and all("fixture-key-value" not in text for _, text, _ in h.sent)
    (claim,) = json.loads(rows[1]["claims"])
    assert claim["refs"][0]["ts"] == now and claim["date"] == datetime.fromtimestamp(now).date().isoformat()
    h.run(manual=True)
    assert len(h.sent) == 3


def test_hindsight_family_never_enters_an_outgoing_request(wiki_home):
    h = wiki_home
    now = h.now - 3000
    names = ["hindsight_reflect", "hindsight_retain", "hindsight_future"]
    messages = [
        msg("user", "inspect", now),
        msg("assistant", "", now + 1, tool_calls=[call(n, {"q": "rehydrated private argument"}, n) for n in names]),
    ]
    messages.extend(msg("tool", "rehydrated private result", now + 2, tool_call_id=n) for n in names)
    h.session(messages=messages + [msg("assistant", "done", now + 3)])
    h.on()
    h.run()
    assert all("rehydrated private" not in text for _, text, _ in h.sent)
    assert all("[tool " + name + ": not included]" in h.sent[0][1] for name in names)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("curl -uperson:pw", "curl -uperson:…"),
        ("curl -u :TOKEN", "curl -u :…"),
        ("curl -u KEY:", "curl -u …:"),
        ("curl -Uproxy:pw", "curl -Uproxy:…"),
        ("curl -U :TOKEN", "curl -U :…"),
        ("curl -U KEY:", "curl -U …:"),
        ("curl --proxy-user=proxy:pw", "curl --proxy-user=proxy:…"),
        ("curl --proxy-user 'proxy:a b'", "curl --proxy-user 'proxy:…'"),
        ("curl --user=KEY:", "curl --user=…:"),
        ("curl --proxy-user=:TOKEN", "curl --proxy-user=:…"),
        ("docker run -u 1000:1000", "docker run -u 1000:1000"),
        ("rsync -u host:/path ./", "rsync -u host:/path ./"),
        ("ps -u root:wheel", "ps -u root:wheel"),
        ("sort -u -t: -k1,1 /etc/passwd", "sort -u -t: -k1,1 /etc/passwd"),
        ("git push -u origin HEAD:main", "git push -u origin HEAD:main"),
        ("echo curl -u user:word", "echo curl -u user:…"),
        ("curl -u real:pw | rsync -u host:/path", "curl -u real:… | rsync -u host:…"),
    ],
)
def test_curl_command_boundaries(command, expected):
    assert hide_credentials(command) == expected
    assert expected in approval_prompt(
        {"kind": "memory_forget", "approval_title": "Example", "approval_summary": command}, 60
    )


def test_legacy_index_content_is_cleaned_on_every_reopen(wiki_home):
    h = wiki_home
    repo = h.memory.record_store
    assert repo.fts_enabled
    ordinary = repo.add(kind="user_fact", content="apple fact")
    with repo.core_transaction() as db:
        db.execute("DROP TRIGGER memory_records_ai")
        db.execute("""CREATE TRIGGER memory_records_ai AFTER INSERT ON memory_records BEGIN
                      INSERT INTO memory_records_fts(id,content,tags) VALUES(new.id,new.content,new.tags_json); END""")
    page = repo.add(kind="page", content="apple wiki body")

    def ids():
        return [r["id"] for r in h.rows("SELECT id FROM memory_records_fts ORDER BY id")]

    assert set(ids()) == {ordinary.record_id, page.record_id}
    MemoryRecordRepository(repo.path)
    assert ids() == [ordinary.record_id]
    with repo.core_transaction() as db:
        # Older code backfills the whole table even when the new trigger definitions remain installed.
        db.execute(
            "INSERT INTO memory_records_fts(id,content,tags) SELECT id,content,tags_json FROM memory_records WHERE id=?",
            (page.record_id,),
        )
    assert page.record_id in ids()
    reopened = MemoryRecordRepository(repo.path)
    assert ids() == [ordinary.record_id] and [r.record_id for r in reopened.recall("apple")] == [ordinary.record_id]


def test_daily_allowances_are_independent_and_howto_does_not_take_the_daily_merge(wiki_home, monkeypatch):
    h = wiki_home
    h.session("guide")
    h.on()

    def guide(req, packet):
        rows = h.answer(req, packet)["claims"]
        return {"claims": [{**row, "kind": "howto"} for row in rows]}

    h.handler = guide
    h.writer.last_busy = h.now
    h.run()
    assert h.rows("SELECT status,pass_id FROM wiki_digests") == [{"status": "merged", "pass_id": None}]
    assert not h.writer.storage.history() and h.writer.storage.summary(local_day(h.now))["last_success"] == ""
    h.handler = h.answer
    h.session("real")
    h.writer.last_busy = h.now
    h.run()
    assert len(h.writer.storage.pending()) == 1
    monkeypatch.setitem(LIMIT, "digest", 2)
    h.now += 601
    h.run()
    assert not h.writer.storage.pending() and len(h.notices) == 1
    monkeypatch.setitem(LIMIT, "digest", 4)
    monkeypatch.setitem(LIMIT, "merge", 1)
    h.session("third")
    h.run(manual=True)
    assert len(h.writer.storage.pending()) == 1 and h.sent[-1][0] == "deepseek-flash" and len(h.notices) == 1


def test_sqlite_writer_lock_does_not_stall_event_loop(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    locked = threading.Event()

    def hold():
        with closing(sqlite3.connect(h.memory.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(2)
            db.rollback()

    thread = threading.Thread(target=hold)
    thread.start()
    assert locked.wait(2)

    async def run():
        times = [time.monotonic()]
        task = asyncio.create_task(h.writer.run_idle())
        while not task.done():
            await asyncio.sleep(0.05)
            times.append(time.monotonic())
        await task
        return [b - a for a, b in zip(times, times[1:])]

    try:
        intervals = asyncio.run(run())
    finally:
        thread.join()
    print(
        f"50 ms heartbeat under 2 s write lock: {len(intervals)} ticks, longest interval {max(intervals) * 1000:.1f} ms"
    )
    assert len(intervals) >= 30 and max(intervals) < 0.30
    assert len(h.sent) == 2


def test_route_and_each_http_hook_check_are_scoped_to_one_settings_read(wiki_home, monkeypatch):
    h = wiki_home
    h.session()
    h.on()
    calls = []
    resolver = h.prefs.resolver

    def count(key):
        calls.append((key, threading.get_ident()))
        return resolver(key)

    monkeypatch.setattr(h.prefs, "resolver", count)
    main = threading.get_ident()
    original = h.prefs.settings
    reads = []

    def read():
        reads.append(threading.get_ident())
        return original()

    monkeypatch.setattr(h.prefs, "settings", read)

    async def peer(req):
        before = len(reads)
        await req.extensions["trace"]("http11.send_request_headers.started", {})
        assert len(reads) == before + 1
        return await h.transport(req)

    h.writer.transport = httpx.MockTransport(peer)
    h.run()
    assert len(h.sent) == 2 and [key for key, _ in calls] == ["deepseek::deepseek-flash", "open::gpt-6.2-sol"]
    assert all(t != main for _, t in calls) and reads and main not in reads


def test_http_hook_stops_if_explicit_model_selection_disappears(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    h.command("model", "digest", "local::other")

    async def peer(request):
        settings = h.prefs.settings()
        del settings["memory_wiki_digest_model"]
        h.settings.write_text(json.dumps(settings), encoding="utf-8")
        await request.extensions["trace"]("http11.send_request_headers.started", {})
        return await h.transport(request)

    h.writer.transport = httpx.MockTransport(peer)
    h.run()
    assert h.writer.pause == "model_changed" and h.sent == []
    assert not h.rows("SELECT id FROM wiki_digests")
