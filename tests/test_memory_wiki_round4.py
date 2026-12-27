"""Route availability, recoverable content failures and cross-provider isolation."""

import asyncio
from dataclasses import replace
import json

import httpx
import pytest

from agent.runtime.wiki.common import local_day
from agent.runtime.wiki.writer import LIMIT
from wiki_p2_support import fail_part_two, msg, two_parts, wiki_home as wiki_home


def stage_of(packet):
    return "digest" if packet["messages"][-1]["content"].startswith("Session:") else "merge"


def calls(h, stage):
    return [text for _, text, packet in h.sent if stage_of(packet) == stage]


def summary(h):
    return h.writer.storage.summary(local_day(h.now))


def reject_stage(h, stage, code):
    def respond(request, packet):
        if stage_of(packet) == stage:
            return httpx.Response(code, json={"error": {"type": "fixture_route", "code": "SAFE_ID"}})
        return h.answer(request, packet)

    h.handler = respond


@pytest.mark.parametrize("stage", ["digest", "merge"])
@pytest.mark.parametrize("code", [400, 401, 402, 403, 404, 408, 409, 413, 422])
def test_first_error_is_a_route_failure_and_preserves_all_content(wiki_home, stage, code):
    h = wiki_home
    for key in ("alpha", "beta", "gamma"):
        h.session(key)
    h.on()
    reject_stage(h, stage, code)
    for attempts, delay in enumerate((600, 3600, 21600), 1):
        h.run(manual=True)
        info = summary(h)
        assert info["backoffs"][stage]["until"] == h.now + delay
        assert info["backoffs"][stage]["http"] == code
        assert info["backoffs"]["merge" if stage == "digest" else "digest"] == {}
        per_run = 2 if stage == "digest" and code in {400, 413, 422} else 1
        assert len(calls(h, stage)) == attempts * per_run
        assert not h.rows("SELECT id FROM wiki_digests WHERE status IN ('skipped_invalid','merge_skipped')")
        rows = h.rows("SELECT status FROM wiki_digests")
        assert rows == ([] if stage == "digest" else [{"status": "pending"}] * 3)
        assert not h.writer.storage.repo.meta("wiki_requested")
        assert all(not row["staged"] for row in h.rows("SELECT staged FROM wiki_session_work"))
        assert f"HTTP {code}" in h.command("status")
        # An explicit request can retry even one second into the prior deadline.
        h.now += 1
    assert "6 小时后重试" in h.command("status")
    h.writer = h.new_writer()
    h.handler = h.answer
    h.run(manual=True)
    assert len(h.rows("SELECT id FROM wiki_digests WHERE status='merged'")) == 3
    assert summary(h)["pages"] == 1 and summary(h)["backoffs"][stage] == {}


@pytest.mark.parametrize("code", [400, 413, 422])
def test_digest_content_4xx_requires_a_success_in_each_run(wiki_home, code):
    h = wiki_home
    h.session("problem")
    h.session("healthy")
    h.on()

    def respond(request, packet):
        if packet["messages"][-1]["content"].startswith("Session: Synthetic problem\n"):
            return httpx.Response(code)
        return h.answer(request, packet)

    h.handler = respond
    h.run()
    assert len(calls(h, "digest")) == 2 and not summary(h)["backoffs"]["digest"]
    assert h.rows("SELECT session_key FROM wiki_digests") == [{"session_key": "healthy"}]
    h.now += 86401
    h.session("another-good")
    h.run()
    assert h.rows("SELECT session_key FROM wiki_digests WHERE status='skipped_invalid'") == [{"session_key": "problem"}]
    before = len(calls(h, "digest"))
    h.run(manual=True)
    assert len(calls(h, "digest")) == before


