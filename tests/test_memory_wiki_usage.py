"""The usage ledger sees each real Wiki request, not each digest record."""

import asyncio
from contextlib import closing
from datetime import datetime, timedelta
import json
import sqlite3
import threading
from zoneinfo import ZoneInfo

import httpx
import pytest

from agent.cli.usage_commands import summary_text
from agent.runtime.json_preferences import update_preferences
from agent.runtime.usage import UsageLedger, UsagePreferences, install_usage_ledger, installed_usage_ledger
from agent.runtime.wiki.common import local_day
from agent.runtime.wiki.store import iso
from agent.runtime.wiki.writer import RESPONSE_BYTES, StageRun
from test_memory_wiki_coverage import reply as coverage_reply
from test_memory_wiki_recovery import seed as seed_recovery
from wiki_p2_support import wiki_home as wiki_home


@pytest.fixture
def billed(wiki_home, monkeypatch):
    h = wiki_home
    monkeypatch.delenv("AGENT_TIMEZONE", raising=False)
    update_preferences(h.settings, lambda s: s.update(
        price_currency="¥", model_prices={
            "deepseek-flash": {"input": 2, "output": 4, "cached_input": 1},
            "open::gpt-6.2-sol": {"input": 4, "output": 8},
        }))
    prior = installed_usage_ledger()
    ledger = UsageLedger(h.state / "ledger.db", preferences=UsagePreferences(h.settings))
    install_usage_ledger(ledger)
    h.on()
    h.session()
    try:
        yield h, ledger
    finally:
        install_usage_ledger(prior)


def test_attempts_match_the_wiki_budget_and_do_not_reprice_or_duplicate(billed):
    h, ledger = billed

    def retry(req, packet):
        payload = {"wrong": []} if len(h.sent) == 1 else h.answer(req, packet)
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(payload)}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "prompt_cache_hit_tokens": 4},
        })

    h.handler = retry
    h.run()
    h.run()
    day = local_day(h.now)
    budget = h.writer.storage.summary(day)["budget"]
    report = ledger.day(day)
    assert len(h.sent) == 3 and report["sources"] == {"wiki": 45}
    assert sum(m["cached"] for m in report["models"]) == 12
    for stage, count in (("digest", 2), ("merge", 1)):
        assert ledger.session("wiki-" + stage)["requests"] == count
        assert report["wiki"][stage] == budget[stage]
    expected = sum(budget[s]["costs"]["¥"] for s in ("digest", "merge"))
    assert report["cost"] == pytest.approx(expected)
    assert "Wiki" in summary_text(report)
    assert ledger.session("")["requests"] == 0
    assert "desktop owner" not in str(report)
    # A later change to the user's price table cannot change the wiki's recorded bill.
    update_preferences(h.settings, lambda s: s.update(model_prices={}))
    assert ledger.day(day)["cost"] == pytest.approx(expected)


@pytest.mark.parametrize("failure", ["no_usage", "timeout", "unpriced"])
def test_unknown_cost_is_visible_and_never_treated_as_zero(billed, failure):
    h, ledger = billed

    def reply(req, packet):
        if failure == "timeout":
            raise httpx.ReadTimeout("PRIVATE_REQUEST")
        if failure == "no_usage":
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                                   "message": {"role": "assistant", "content": '{"claims":[]}'}}]})
        return {"claims": []}

    if failure == "unpriced":
        update_preferences(h.settings, lambda s: s.update(model_prices={}))
    h.handler = reply
    h.run()
    day = local_day(h.now)
    summary = ledger.day(day)
    assert ledger.session("wiki-digest")["requests"] == len(h.sent) == 1
    assert summary["wiki"]["digest"] == h.writer.storage.summary(day)["budget"]["digest"]
    item = summary["wiki"]["digest"]
    assert item["unknown"] == int(failure != "unpriced")
    assert item.get("unpriced", 0) == int(failure == "unpriced")
    label = "有用量但未定价" if failure == "unpriced" else "计费未知"
    assert summary["cost"] is None and label in summary_text(summary) and label in h.command()
    assert "PRIVATE_REQUEST" not in str(summary)
    with closing(sqlite3.connect(ledger.path)) as db:
        assert "desktop owner" not in " ".join(db.iterdump())


def test_revocation_before_send_does_not_record_a_request(billed):
    h, ledger = billed
    h.command("off")
    h.run()
    assert not h.sent and not ledger.day(local_day(h.now))["sources"]


def test_unavailable_global_ledger_does_not_replay_or_break_wiki(billed, monkeypatch):
    h, ledger = billed
    attempts = []

    def failed(**kwargs):
        attempts.append(kwargs["session"])
        raise sqlite3.OperationalError("unavailable")

    monkeypatch.setattr(ledger, "record", failed)
    h.run()
    h.run()
    assert len(h.sent) == 2 and attempts == ["wiki-digest", "wiki-merge"]
    assert len(h.writer.storage.pages()) == 1


