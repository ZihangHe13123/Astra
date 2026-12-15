"""One-shot manual scans, independent failure accounting and foreground responsiveness."""

import asyncio
from contextlib import closing, contextmanager
import json
import sqlite3
import threading
import time

import httpx
import pytest

from agent.runtime.wiki.common import local_day
from agent.runtime.wiki.writer import LIMIT
from wiki_p2_support import msg, wiki_home as wiki_home


def steady_failure(h, stage, reason):
    def answer(request, packet):
        is_digest = packet["messages"][-1]["content"].startswith("Session:")
        if is_digest != (stage == "digest"):
            return h.answer(request, packet)
        if reason == "invalid":
            return {"unexpected": []}
        if reason == "truncated":
            return httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": ""}}]})
        return httpx.Response(reason, json={"error": {"type": "simulated_response"}})

    h.handler = answer


def merges(h):
    return [text for _, text, _ in h.sent if not text.startswith("Session:")]


@pytest.mark.parametrize(("reason", "requests"), [("invalid", 2), ("truncated", 1)])
def test_two_failed_merge_runs_skip_and_requeue_only_on_model_change(wiki_home, reason, requests):
    h = wiki_home
    h.session()
    h.on()
    steady_failure(h, "merge", reason)
    h.command("run")
    asyncio.run(h.writer.run_idle())
    assert not h.writer.storage.repo.meta("wiki_requested") and len(merges(h)) == requests
    summary = h.writer.storage.summary(local_day(h.now))
    assert summary["backoff"]["until"] == h.now + 600 and summary["pending"] == 1
    h.now += 599
    asyncio.run(h.writer.run_idle())
    assert len(merges(h)) == requests
    h.now += 2
    h.writer = h.new_writer()
    h.writer.last_busy = h.now - 601
    asyncio.run(h.writer.run_idle())
    summary = h.writer.storage.summary(local_day(h.now))
    assert summary["backoff"]["until"] == h.now + 3600 and len(merges(h)) == requests * 2
    assert summary["pending"] == 0 and "merge_skipped 1" in h.command("status")
    assert h.rows("SELECT status,pass_id FROM wiki_digests") == [{"status": "merge_skipped", "pass_id": None}]
    h.now += 3601
    h.run(manual=True)
    assert len(merges(h)) == requests * 2
    h.handler = h.answer
    h.command("model", "merge", "local::other")
    assert h.writer.storage.summary(local_day(h.now))["pending"] == 1
    h.run(manual=True)
    assert len(merges(h)) == requests * 2 + 1 and h.sent[-1][0] == "other"
    assert "merge_skipped 0" in h.command("status") and len(h.writer.storage.pages()) == 1


def test_new_digest_cannot_join_a_previously_failed_block(wiki_home):
    h = wiki_home
    h.session("original")
    h.on()
    steady_failure(h, "merge", "invalid")
    h.run()
    h.session("newer")
    h.now += 601
    h.run()
    rows = h.rows("SELECT session_key,status FROM wiki_digests ORDER BY id")
    assert rows == [
        {"session_key": "original", "status": "merge_skipped"},
        {"session_key": "newer", "status": "pending"},
    ]
    assert [json.loads(r["digest_ids"]) for r in h.writer.storage.history()] == [[1], [1]]
    h.now += 3601
    h.handler = h.answer
    h.run()
    assert h.rows("SELECT status FROM wiki_digests ORDER BY id") == [{"status": "merge_skipped"}, {"status": "merged"}]


@pytest.mark.parametrize("reason", [401, 403, 429, 503])
def test_merge_auth_and_transient_failures_back_off_without_skipping(wiki_home, reason):
    h = wiki_home
    h.session()
    h.on()
    steady_failure(h, "merge", reason)
    for delay in (600, 3600, 21600):
        h.run(manual=True)
        summary = h.writer.storage.summary(local_day(h.now))
        assert summary["backoff"]["until"] == h.now + delay
        assert summary["pending"] == 1 and summary["merge_skipped"] == 0
        assert not h.writer.storage.repo.meta("wiki_requested")
        h.now += delay + 1


@pytest.mark.parametrize("reason,requests", [("invalid", 2), ("truncated", 1)])
def test_digest_two_failed_runs_are_the_last_charged_runs(wiki_home, reason, requests):
    h = wiki_home
    h.session()
    h.on()
    steady_failure(h, "digest", reason)
    attempts = []
    for _ in range(4):
        start = len(h.sent)
        h.run(manual=True)
        attempts.append(len(h.sent) - start)
        h.now += 86401
    assert attempts == [requests, requests, 0, 0]
    assert h.rows("SELECT status FROM wiki_digests") == [{"status": "skipped_invalid"}]


@pytest.mark.parametrize("readiness", ["ready", "missing_merge_grant", "no_merge_model"])
def test_manual_request_consumed_even_when_routes_are_not_ready(wiki_home, monkeypatch, readiness):
    h = wiki_home
    h.session()
    ready = readiness == "ready"
    if readiness == "no_merge_model":
        h.entries[:] = [entry for entry in h.entries if entry.provider_id != "open"]
    h.on(grants=ready)
    if not ready:
        h.command("allow", "digest", h.prefs.selection(h.prefs.settings(), "digest").destination.identifier)
    routes = h.prefs.routes
    checked = []

    def counted():
        checked.append(h.now)
        return routes()

    monkeypatch.setattr(h.prefs, "routes", counted)
    h.command("run")
    for _ in range(40):
        asyncio.run(h.writer.run_idle())
        h.now += 15
    assert len(checked) == 1 and not h.writer.storage.repo.meta("wiki_requested")
    assert len(h.sent) == (2 if ready else 0)
    asyncio.run(h.writer.run_idle())
    assert len(checked) == 2


