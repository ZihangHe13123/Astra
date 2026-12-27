"""Idle consolidation proposes saved-memory changes; nothing changes until the user accepts."""

import asyncio
import json
import logging
import os
import random
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent.cli.memory_commands import execute_memory_command
from agent.cli.usage_commands import execute_usage_command
from agent.runtime import memory_proposals
from agent.runtime.context_index.query import plan_query
from agent.runtime.context_index.record_source import RecordSource
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.memory import MemoryStore
from agent.runtime.memory_proposals import (
    FOLLOW_UP_SECONDS, IDLE_SECONDS, ConsolidationResult, ConsolidationScheduler, consolidate,
)
from agent.runtime.session_recall import SessionRecall
from agent.runtime.time_utils import user_zone
from agent.runtime.usage import UsageLedger, install_usage_ledger, installed_usage_ledger, report_usage


class ScriptedModel:
    def __init__(self, reply):
        self.reply, self.requests = reply, []
        self.options = []

    async def chat_limited(self, messages, tools=None, **options):
        self.requests.append(messages)
        self.options.append(options)
        reply = self.reply(json.loads(messages[-1]["content"])) if callable(self.reply) else self.reply
        return {"content": reply if isinstance(reply, str) else json.dumps(reply)}


def _world(tmp_path, lines, *, timestamps=None):
    return _workspace_world(tmp_path, [("repo-a", lines)], timestamps=timestamps)


def _workspace_world(tmp_path, chats, *, timestamps=None):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    changes = []
    store.on_change = changes.append
    recall = SessionRecall(tmp_path / "sessions.db")
    recall.init_db()
    ids = {}
    for number, (workspace, lines) in enumerate(chats, 1):
        name = f"chat-{number}"
        session = recall.get_or_create_session(name, title=name, workspace_key=workspace)
        for key, role, text in lines:
            at = (timestamps or {}).get(key)
            ids[key] = recall.log_message(session, role, text, timestamp=at.timestamp() if at is not None else None)
    recall.close()
    return store, tmp_path / "sessions.db", ids, changes


def _run(store, archive, model, **options):
    return asyncio.run(consolidate(store, archive, lambda: (model, "scripted"), **options))


def _run_auto(store, archive, model):
    notices = []
    scheduler = ConsolidationScheduler(store, archive, lambda: (model, "scripted"), mode="auto",
                                       notify=notices.append)

    async def review():
        scheduler.request()
        scheduler.tick(busy=False)
        assert scheduler.task is not None
        await scheduler.task

    asyncio.run(review())
    return notices


CHAT = [
    ("u1", "user", "以后前端项目都用 pnpm，别再用 npm 了。"),
    ("a1", "assistant", "好的，之后用 pnpm。"),
    ("u2", "user", "车位换了，现在是 B2 层 47 号。"),
    ("a2", "assistant", "记下了。"),
    ("u3", "user", "帮我看看这段报错。"),
    ("u4", "user", "谢谢，没事了。"),
]


def test_auto_leaves_old_backfilled_evidence_for_review_but_applies_fresh_evidence(tmp_path):
    now = datetime.now(timezone.utc)
    store, archive, ids, _ = _world(tmp_path, [
        ("reviewed", "user", "此前完成了一轮整理。"), *CHAT,
    ], timestamps={"u2": now - timedelta(days=10)})
    # A later import can add old messages after the last successful review's watermark.
    store.record_store.set_meta("consolidation_through", str(ids["reviewed"]))
    model = ScriptedModel({"proposals": [
        {"action": "remember", "kind": "user_fact", "summary": "车位换到 B2 层 47 号", "evidence": [ids["u2"]]},
        {"action": "remember", "kind": "preference", "summary": "前端项目用 pnpm", "evidence": [ids["u1"]]},
    ]})

    _run_auto(store, archive, model)

    assert [item["summary"] for item in store.record_store.proposals()] == ["车位换到 B2 层 47 号"]
    assert [record.content for record in store.record_store.list_records(status="active")] == ["前端项目用 pnpm"]


def test_remember_uses_precise_evidence_range_and_actual_write_time(tmp_path):
    earliest = datetime.now(timezone.utc) - timedelta(days=2, microseconds=123)
    latest = earliest + timedelta(days=1, microseconds=456)
    store, archive, ids, _ = _world(tmp_path, CHAT, timestamps={"u1": earliest, "u2": latest})
    model = ScriptedModel({"proposals": [
        {"action": "remember", "kind": "preference", "summary": "项目工作偏好", "evidence": [ids["u2"], ids["u1"]]},
    ]})
    assert _run(store, archive, model).proposed
    [proposal] = store.record_store.proposals()

    before = datetime.now(timezone.utc)
    output, error = execute_memory_command(store, ["accept", "all"], session_id="s")
    after = datetime.now(timezone.utc)

    assert output.startswith("Saved #") and not error
    [record] = store.record_store.list_records(status="active")
    assert datetime.fromisoformat(record.valid_from) == earliest
    assert datetime.fromisoformat(record.last_confirmed_at) == latest
    assert before <= datetime.fromisoformat(record.created_at) <= after
    assert [datetime.fromisoformat(ref["at"]) for ref in proposal["evidence"]] == [latest, earliest]


def test_proposal_listing_annotates_the_evidence_date(tmp_path):
    evidence = datetime.now(timezone.utc) - timedelta(days=2)
    store, archive, ids, _ = _world(tmp_path, CHAT, timestamps={"u1": evidence})
    model = ScriptedModel({"proposals": [
        {"action": "remember", "kind": "preference", "summary": "前端项目用 pnpm", "evidence": [ids["u1"]]},
    ]})
    assert _run(store, archive, model).proposed

    listing, error = execute_memory_command(store, ["proposals"], session_id="s")

    assert not error
    assert f"前端项目用 pnpm（据 {evidence.astimezone(user_zone()):%m-%d} 的消息）" in listing


def test_future_evidence_is_capped_at_acceptance(tmp_path):
    now = datetime.now(timezone.utc)
    past, future = now - timedelta(days=1), now + timedelta(days=1)
    store, archive, ids, _ = _world(tmp_path, CHAT, timestamps={"u1": past, "u2": future})
    model = ScriptedModel({"proposals": [
        {"action": "remember", "kind": "preference", "summary": "项目工作偏好", "evidence": [ids["u1"], ids["u2"]]},
    ]})
    assert _run(store, archive, model).proposed

    before = datetime.now(timezone.utc)
    output, error = execute_memory_command(store, ["accept", "all"], session_id="s")

    assert output.startswith("Saved #") and not error
    [record] = store.record_store.list_records(status="active")
    assert datetime.fromisoformat(record.valid_from) == past
    assert before <= datetime.fromisoformat(record.last_confirmed_at) <= datetime.fromisoformat(record.created_at)


def test_revise_dates_both_versions_with_the_latest_evidence(tmp_path, monkeypatch):
    latest = datetime.now(timezone.utc) - timedelta(days=1)
    earliest = latest - timedelta(hours=5)
    store, archive, ids, _ = _world(tmp_path, CHAT, timestamps={"u1": latest, "u2": earliest})
    with monkeypatch.context() as patch:
        patch.setattr("agent.runtime.memory_records._now", lambda: (latest - timedelta(days=5)).isoformat())
        parking, _ = store.remember(kind="user_fact", summary="车位在 B1 层 12 号")
    model = ScriptedModel({"proposals": [
        {"action": "revise", "memory_id": parking.record_id[:8], "summary": "车位在 B2 层 47 号",
         "content": "车位换到 B2 层 47 号。", "evidence": [ids["u2"], ids["u1"]]},
    ]})
    assert _run(store, archive, model).proposed

    before = datetime.now(timezone.utc)
    output, error = execute_memory_command(store, ["accept", "all"], session_id="s")

    assert output.startswith("Revised #") and not error
    [record] = store.record_store.list_records(status="active")
    retired = store.record_store.get(parking.record_id)
    assert retired is not None and retired.status == "superseded"
    assert datetime.fromisoformat(retired.valid_until) == latest
    assert datetime.fromisoformat(record.valid_from) == datetime.fromisoformat(record.last_confirmed_at) == latest
    assert before <= datetime.fromisoformat(record.created_at) <= datetime.now(timezone.utc)


def test_auto_leaves_revisions_and_forgets_based_on_older_statements_pending(tmp_path):
    evidence = datetime.now(timezone.utc) - timedelta(days=1)
    store, archive, ids, changes = _world(tmp_path, CHAT, timestamps={"u1": evidence, "u2": evidence})
    parking, _ = store.remember(kind="user_fact", summary="车位在 B1 层 12 号")
    badge, _ = store.remember(kind="user_fact", summary="周末使用旧门禁卡")
    changes.clear()
    model = ScriptedModel({"proposals": [
        {"action": "revise", "memory_id": parking.record_id[:8], "summary": "车位在 B2 层 47 号",
         "content": "车位换到 B2 层 47 号。", "evidence": [ids["u2"]]},
        {"action": "forget", "memory_id": badge.record_id[:8], "evidence": [ids["u1"]]},
    ]})

    _run_auto(store, archive, model)

    assert [item["action"] for item in store.record_store.proposals()] == ["revise", "forget"]
    assert {record.record_id for record in store.record_store.list_records(status="active")} == {
        parking.record_id, badge.record_id,
    }
    assert changes == []


def test_accept_legacy_evidence_looks_up_the_archive_and_uses_now_if_missing(tmp_path, monkeypatch):
    evidence = datetime.now(timezone.utc) - timedelta(days=10, microseconds=987)
    store, archive, ids, _ = _world(tmp_path, CHAT, timestamps={"u1": evidence})
    monkeypatch.setenv("ASTRA_SESSION_RECALL_DB", str(archive))
    store.record_store.add_proposals([
        ({"action": "remember", "kind": "preference", "scope": "global", "summary": "前端项目用 pnpm",
          "content": "前端项目用 pnpm"},
         [{"message_id": ids["u1"], "session": "chat-1", "date": "2026-10-01"}]),
        ({"action": "remember", "kind": "user_fact", "scope": "global", "summary": "周末使用旧门禁卡",
          "content": "周末使用旧门禁卡"},
         [{"message_id": 10000, "session": "chat-1", "date": "2026-10-01"}]),
    ], model="scripted")

    before = datetime.now(timezone.utc)
    output, error = execute_memory_command(store, ["accept", "all"], session_id="s")
    after = datetime.now(timezone.utc)

    assert not error and output.count("Saved #") == 2
    records = {record.content: record for record in store.record_store.list_records(status="active")}
    found = records["前端项目用 pnpm"]
    missing = records["周末使用旧门禁卡"]
    assert datetime.fromisoformat(found.valid_from) == datetime.fromisoformat(found.last_confirmed_at) == evidence
    assert before <= datetime.fromisoformat(missing.valid_from) <= after
    assert missing.valid_from == missing.last_confirmed_at