def test_retry_across_midnight_keeps_each_ledgers_own_calendar(billed, monkeypatch):
    h, ledger = billed
    # Agent midnight need not be local midnight. Choose a zone where the first dates differ.
    first = (datetime.fromtimestamp(h.now) + timedelta(days=2)).replace(
        hour=23, minute=59, second=59, microsecond=0)
    h.now = first.timestamp()
    local_before = local_day(h.now)
    zone = ZoneInfo("Pacific/Kiritimati")
    if datetime.fromtimestamp(h.now, zone).date().isoformat() == local_before:
        zone = ZoneInfo("Pacific/Honolulu")
    monkeypatch.setenv("AGENT_TIMEZONE", zone.key)
    agent_before = datetime.fromtimestamp(h.now, zone).date().isoformat()

    def retry(*_):
        if len(h.sent) == 1:
            h.now += 2
            return {"wrong": []}
        return {"claims": []}

    h.handler = retry
    h.run(manual=True)
    assert len(h.sent) == 2
    local_after = local_day(h.now)
    agent_after = datetime.fromtimestamp(h.now, zone).date().isoformat()
    assert local_before != local_after and agent_before != local_before
    for day in (local_before, local_after):
        assert h.writer.storage.summary(day)["budget"]["digest"]["requests"] == 1
    for day in {agent_before, agent_after}:
        assert ledger.day(day)["wiki"]["digest"]["requests"] == [agent_before, agent_after].count(day)


@pytest.mark.parametrize("failure", ["connect", "rate_limit", "oversized", "http_timeout"])
def test_definite_zero_fees_and_unconfirmed_responses_are_distinct(billed, failure):
    h, ledger = billed
    zero = failure in {"connect", "rate_limit"}
    if zero:
        update_preferences(h.settings, lambda s: s.update(model_prices={}))

    def refuse(*_):
        if failure == "connect":
            raise httpx.ConnectError("offline")
        if failure == "oversized":
            return httpx.Response(200, content=b"x" * (RESPONSE_BYTES + 1))
        return httpx.Response(429 if failure == "rate_limit" else 408)

    h.handler = refuse
    h.run()
    day = local_day(h.now)
    summary = ledger.day(day)
    row = summary["wiki"]["digest"]
    assert row == h.writer.storage.summary(day)["budget"]["digest"]
    assert row["requests"] == len(h.sent) > 0
    assert row["unknown"] == (0 if zero else len(h.sent))
    assert row["costs"] == ({"¥": 0.0} if zero else {})
    assert summary["cost"] == (0.0 if zero else None)
    assert not summary["unpriced"]


def test_ordinary_multi_source_costs_still_use_one_model_total_at_the_budget_boundary(billed):
    h, ledger = billed
    update_preferences(h.settings, lambda s: s.update(
        model_prices={"m": {"input": 1, "output": 1}}, usage_budget={"daily_cost": 0.8}))
    alerts = []
    ledger.on_over_budget = alerts.append
    for count, source in ((100000, "chat"), (700000, "job")):
        ledger.record(provider="p", model="m", source=source, usage={"prompt_tokens": count}, at=h.now)
    summary = ledger.day(local_day(h.now))
    assert summary["cost"] == 0.8 and summary["over_budget"] and alerts == [summary]
    assert "wiki" not in summary


def test_foreign_currency_and_unknown_bills_are_not_unpriced_tokens(billed):
    h, ledger = billed
    h.handler = lambda *_: {"claims": []}
    h.run()
    update_preferences(h.settings, lambda s: s.update(price_currency="$", usage_budget={"daily_cost": 0.00006}))
    h.session("other")
    h.run()
    h.session("timeout")
    h.handler = lambda *_: httpx.Response(200, content=b"not-json")
    h.run()
    day = local_day(h.now)
    summary = ledger.day(day)
    row = summary["wiki"]["digest"]
    assert row == h.writer.storage.summary(day)["budget"]["digest"]
    assert row["costs"] == {"¥": 0.00004, "$": 0.00004} and row["unknown"] == 1
    assert summary["cost"] == 0.00004 and not summary["over_budget"]
    assert not summary["unpriced"]
    message = summary_text(summary)
    assert "未定价" not in message and "计费未知" in message and "未计入" in message


def test_unpriced_wiki_tokens_are_never_repriced_with_ordinary_tokens_of_the_same_model(billed):
    h, ledger = billed
    h.handler = lambda *_: {"claims": []}
    h.run()
    update_preferences(h.settings, lambda s: s.update(model_prices={}))
    h.session("unpriced")
    h.run()
    model = "deepseek::deepseek-flash"
    update_preferences(h.settings, lambda s: s.update(model_prices={model: {"input": 3, "output": 4}}))
    ledger.record(provider="deepseek", model=model, source="chat", usage={"prompt_tokens": 100}, at=h.now)
    summary = ledger.day(local_day(h.now))
    assert summary["sources"] == {"chat": 100, "wiki": 30}
    assert summary["wiki"]["digest"] == {"requests": 2, "costs": {"¥": 0.00004}, "unknown": 0, "unpriced": 1}
    assert summary["unpriced"] == [model] and len(summary["models"]) == 1
    assert summary["cost"] == pytest.approx(0.00034)