@pytest.mark.parametrize("code", [400, 413, 422])
def test_merge_content_4xx_counts_only_successes_from_another_merge_block(wiki_home, code):
    h = wiki_home
    for name in ("a-good", "b-good", "c-problem"):
        h.session(name)
    h.on()

    def respond(request, packet):
        text = packet["messages"][-1]["content"]
        if stage_of(packet) == "digest":
            claim = h.answer(request, packet)["claims"][0]
            prefix = "bad fixture" if "Synthetic c-problem" in text else "safe fixture"
            return {"claims": [{**claim, "text": f"{prefix} {i}"} for i in range(40)]}
        if "bad fixture" in text:
            return httpx.Response(code)
        return h.answer(request, packet)

    h.handler = respond
    h.run(manual=True)
    assert summary(h)["pending"] == 1 and len(calls(h, "merge")) == 2
    h.session("d-fresh")
    h.now += 601
    h.run(manual=True)
    assert summary(h)["merge_skipped"] == 1 and len(calls(h, "merge")) == 4
    assert h.rows("SELECT session_key FROM wiki_digests WHERE status='merge_skipped'") == [{"session_key": "c-problem"}]
    h.handler = h.answer
    h.command("model", "merge", "local::other")
    h.run(manual=True)
    assert summary(h)["pending"] == 0 and summary(h)["merge_skipped"] == 0


@pytest.mark.parametrize("blocked", ["digest", "merge"])
def test_route_backoff_only_suspends_its_own_stage(wiki_home, blocked):
    h = wiki_home
    h.session("prior")
    h.on()
    h.writer.last_busy = h.now
    h.run()  # Stage one has work for stage two.
    h.session("fault")
    reject_stage(h, blocked, 402)
    if blocked == "digest":
        # The merge becomes idle only on the following scan.
        h.run()
    else:
        h.run(manual=True)
    assert summary(h)["backoffs"][blocked]
    before = len(calls(h, blocked))
    h.session("later")
    h.writer = h.new_writer()
    h.writer.last_busy = h.now - 601
    h.handler = h.answer
    asyncio.run(h.writer.run_idle())
    assert len(calls(h, blocked)) == before
    assert summary(h)["backoffs"][blocked] and not summary(h)["backoffs"]["merge" if blocked == "digest" else "digest"]
    if blocked == "digest":
        assert summary(h)["pages"] == 1
        assert h.rows("SELECT session_key FROM wiki_digests") == [{"session_key": "prior"}]
    else:
        assert summary(h)["pending"] == 3 and summary(h)["pages"] == 0


@pytest.mark.parametrize("rename", [False, True])
def test_digest_model_change_recovers_only_skipped_part_and_its_archive_links(wiki_home, monkeypatch, rename):
    h = wiki_home
    two_parts(h)
    h.on()
    fail_part_two(h, "invalid")
    h.run()
    h.now += 86401
    h.run(manual=True)
    old = h.rows("SELECT id,status,claims,end_offset FROM wiki_digests ORDER BY id")
    assert [r["status"] for r in old] == ["merged", "skipped_invalid"]
    if rename:
        from agent.cli import sessions

        monkeypatch.setattr(sessions, "SESSION_DIR", h.directory)
        sessions.rename_session("desktop", "renamed")
    h.command("model", "digest", "local::other")
    assert h.rows("SELECT status FROM wiki_digests WHERE id=?", (old[1]["id"],))[0]["status"] == "digest_retry"
    h.handler = h.answer
    h.writer = h.new_writer()
    before = len(calls(h, "digest"))
    h.run(manual=True)
    new = calls(h, "digest")[before:]
    assert len(new) == 1 and "owner 8 " in new[0] and "owner 0 " not in new[0]
    published = h.rows("SELECT model,claims,end_offset,status FROM wiki_digests ORDER BY id DESC LIMIT 1")[0]
    assert published["model"] == "local::other" and published["end_offset"] == old[1]["end_offset"]
    assert published["status"] == "merged" and json.loads(published["claims"])
    old_refs = {ref["ref"] for claim in json.loads(old[0]["claims"]) for ref in claim["refs"]}
    new_refs = {ref["ref"] for claim in json.loads(published["claims"]) for ref in claim["refs"]}
    assert new_refs and not new_refs.intersection(old_refs)
    assert all(ref.startswith("archive:") for ref in new_refs)
    h.run(manual=True)
    assert len(calls(h, "digest")) == before + 1


def test_busy_preserves_manual_merge_and_backoff_run_reaches_merge(wiki_home):
    h = wiki_home
    h.session()
    h.on()
    h.writer.last_busy = h.now
    h.writer.storage.fail(h.now, "unavailable", stage="digest", http=402)

    def busy(request, packet):
        if stage_of(packet) == "digest":
            h.writer.tick(busy=True)
        return h.answer(request, packet)

    h.handler = busy
    h.command("run")
    token = h.writer.storage.repo.meta("wiki_requested")
    asyncio.run(h.writer.run_idle())
    assert len(calls(h, "digest")) == 1 and not calls(h, "merge")
    assert token and h.writer.storage.repo.meta("wiki_requested") == token
    assert summary(h)["pending"] == 1 and h.writer.pause == "busy"
    h.writer.busy = False
    h.now += 15
    h.handler = h.answer
    asyncio.run(h.writer.run_idle())
    assert not h.writer.storage.repo.meta("wiki_requested") and summary(h)["pages"] == 1