def test_context_index_finds_a_backfilled_memory_on_the_evidence_date(tmp_path):
    now = datetime.now().astimezone()
    evidence = (now - timedelta(days=10)).replace(hour=12, minute=0, second=0, microsecond=0)
    store, archive, ids, _ = _world(tmp_path, CHAT, timestamps={"u2": evidence})
    store.record_store.set_meta("consolidation_through", str(ids["a1"]))
    model = ScriptedModel({"proposals": [
        {"action": "remember", "kind": "user_fact", "summary": "车位在 B2 层 47 号", "evidence": [ids["u2"]]},
    ]})
    assert _run(store, archive, model, force=True).proposed
    output, error = execute_memory_command(store, ["accept", "all"], session_id="s")
    assert output.startswith("Saved #") and not error
    [record] = store.record_store.list_records(status="active")
    reader = RecordSource(store.path)
    cutoff = datetime.now().astimezone()
    workspace = WorkspaceIdentity("repo-a", "", "repo-a")

    on_the_day, today = plan_query(f"{evidence:%Y-%m-%d} B2 车位", cutoff), plan_query("今天 B2 车位", cutoff)
    dated = reader.recommend(on_the_day, workspace, frozenset())

    assert not dated.error_category
    assert [item.identity for item in dated.relevance] == [record.record_id]
    assert on_the_day.contains(dated.relevance[0].timestamp) and not today.contains(dated.relevance[0].timestamp)


@pytest.mark.parametrize(("options", "disable", "timeout", "effort"), [
    ({}, True, 90, {}),
    ({"reasoning": "off"}, True, 90, {}),
    ({"reasoning": "high"}, False, 300, {"reasoning_effort": "high"}),
], ids=["default", "off", "high"])
def test_consolidation_reasoning_request_options(tmp_path, options, disable, timeout, effort):
    store, archive, _, _ = _world(tmp_path, CHAT)
    model = ScriptedModel({"proposals": []})
    assert not _run(store, archive, model, **options).skipped
    assert model.options == [{
        "max_tokens": 1500, "temperature": 0.1, "max_retries": 0,
        "disable_thinking": disable, "request_timeout": timeout, **effort,
    }]


def test_consolidation_request_usage_has_its_own_source_and_session(tmp_path):
    store, archive, _, _ = _world(tmp_path, CHAT)
    ledger = UsageLedger(tmp_path / "usage.sqlite3")
    previous = installed_usage_ledger()
    install_usage_ledger(ledger)

    def reply(request):
        report_usage("scripted-provider", "scripted", {"prompt_tokens": 12, "completion_tokens": 3})
        return {"proposals": []}

    try:
        assert not _run(store, archive, ScriptedModel(reply)).skipped
        output, error = execute_usage_command("")
    finally:
        install_usage_ledger(previous)

    assert ledger.day()["sources"] == {"memory": 15}
    assert ledger.session("memory-consolidation") == {"prompt": 12, "completion": 3, "requests": 1}
    assert not error and "记忆整理 15" in output


def test_a_pass_proposes_changes_that_only_apply_when_accepted(tmp_path):
    store, archive, ids, changes = _world(tmp_path, CHAT)
    parking, _ = store.remember(kind="user_fact", summary="车位在 B1 层 12 号")
    changes.clear()
    model = ScriptedModel(lambda request: {"proposals": [
        {"action": "remember", "kind": "preference", "scope": "project", "summary": "前端项目用 pnpm",
         "content": "前端项目用 pnpm，不用 npm。", "evidence": [ids["u1"]], "reason": "stated as a rule"},
        {"action": "revise", "memory_id": parking.record_id[:8], "summary": "车位在 B2 层 47 号",
         "content": "车位换到 B2 层 47 号。", "evidence": [ids["u2"]], "reason": "the user moved"},
    ]})
    result = _run(store, archive, model)
    assert [item["action"] for item in result.proposed] == ["remember", "revise"]
    request = json.loads(model.requests[0][-1]["content"])
    assert [item["id"] for item in request["saved_memories"]] == [parking.record_id[:8]]
    assert [item["id"] for item in request["messages"]] == list(ids.values())
    # Nothing changed yet.
    assert changes == [] and store.resolve_record(parking.record_id, active_only=True) is not None

    listing, _ = execute_memory_command(store, ["proposals"], session_id="s")
    assert "前端项目用 pnpm" in listing and "以后前端项目都用 pnpm" in listing and "车位在 B1 层 12 号" in listing
    first, second = (item["id"] for item in store.record_store.proposals())
    output, error = execute_memory_command(store, ["accept", "all"], session_id="s")
    assert not error and "Saved" in output and "Revised" in output
    saved = next(record for record in store.record_store.list_records(status="active")
                 if record.metadata.get("summary") == "前端项目用 pnpm")
    assert saved.source_session_id == "chat-1" and saved.source_message_id == f"archive:{ids['u1']}"
    assert saved.metadata["scope"] == "project" and saved.metadata["workspace_key"] == "repo-a"
    assert store.record_store.get(parking.record_id).status == "superseded"
    assert [change["event"] for change in changes] == ["saved", "revised"]
    assert store.record_store.proposals() == [] and {item["id"] for item in store.record_store.proposals(
        status="accepted")} == {first, second}
    # The next pass starts after what was reviewed.
    assert _run(store, archive, model).skipped and len(model.requests) == 1


def test_proposals_need_the_users_own_words_and_never_keep_secrets(tmp_path):
    store, archive, ids, _ = _world(tmp_path, CHAT)
    store.remember(kind="preference", summary="Prefers dark themes")
    model = ScriptedModel({"proposals": [
        {"action": "remember", "kind": "preference", "summary": "Agrees to pnpm", "evidence": [ids["a1"]]},
        {"action": "remember", "kind": "user_fact", "summary": "API key sk-live-0123456789abcdef0123456789",
         "evidence": [ids["u3"]]},
        {"action": "remember", "kind": "preference", "summary": "prefers DARK themes", "evidence": [ids["u1"]]},
        {"action": "revise", "memory_id": "deadbeef", "content": "x", "evidence": [ids["u2"]]},
        {"action": "remember", "kind": "mood", "summary": "Happy today", "evidence": [ids["u4"]]},
        {"action": "remember", "kind": "preference", "summary": "Uses pnpm", "evidence": [ids["u1"]]},
    ]})
    result = _run(store, archive, model)
    assert [item["summary"] for item in result.proposed] == ["Uses pnpm"]


def test_credentials_are_hidden_from_the_review_model_and_saved_evidence(tmp_path):
    key = "sk-ant-api03-" + "Ab1" * 20
    filler = "x" * (memory_proposals._ASSISTANT_CHARS - 30)
    store, archive, ids, _ = _world(tmp_path, [
        ("typed", "user", f"I always deploy from Singapore. The key is {key}"),
        ("lines", "user", "My settings:\nDEPLOY_PASSWORD=correct-horse-battery\nRegion is Singapore"),
        ("cut", "assistant", f"{filler} {key}"),
        ("more", "user", "Please remember that"), ("last", "user", "Thanks"),
    ])
    model = ScriptedModel({"proposals": [{"action": "remember", "kind": "user_fact", "scope": "global",
                                          "summary": "The user deploys from Singapore", "evidence": [ids["typed"]]}]})
    _run(store, archive, model, force=True)
    request = json.dumps(model.requests, ensure_ascii=False)
    assert "I always deploy from Singapore" in request and "Region is Singapore" in request
    assert "Ab1Ab1" not in request and "correct-horse-battery" not in request
    [proposal] = store.record_store.proposals()
    saved = json.dumps(proposal, ensure_ascii=False)
    assert "I always deploy from Singapore" in saved and "Ab1Ab1" not in saved


def test_an_unreadable_reply_or_a_missing_key_reviews_the_same_messages_again(tmp_path):
    store, archive, _, _ = _world(tmp_path, CHAT)
    unavailable = asyncio.run(consolidate(store, archive, lambda: (None, "DEEPSEEK_API_KEY is not set")))
    assert unavailable.skipped == "DEEPSEEK_API_KEY is not set"
    assert _run(store, archive, ScriptedModel("I could not decide.")).skipped
    retry = ScriptedModel({"proposals": []})
    assert not _run(store, archive, retry, force=True).skipped
    assert len(json.loads(retry.requests[0][-1]["content"])["messages"]) == 6


@pytest.mark.parametrize("failure", ["unreadable", "transport", "missing", "wrong_type"])
def test_four_backends_share_one_failure_wait_without_advancing(tmp_path, failure):
    store, archive, ids, _ = _world(tmp_path, CHAT)
    start = datetime.now(timezone.utc)

    def fail(_):
        if failure == "transport":
            raise TimeoutError
        if failure == "missing":
            return {}
        if failure == "wrong_type":
            return {"proposals": "no changes"}
        return "invalid reply"

    model = ScriptedModel(fail)
    for offset in (0, 30, 600, memory_proposals.INTERVAL_SECONDS - 1):
        backend = MemoryStore(store.path, core_dir=tmp_path / "core")
        if not offset and failure == "transport":
            with pytest.raises(TimeoutError):
                _run(backend, archive, model, now=start)
        else:
            assert _run(backend, archive, model, now=start + timedelta(seconds=offset)).skipped
        assert not backend.record_store.meta("consolidation_through")
        assert not backend.record_store.meta("consolidation_last_run")
    assert len(model.requests) == 1
    model.reply = {"proposals": []}
    assert not _run(store, archive, model, now=start + timedelta(seconds=memory_proposals.INTERVAL_SECONDS)).skipped
    assert len(model.requests) == 2 and model.requests[0][-1] == model.requests[1][-1]
    assert store.record_store.meta("consolidation_through") == str(ids["u4"])


def test_few_new_messages_wait_unless_asked_and_a_first_pass_skips_old_history(tmp_path):
    store, archive, ids, _ = _world(tmp_path, CHAT[:3])
    model = ScriptedModel({"proposals": []})
    assert "2 new messages" in _run(store, archive, model).skipped and not model.requests
    assert not _run(store, archive, model, force=True).skipped and len(model.requests) == 1

    later = tmp_path / "later"
    later.mkdir()
    store, archive, ids, _ = _world(later, CHAT)
    # Messages older than a few days are not read on a first pass.
    old = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
    recall = SessionRecall(archive)
    recall._get_conn().execute("UPDATE messages SET timestamp = ? WHERE id <= ?", (old, ids["a2"]))
    recall._get_conn().commit()
    model = ScriptedModel({"proposals": []})
    _run(store, archive, model, force=True)
    assert [item["id"] for item in json.loads(model.requests[0][-1]["content"])["messages"]] == [ids["u3"], ids["u4"]]


def test_a_proposal_for_a_memory_changed_since_is_dismissed_not_applied(tmp_path):
    store, archive, ids, _ = _world(tmp_path, CHAT)
    parking, _ = store.remember(kind="user_fact", summary="车位在 B1 层 12 号")
    _run(store, archive, ScriptedModel({"proposals": [
        {"action": "forget", "memory_id": parking.record_id[:8], "evidence": [ids["u2"]], "reason": "moved"}]}))
    store.revise(parking.record_id, content="车位在 B3 层")
    [proposal] = store.record_store.proposals()
    output, _ = execute_memory_command(store, ["accept", f"P{proposal['id']}"], session_id="s")
    assert "dismissed" in output and store.record_store.proposals(status="dismissed")
    assert any(record.content == "车位在 B3 层" for record in store.record_store.list_records(status="active"))