@pytest.mark.parametrize("case", ["initial", "retry", "denied", "headers", "supplement", "recovery"])
def test_cancel_before_send_compensates_only_the_owned_reservation(billed, monkeypatch, case):
    h, ledger = billed
    store = h.writer.storage
    if case == "recovery":
        seed_recovery(h)
        h.command("recover")
    elif case == "supplement":
        coverage_reply(h, 1, lambda *_: [])
        h.run(manual=True)
        h.command("run")
        h.sent.clear()
    elif case == "retry":
        h.handler = lambda *_: httpx.Response(429)
    elif case == "denied":
        # Someone else consumed this slot. A denied reservation must never refund it.
        assert store.reserve("digest", local_day(h.now), 80, h.now)
    day = local_day(h.now)
    stage = "merge" if case in {"supplement", "recovery"} else "digest"
    old_count = store.summary(day)["budget"].get(stage, {}).get("requests", 0)
    old_stamp = store.summary(day)[stage + "_last"]
    session = "wiki-" + stage
    old_global = ledger.session(session)["requests"]
    reserve = store.reserve
    check = StageRun.check_request

    async def interrupt():
        ready = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        at_headers = False

        def wait():
            loop.call_soon_threadsafe(ready.set)
            assert release.wait(10)

        def stop_after_commit(stage, day, limit, stamp, **kwargs):
            ok = reserve(stage, day, 1 if case == "denied" else limit, stamp, **kwargs)
            if case != "retry" or h.sent:
                wait()
            return ok

        async def peer(request):
            nonlocal at_headers
            at_headers = True
            await request.extensions["trace"]("http11.send_request_headers.started", {})
            return await h.transport(request)

        def stop_at_headers(*args, **kwargs):
            check(*args, **kwargs)
            if at_headers:
                wait()

        if case == "headers":
            h.writer.transport = httpx.MockTransport(peer)
            monkeypatch.setattr(StageRun, "check_request", stop_at_headers)
        else:
            monkeypatch.setattr(store, "reserve", stop_after_commit)
        h.writer.next_after = 0
        task = asyncio.create_task(h.writer.run_idle())
        try:
            await asyncio.wait_for(ready.wait(), 10)
        finally:
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(interrupt())
    assert len(h.sent) == int(case == "retry")
    assert ledger.session(session)["requests"] == old_global + len(h.sent)
    assert store.summary(day)["budget"][stage]["requests"] == old_count + len(h.sent)
    assert store.summary(day)[stage + "_last"] == (iso(h.now) if h.sent else old_stamp)
    if case == "supplement":
        assert len(store.supplements(pending_only=True)) == 1
        h.writer = h.new_writer()
        h.handler = h.answer
        h.run(manual=True)
        assert len(h.sent) == 1 and len(store.pages()) == 1
    if case == "recovery":
        assert h.rows("SELECT state, requests FROM wiki_recovery_runs") == [{"state": "paused", "requests": 0}]
        h.writer = h.new_writer()
        h.command("recover", "resume")
        h.run()
        assert len(h.sent) == 1 and "recovered 1" in h.command("recover", "status")


def test_cancel_after_dispatch_is_a_single_unknown_charge(billed):
    h, ledger = billed

    async def interrupt():
        entered = asyncio.Event()

        async def in_flight(*_):
            entered.set()
            await asyncio.Event().wait()

        h.handler = in_flight
        task = asyncio.create_task(h.writer.run_idle())
        await asyncio.wait_for(entered.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(interrupt())
    day = local_day(h.now)
    row = ledger.day(day)["wiki"]["digest"]
    assert row == h.writer.storage.summary(day)["budget"]["digest"]
    assert row == {"requests": 1, "unknown": 1, "costs": {}}


def test_supplement_only_success_marks_previous_merge_error_as_recovered(billed):
    h, ledger = billed
    coverage_reply(h, 1, lambda *_: [])
    h.run(manual=True)
    h.handler = lambda *_: httpx.Response(429)
    h.run(manual=True)
    day = local_day(h.now)
    error = h.writer.storage.summary(day)["recent_errors"]["merge"]
    assert "recovered_at" not in error
    h.sent.clear()
    h.handler = h.answer
    h.run(manual=True)
    assert len(h.sent) == 1 and len(h.writer.storage.pages()) == 1
    state = h.writer.storage.summary(day)
    assert ledger.day(day)["wiki"]["merge"] == state["budget"]["merge"]
    assert state["recent_errors"]["merge"] == {**error, "recovered_at": iso(h.now)}
    report = ledger.day(day)
    assert report["wiki"]["merge"]["requests"] == 3
    assert report["wiki_supplement"] == {"requests": 2, "costs": {"¥": pytest.approx(0.00008)}, "unknown": 0}
    assert "其中补合并 2 次" in summary_text(report)
    assert report["cost"] == pytest.approx(sum(row["costs"]["¥"] for row in report["wiki"].values()))