def distinct_credentials(h, monkeypatch):
    first, second = "first-fixture-credential", "second-fixture-credential"
    monkeypatch.setenv("WIKI_P2_SYNTHETIC", first)
    monkeypatch.setenv("WIKI_P2_SECOND", second)
    entry = h.entries[1]
    h.entries[1] = replace(entry, profile=replace(entry.profile, api_key_env="WIKI_P2_SECOND"))
    return first, second


def test_cross_provider_keys_never_enter_the_digest_request_or_the_saved_reply(wiki_home, monkeypatch):
    h = wiki_home
    first, second = distinct_credentials(h, monkeypatch)
    h.session("a-input", [msg("user", "A fixture value " + second, h.now - 3000)])
    h.session("b-output")
    h.session("c-healthy")
    h.on()

    def respond(request, packet):
        stage = stage_of(packet)
        peer_key = second if stage == "digest" else first
        assert peer_key.encode() not in request.content and peer_key not in str(dict(request.headers))
        if packet["messages"][-1]["content"].startswith("Session: Synthetic b-output\n"):
            return {"claims": [{"kind": "state", "subject": "Synthetic", "text": second, "cites": ["u1"]}]}
        return h.answer(request, packet)

    h.handler = respond
    h.run(manual=True)
    assert len(calls(h, "digest")) == 2 and len(calls(h, "merge")) == 1
    assert h.rows("SELECT session_key,status FROM wiki_digests ORDER BY session_key") == [
        {"session_key": "a-input", "status": "skipped_credential"},
        {"session_key": "b-output", "status": "empty"},
        {"session_key": "c-healthy", "status": "merged"},
    ]
    assert summary(h)["dropped_by_stage"] == {"digest": 1, "merge": 0}
    assert second not in str(h.writer.storage.pages()) and second not in h.command()


@pytest.mark.parametrize("all_dirty", [True, False])
def test_old_pending_credentials_are_removed_once_without_blocking_pages(wiki_home, monkeypatch, all_dirty):
    h = wiki_home
    first, second = distinct_credentials(h, monkeypatch)
    h.session()
    h.on()
    h.writer.last_busy = h.now
    h.run()
    with h.memory.record_store.core_transaction() as db:
        row = db.execute("SELECT id,claims FROM wiki_digests").fetchone()
        claim = json.loads(row["claims"])[0]
        dirty = [
            {**claim, "id": "c1", "text": "Archived synthetic value " + second},
            {**claim, "id": "c2", "refs": [{**claim["refs"][0], "excerpt": first}]},
        ]
        keep = [] if all_dirty else [{**claim, "id": "c3", "text": "Preserve this grounded claim"}]
        db.execute("UPDATE wiki_digests SET claims=? WHERE id=?", (json.dumps(dirty + keep), row["id"]))

    def respond(request, packet):
        assert not any(key.encode() in request.content for key in (first, second))
        result = h.answer(request, packet)
        if stage_of(packet) == "merge":
            # A different stage's key returned by a peer may never reach a page or operation log.
            result["operations"].append({**result["operations"][0], "title": first})
        return result

    h.handler = respond
    if not all_dirty:
        reject_stage(h, "merge", 402)
        h.run(manual=True)
        assert summary(h)["dropped_credential_claims"] == 0
        assert len(json.loads(h.rows("SELECT claims FROM wiki_digests")[0]["claims"])) == 3
        h.handler = respond
    before = len(calls(h, "merge"))
    h.run(manual=True)
    assert len(calls(h, "merge")) - before == (0 if all_dirty else 1)
    assert summary(h)["dropped_credential_claims"] == 2 and "含凭据的说法 2 条" in h.command("status")
    clean = json.loads(h.rows("SELECT claims FROM wiki_digests")[0]["claims"])
    assert [item["id"] for item in clean] == ([] if all_dirty else ["c3"])
    assert summary(h)["pages"] == (0 if all_dirty else 1)
    assert all(key not in str(h.writer.storage.pages()) + str(h.writer.storage.history()) for key in (first, second))
    if all_dirty:
        assert not summary(h)["last_success"] and not h.writer.storage.history()
    h.run(manual=True)
    assert summary(h)["dropped_credential_claims"] == 2