def test_dismissing_leaves_memory_unchanged(tmp_path):
    store, archive, ids, changes = _world(tmp_path, CHAT)
    _run(store, archive, ScriptedModel({"proposals": [
        {"action": "remember", "kind": "preference", "summary": "Uses pnpm", "evidence": [ids["u1"]]}]}))
    output, error = execute_memory_command(store, ["dismiss", "all"], session_id="s")
    assert not error and output.startswith("Dismissed P")
    assert not store.record_store.list_records(status="active") and changes == []
    assert execute_memory_command(store, ["accept", "all"], session_id="s")[1]


def test_the_scheduler_waits_for_an_idle_backend_and_announces_proposals(tmp_path):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    now = [1000.0]
    runs, notices = [], []

    async def run(store, archive, client, *, force=False):
        runs.append(force)
        return ConsolidationResult([{"id": 1, "action": "remember", "summary": "Uses pnpm"}])

    scheduler = ConsolidationScheduler(store, tmp_path / "sessions.db", lambda: (None, ""), mode="review",
                                       notify=notices.append, clock=lambda: now[0], run=run)

    async def ticks():
        scheduler.tick(busy=True)
        now[0] += IDLE_SECONDS - 1
        scheduler.tick(busy=False)
        assert scheduler.task is None
        now[0] += 2
        scheduler.tick(busy=False)
        await scheduler.task
        scheduler.tick(busy=False)  # the next pass waits for the interval
        assert scheduler.task.done() and runs == [False]
        scheduler.mode = "off"
        scheduler.request()
        scheduler.tick(busy=False)
        await scheduler.task

    asyncio.run(ticks())
    assert runs == [False, True]
    assert notices[0] == {"type": "memory_notice", "event": "proposed", "count": 1, "summary": "Uses pnpm"}


def test_a_failed_pass_never_reaches_the_conversation(tmp_path):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")

    async def run(*args, **kwargs):
        raise RuntimeError("network down")

    now = [0.0]
    scheduler = ConsolidationScheduler(store, tmp_path / "sessions.db", lambda: (None, ""), mode="review",
                                       notify=lambda event: None, clock=lambda: now[0], run=run)

    async def once():
        now[0] += IDLE_SECONDS
        scheduler.tick(busy=False)
        await scheduler.task

    asyncio.run(once())
    assert "failed: RuntimeError" in scheduler.status()


def test_consolidation_reasoning_preference(tmp_path, monkeypatch):
    from agent.cli.memory_consolidation_preferences import (
        load_memory_consolidation_reasoning, save_memory_consolidation_reasoning,
    )

    settings = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    assert load_memory_consolidation_reasoning() == "off"
    for unknown in ("medium", True, []):
        settings.write_text(json.dumps({"memory_consolidation_reasoning": unknown, "other": 42}), encoding="utf-8")
        assert load_memory_consolidation_reasoning() == "off"
    for level in ("high", "off"):
        assert save_memory_consolidation_reasoning(level) == settings
        assert load_memory_consolidation_reasoning() == level
        assert json.loads(settings.read_bytes()) == {"memory_consolidation_reasoning": level, "other": 42}
    before = settings.read_bytes()
    with pytest.raises(ValueError):
        save_memory_consolidation_reasoning("medium")
    assert settings.read_bytes() == before


def test_background_consolidation_uses_high_effort_even_when_interactive_effort_is_low(tmp_path, monkeypatch):
    from agent.cli import memory_consolidation_preferences as prefs
    from agent.cli.mode_preferences import read_reasoning_effort, save_reasoning_effort
    from agent.runtime import llm

    models = tmp_path / "models.json"
    profile = {"provider": "openai-compatible", "base_url": "http://127.0.0.1:9/v1"}
    models.write_text(json.dumps({"version": 1, "providers": {"one": profile}, "models": {"fixture": profile}}))
    monkeypatch.setenv("AGENT_MODELS_FILE", str(models))
    monkeypatch.setenv("AGENT_USER_MODELS_FILE", str(tmp_path / "empty"))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setenv("ASTRA_ENV_FILE", str(tmp_path / ".env"))
    prefs.save_consolidation_model("one::fixture")
    prefs.save_memory_consolidation_reasoning("high")
    monkeypatch.setattr(llm, "LLMClient", lambda config: config)
    captured = []
    for effort in ("max", "low"):
        save_reasoning_effort(effort)
        config, _, allowed = prefs.consolidation_client()
        assert config is not None and allowed() == ""
        captured.append(config.reasoning_effort)
        assert read_reasoning_effort() == effort
    assert captured == ["high", "high"]


def test_scheduler_uses_off_if_reasoning_cannot_be_read(tmp_path):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    calls = []

    def unreadable():
        raise OSError("settings unavailable")

    async def run(store, archive, client, *, force, reasoning):
        calls.append((force, reasoning))
        return ConsolidationResult()

    scheduler = ConsolidationScheduler(store, tmp_path / "sessions.db", lambda: (None, ""),
                                       run=run, notify=lambda event: None, load_reasoning=unreadable)

    async def review():
        scheduler.request()
        scheduler.tick(busy=False)
        await scheduler.task

    asyncio.run(review())
    assert calls == [(True, "off")]
    assert "Thinking: off" in scheduler.status().splitlines()
    assert scheduler.status_event()["reasoning"] == "off"


def test_the_mode_is_saved_and_an_older_on_off_setting_still_reads(tmp_path, monkeypatch):
    from agent.cli.memory_consolidation_preferences import load_memory_consolidation_mode

    settings = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    assert load_memory_consolidation_mode() == "review"
    for saved, mode in ((True, "review"), (False, "off"), ("sometimes", "review")):
        settings.write_text(json.dumps({"memory_consolidation": saved}), encoding="utf-8")
        assert load_memory_consolidation_mode() == mode
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    scheduler = ConsolidationScheduler(store, tmp_path / "sessions.db", lambda: (None, ""),
                                       mode=load_memory_consolidation_mode(), notify=lambda event: None)
    output, _ = execute_memory_command(store, ["consolidation", "off"], session_id="s", consolidation=scheduler)
    assert "Memory consolidation: off" in output and load_memory_consolidation_mode() == "off"
    assert not scheduler.enabled
    output, _ = execute_memory_command(store, ["consolidation", "auto"], session_id="s", consolidation=scheduler)
    assert "Memory consolidation: auto" in output and load_memory_consolidation_mode() == "auto"
    status, _ = execute_memory_command(store, [], session_id="s", consolidation=scheduler)
    assert "forgetting waits for you" in status
    execute_memory_command(store, ["consolidation", "on"], session_id="s", consolidation=scheduler)
    assert scheduler.mode == "review" == load_memory_consolidation_mode()
    assert execute_memory_command(store, ["consolidation", "always"], session_id="s", consolidation=scheduler)[1]


@pytest.mark.parametrize("auto", [True, False])
@pytest.mark.parametrize("expiration", [None, "keep", "clear", "later"])
def test_consolidation_revision_distinguishes_inherited_and_changed_expiry(tmp_path, monkeypatch, auto, expiration):
    from agent.ui import memory_page

    now = datetime.now(timezone.utc)
    end = (now + timedelta(days=4)).date().isoformat()
    extended = (now + timedelta(days=12)).date().isoformat()
    store, archive, ids, _ = _world(tmp_path, CHAT)
    original, _ = store.remember(kind="user_fact", summary="车位在 B1", valid_until=end,
                                 last_confirmed_at=(now - timedelta(days=1)).isoformat())
    revision = {"action": "revise", "memory_id": original.record_id[:8],
                "content": "车位在 B2", "evidence": [ids["u2"]]}
    if expiration is not None:
        revision["valid_until"] = extended if expiration == "later" else expiration
    model = ScriptedModel({"proposals": [revision]})
    if auto:
        _run_auto(store, archive, model)
    else:
        _run(store, archive, model)
    [saved] = json.loads(model.requests[0][-1]["content"])["saved_memories"]
    assert saved["valid_until"] == end
    waiting = store.record_store.proposals()
    if auto and expiration is not None:
        assert not waiting
    else:
        [proposal] = waiting
        assert store.resolve_record(original.record_id, active_only=True)
        monkeypatch.setattr(memory_page, "_store", lambda: store)
        [card] = memory_page.memory_overview()["proposals"]
        assert end in card["expiry_note"] and end in memory_proposals.format_proposals(waiting)
        if expiration == "later":
            assert extended in card["expiry_note"]
        if expiration == "clear":
            assert "取消" in card["expiry_note"]
        decision = memory_proposals.accept_proposal_result(store, proposal, archive=archive)
        assert decision.outcome == "applied"
    [revised] = [r for r in store.record_store.list_records() if r.supersedes_id == original.record_id]
    assert revised.valid_until == {"clear": "", "later": extended}.get(expiration, end)


def test_pending_revision_from_before_upgrade_shows_its_live_expiry_after_restart(tmp_path, monkeypatch):
    from agent.ui import memory_page

    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(tmp_path / "memory.db"))
    store = MemoryStore()
    end = (datetime.now(timezone.utc) + timedelta(days=6)).date().isoformat()
    original, _ = store.remember(kind="user_fact", summary="临时车位", content="本周车位 B1", valid_until=end)
    _queue(store, action="revise", memory_id=original.record_id, previous="本周车位 B1", content="车位 B2")
    reopened = MemoryStore(store.path)
    [card] = memory_page.memory_overview()["proposals"]
    description, error = execute_memory_command(reopened, ["proposals"], session_id="s")
    assert not error
    assert end in card.get("expiry_note", "") and end in description
    [proposal] = reopened.record_store.proposals()
    assert reopened.record_store.pending_proposal(proposal["id"]) == proposal
    assert memory_proposals.accept_proposal_result(reopened, proposal, automatic=True).outcome == "pending_revision"
    assert reopened.resolve_record(original.record_id, active_only=True)
    assert "已保存" in memory_page.apply("accept", [card["decision"]])
    [revision] = MemoryStore(store.path).record_store.list_records(status="active")
    assert (revision.supersedes_id, revision.content, revision.valid_until) == (original.record_id, "车位 B2", end)


@pytest.mark.parametrize("invalid", ["", None, "forever", "2000-01-01", "2099-02-30"])
def test_malformed_expiry_cannot_become_an_automatic_permanent_revision(tmp_path, invalid):
    now = datetime.now(timezone.utc)
    store, archive, ids, _ = _world(tmp_path, CHAT)
    old, _ = store.remember(kind="user_fact", summary="车位在 B1", valid_until=(now + timedelta(days=4)).isoformat(),
                            last_confirmed_at=(now - timedelta(days=1)).isoformat())
    model = ScriptedModel({"proposals": [{"action": "revise", "memory_id": old.record_id[:8],
                                         "content": "车位在 B2", "evidence": [ids["u2"]], "valid_until": invalid}]})
    _run_auto(store, archive, model)
    assert store.resolve_record(old.record_id, active_only=True).valid_until == old.valid_until
    assert not store.record_store.proposals()