def test_manual_request_issued_during_an_earlier_scan_survives_it(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    h.command("run")
    original = h.writer.storage.repo.meta("wiki_requested")

    def request_again(request, packet):
        if len(h.sent) == 1:
            h.command("run")
        return h.answer(request, packet)

    h.handler = request_again
    asyncio.run(h.writer.run_idle())
    newer = h.writer.storage.repo.meta("wiki_requested")
    assert newer and newer != original
    asyncio.run(h.writer.run_idle())
    assert not h.writer.storage.repo.meta("wiki_requested") and len(h.sent) == 2


@pytest.mark.parametrize(
    ("key", "owner", "reply", "expected"),
    [
        ("ollama", "We use ollama locally", "Local model", "merged"),
        ("1234", "A local port", "Port 12345", "merged"),
        ("12345678901234567", "Found 12345678901234567 in input", "No dispatch", "skipped_credential"),
        ("12345678901234567", "A local port", "Value 12345678901234567", "empty"),
    ],
)
def test_key_matching_has_a_minimum_length(wiki_home, monkeypatch, key, owner, reply, expected):
    h = wiki_home
    monkeypatch.setenv("WIKI_P2_SYNTHETIC", key)
    h.session(messages=[msg("user", owner, h.now - 3000)])
    h.on()
    h.command("model", "digest", "local::other")

    def answer(request, packet):
        if packet["model"] == "other":
            return {"claims": [{"kind": "state", "subject": "Local", "text": reply, "cites": ["u1"]}]}
        return h.answer(request, packet)

    h.handler = answer
    h.run()
    rows = h.rows("SELECT status FROM wiki_digests")
    assert rows == [{"status": expected}]
    assert len(h.sent) == {"merged": 2, "empty": 1, "skipped_credential": 0}[expected]
    if expected == "empty":
        assert h.writer.storage.summary(local_day(h.now))["dropped_by_stage"]["digest"] == 1


def test_merge_cap_precedes_snapshot_and_prompt(wiki_home, monkeypatch):
    h = wiki_home
    h.session()
    h.on()
    monkeypatch.setitem(LIMIT, "merge", 0)
    built = []
    original = h.writer.storage.snapshot

    def counted(block):
        built.append(block)
        return original(block)

    monkeypatch.setattr(h.writer.storage, "snapshot", counted)
    h.run()
    h.run(manual=True)
    assert not built and not merges(h)
    assert len(h.writer.storage.pending()) == 1 and "merge_daily_limit" in h.command()


def test_working_memory_wal_read_while_wiki_waits_for_sqlite(wiki_home, monkeypatch):
    h = wiki_home
    h.session()
    h.on()
    h.memory.update_working("desktop", "turn_notes", "foreground")
    waiting = threading.Event()
    repo = h.writer.storage.repo
    connect = repo._connection

    @contextmanager
    def observed():
        with connect() as db:
            db.set_trace_callback(lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None)
            yield db

    monkeypatch.setattr(repo, "_connection", observed)

    async def read_during_write():
        with closing(sqlite3.connect(h.memory.path)) as holder:
            holder.execute("BEGIN IMMEDIATE")
            task = asyncio.create_task(h.writer.run_idle())
            try:
                assert await asyncio.to_thread(waiting.wait, 2)
                start = time.monotonic()
                assert h.memory.get_working("desktop") == {"turn_notes": "foreground"}
                elapsed = time.monotonic() - start
            finally:
                holder.rollback()
                await task
        return elapsed

    elapsed = asyncio.run(read_during_write())
    print(f"foreground SQLite read while wiki is waiting: {elapsed * 1000:.2f} ms")
    assert elapsed < 0.1


def test_manual_request_is_consumed_if_another_process_switches_wiki_off(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    h.command("run")
    h.prefs.mode(False)
    asyncio.run(h.writer.run_idle())
    assert not h.writer.storage.repo.meta("wiki_requested") and not h.sent


def test_merge_stops_before_building_the_second_snapshot_at_the_cap(wiki_home, monkeypatch):
    h = wiki_home
    for name in ("first", "second", "third"):
        h.session(name)
    h.on()
    monkeypatch.setitem(LIMIT, "merge", 1)
    snapshots = []
    original = h.writer.storage.snapshot

    def snapshot(block):
        snapshots.append([r["id"] for r in block])
        return original(block)

    def answer(request, packet):
        result = h.answer(request, packet)
        if "claims" in result:
            claim = result["claims"][0]
            return {"claims": [{**claim, "text": f"Claim {n}"} for n in range(40)]}
        return result

    monkeypatch.setattr(h.writer.storage, "snapshot", snapshot)
    h.handler = answer
    h.run()
    assert snapshots == [[1, 2]] and len(merges(h)) == 1
    assert [r["id"] for r in h.writer.storage.pending()] == [3]