def test_digest_requeue_uses_the_active_head_after_user_withdraws_a_turn(wiki_home, monkeypatch):
    h = wiki_home
    stamp = h.now - 7200
    keep = [msg("user", "decision still present", stamp), msg("assistant", "ok", stamp + 1)]
    old = keep + [msg("user", "withdrawn-only fixture", stamp + 2), msg("assistant", "old tail", stamp + 3)]
    store = h.session(messages=old)
    h.on()
    h.handler = lambda *_: {"wrong": []}
    h.run()
    h.now += 86401
    h.run()
    assert h.rows("SELECT status FROM wiki_digests") == [{"status": "skipped_invalid"}]
    store.save({"messages": keep})
    fresh = [msg("user", "replacement fixture", h.now - 2100)]
    store.save({"messages": keep + fresh}, append_from=len(keep))
    h.archive_messages("desktop", fresh)
    h.command("model", "digest", "local::other")
    before = len(h.sent)
    h.handler = h.answer
    h.run(manual=True)
    prompts = [text for _, text, packet in h.sent[before:] if stage_of(packet) == "digest"]
    assert prompts and "decision still present" in prompts[0] and "replacement fixture" in prompts[0]
    assert all("withdrawn-only fixture" not in text and "old tail" not in text for text in prompts)
    cursor = h.writer.storage.cursor("desktop", store.branch_id)
    assert cursor is not None and cursor.offset > 0 and not cursor.retries
    starts = []
    read = h.writer.source.read

    def observe_read(*args, **kwargs):
        batch = read(*args, **kwargs)
        if batch is not None:
            starts.append(batch.start)
        return batch

    monkeypatch.setattr(h.writer.source, "read", observe_read)
    h.session("desktop", [msg("user", "new incremental fixture", h.now - 2000)], append=True)
    h.run()
    assert starts == [cursor.offset]
    assert "new incremental fixture" in calls(h, "digest")[-1]
    assert "replacement fixture" not in calls(h, "digest")[-1]
    done = len(calls(h, "digest"))
    h.run(manual=True)
    assert len(calls(h, "digest")) == done


def test_finished_manual_merge_clears_request_if_the_user_became_busy_on_its_last_call(wiki_home):
    h = wiki_home
    h.session()
    h.on()

    def respond(req, packet):
        if stage_of(packet) == "merge":
            h.writer.tick(busy=True)
        return h.answer(req, packet)

    h.handler = respond
    h.run(manual=True)
    assert summary(h)["pages"] == 1 and not h.writer.storage.repo.meta("wiki_requested")


def test_partial_digest_output_is_counted_only_when_the_session_commits(wiki_home, monkeypatch):
    h = wiki_home
    first, second = distinct_credentials(h, monkeypatch)
    two_parts(h)
    h.on()
    interrupt = True

    def respond(req, packet):
        text = packet["messages"][-1]["content"]
        if stage_of(packet) == "merge":
            assert first not in text and second not in text
            return h.answer(req, packet)
        if "Part 2 of" in text and interrupt:
            raise httpx.ReadTimeout("fixture")
        claims = h.answer(req, packet)["claims"]
        if "Part 1 of" in text:
            return {"claims": [*claims, {**claims[0], "subject": first}, {**claims[0], "text": second}]}
        return {"claims": claims}

    h.handler = respond
    h.run(manual=True)
    assert not h.rows("SELECT id FROM wiki_digests")
    assert summary(h)["dropped_credential_claims"] == 0
    staged = h.rows("SELECT staged FROM wiki_session_work")[0]["staged"]
    assert first not in staged and second not in staged
    interrupt = False
    h.writer = h.new_writer()
    h.run(manual=True)
    assert summary(h)["pages"] == 1 and summary(h)["dropped_by_stage"] == {"digest": 2, "merge": 0}
    assert first not in str(h.writer.storage.pages()) and second not in str(h.writer.storage.pages())
    assert "含凭据的说法 2 条" in h.command()
    h.run(manual=True)
    assert summary(h)["dropped_credential_claims"] == 2