def test_auto_mode_saves_and_revises_at_once_but_forgetting_waits(tmp_path, monkeypatch):
    store, archive, ids, changes = _world(tmp_path, [
        *CHAT, ("u5", "user", "我已经不养猫了，把那条忘掉吧。"),
    ])
    with monkeypatch.context() as patch:
        confirmed = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        patch.setattr("agent.runtime.memory_records._now", lambda: confirmed)
        parking, _ = store.remember(kind="user_fact", summary="车位在 B1 层 12 号")
        cat, _ = store.remember(kind="user_fact", summary="养了一只猫叫年糕")
    changes.clear()
    model = ScriptedModel({"proposals": [
        {"action": "remember", "kind": "preference", "scope": "global", "summary": "前端项目用 pnpm",
         "content": "前端项目用 pnpm，不用 npm。", "evidence": [ids["u1"]]},
        {"action": "revise", "memory_id": parking.record_id[:8], "summary": "车位在 B2 层 47 号",
         "content": "车位换到 B2 层 47 号。", "evidence": [ids["u2"]]},
        {"action": "forget", "memory_id": cat.record_id[:8], "evidence": [ids["u5"]]},
    ]})
    notices = _run_auto(store, archive, model)
    assert [(change["event"], change.get("origin")) for change in changes] == [
        ("saved", "consolidation"), ("revised", "consolidation")]
    assert store.record_store.get(parking.record_id).status == "superseded"
    assert store.resolve_record(cat.record_id, active_only=True) is not None
    [waiting] = store.record_store.proposals()
    assert waiting["action"] == "forget"
    assert notices == [{"type": "memory_notice", "event": "proposed", "count": 1, "summary": "养了一只猫叫年糕"},
                       {"type": "memory_consolidation_status", "mode": "auto", "reasoning": "off", "pending": 1,
                        "proposals": [{"id": waiting["id"], "action": "forget", "summary": "养了一只猫叫年糕"}]}]


def test_the_scheduler_follows_the_saved_mode_and_reports_it(tmp_path):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    saved, reads, runs, notices = ["off"], [], [], []
    now = [0.0]

    def load_mode():
        reads.append(saved[0])
        return saved[0]

    async def run(store, archive, client, *, force=False):
        runs.append(force)
        return ConsolidationResult([{"id": 1, "action": "remember", "summary": "Uses pnpm"}])

    # Started while another window had the review off.
    scheduler = ConsolidationScheduler(store, tmp_path / "sessions.db", lambda: (None, ""), mode="off",
                                       notify=notices.append, clock=lambda: now[0], run=run, load_mode=load_mode)

    async def ticks():
        now[0] += IDLE_SECONDS
        scheduler.tick(busy=False)
        scheduler.tick(busy=False)
        assert scheduler.task is None and len(reads) == 1  # off: the file is read again later, not every tick
        saved[0] = "review"  # another window turned it on
        now[0] += FOLLOW_UP_SECONDS
        scheduler.tick(busy=False)
        await scheduler.task

    asyncio.run(ticks())
    assert runs == [False] and scheduler.mode == "review"
    assert notices[-1] == {
        "type": "memory_consolidation_status", "mode": "review", "reasoning": "off", "pending": 0, "proposals": []}
    saved[0] = "auto"
    assert scheduler.status_event(message="ok") == {
        "type": "memory_consolidation_status", "mode": "auto", "reasoning": "off",
        "pending": 0, "proposals": [], "message": "ok"}


@pytest.mark.parametrize(("change_at", "applied"), [("reply", 0), ("first_apply", 1)])
def test_auto_pass_reads_the_saved_mode_before_applying_each_proposal(tmp_path, monkeypatch, change_at, applied):
    from agent.cli.memory_consolidation_preferences import load_memory_consolidation_mode, save_memory_consolidation_mode

    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    save_memory_consolidation_mode("auto")
    store, archive, ids, changes = _world(tmp_path, CHAT)

    def answer(_request):
        if change_at == "reply":
            save_memory_consolidation_mode("review")
        return {"proposals": [
            {"action": "remember", "kind": "preference", "summary": "Uses pnpm", "evidence": [ids["u1"]]},
            {"action": "remember", "kind": "user_fact", "summary": "Parks in B2", "evidence": [ids["u2"]]},
        ]}

    def saved(change):
        changes.append(change)
        if change_at == "first_apply" and len(changes) == 1:
            save_memory_consolidation_mode("review")

    store.on_change = saved
    model = ScriptedModel(answer)
    scheduler = ConsolidationScheduler(store, archive, lambda: (model, "scripted"), mode="auto",
                                       load_mode=load_memory_consolidation_mode, notify=lambda event: None)

    async def run():
        scheduler.request()
        scheduler.tick(busy=False)
        assert scheduler.task is not None
        await scheduler.task

    asyncio.run(run())
    assert len(changes) == applied
    assert len(store.record_store.proposals()) == 2 - applied
    assert len(model.requests) == 1


def test_only_one_astra_reviews_at_a_time(tmp_path):
    from agent.runtime.instance_lock import InstanceLock

    store, archive, _, _ = _world(tmp_path, CHAT)
    with InstanceLock(store.path.with_name(store.path.name + ".consolidation.lock")):
        model = ScriptedModel({"proposals": []})
        assert "another Astra" in _run(store, archive, model, force=True).skipped and not model.requests


def _newer_memories(store, count):
    start = datetime.now(timezone.utc)
    return [
        store.add_record(
            kind="preference", content=f"周末烘焙笔记编号 {number:04d}",
            valid_from=(start + timedelta(microseconds=number + 1)).isoformat(),
        )
        for number in range(count)
    ]


def _saved_memories_in(model):
    return json.loads(model.requests[0][-1]["content"])["saved_memories"]


def test_old_relevant_memory_is_shown_and_can_be_revised(tmp_path):
    store, archive, ids, _ = _world(tmp_path, [
        ("switch", "user", "我已经换成 iPhone 了，安卓手机送人了"), *CHAT,
    ])
    past = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
    phone = store.add_record(kind="user_fact", content="用户用安卓手机", valid_from=past, last_confirmed_at=past)
    model_name = store.add_record(kind="observation", content="安卓手机", valid_from=past)
    newer = _newer_memories(store, 198)
    model = ScriptedModel({"proposals": [
        {"action": "revise", "memory_id": phone.record_id[:8], "summary": "用户改用 iPhone",
         "content": "用户已将安卓手机送人，换成了 iPhone。", "evidence": [ids["switch"]]},
    ]})

    _run_auto(store, archive, model)

    visible = [item["id"] for item in _saved_memories_in(model)]
    assert visible[:2] == [model_name.record_id[:8], phone.record_id[:8]]
    assert visible[2:] == [record.record_id[:8] for record in reversed(newer[-78:])]
    [accepted] = store.record_store.proposals(status="accepted")
    assert accepted["memory_id"] == phone.record_id
    assert store.record_store.get(phone.record_id).status == "superseded"


def test_remember_deduplicates_against_hidden_content_and_pinned_summaries(tmp_path):
    store, archive, ids, _ = _world(tmp_path, [
        ("habit", "user", "收到，餐具还是老规矩。会议时还是把设备静音。"), *CHAT,
    ])
    old = store.add_record(kind="preference", content="玻璃水杯优先")
    similar = store.add_record(kind="preference", content="逛书店时，周六上午去", metadata={"summary": "周末安排"})
    _newer_memories(store, 998)
    pinned = store.add_record(kind="user_fact", content="会议时把设备静音",
                              metadata={"pinned": True, "summary": "会议设备静音"})
    model = ScriptedModel({"proposals": [
        {"action": "remember", "kind": "preference", "summary": summary, "evidence": [ids["habit"]]}
        for summary in ("玻璃水杯优先", "逛书店时周六上午去", "会议设备静音")
    ]})

    result = _run(store, archive, model)

    visible = {item["id"] for item in _saved_memories_in(model)}
    assert visible.isdisjoint(record.record_id[:8] for record in (old, similar, pinned))
    assert not result.proposed
    assert not store.record_store.proposals()


def test_old_related_memory_is_selected_despite_date_words(tmp_path):
    store, archive, _, _ = _world(tmp_path, [
        ("switch", "user", "我上周已经换成 iPhone 了，安卓手机送人了"), *CHAT,
    ])
    past = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
    phone = store.add_record(kind="preference", content="用户用安卓手机", valid_from=past,
                             metadata={"scope": "project", "workspace_key": "repo-a"})
    _newer_memories(store, 80)
    model = ScriptedModel({"proposals": []})

    _run(store, archive, model)

    assert _saved_memories_in(model)[0]["id"] == phone.record_id[:8]


def test_review_shows_only_global_and_batch_project_memories(tmp_path):
    store, archive, ids, _ = _world(tmp_path, CHAT)
    global_memory = store.add_record(kind="preference", content="喜欢喝绿茶")
    project = store.add_record(kind="user_fact", content="仓库 A 的测试用 pytest -q",
                               metadata={"scope": "project", "workspace_key": "repo-a"})
    other = store.add_record(kind="user_fact", content="仓库 O 的测试用 tox",
                             metadata={"scope": "project", "workspace_key": "repo-other"})
    model = ScriptedModel({"proposals": [
        {"action": "revise", "memory_id": other.record_id[:8], "summary": "仓库 O 改用 pytest",
         "content": "仓库 O 的测试用 pytest", "evidence": [ids["u3"]]},
    ]})

    result = _run(store, archive, model)

    assert {item["id"] for item in _saved_memories_in(model)} == {global_memory.record_id[:8], project.record_id[:8]}
    assert not result.proposed
    assert not store.record_store.proposals()
    assert store.record_store.get(other.record_id).status == "active"


def test_remember_deduplicates_only_within_its_save_scope(tmp_path):
    store, archive, ids, _ = _world(tmp_path, CHAT)
    other_project = {"scope": "project", "workspace_key": "repo-other"}
    store.add_record(kind="preference", content="前端项目用 pnpm", metadata=other_project)
    store.add_record(kind="user_fact", content="用户的车位在 B2 层 47 号，周末去游泳",
                     metadata={**other_project, "summary": "用车和周末安排"})
    store.add_record(kind="preference", content="以后用中文回复")
    store.add_record(kind="preference", content="仓库 A 用 ruff",
                     metadata={"scope": "project", "workspace_key": "repo-a"})
    [other_pending] = store.record_store.add_proposals([
        ({"action": "remember", "kind": "preference", "summary": "提交前跑测试", **other_project}, []),
    ], model="scripted")
    model = ScriptedModel({"proposals": [
        {"action": "remember", "kind": "preference", "scope": scope, "summary": summary, "evidence": [ids[ref]]}
        for scope, summary, ref in [
            ("project", "前端项目用 pnpm", "u1"),
            ("global", "车位在 B2 层 47 号", "u2"),
            ("project", "以后用中文回复", "u1"),
            ("project", "仓库 A 用 ruff", "u3"),
            ("project", "提交前跑测试", "u4"),
        ]
    ]})

    _run(store, archive, model)

    pending = [item for item in store.record_store.proposals() if item["id"] != other_pending]
    assert [(item["scope"], item["workspace_key"], item["summary"]) for item in pending] == [
        ("project", "repo-a", "前端项目用 pnpm"),
        ("global", "", "车位在 B2 层 47 号"),
        ("project", "repo-a", "提交前跑测试"),
    ]


