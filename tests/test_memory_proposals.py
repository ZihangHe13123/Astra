"""Idle consolidation proposes saved-memory changes; nothing changes until the user accepts."""

import asyncio
import json
import logging
import random
import time
from datetime import datetime, timedelta, timezone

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
from agent.runtime.usage import UsageLedger, install_usage_ledger, installed_usage_ledger, report_usage


class ScriptedModel:
    def __init__(self, reply):
        self.reply, self.requests = reply, []

    async def chat_limited(self, messages, tools=None, **options):
        self.requests.append(messages)
        reply = self.reply(json.loads(messages[-1]["content"])) if callable(self.reply) else self.reply
        return {"content": reply if isinstance(reply, str) else json.dumps(reply)}


def _world(tmp_path, lines, *, timestamps=None):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    changes = []
    store.on_change = changes.append
    recall = SessionRecall(tmp_path / "sessions.db")
    recall.init_db()
    session = recall.get_or_create_session("chat-1", title="chat-1", workspace_key="repo-a")
    ids = {}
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
    assert f"前端项目用 pnpm（据 {evidence.astimezone():%m-%d} 的消息）" in listing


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

    dated = reader.recommend(plan_query(f"{evidence:%Y-%m-%d} B2 车位", cutoff), workspace, frozenset())
    today = reader.recommend(plan_query("今天 B2 车位", cutoff), workspace, frozenset())

    assert not dated.error_category and not today.error_category
    assert [item.identity for item in dated.relevance] == [record.record_id]
    assert not today.relevance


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


def test_an_unreadable_reply_or_a_missing_key_reviews_the_same_messages_again(tmp_path):
    store, archive, _, _ = _world(tmp_path, CHAT)
    assert _run(store, archive, ScriptedModel("I could not decide.")).skipped
    unavailable = asyncio.run(consolidate(store, archive, lambda: (None, "DEEPSEEK_API_KEY is not set")))
    assert unavailable.skipped == "DEEPSEEK_API_KEY is not set"
    retry = ScriptedModel({"proposals": []})
    assert not _run(store, archive, retry).skipped and len(json.loads(retry.requests[0][-1]["content"])["messages"]) == 6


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
                       {"type": "memory_consolidation_status", "mode": "auto", "pending": 1,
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
    assert notices[-1] == {"type": "memory_consolidation_status", "mode": "review", "pending": 0, "proposals": []}
    saved[0] = "auto"
    assert scheduler.status_event(message="ok") == {
        "type": "memory_consolidation_status", "mode": "auto", "pending": 0, "proposals": [], "message": "ok"}


def test_only_one_astra_reviews_at_a_time(tmp_path):
    from agent.runtime.instance_lock import InstanceLock

    store, archive, _, _ = _world(tmp_path, CHAT)
    with InstanceLock(store.path.with_name(store.path.name + ".consolidation.lock")):
        model = ScriptedModel({"proposals": []})
        assert "another Astra" in _run(store, archive, model, force=True).skipped and not model.requests


def _newer_memories(store, count):
    return [
        store.add_record(kind="preference", content=f"周末烘焙笔记编号 {number:04d}")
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


def test_old_related_memory_is_selected_despite_date_words_and_other_workspace(tmp_path):
    store, archive, _, _ = _world(tmp_path, [
        ("switch", "user", "我上周已经换成 iPhone 了，安卓手机送人了"), *CHAT,
    ])
    past = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
    phone = store.add_record(kind="preference", content="用户用安卓手机", valid_from=past,
                             metadata={"scope": "project", "workspace_key": "other-workspace"})
    _newer_memories(store, 80)
    model = ScriptedModel({"proposals": []})

    _run(store, archive, model)

    assert _saved_memories_in(model)[0]["id"] == phone.record_id[:8]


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
    assert elapsed < 200
    assert {item["id"] for item in visible[:40]} <= {record.record_id[:8] for record in relevant}
    assert [event.message for event in caplog.records if event.name == memory_proposals.__name__] == [
        "Memory consolidation selection: selected=80 relevant=40 active=1000",
    ]