@pytest.mark.parametrize("stage", ["digest", "merge"])
def test_quota_cutting_off_a_retry_keeps_its_route_backoff(wiki_home, monkeypatch, stage):
    h = wiki_home
    h.session()
    h.on()
    monkeypatch.setitem(LIMIT, stage, 1)
    reject_stage(h, stage, 503)
    h.run(manual=True)
    state = summary(h)
    assert state["backoffs"][stage]["http"] == 503
    assert state["backoffs"][stage]["until"] == h.now + 600
    assert state["budget"][stage]["requests"] == 1
    assert "HTTP 503" in h.command() and f"{stage}_daily_limit" in h.command()
    assert h.rows("SELECT status FROM wiki_digests") == ([] if stage == "digest" else [{"status": "pending"}])


def test_rotated_key_in_a_historical_page_is_not_disclosed_in_another_merge(wiki_home, monkeypatch):
    h = wiki_home
    distinct_credentials(h, monkeypatch)
    future = "future-fixture-credential"
    h.session()
    h.on()

    def seed(req, packet):
        result = h.answer(req, packet)
        if stage_of(packet) == "merge":
            result["operations"][0]["title"] = future
        return result

    h.handler = seed
    h.run()
    monkeypatch.setenv("WIKI_P2_SECOND", future)
    h.session("ordinary")
    h.writer = h.new_writer()
    start = len(h.sent)
    h.handler = h.answer
    h.run(manual=True)
    new = h.sent[start:]
    assert [stage_of(packet) for _, _, packet in new] == ["digest", "merge"]
    assert future not in str(new) and len(h.writer.storage.pages()) == 2


def test_http_diagnostics_cannot_quote_either_route_key(wiki_home, monkeypatch):
    h = wiki_home
    first, second = distinct_credentials(h, monkeypatch)
    h.session()
    h.on()
    h.handler = lambda *_: httpx.Response(
        402, json={"error": {"type": first, "code": second, "message": first + second}}
    )
    h.run()
    assert summary(h)["last_error"] == {"error": "http_error", "code": "402"}
    assert "HTTP 402" in h.command()
    assert all(key not in str(summary(h)) + h.command() for key in (first, second))


def test_staged_claims_are_rechecked_after_the_peer_key_rotates(wiki_home, monkeypatch):
    h = wiki_home
    distinct_credentials(h, monkeypatch)
    future = "rotated-fixture-key"
    two_parts(h)
    h.on()

    def seed(req, packet):
        prompt = packet["messages"][-1]["content"]
        if "Part 2 of" in prompt:
            raise httpx.ReadTimeout("fixture")
        return {"claims": [{"kind": "state", "text": future, "subject": "Setup", "cites": ["u1"]}]}

    h.handler = seed
    h.run(manual=True)
    assert not h.rows("SELECT id FROM wiki_digests")
    monkeypatch.setenv("WIKI_P2_SECOND", future)
    h.writer = h.new_writer()
    h.handler = h.answer
    start = len(calls(h, "digest"))
    h.run(manual=True)
    assert all("Part 2 of 2" in text for text in calls(h, "digest")[start:])
    assert len(calls(h, "digest")) == start + 1
    rows = h.rows("SELECT status,claims FROM wiki_digests ORDER BY id")
    assert [r["status"] for r in rows] == ["empty", "merged"] and future not in str(rows)
    assert summary(h)["dropped_by_stage"] == {"digest": 1, "merge": 0}


def test_busy_continuation_has_one_backoff_override_per_request_and_stage(wiki_home):
    h = wiki_home
    h.session("ready")
    h.on()
    h.writer.last_busy = h.now
    h.run()
    h.session("unavailable")

    def interrupt(req, packet):
        h.writer.tick(busy=True)
        return httpx.Response(402)

    h.handler = interrupt
    h.command("run")
    asyncio.run(h.writer.run_idle())
    assert h.writer.storage.repo.meta("wiki_requested") and summary(h)["pending"] == 1
    count = len(calls(h, "digest"))
    h.handler = h.answer
    h.writer.busy = False
    h.now += 20
    asyncio.run(h.writer.run_idle())
    assert len(calls(h, "digest")) == count and len(calls(h, "merge")) == 1
    assert not h.writer.storage.repo.meta("wiki_requested") and summary(h)["backoffs"]["digest"]
    h.run(manual=True)
    assert len(calls(h, "digest")) == count + 1 and not summary(h)["backoffs"]["digest"]