def test_project_memories_require_same_project_revision_and_forget_evidence(tmp_path):
    store, archive, ids, _ = _workspace_world(tmp_path, [
        ("repo-a", [("a1", "user", "仓库 A 的依赖管理改用 uv。"), ("a2", "user", "仓库 A 的 Travis 还在用。")]),
        ("repo-b", [("b1", "user", "仓库 B 不用 Travis，也改用 uv。"),
                    ("b2", "user", "仓库 B 的测试改用 pytest，我也换到 Linux 了。")]),
    ])
    project_a = {"scope": "project", "workspace_key": "repo-a"}
    poetry = store.add_record(kind="user_fact", content="仓库 A 用 poetry 管理依赖", metadata=project_a)
    travis = store.add_record(kind="user_fact", content="仓库 A 的 CI 用 Travis", metadata=project_a)
    unittest = store.add_record(kind="user_fact", content="仓库 B 的测试用 unittest",
                                metadata={"scope": "project", "workspace_key": "repo-b"})
    macos = store.add_record(kind="user_fact", content="用户用 macOS")
    model = ScriptedModel({"proposals": [
        {"action": "revise", "memory_id": poetry.record_id[:8], "content": "仓库 A 改用 uv", "evidence": [ids["b1"]]},
        {"action": "forget", "memory_id": travis.record_id[:8], "evidence": [ids["b1"]]},
        {"action": "revise", "memory_id": poetry.record_id[:8], "content": "仓库 A 改用 uv", "evidence": [ids["a1"]]},
        {"action": "revise", "memory_id": unittest.record_id[:8], "content": "仓库 B 改用 pytest",
         "evidence": [ids["b2"]]},
        {"action": "revise", "memory_id": macos.record_id[:8], "content": "用户用 Linux", "evidence": [ids["b2"]]},
    ]})

    _run(store, archive, model)

    pending = store.record_store.proposals()
    assert [(item["action"], item["memory_id"], item["evidence"][0]["message_id"]) for item in pending] == [
        ("revise", poetry.record_id, ids["a1"]),
        ("revise", unittest.record_id, ids["b2"]),
        ("revise", macos.record_id, ids["b2"]),
    ]


def test_project_remember_requires_evidence_from_one_project(tmp_path):
    store, archive, ids, _ = _workspace_world(tmp_path, [
        ("repo-a", [("a1", "user", "仓库 A 用 pnpm。"), ("a2", "user", "仓库 A 之后继续使用 pnpm。")]),
        ("repo-b", [("b1", "user", "仓库 B 也用 pnpm。")]),
        ("", [("n1", "user", "家里路由器搬到书房了。"), ("n2", "user", "Astra 的测试统一用 pytest。")]),
    ])
    model = ScriptedModel({"proposals": [
        {"action": "remember", "kind": "user_fact", "scope": scope, "summary": summary,
         "evidence": [ids[key] for key in keys]}
        for scope, summary, keys in [
            ("project", "两个仓库都用 pnpm", ("a1", "b1")),
            ("project", "Astra 的测试统一用 pytest", ("n2",)),
            ("global", "家里路由器在书房", ("n1",)),
            ("project", "仓库 A 用 pnpm", ("a2",)),
            ("project", "书房路由器供仓库 A 使用", ("a1", "n1")),
        ]
    ]})

    _run(store, archive, model)

    assert [(item["scope"], item["workspace_key"], item["summary"]) for item in store.record_store.proposals()] == [
        ("global", "", "家里路由器在书房"),
        ("project", "repo-a", "仓库 A 用 pnpm"),
    ]


def _review_home(tmp_path, monkeypatch):
    home = tmp_path / "home-folder"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return os.path.normcase(str(Path.home().resolve())).casefold()


def test_review_request_names_projects_by_folder_only(tmp_path, monkeypatch):
    home = _review_home(tmp_path, monkeypatch)
    store, archive, _, _ = _workspace_world(tmp_path, [
        ("/tmp/client-x/app", [("a1", "user", "先看测试。"), ("a2", "assistant", "收到。")]),
        ("/srv/work/app", [("b1", "user", "这里有一个新任务。")]),
        (home, [("h1", "user", "我喜欢喝绿茶。")]),
        ("", [("n1", "user", "下周再聊。")]),
    ])
    store.add_record(kind="preference", content="喜欢喝绿茶")
    store.add_record(kind="user_fact", content="使用 pnpm 管理依赖",
                     metadata={"scope": "project", "workspace_key": "/tmp/client-x/app"})
    model = ScriptedModel({"proposals": []})

    _run(store, archive, model)

    request = model.requests[0]
    payload = json.loads(request[-1]["content"])
    assert [item["project"] for item in payload["saved_memories"]] == ["", "app-2"]
    assert [item["project"] for item in payload["messages"]] == ["app-2", "app-2", "app", "home", ""]
    assert list(payload["saved_memories"][0]) == ["id", "date", "kind", "scope", "project", "summary"]
    assert list(payload["messages"][0]) == ["id", "date", "role", "project", "text"]
    request_text = "\n".join(message["content"] for message in request)
    for fragment in ("/srv/work", "/tmp/client-x", "home-folder", home, str(tmp_path)):
        assert fragment not in request_text
        assert json.dumps(fragment, ensure_ascii=False)[1:-1] not in request_text


def test_review_request_project_names_stay_distinct(tmp_path, monkeypatch):
    home = _review_home(tmp_path, monkeypatch)
    keys = ["/srv/work/app", "/tmp/client-x/app", "/projects/app-2", "/data/home", home]
    texts = ["继续...", "检查测试。", "参考 /projects/app-2/README.md。", "另一个项目。", "家目录里的对话。"]
    store, archive, _, _ = _workspace_world(tmp_path, [
        (key, [(str(index), "user", text)]) for index, (key, text) in enumerate(zip(keys, texts))
    ])
    model = ScriptedModel({"proposals": []})

    _run(store, archive, model)

    messages = json.loads(model.requests[0][-1]["content"])["messages"]
    projects = [message["project"] for message in messages]
    assert projects == ["app", "app-3", "app-2", "home-2", "home"]
    assert len(set(projects)) == len(keys)
    assert [message["text"] for message in messages] == texts


def test_relevance_uses_one_user_message_and_only_reviewable_memories(tmp_path):
    store, archive, _, _ = _world(tmp_path, [
        ("notes", "user", "vector piano"),
        ("banner", "user", "banner"),
        ("envelope", "user", "envelope"),
        ("other_user", "user", "杏仁 绿茶"),
        ("assistant", "assistant", "vector piano banner envelope"),
    ])
    split = store.add_record(kind="preference", content="vector piano banner envelope ledger")
    half = store.add_record(kind="preference", content="杏仁 绿茶 红枣 山药")
    pinned = store.add_record(kind="preference", content="杏仁 绿茶", metadata={"pinned": True})
    pending = store.add_record(kind="preference", content="杏仁 绿茶", metadata={"conflict_state": "pending"})
    _newer_memories(store, 80)
    model = ScriptedModel({"proposals": []})

    _run(store, archive, model)

    visible = [item["id"] for item in _saved_memories_in(model)]
    assert visible[0] == half.record_id[:8]  # Exactly 0.5 is eligible.
    assert set(visible).isdisjoint(record.record_id[:8] for record in (split, pinned, pending))


def test_review_selection_stays_bounded_at_a_thousand_memories_and_400_messages(tmp_path, monkeypatch, caplog):
    randomizer = random.Random(20261128)
    vocabulary = [f"v{number:02d}" for number in range(16)]
    relevant_summaries = [
        f"Manual for kit-{number:03d} and tray-{number:03d}: walnut dividers, recessed labels, spare brass clips."
        for number in range(45)
    ]
    archive_messages = [
        (f"note-{number}", "user", " ".join(randomizer.sample(vocabulary, 8)))
        for number in range(355)
    ] + [
        (f"kit-{number}", "user", summary) for number, summary in enumerate(relevant_summaries)
    ]
    store, archive, _, _ = _world(tmp_path, archive_messages)
    relevant = [store.add_record(kind="preference", content=summary) for summary in relevant_summaries]
    for number in range(955):
        store.add_record(
            kind="preference",
            content=" ".join(randomizer.sample(vocabulary, 12)) + f" reading-{number:04d} "
                    + "借阅笔记记下图书名字，方便返回目录查找原文或者把页码抄在纸上。" * 6,
        )
    model = ScriptedModel({"proposals": []})
    original = memory_proposals.reviewed_memories
    selection_ms = []

    def timed_selection(*args, **kwargs):
        started = time.perf_counter()
        selected = original(*args, **kwargs)
        selection_ms.append((time.perf_counter() - started) * 1000)
        return selected

    monkeypatch.setattr(memory_proposals, "reviewed_memories", timed_selection)
    with caplog.at_level(logging.INFO, logger=memory_proposals.__name__):
        _run(store, archive, model)

    visible = _saved_memories_in(model)
    assert len(json.loads(model.requests[0][-1]["content"])["messages"]) == 400
    assert len(visible) == len({item["id"] for item in visible}) == 80
    assert sum(len(item["summary"]) for item in visible) <= 12800
    [elapsed] = selection_ms
    print(f"Memory review selection for 1000 memories and 400 messages: {elapsed:.1f} ms")
    # Catch algorithmic regressions while leaving precise timing comparisons to benchmarks.
    assert elapsed < 1000
    assert {item["id"] for item in visible[:40]} <= {record.record_id[:8] for record in relevant}
    assert [event.message for event in caplog.records if event.name == memory_proposals.__name__] == [
        "Memory consolidation selection: selected=80 relevant=40 active=1000",
    ]


def _queue(store, *, evidence=None, **payload):
    if payload["action"] == "remember":
        payload = {"scope": "global", "kind": "preference", "summary": payload["content"], **payload}
    if evidence is None:
        evidence = [{"session": "s", "message_id": 1, "at": datetime.now(timezone.utc).isoformat()}]
    [pid] = store.record_store.add_proposals([(payload, evidence)], model="scripted")
    return next(p for p in store.record_store.proposals() if p["id"] == pid)


@pytest.mark.parametrize("target", [{}, {"memory_id": None}, {"memory_id": " "}])
def test_incomplete_standing_proposal_cannot_break_startup_or_change_a_similar_memory(tmp_path, target):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    summary = "喜欢简短的回答"
    saved, _ = store.remember(kind="preference", summary=summary, content="先说结论。")
    broken = _queue(store, action="standing", previous=summary, standing="critical", **target)
    valid = _queue(store, action="standing", previous=summary, standing="notes", memory_id=saved.record_id)
    scheduler = ConsolidationScheduler(store, tmp_path / "sessions.db", lambda: (None, ""), notify=lambda event: None)
    event = scheduler.status_event()
    assert [item["id"] for item in event["proposals"]] == [broken["id"], valid["id"]]
    assert "missing memory ID" in event["proposals"][0]["summary"]
    assert saved.record_id[:8] in event["proposals"][1]["summary"]
    assert "missing memory ID" in memory_proposals.format_proposals(store.record_store.proposals())
    assert memory_proposals.accept_proposal_result(store, broken).outcome == "stale"
    assert not store.resolve_record(saved.record_id).metadata.get("standing")
    assert store.record_store.proposals() == [valid]
    assert memory_proposals.accept_proposal_result(store, valid).outcome == "applied"
    assert store.resolve_record(saved.record_id).metadata["standing"] == "notes"


