"""Review inputs, version checks and the first archive window across backend restarts."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from agent.runtime import memory_proposals as mp
from agent.runtime.memory import MemoryStore
from agent.runtime.session_recall import SessionRecall
from test_memory_proposals import ScriptedModel, _run, _run_auto, _workspace_world, _world


@pytest.mark.parametrize("action", ["remember", "revise", "forget"])
@pytest.mark.parametrize("other_index", [1, 3, None])
def test_project_scope_validates_all_citations_before_limiting_excerpts(tmp_path, action, other_index):
    earlier = datetime.now(timezone.utc) - timedelta(days=1)
    store, archive, ids, _ = _workspace_world(tmp_path, [
        ("a", [(f"a{i}", "user", f"Export note {i}") for i in range(4)]),
        ("b", [("other", "user", "Another project's export")]),
    ], timestamps={f"a{i}": earlier + timedelta(minutes=i) for i in range(4)})
    refs = [ids[f"a{i}"] for i in range(4)]
    if other_index is not None:
        refs[other_index] = ids["other"]
    proposal = {"action": action, "evidence": refs, "summary": "Export format", "content": "Use JSON Lines"}
    if action == "remember":
        proposal.update(scope="project", kind="preference")
    else:
        old, _ = store.remember(kind="preference", scope="project", workspace_key="a", summary="Exports use CSV",
                                last_confirmed_at=(earlier - timedelta(days=1)).isoformat())
        proposal["memory_id"] = old.record_id[:8]
    _run_auto(store, archive, ScriptedModel({"proposals": [proposal]}))
    repo = MemoryStore(store.path).record_store
    accepted, pending = repo.proposals(status="accepted"), repo.proposals()
    if other_index is not None:
        assert not accepted and not pending
        assert repo.list_records() == ([] if action == "remember" else [old])
    elif action == "forget":
        assert not accepted and len(pending) == 1 and repo.list_records() == [old]
        assert mp.format_proposals(pending).count("you said:") == 3
    else:
        assert not pending and len(accepted) == 1
        [saved] = repo.list_records(status="active")
        assert saved.metadata["workspace_key"] == "a" and saved.content == "Use JSON Lines"
        assert datetime.fromisoformat(saved.last_confirmed_at) == earlier + timedelta(minutes=3)


@pytest.mark.parametrize("action", ["standing", "revise"])
@pytest.mark.parametrize("change", ["none", "pin", "pin_then_unpin"])
def test_automatic_review_cannot_replace_a_new_user_group_decision(tmp_path, action, change):
    store, archive, ids, _ = _world(tmp_path, [("note", "user", "Use Cobalt in daily reports")])
    old, _ = store.remember(kind="preference", summary="Daily reports",
                            last_confirmed_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
    other = MemoryStore(store.path)
    def reply(request):
        assert "standing" not in request["saved_memories"][0]
        if change != "none":
            other.set_standing(old.record_id, "critical", source="user")
        if change == "pin_then_unpin":
            other.set_standing(old.record_id, None, source="user")
        item = {"action": action, "memory_id": old.record_id[:8], "standing": "notes"}
        if action == "revise":
            item.update(content="Use Cobalt in daily reports", evidence=[ids["note"]])
        return {"proposals": [item]}

    _run_auto(store, archive, ScriptedModel(reply))
    repo = MemoryStore(store.path).record_store
    [current] = repo.list_records(status="active")
    if change == "none":
        assert current.metadata["standing"] == "notes"
        assert len(repo.proposals(status="accepted")) == 1
    else:
        assert current.record_id == old.record_id
        assert current.metadata.get("standing") == ("critical" if change == "pin" else None)
        assert all(e["source"] == "user" for e in current.metadata["lifecycle_events"])
        assert not repo.proposals(status="accepted") and len(repo.proposals(status="dismissed")) == 1


def test_expired_memory_is_not_offered_or_used_for_review_dedup(tmp_path):
    store, archive, ids, _ = _world(tmp_path, [("new", "user", "Use Moonpie on this project")])
    old, _ = store.remember(kind="observation", summary="Use Moonpie", valid_until="2000-01-01")
    model = ScriptedModel({"proposals": [{"action": "remember", "kind": "observation",
                                          "summary": old.content, "evidence": [ids["new"]]}]})
    _run_auto(store, archive, model)
    assert not json.loads(model.requests[0][-1]["content"])["saved_memories"]
    [accepted] = store.record_store.proposals(status="accepted")
    assert accepted["summary"] == old.content and old.content in MemoryStore(store.path).memory_index()


def test_out_of_order_backfill_never_skips_recent_rows_across_batches_and_restarts(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    lines = [(i, "user", f"Recent {i}") for i in range(10)]
    dates = {i: now - timedelta(days=20) for i in (2, 5)}
    store, archive, ids, _ = _world(tmp_path, lines, timestamps=dates)
    model = ScriptedModel({"proposals": []})
    monkeypatch.setattr(mp, "BATCH_CHARS", 4 * len("Recent 0"))
    first = _run(store, archive, model, now=now)
    assert not first.skipped and first.more
    assert [m["id"] for m in json.loads(model.requests[-1][-1]["content"])["messages"]] == [
        ids[i] for i in (0, 1, 3, 4)]
    assert int(store.record_store.meta("consolidation_through")) == ids[4]

    reopened = MemoryStore(store.path)
    second = _run(reopened, archive, model, now=now + timedelta(minutes=2))
    assert not second.skipped and not second.more
    assert [m["id"] for m in json.loads(model.requests[-1][-1]["content"])["messages"]] == [
        ids[i] for i in (6, 7, 8, 9)]
    assert int(reopened.record_store.meta("consolidation_through")) == ids[9]
    assert _run(reopened, archive, model, force=True).skipped and len(model.requests) == 2

    # Older messages imported after initialization are still available for explicit review.
    recall = SessionRecall(archive)
    try:
        session = recall.get_or_create_session("more")
        imported = recall.log_message(session, "user", "Late import", timestamp=dates[2].timestamp())
    finally:
        recall.close()
    assert not _run(reopened, archive, model, force=True).skipped
    assert [m["id"] for m in json.loads(model.requests[-1][-1]["content"])["messages"]] == [imported]


def test_automatic_remember_cannot_regroup_an_existing_body_pinned_during_review(tmp_path):
    store, archive, ids, _ = _world(tmp_path, [("u", "user", "Keep using Cobalt.")])
    old, _ = store.remember(kind="preference", summary="Report color", content="Use Cobalt")

    def reply(_):
        MemoryStore(store.path).set_standing(old.record_id, "critical", source="user")
        return {"proposals": [{"action": "remember", "kind": "preference", "summary": "Chart style",
                               "content": old.content, "standing": "notes", "evidence": [ids["u"]]}]}

    _run_auto(store, archive, ScriptedModel(reply))
    reopened = MemoryStore(store.path)
    [current] = reopened.record_store.list_records()
    assert current.record_id == old.record_id and current.metadata["standing"] == "critical"
    assert not reopened.record_store.proposals(status="accepted")


def test_pending_standing_change_rechecks_the_user_choice_when_accepted(tmp_path):
    from agent.cli.memory_commands import execute_memory_command

    store, archive, _, _ = _world(tmp_path, [("u", "user", "Use Cobalt in daily reports.")])
    old, _ = store.remember(kind="preference", summary="Use Cobalt")
    model = ScriptedModel({"proposals": [{"action": "standing", "memory_id": old.record_id, "standing": "notes"}]})
    _run(store, archive, model, force=True)
    [item] = store.record_store.proposals()
    pinned = MemoryStore(store.path).set_standing(old.record_id, "critical", source="user")
    result, error = execute_memory_command(store, ["accept", str(item["id"])], session_id="fixture")
    assert not error and "dismissed" in result
    assert MemoryStore(store.path).record_store.get(old.record_id) == pinned
    assert not store.record_store.proposals()


def test_first_review_filters_old_imports_per_message_and_retries_without_advancing(tmp_path):
    now = datetime.now(timezone.utc)
    store, archive, ids, _ = _world(tmp_path, [(i, "user", f"Note {i}") for i in range(7)],
                                    timestamps={5: now - timedelta(days=20)})
    model = ScriptedModel("invalid")
    assert _run(store, archive, model, now=now).skipped
    assert model.requests and not store.record_store.meta("consolidation_through")
    reopened = MemoryStore(store.path)
    model.reply = {"proposals": []}
    assert not _run(reopened, archive, model, force=True, now=now).skipped
    for request in model.requests:
        assert [r["id"] for r in json.loads(request[-1]["content"])["messages"]] == [
            ids[i] for i in range(7) if i != 5]
    assert int(reopened.record_store.meta("consolidation_through")) == ids[6]


@pytest.mark.parametrize("failure", ["invalid", "timeout", "cancelled", "blocked"])
def test_first_review_keeps_its_window_across_a_delayed_retry_only_after_dispatch(tmp_path, failure):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=mp.BACKFILL_DAYS)
    store, archive, ids, _ = _world(tmp_path, [(i, "user", f"Note {i}") for i in range(6)],
                                  timestamps={0: cutoff + timedelta(minutes=1), 1: cutoff - timedelta(days=1)})

    def fail(_):
        if failure == "timeout":
            raise TimeoutError
        if failure == "cancelled":
            raise asyncio.CancelledError
        return "invalid reply"

    model = ScriptedModel(fail)
    if failure == "blocked":
        route = (model, "scripted", lambda: "consent_revoked")
        assert asyncio.run(mp.consolidate(store, archive, lambda: route, now=now)).skipped == "consent_revoked"
        assert not model.requests
    elif failure == "invalid":
        assert _run(store, archive, model, now=now).skipped
    else:
        with pytest.raises(TimeoutError if failure == "timeout" else asyncio.CancelledError):
            _run(store, archive, model, now=now)
    assert not store.record_store.meta("consolidation_through")
    assert not store.record_store.meta("consolidation_last_run")

    # The first eligible row ages out of a newly computed window during the retry wait.
    reopened = MemoryStore(store.path)
    model.reply = {"proposals": []}
    retry = now + timedelta(seconds=mp.INTERVAL_SECONDS)
    assert not _run(reopened, archive, model, now=retry).skipped
    expected = [ids[i] for i in (2, 3, 4, 5)]
    if failure != "blocked":
        expected.insert(0, ids[0])
        assert len(model.requests) == 2
    for request in model.requests:
        assert [r["id"] for r in json.loads(request[-1]["content"])["messages"]] == expected
    assert int(reopened.record_store.meta("consolidation_through")) == ids[5]
    assert not reopened.record_store.meta("consolidation_initial_window")


@pytest.mark.parametrize("invalid", ["assistant", "missing", "boolean"])
def test_non_user_citation_does_not_disappear_from_the_end_of_a_proposal(tmp_path, invalid):
    store, archive, ids, _ = _world(tmp_path, [
        ("first", "user", "Export"), ("second", "user", "Locally"), ("third", "user", "Weekly"),
        ("assistant", "assistant", "Suggestion"),
    ])
    refs = [ids["first"], ids["second"], ids["third"],
            {"assistant": ids["assistant"], "missing": max(ids.values()) + 1, "boolean": True}[invalid]]
    model = ScriptedModel({"proposals": [{"action": "remember", "kind": "preference", "scope": "project",
                                          "summary": "Export CSV", "evidence": refs}]})
    assert not _run(store, archive, model, force=True).proposed
    assert not store.record_store.proposals() and not store.record_store.list_records()


@pytest.mark.parametrize("summary", ["周报导出为表格", "Export weekly reports as spreadsheets"])
@pytest.mark.parametrize(("expires", "current"), [
    ("2026-01-31", False), ("2026-02-01", True), ("2026-02-02", True),
    ("2026-02-01T00:00:00+08:00", False), ("2026-02-01T00:00:01+08:00", True),
])
def test_review_and_direct_save_dedup_only_while_the_old_memory_holds(
        tmp_path, monkeypatch, summary, expires, current):
    from agent.runtime import memory, memory_records
    from test_memory_revision import call, registry

    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Shanghai")
    now = datetime.fromisoformat("2026-01-31T16:00:00+00:00")
    monkeypatch.setattr(memory, "_now", now.isoformat)
    monkeypatch.setattr(memory_records, "_now", now.isoformat)
    store, archive, ids, _ = _world(tmp_path, [("new", "user", summary)], timestamps={"new": now})
    tools = registry(store)
    args = dict(kind="observation", summary=summary)
    call(tools, "remember", valid_until=expires, **args)
    [old] = store.record_store.list_records()
    model = ScriptedModel({"proposals": [{"action": "remember", **args, "evidence": [ids["new"]]}]})
    result = _run(store, archive, model, now=now, force=True)
    shown = json.loads(model.requests[0][-1]["content"])["saved_memories"]
    assert [entry["id"] for entry in shown] == ([old.record_id[:8]] if current else [])
    assert bool(result.proposed) == (not current)
    saved = call(tools, "remember", **args)
    reopened = MemoryStore(store.path)
    [visible] = reopened.visible_records("", now.timestamp())
    assert (visible.record_id == old.record_id) == current
    assert ("Already saved" if current else "Saved memory") in saved
    assert visible.record_id[:8] in saved and visible.record_id[:8] in reopened.memory_index()
    assert reopened.record_store.get(old.record_id) == old