@pytest.mark.parametrize("write", ["remember", "revise", "set_standing"])
def test_atomic_accept_interrupted_after_write(tmp_path, write):
    store = MemoryStore(tmp_path / "memory.db")
    if write == "remember":
        proposal = _queue(store, action="remember", content="pnpm")
    else:
        old, _ = store.remember(kind="preference", summary="yarn")
        proposal = _queue(store, action="revise", memory_id=old.record_id, content="pnpm",
                          **({"standing": "notes"} if write == "set_standing" else {}))
    before = store.record_store.list_records()
    child = """
import os
import sys
from agent.runtime.memory import MemoryStore
from agent.runtime.memory_proposals import accept_proposal

store = MemoryStore(sys.argv[1])
write = getattr(store, sys.argv[2])
def interrupted(*args, **kwargs):
    write(*args, **kwargs)
    [record] = store.record_store.list_records(status="active")
    assert record.content == "pnpm"
    if sys.argv[2] == "set_standing":
        assert record.metadata["standing"] == "notes"
    os._exit(63)

setattr(store, sys.argv[2], interrupted)
accept_proposal(store, store.record_store.proposals()[0])
"""
    process = subprocess.run([sys.executable, "-c", child, str(store.path), write],
                             cwd=Path(__file__).resolve().parents[1], timeout=20)
    assert process.returncode == 63
    reopened = MemoryStore(store.path)
    assert reopened.record_store.list_records() == before
    assert reopened.record_store.proposals() == [proposal]
    assert reopened.record_store.proposals(status="dismissed") == []
    memory_proposals.accept_proposal(reopened, proposal)
    final = MemoryStore(store.path).record_store
    [saved] = final.list_records(status="active")
    assert saved.content == "pnpm"
    assert saved.metadata.get("standing") == ("notes" if write == "set_standing" else None)
    assert final.proposals() == []
    assert [p["id"] for p in final.proposals(status="accepted")] == [proposal["id"]]


@pytest.mark.parametrize("other_action", ["accept", "dismiss", "accept_then_correct"])
def test_atomic_accept_stale_list_cannot_overwrite_another_window(tmp_path, other_action):
    first = MemoryStore(tmp_path / "memory.db")
    second = MemoryStore(first.path)
    item = _queue(first, action="remember", content="pnpm")
    [stale] = second.record_store.proposals()
    command = "dismiss" if other_action == "dismiss" else "accept"
    assert not execute_memory_command(first, [command, "all"], session_id="s")[1]
    if other_action == "accept_then_correct":
        [saved] = first.record_store.list_records()
        assert not execute_memory_command(first, ["correct", saved.record_id, "bun"], session_id="s")[1]
    before = first.record_store.list_records()
    notices = []
    second.on_change = notices.append
    reply = memory_proposals.accept_proposal(second, stale)
    assert MemoryStore(first.path).record_store.list_records() == before
    assert not notices
    assert reply == f"P{item['id']} was already decided."


def test_atomic_dismiss_lists_only_the_decisions_it_won(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path / "memory.db")
    other = MemoryStore(store.path)
    p = _queue(store, action="remember", content="indigo")
    q = _queue(store, action="remember", content="cobalt")
    stale = store.record_store.proposals()
    memory_proposals.accept_proposal(other, p)
    monkeypatch.setattr(store.record_store, "proposals", lambda: stale)
    out, err = execute_memory_command(store, ["dismiss", "all"], session_id="s")
    assert not err
    assert out.splitlines() == [f"Dismissed P{q['id']}.", f"P{p['id']} was already decided."]
    assert [r["id"] for r in other.record_store.proposals(status="dismissed")] == [q["id"]]
    assert [r["id"] for r in other.record_store.proposals(status="accepted")] == [p["id"]]


def test_atomic_accept_commit_error_drops_notifications(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    item = _queue(store, action="remember", content="pnpm", standing="notes")
    notices = []
    store.on_change = notices.append
    # The constraint is deferred so the write succeeds and COMMIT itself fails.
    with store.record_store.core_transaction() as db:
        db.execute("CREATE TABLE parent(id INTEGER PRIMARY KEY)")
        db.execute("CREATE TABLE child(id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)")
        db.execute("CREATE TRIGGER fail_commit AFTER UPDATE OF status ON memory_proposals "
                   "BEGIN INSERT INTO child VALUES(1); END")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        memory_proposals.accept_proposal(store, item)
    assert notices == []
    reopened = MemoryStore(store.path).record_store
    assert reopened.list_records() == []
    assert reopened.proposals() == [item]
    with store.record_store.core_transaction() as db:
        db.execute("DROP TRIGGER fail_commit")
    memory_proposals.accept_proposal(store, item)
    assert [n["event"] for n in notices] == ["saved", "standing"]


@pytest.mark.parametrize("full", [False, True])
def test_atomic_accept_preserves_revision_and_standing_notices(tmp_path, monkeypatch, full):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="preference", summary="yarn")
    if full:
        monkeypatch.setattr("agent.runtime.memory.STANDING_SECTION_CHARS", 1)
    proposal = _queue(store, action="revise", memory_id=old.record_id, content="pnpm", standing="notes")
    notices = []
    store.on_change = notices.append
    result = memory_proposals.accept_proposal(store, proposal)
    repo = MemoryStore(store.path).record_store
    [new] = repo.list_records(status="active")
    assert repo.get(old.record_id).status == "superseded"
    assert new.content == "pnpm" and new.supersedes_id == old.record_id
    assert new.metadata.get("standing") == (None if full else "notes")
    assert [p["id"] for p in repo.proposals(status="accepted")] == [proposal["id"]]
    shared = dict(memory_id=new.record_id, summary="pnpm", kind="preference", scope="global", origin="consolidation")
    expected = [dict(shared, event="revised", previous_id=old.record_id)]
    if not full:
        expected.append(dict(shared, event="standing", standing="notes", previous_standing=""))
    assert notices == expected
    suffix = " (saved without standing: the standing section is full)" if full else ""
    assert result == f"Revised #{old.record_id[:8]} as #{new.record_id[:8]}: pnpm{suffix}"


@pytest.mark.parametrize("rollback", [False, True])
def test_atomic_direct_connection_waits_for_owner(tmp_path, rollback):
    repo = MemoryStore(tmp_path / "memory.db").record_store
    attempting = threading.Event()
    acquired = threading.Event()
    observed = []

    def read():
        attempting.set()
        with repo._connection() as db:
            acquired.set()
            observed.extend(row[0] for row in db.execute("SELECT content FROM memory_records"))

    reader = threading.Thread(target=read, daemon=True)
    try:
        with repo.transaction():
            repo.add(kind="preference", content="pnpm")
            reader.start()
            assert attempting.wait(timeout=5)
            assert not acquired.wait(timeout=0.2)
            if rollback:
                raise RuntimeError("roll back this write")
    except RuntimeError as exc:
        assert rollback and str(exc) == "roll back this write"
    reader.join(timeout=5)
    assert not reader.is_alive() and acquired.is_set()
    assert observed == ([] if rollback else ["pnpm"])


def _conflict_notice(pid, record, content):
    return (f"P{pid} was not applied: #{record.record_id[:8]} has the same summary with different text.\n"
            f"  saved: {record.content}\n  proposed: {content}\n"
            f"P{pid} now proposes this revision. Accept it to replace the saved text, or dismiss it.")


@pytest.mark.parametrize("decision", ["accept", "dismiss"])
def test_accept_conflict_becomes_a_pending_revision(tmp_path, decision):
    store = MemoryStore(tmp_path / "memory.db")
    item = _queue(store, action="remember", content="用 pnpm", summary="包管理器", standing="notes",
                  reason="用户要求", workspace_key="")
    old, _ = store.remember(kind="preference", summary="包管理器", content="用 yarn")
    notices = []
    store.on_change = notices.append
    assert execute_memory_command(store, ["accept", "1"], session_id="s") == (
        _conflict_notice(item["id"], old, "用 pnpm"), "")
    assert not notices
    store = MemoryStore(store.path)
    assert store.record_store.list_records() == [old]
    assert store.record_store.proposals() == [
        {**{k: v for k, v in item.items() if k not in ("kind", "scope", "workspace_key")},
         "action": "revise", "memory_id": old.record_id, "previous": old.content}]
    out, err = execute_memory_command(store, [decision, "1"], session_id="s")
    assert not err
    repo = MemoryStore(store.path).record_store
    assert repo.proposals() == []
    if decision == "accept":
        [new] = repo.list_records(status="active")
        assert new.content == "用 pnpm" and new.metadata["standing"] == "notes"
        assert new.supersedes_id == old.record_id and repo.get(old.record_id).status == "superseded"
        assert out == f"Revised #{old.record_id[:8]} as #{new.record_id[:8]}: 包管理器"
    else:
        assert out == "Dismissed P1." and repo.list_records() == [old]


def test_an_accepted_case_sensitive_option_still_needs_confirmation_to_replace_another(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="preference", summary="Report option", content="Use -S", standing="notes")
    item = _queue(store, action="remember", summary="Report option", content="Use -s", standing="critical")
    assert memory_proposals.accept_proposal(store, item) == _conflict_notice(item["id"], old, "Use -s")
    reopened = MemoryStore(store.path)
    assert reopened.record_store.list_records() == [old]
    [revision] = reopened.record_store.proposals()
    assert (revision["action"], revision["memory_id"], revision["content"]) == ("revise", old.record_id, "Use -s")


@pytest.mark.parametrize("standing", [None, "notes"])
def test_accept_existing_body_reports_actual_summary_and_applies_group(tmp_path, standing):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="preference", summary="当前工具", content="用 Yarn")
    item = _queue(store, action="remember", content="用  Yarn", summary="包管理器",
                  **({"standing": standing} if standing else {}))
    assert memory_proposals.accept_proposal(store, item) == f"Already saved as #{old.record_id[:8]}: 当前工具"
    repo = MemoryStore(store.path).record_store
    [current] = repo.list_records()
    assert current.record_id == old.record_id and current.metadata.get("standing") == standing
    assert [p["id"] for p in repo.proposals(status="accepted")] == [item["id"]]


@pytest.mark.parametrize("standing", [None, "notes"])
def test_accept_keeps_different_case_under_another_title_separate(tmp_path, standing):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="preference", summary="当前工具", content="用 Yarn")
    item = _queue(store, action="remember", content="用  yarn", summary="包管理器",
                  **({"standing": standing} if standing else {}))
    reply = memory_proposals.accept_proposal(store, item)
    repo = MemoryStore(store.path).record_store
    assert repo.get(old.record_id) == old
    [new] = [r for r in repo.list_records() if r.record_id != old.record_id]
    assert new.content == "用 yarn" and new.metadata.get("standing") == standing
    assert reply == f"Saved #{new.record_id[:8]}: 包管理器"
    assert [p["id"] for p in repo.proposals(status="accepted")] == [item["id"]]


def test_accept_conflict_respects_save_scope_and_competing_revision(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    original = {}
    for project in ("A", "B", ""):
        scope = "project" if project else "global"
        original[project], _ = store.remember(kind="preference", scope=scope, workspace_key=project,
                                              summary="包管理器", content=f"{project} 用 yarn")
    target = original["A"]
    other = _queue(store, action="revise", memory_id=target.record_id, content="用 bun")
    item = _queue(store, action="remember", summary="包管理器", content="用 pnpm", scope="project", workspace_key="A")
    assert memory_proposals.accept_proposal(store, item) == _conflict_notice(item["id"], target, "用 pnpm")
    [_, revision] = store.record_store.proposals()
    assert revision["memory_id"] == target.record_id
    memory_proposals.accept_proposal(store, other)
    assert memory_proposals.accept_proposal(store, revision) == (
        f"P{item['id']} was dismissed: #{target.record_id[:8]} changed after it was proposed.")
    repo = MemoryStore(store.path).record_store
    assert repo.get(original["B"].record_id) == original["B"] and repo.get(original[""].record_id) == original[""]
    assert {r.content for r in repo.list_records(status="active")} == {"用 bun", "B 用 yarn", "用 yarn"}


def test_accept_conflict_is_reported_as_waiting_in_auto_mode(tmp_path):
    store, archive, ids, _ = _world(tmp_path, CHAT)
    notices = []
    model = ScriptedModel({"proposals": [{"action": "remember", "kind": "preference", "summary": "包管理器",
                                         "content": "用 pnpm", "evidence": [ids["u1"]]}]})

    async def race(*args, **kwargs):
        result = await consolidate(*args, **kwargs)
        MemoryStore(store.path).remember(kind="preference", summary="包管理器", content="用 yarn")
        return result

    scheduler = ConsolidationScheduler(store, archive, lambda: (model, "scripted"), mode="auto",
                                       notify=notices.append, run=race)

    async def review():
        scheduler.request()
        scheduler.tick(busy=False)
        await scheduler.task

    asyncio.run(review())
    [current] = MemoryStore(store.path).record_store.list_records()
    assert current.content == "用 yarn"
    [item] = store.record_store.proposals()
    assert item["action"] == "revise" and item["memory_id"] == current.record_id
    assert notices[0] == {"type": "memory_notice", "event": "proposed", "count": 1, "summary": "包管理器"}
    assert notices[1]["pending"] == 1 and notices[1]["proposals"][0]["action"] == "revise"


def test_auto_cannot_decide_a_new_revision_using_the_original_remember(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    other = MemoryStore(store.path)
    saved, _ = store.remember(kind="preference", summary="Flags", content="keep -S")
    original = _queue(store, action="remember", summary="Flags", content="use -s")
    assert memory_proposals.accept_proposal_result(other, original).outcome == "pending_revision"
    [waiting] = other.record_store.proposals()
    scheduler = ConsolidationScheduler(store, tmp_path / "sessions.db", lambda: (None, ""),
                                       mode="auto", notify=lambda event: None)
    earlier = {k: original[k] for k in ("id", "action", "kind", "scope", "summary", "content")}
    scheduler._apply([earlier], datetime.now(timezone.utc))
    assert store.record_store.list_records() == [saved]
    assert store.record_store.proposals() == [waiting]
    assert memory_proposals.accept_proposal_result(store, original, automatic=True).outcome == "stale"
    assert other.record_store.proposals() == [waiting]
    assert memory_proposals.accept_proposal_result(other, waiting).outcome == "applied"
    assert [row.content for row in store.record_store.list_records(status="active")] == ["use -s"]


def test_accept_all_reports_saved_existing_and_conflicting_rows(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="preference", summary="包管理器", content="用 yarn")
    _queue(store, action="remember", content="默认用中文")
    _queue(store, action="remember", content="用 yarn")
    conflict = _queue(store, action="remember", content="用 pnpm", summary="包管理器")
    reply, error = execute_memory_command(store, ["accept", "all"], session_id="s")
    repo = MemoryStore(store.path).record_store
    saved = {r.content: r.record_id[:8] for r in repo.list_records()}
    assert not error and set(saved) == {"默认用中文", "用 yarn"}
    assert reply == "\n".join([f"Saved #{saved['默认用中文']}: 默认用中文", f"Already saved as #{saved['用 yarn']}: 包管理器",
                               _conflict_notice(conflict["id"], old, "用 pnpm")])
    assert [p["id"] for p in repo.proposals(status="accepted")] == [1, 2]
    assert [p["id"] for p in repo.proposals()] == [3]


def _csv_proposal(mid, **fields):
    return {"action": "remember", "kind": "preference", "summary": "导出用 CSV", "evidence": [mid], **fields}


def _batch_request(store, messages):
    selected = memory_proposals.reviewed_memories(store, messages)
    return memory_proposals.build_request(selected, messages, store)


def _archived(mid, at, text="导出用 CSV", workspace="repo-a", role="user"):
    return memory_proposals.ArchiveMessage(mid, "s", role, text, at.timestamp(), workspace)


def _review_counts(store):
    with store.record_store.core_transaction(write=False) as db:
        return dict(db.execute("SELECT metric, sum(total) FROM memory_review_counts GROUP BY metric"))


@pytest.mark.parametrize("automatic", [False, True], ids=["review", "auto"])
@pytest.mark.parametrize("change", ["forget", "correct", "unchanged"])
def test_retired_foreground_fact_is_not_recreated(tmp_path, monkeypatch, automatic, change):
    from agent.runtime.session_recall import hide_turn_messages, restore_turn_messages, turn_messages
    from agent.runtime.tools.memory import register_memory_tools
    from agent.runtime.tools.registry import ToolRegistry

    text = "导出用 CSV"
    store, archive, ids, changes = _world(tmp_path, [("csv", "user", text), *CHAT])
    monkeypatch.setenv("ASTRA_SESSION_RECALL_DB", str(archive))
    tools = ToolRegistry()
    register_memory_tools(tools, store, session_id=lambda: "chat-1",
                          messages=lambda: [{"role": "user", "content": text}])
    recall = SessionRecall(archive)
    recall.init_db()
    token = hide_turn_messages(turn_messages(recall, ids["csv"]))
    try:
        result = asyncio.run(tools.execute("memory", dict(action="remember", kind="preference", summary=text)))
        assert not result["error"]
    finally:
        restore_turn_messages(token)
        recall.close()
    [old] = store.record_store.list_records()
    assert old.source_message_id == f"turn-archive:{ids['csv']}"
    if change != "unchanged":
        args = [change, old.record_id] + (["导出用 JSONL"] if change == "correct" else [])
        assert not execute_memory_command(store, args, session_id="chat-1")[1]
    before = store.record_store.list_records()
    changes.clear()
    model = ScriptedModel({"proposals": [_csv_proposal(ids["csv"])]})
    if automatic:
        _run_auto(store, archive, model)
    else:
        _run(store, archive, model)
    assert len(model.requests) == 1
    reopened = MemoryStore(store.path).record_store
    assert reopened.proposals() == [] and reopened.list_records() == before and changes == []
    counts = _review_counts(store)
    assert counts.get("retired", 0) == int(change != "unchanged")
    assert counts.get("duplicates", 0) == int(change == "unchanged")
    assert counts.get("filtered", 0) == 0


@pytest.mark.parametrize("change", ["forget", "revise", "move"])
def test_retired_fact_is_rechecked_when_accepting_stale_proposal(tmp_path, change):
    store = MemoryStore(tmp_path / "memory.db")
    item = _queue(store, action="remember", content="导出用 c.s.v！", summary="旧导出格式")
    old, _ = store.remember(kind="preference", summary="导出用 CSV")
    other = MemoryStore(store.path)
    if change == "forget":
        assert other.forget_record(old.record_id)
    else:
        scope = {"scope": "project", "workspace_key": "A"} if change == "move" else {}
        current = other.revise(old.record_id, content="导出用 JSONL", **scope)
    before = other.record_store.list_records()
    day = memory_proposals.local_date(other.record_store.get(old.record_id).valid_until)
    status = "forgotten" if change == "forget" else "changed"
    suffix = f", after the message it is based on (now #{current.record_id[:8]})" if change == "revise" else ""
    assert execute_memory_command(store, ["accept", str(item["id"])], session_id="s") == (
        f"P{item['id']} was dismissed: this was {status} on {day}{suffix}.", "")
    repo = MemoryStore(store.path).record_store
    assert repo.list_records() == before and not repo.proposals()
    assert [r["id"] for r in repo.proposals(status="dismissed")] == [item["id"]]


def test_retired_same_day_uses_latest_evidence_and_inclusive_cutoff(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path / "memory.db")
    ten = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    noon = ten + timedelta(hours=2)
    monkeypatch.setattr("agent.runtime.memory_records._now", noon.isoformat)
    messages = [_archived(10, ten - timedelta(hours=1)), _archived(11, ten, "改用 JSONL"),
                _archived(12, ten + timedelta(hours=1), "改回 CSV")]
    old, _ = store.remember(kind="preference", summary="导出用 CSV")
    edit = _queue(store, action="revise", memory_id=old.record_id, content="改用 JSONL",
                  evidence=[{"session": "s", "message_id": 11, "at": ten.isoformat()}])
    memory_proposals.accept_proposal(store, edit, automatic=True)
    current, = store.record_store.list_records(status="active")
    assert datetime.fromisoformat(current.created_at) == noon
    request = _batch_request(store, messages)
    assert json.loads(request[-1]["content"])["retired_memories"] == [
        {"id": old.record_id[:8], "scope": "global", "project": "", "summary": "导出用 CSV",
         "ended": "revised", "through": 11, "now": "改用 JSONL"}]
    assert 'and "now", when given, is the memory that replaced it.' in request[0]["content"]
    for mid in (10, 11):
        assert memory_proposals.parse_proposals(
            json.dumps({"proposals": [_csv_proposal(mid)]}), {}, messages, store) == []
    parsed = memory_proposals.parse_proposals(
        json.dumps({"proposals": [_csv_proposal(12, evidence=[12, 10])]}), {}, messages, store)
    [pid] = store.record_store.add_proposals(parsed, model="fixture")
    assert execute_memory_command(store, ["accept", str(pid)], session_id="s")[0].startswith("Saved #")
    saved, = [r for r in store.record_store.list_records(status="active") if r.content == "导出用 CSV"]
    assert saved.last_confirmed_at == messages[2].at.isoformat()


def test_retired_matching_is_exact_and_does_not_block_other_facts_or_projects(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    then = datetime(2026, 1, 12, tzinfo=timezone.utc)
    messages = [_archived(1, then, "导出用 CSV，纸张用 A4", "/synthetic/A"),
                _archived(2, then, "导出用 CSV", "/synthetic/B")]
    record, _ = store.remember(kind="preference", scope="project", workspace_key="/synthetic/A",
                               summary="导出工具", content="导出用 CSV", source_message_id="archive:1")
    store.forget_record(record.record_id)
    long, _ = store.remember(kind="preference", summary="导出用 CSV 并保留原文件")
    store.revise(long.record_id, content="导出用 JSONL")
    request = _batch_request(store, messages)
    rows = json.loads(request[-1]["content"])["retired_memories"]
    assert [(r["summary"], r["project"]) for r in rows] == [("导出用 CSV 并保留原文件", ""), ("导出工具", "A")]
    assert "/synthetic/" not in str(request)
    reply = {"proposals": [
        _csv_proposal(1, scope="project", summary="导出用c s v。"),
        _csv_proposal(1, scope="project", summary="纸张用 A4"),
        _csv_proposal(2, scope="project"),
        _csv_proposal(1),
    ]}
    parsed = memory_proposals.parse_proposals(json.dumps(reply), {}, messages, store)
    assert [(row["summary"], row["workspace_key"]) for row, _ in parsed] == [
        ("纸张用 A4", "/synthetic/A"), ("导出用 CSV", "/synthetic/B"), ("导出用 CSV", "")]
    store.record_store.add_proposals(parsed, model="fixture")
    output, error = execute_memory_command(store, ["accept", "all"], session_id="s")
    assert not error and output.count("Saved #") == 3


@pytest.mark.parametrize("source", ["archive:1", "turn-archive:1", "archive:99", ""])
def test_retired_forgotten_chain_never_resends_unrelated_text(tmp_path, source):
    store = MemoryStore(tmp_path / "memory.db")
    included = source in {"archive:1", "turn-archive:1"}
    old, _ = store.remember(kind="user_fact", summary="海蓝色", source_message_id=source)
    new = store.revise(old.record_id, content="藏青色", source_message_id="archive:88")
    store.forget_record(new.record_id)
    msg = _archived(1, datetime.now(timezone.utc) - timedelta(hours=1), "海蓝色" if included else "无关消息")
    request = _batch_request(store, [msg])
    body = json.loads(request[-1]["content"])
    assert "藏青色" not in str(request) and new.record_id[:8] not in str(request)
    if included:
        assert body["retired_memories"] == [
            {"id": old.record_id[:8], "scope": "global", "project": "", "summary": "海蓝色",
             "ended": "forgotten", "through": 1}]
    else:
        assert "retired_memories" not in body and "海蓝色" not in str(request)


@pytest.mark.parametrize("case", ["B", "A+B", "expired", "pinned", "conflict"])
def test_retired_last_version_visibility(tmp_path, case):
    store = MemoryStore(tmp_path / "memory.db")
    first, _ = store.remember(kind="preference", summary="导出用 CSV")
    mid = store.revise(first.record_id, content="过渡格式", scope="project", workspace_key="/synthetic/A")
    last = store.revise(mid.record_id, content="甲项目专用格式")
    if case == "expired":
        with store.record_store.core_transaction() as db:
            db.execute("UPDATE memory_records SET status='expired' WHERE id=?", (last.record_id,))
    if case in ("pinned", "conflict"):
        extra = {"pinned": True} if case == "pinned" else {"conflict_state": "pending"}
        store.record_store.update_metadata(last.record_id, {**last.metadata, **extra})
    before = datetime.now(timezone.utc) - timedelta(hours=1)
    messages = [_archived(1, before, workspace="/synthetic/B"),
                _archived(2, before, "另一项目", "/synthetic/A", "assistant" if case == "B" else "user")]
    request = _batch_request(store, messages)
    rows = json.loads(request[-1]["content"])["retired_memories"]
    row, = [r for r in rows if r["id"] == first.record_id[:8]]
    expected = {"id": first.record_id[:8], "scope": "global", "project": "", "summary": "导出用 CSV",
                "ended": "revised", "through": 2}
    if case == "A+B":
        expected["now"] = "甲项目专用格式"
    else:
        assert "甲项目专用格式" not in str(request) and last.record_id[:8] not in str(request)
    assert row == expected
    if case == "B":
        assert rows == [expected] and "过渡格式" not in str(request)


def test_retired_prompt_limit_does_not_limit_rejection(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    start = datetime.now(timezone.utc) - timedelta(days=1)
    for i in range(42):
        old, _ = store.remember(kind="preference", summary=f"旧设置 {i}")
        store.revise(old.record_id, content=f"新设置 {i}", previous_valid_until=(start + timedelta(seconds=i)).isoformat())
    messages = [_archived(1, start, "旧设置 1")]
    rows = json.loads(_batch_request(store, messages)[-1]["content"])["retired_memories"]
    assert [r["summary"] for r in rows] == [f"旧设置 {i}" for i in range(41, 1, -1)]
    assert memory_proposals.parse_proposals(
        json.dumps({"proposals": [_csv_proposal(1, summary="旧设置 1")]}), {}, messages, store) == []


def test_retired_text_saved_before_todays_checks_is_masked_and_does_not_stop_the_review(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    key = "sk-" + "a1B2c3D4" * 6
    old, _ = store.remember(kind="preference", summary="old")
    new = store.revise(old.record_id, content="new")
    with store.record_store.core_transaction() as db:
        for record, text in ((old, f"以前用 {key}"), (new, f"现在用 {key}")):
            db.execute("UPDATE memory_records SET content=?, metadata_json=json_set(metadata_json,'$.summary',?) WHERE id=?",
                       (text, text, record.record_id))
    messages = [_archived(1, datetime.now(timezone.utc) - timedelta(hours=1))]
    [row] = json.loads(_batch_request(store, messages)[-1]["content"])["retired_memories"]
    assert key not in json.dumps(row) and row["summary"].startswith("以前用") and row["now"].startswith("现在用")


def test_retired_empty_batch_keeps_existing_request(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    msg = _archived(8, datetime.now(timezone.utc), "普通消息")
    assert _batch_request(store, [msg]) == [
        {"role": "system", "content": memory_proposals._INSTRUCTIONS},
        {"role": "user", "content": json.dumps({
            "saved_memories": [],
            "messages": [{"id": 8, "date": msg.date, "role": "user", "project": "repo-a", "text": "普通消息"}],
        }, ensure_ascii=False)},
    ]


def test_retired_visible_records_follow_batch_time_and_origin_rules(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    at = datetime.now(timezone.utc) - timedelta(hours=2)
    for name, metadata in (("pinned", {"origin": "memory_tool", "pinned": True}), ("imported", {})):
        old = store.add_record(kind="preference", content=name, metadata=metadata)
        store.supersede_record(old.record_id, content="current " + name)
    old, _ = store.remember(kind="preference", summary="已失效")
    store.revise(old.record_id, content="现状", previous_valid_until=at.isoformat())
    request = _batch_request(store, [_archived(1, at - timedelta(hours=1), role="assistant"), _archived(2, at)])
    assert "retired_memories" not in json.loads(request[-1]["content"])
    # Even when it is outside the prompt window, equality at the cutoff still rejects an old claim.
    reply = {"proposals": [_csv_proposal(2, summary="已失效")]}
    assert memory_proposals.parse_proposals(json.dumps(reply), {}, [_archived(2, at)], store) == []


def test_retired_reconfirmed_fact_still_uses_active_match_first(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    item = _queue(store, action="remember", content="导出用 CSV")
    old, _ = store.remember(kind="preference", summary="导出用 CSV")
    store.forget_record(old.record_id)
    current, _ = store.remember(kind="preference", summary="导出用 CSV")
    assert memory_proposals.accept_proposal(store, item) == f"Already saved as #{current.record_id[:8]}: 导出用 CSV"
    msg = _archived(1, datetime.now(timezone.utc) - timedelta(hours=1))
    counts = Counter()
    assert memory_proposals.parse_proposals(json.dumps({"proposals": [_csv_proposal(1)]}),
                                             {}, [msg], store, counts=counts) == []
    assert counts["duplicates"] == 1 and counts["retired"] == 0


def test_retired_no_legacy_date_keeps_acceptance_time_fallback(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="preference", summary="导出用 CSV")
    store.forget_record(old.record_id)
    item = _queue(store, action="remember", content=old.content, evidence=[{"message_id": 999}])
    result = memory_proposals.accept_proposal(store, item, archive=tmp_path / "missing.db")
    [current] = MemoryStore(store.path).record_store.list_records(status="active")
    assert current.content == old.content
    assert result == f"Saved #{current.record_id[:8]}: 导出用 CSV"


@pytest.mark.parametrize("ending", ["更正，改用 JSONL。", "以上决定没有生效。", "这是我引用客户的话。"],
                         ids=["correction", "negation", "quote"])
@pytest.mark.parametrize("length", [1199, 1200, 1201, 4000, 4001])
def test_long_review_user_message_bounds(tmp_path, ending, length):
    raw = "导出用 CSV。\n\t " + "甲" * (length - len("导出用 CSV。 ") - len(ending)) + ending
    normalized = " ".join(raw.split())
    assert len(normalized) == length
    store, archive, ids, _ = _world(tmp_path, [("long", "user", raw), ("assistant", "assistant", "乙" * 401)])
    model = ScriptedModel({"proposals": []})
    assert not _run(store, archive, model, force=True).skipped
    [request] = model.requests
    user, assistant = json.loads(request[-1]["content"])["messages"]
    assert user["id"] == ids["long"] and user["text"] == normalized[:4000]
    if length > 4000:
        assert user["cut"] is True
        assert ('A message with "cut": true goes on after the text shown. '
                'Do not save from it anything its missing end could change.') in request[0]["content"]
    else:
        assert "cut" not in user
    assert assistant["text"] == "乙" * 400 and "cut" not in assistant


def test_long_review_thirteen_messages_cross_the_batch_boundary(tmp_path):
    lines = [(i, "user", f"{i:02}" + "段" * 1795 + "已撤销") for i in range(13)]
    store, archive, ids, _ = _world(tmp_path, lines)
    model = ScriptedModel({"proposals": []})
    for start, stop in ((0, 8), (8, 13)):
        result = _run(store, archive, model)
        assert not result.skipped and result.more == (stop < 13)
        batch = json.loads(model.requests[-1][-1]["content"])["messages"]
        assert [(m["id"], m["text"]) for m in batch] == [(ids[i], text) for i, _, text in lines[start:stop]]
        assert store.record_store.meta("consolidation_through") == str(ids[stop - 1])
    assert len(model.requests) == 2 and not store.record_store.proposals()


def test_long_review_prioritizes_prefix_matches_before_new_tail_matches(tmp_path):
    text = "teal nebula " + "甲" * 1700 + " lunar amber cobalt pepper"
    store, archive, _, _ = _world(tmp_path, [("long", "user", text)])
    standing, _ = store.remember(kind="preference", summary="Standing convention", standing="notes")
    prefix = store.add_record(kind="observation", content="teal nebula jet canyon")
    tails = [store.add_record(kind="observation", content=f"lunar amber cobalt pepper item{i}") for i in range(41)]
    _newer_memories(store, 86)
    model = ScriptedModel({"proposals": []})
    _run(store, archive, model, force=True)
    selected = [m["id"] for m in _saved_memories_in(model)]
    assert len(selected) == 80
    assert selected[:2] == [standing.record_id[:8], prefix.record_id[:8]]
    assert set(selected[2:41]) <= {r.record_id[:8] for r in tails}
    assert len(set(selected) & {r.record_id[:8] for r in tails}) == 39
