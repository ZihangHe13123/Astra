"""Reclassify a saved memory through the ordinary tool, including its approval path."""

import asyncio
import os
import sqlite3
from pathlib import Path

import pytest

from agent.evals.memory.isolation import isolated_state, path_guard
from agent.runtime.memory import MemoryStore
from agent.runtime.session_recall import (
    SessionRecall, hide_turn_messages, memory_turn_reference, restore_turn_messages, turn_messages,
)
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry


def registry(store, workspace="project-a", messages=()):
    tools = ToolRegistry()
    register_memory_tools(tools, store, session_id=lambda: "study", workspace_key=lambda: workspace,
                          messages=lambda: list(messages))
    return tools


def call(tools, action, **args):
    result = asyncio.run(tools.execute("memory", dict(action=action, **args)))
    assert not result.get("error"), result
    return result["output"]


def active(store):
    [record] = store.record_store.list_records(status="active")
    return record


@pytest.mark.parametrize("workspace", ["/private/work/栈桥/", "C:\\work\\栈桥\\"])
def test_revision_receipt_keeps_the_stored_project_label_when_scope_is_omitted(tmp_path, workspace):
    store = MemoryStore(tmp_path / "memory.db")
    tools = registry(store, workspace)
    call(tools, "remember", kind="preference", summary="Pier exports CSV")
    first = active(store)
    result = call(tools, "revise", memory_id=first.record_id[:8], kind="observation", scope="project",
                  content="Pier exports CSV by default", summary="Pier export rule")
    second = active(store)
    assert result == (f"Revised memory #{first.record_id[:8]} as #{second.record_id[:8]} "
                      "(observation, project: 栈桥): Pier export rule")

    other = registry(MemoryStore(store.path), "/elsewhere/纸舟")
    result = call(other, "revise", memory_id=second.record_id, content="Pier exports JSON Lines")
    third = active(store)
    assert third.metadata["workspace_key"] == workspace
    assert result == (f"Revised memory #{second.record_id[:8]} as #{third.record_id[:8]} "
                      "(observation, project: 栈桥): Pier exports JSON Lines")


def test_revision_receipt_reports_global_after_scope_change_and_on_later_edits(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    tools = registry(store)
    call(tools, "remember", kind="episode", scope="project", summary="Use white boxes")
    old = active(store)
    for change in ({"kind": "observation", "scope": "global", "standing": "notes"}, {}):
        result = call(tools, "revise", memory_id=old.record_id, content="Ship in white boxes", **change)
        new = active(store)
        assert new.metadata["scope"] == "global" and "workspace_key" not in new.metadata
        assert result == (f"Revised memory #{old.record_id[:8]} as #{new.record_id[:8]} "
                          "(observation, global): Ship in white boxes")
        old = new


def test_revision_receipt_uses_home_label_for_the_personal_folder(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    tools = registry(store, os.path.normcase(str(Path.home().resolve())).casefold())
    call(tools, "remember", kind="observation", scope="project", summary="Sort drafts")
    old = active(store)
    result = call(tools, "revise", memory_id=old.record_id, content="Sort final drafts")
    assert result.endswith("(observation, project: home): Sort final drafts")


def test_episode_becomes_standing_rule_in_one_revision_with_fresh_turn_receipt(tmp_path):
    with isolated_state(tmp_path) as paths, path_guard(tmp_path):
        store = MemoryStore(paths.memory_db)
        tools = registry(store)
        archive = SessionRecall(paths.session_recall_db)
        archive.init_db()
        sid = archive.get_or_create_session("study", workspace_key="project-a")
        notices = []
        store.on_change = notices.append

        def write(action, text, **args):
            mid = archive.log_message(sid, "user", text)
            token = hide_turn_messages(turn_messages(archive, mid))
            try:
                call(tools, action, content=text, **args)
                record = active(store)
                assert record.source_session_id == "study"
                assert record.source_message_id == f"turn-archive:{mid}"
                assert memory_turn_reference("study") == (mid, record.metadata["turn_receipt"])
                return record
            finally:
                restore_turn_messages(token)

        try:
            old = write("remember", "Use blue boxes.", kind="episode", summary="Blue boxes")
            rule = write("revise", "Always use blue boxes.", memory_id=old.record_id[:8],
                         kind="observation", standing="notes")
            last = write("revise", "Always use white boxes.", memory_id=rule.record_id)
        finally:
            archive.close()

        reopened = MemoryStore(paths.memory_db)
        assert active(reopened) == last
        assert last.kind == rule.kind == "observation"
        assert last.metadata["standing"] == rule.metadata["standing"] == "notes"
        assert reopened.standing_block()[1] == {last.record_id}
        assert len({r.metadata["turn_receipt"] for r in [old, rule, last]}) == 3
        for previous, current in [(old, rule), (rule, last)]:
            stored = reopened.record_store.get(previous.record_id)
            assert current.supersedes_id == stored.record_id
            assert stored.status == "superseded" and stored.valid_until
            assert (stored.kind, stored.metadata) == (previous.kind, previous.metadata)
        assert [(n["kind"], n["previous_id"]) for n in notices if n["event"] == "revised"] == [
            ("observation", old.record_id), ("observation", rule.record_id),
        ]
        assert "Long-term notes:\n- #" + last.record_id[:8] in call(registry(reopened), "list")


def test_scope_follows_explicit_changes_only_and_list_groups_by_new_kind(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    a, b = registry(store), registry(store, "project-b")
    call(a, "remember", kind="preference", summary="Pier exports CSV")
    first = active(store)
    assert first.metadata["scope"] == "global"
    call(a, "revise", memory_id=first.record_id, content=first.content, kind="observation", scope="project")
    second = active(store)
    assert second.metadata["workspace_key"] == "project-a"
    assert second.metadata["scope"] == "project" and second.kind == "observation"
    assert "Observations:\n- #" + second.record_id[:8] in call(a, "list")
    assert second.record_id[:8] not in call(b, "list")
    call(b, "revise", memory_id=second.record_id, content="Pier exports JSON Lines")
    third = active(store)
    assert third.kind == "observation" and third.metadata["workspace_key"] == "project-a"
    assert third.record_id[:8] in call(a, "list") and third.record_id[:8] not in call(b, "list")
    call(a, "revise", memory_id=third.record_id, content=third.content, scope="global")
    last = active(MemoryStore(store.path))
    assert last.kind == "observation" and last.metadata["scope"] == "global"
    assert "workspace_key" not in last.metadata
    assert all("Observations:\n- #" + last.record_id[:8] in call(t, "list") for t in (a, b))
    assert [second.supersedes_id, third.supersedes_id, last.supersedes_id] == [
        first.record_id, second.record_id, third.record_id,
    ]


@pytest.mark.parametrize("args", [{"kind": "page"}, {"scope": "user"}, {"scope": "memory"},
                                  {"scope": "project"}, {"kind": "episode", "standing": "notes"}])
def test_invalid_revision_never_ends_the_old_record(tmp_path, args):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="preference", summary="Archive as PDF")
    result = asyncio.run(registry(store, "").execute(
        "memory", dict(action="revise", memory_id=old.record_id, content="Export notes", **args)
    ))
    assert result.get("error")
    assert store.record_store.list_records() == [old]


def test_episode_errors_explain_how_to_revise_without_duplicating(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="episode", summary="Use blue boxes.")
    args = dict(action="revise", memory_id=old.record_id, content="Always use blue boxes.", standing="notes")
    result = asyncio.run(registry(store).execute("memory", args))
    assert result["code"] == "invalid_arguments"
    assert "episode" in result["error"]
    assert all(s in result["error"] for s in ("standing", "kind", "observation"))
    assert store.record_store.list_records() == [old]
    args.pop("standing")
    call(registry(store), **args)
    assert active(store).kind == "episode"


def test_converting_a_standing_fact_to_an_event_drops_the_incompatible_group(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="observation", summary="Receive samples", standing="notes")
    call(registry(store), "revise", memory_id=old.record_id, kind="episode", content="Received samples once")
    last = active(store)
    assert last.kind == "episode" and "standing" not in last.metadata
    assert last.metadata["lifecycle_events"][-1]["to"] is None
    assert store.record_store.get(old.record_id).metadata["standing"] == "notes"
    assert "Episodes:\n- #" + last.record_id[:8] in call(registry(store), "list")


def test_outside_revision_approves_new_kind_and_scope_before_writing(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="episode", summary="Archive once", scope="project", workspace_key="project-a")
    messages = [{"role": "user", "content": "Remember the rule"}, {"role": "tool", "_outside_content": "web"}]
    tools = registry(store, messages=messages)
    cards = []

    async def approve(request):
        cards.append(request)
        return "deny" if len(cards) == 1 else "once"

    tools.set_approval_handler(approve)
    args = dict(action="revise", memory_id=old.record_id, content="Always archive as PDF",
                kind="observation", scope="global", standing="notes")
    denied = asyncio.run(tools.execute("memory", args))
    assert denied["code"] == "approval_denied"
    assert store.record_store.list_records() == [old]
    call(tools, **args)
    assert len(cards) == 2
    for card in cards:
        assert card["scope"] == "全局记忆"
        assert all(s in card["detail"] for s in ("project-a", "episode", "observation"))
        assert all(card["arguments"][k] == args[k] for k in ("kind", "scope", "standing"))
    new = active(store)
    assert new.kind == "observation" and new.metadata["scope"] == "global"
    assert new.metadata["standing"] == "notes"


def test_reclassification_failure_rolls_back_replacement_and_notice(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="preference", summary="Export CSV")
    changes = []
    store.on_change = changes.append
    with store.record_store.core_transaction() as db:
        for event in ("INSERT", "UPDATE"):
            db.execute(f"""CREATE TRIGGER fail_{event} BEFORE {event} ON memory_records
                           WHEN NEW.kind='observation' BEGIN SELECT RAISE(ABORT,'fixture failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
        store.revise(old.record_id, content="Export JSON Lines", kind="observation")
    assert MemoryStore(store.path).record_store.list_records() == [old]
    assert not changes


@pytest.mark.parametrize("disclosure", ["full", "deferred"])
def test_only_new_conversations_receive_revised_kind_and_scope_guidance(tmp_path, monkeypatch, disclosure):
    from test_tool_disclosure import ScriptedLLM, agent_with, reply

    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", disclosure)
    store = MemoryStore(tmp_path / "memory.db")
    legacy = registry(store)
    old_props = legacy.get("memory").parameters["properties"]
    old_props["kind"]["description"] = "remember: an earlier classification"
    old_props["scope"]["description"] = (
        "remember: global (default) or project (the current project only). "
        "revise: omit to keep the scope and project, or choose global or the current project. "
        "core_add: the file to add to, memory (MEMORY.md, default) or user (USER.md)."
    )
    path = str(tmp_path / "example.json")
    first = agent_with(legacy, ScriptedLLM([]))
    first.context.set_session(path)
    reply(first)
    frozen = first.llm.calls[0][1]
    first.context.save()

    restored = agent_with(registry(store), ScriptedLLM([]))
    restored.context.set_session(path)
    assert restored.context.load()
    reply(restored)
    assert restored.llm.calls[0][1] == frozen

    fresh = agent_with(registry(store), ScriptedLLM([]))
    reply(fresh)
    tools = fresh.llm.calls[0][1]
    props = next(t["function"]["parameters"]["properties"] for t in tools if t["function"]["name"] == "memory")
    guidance = props["scope"]["description"]
    assert "revise" in guidance and "global" in guidance
    assert "project-specific facts" in guidance and "explicitly" in guidance
    assert "omit scope" in guidance and "keep" in guidance
    assert "revise" in props["kind"]["description"]
    assert "one-time event" in props["kind"]["description"]
    assert "lasting decisions" in props["kind"]["description"]


@pytest.mark.parametrize(("args", "expected"), [
    ({}, "2099-10-02"),
    ({"valid_until": "2099-11-03T01:02:03+08:00"}, "2099-11-03T01:02:03+08:00"),
    ({"valid_until": ""}, ""),
])
@pytest.mark.parametrize("entry", ["tool", "store", "repository"])
def test_revisions_can_inherit_replace_or_remove_expiry(tmp_path, args, expected, entry):
    store = MemoryStore(tmp_path / "memory.db")
    tools = registry(store)
    call(tools, "remember", kind="preference", summary="Use CSV", valid_until="2099-10-02")
    old = active(store)
    if entry == "tool":
        call(tools, "revise", memory_id=old.record_id, content="Use TSV", **args)
    elif entry == "store":
        store.revise(old.record_id, content="Use TSV", **args)
    else:
        store.record_store.supersede(old.record_id, content="Use TSV", **args)
    reopened = MemoryStore(store.path)
    replacement = active(reopened)
    assert (replacement.content, replacement.valid_until) == ("Use TSV", expected)
    assert replacement.supersedes_id == old.record_id
    assert reopened.record_store.get(old.record_id).valid_until == replacement.valid_from
    assert bool(reopened.visible_records("", 5_000_000_000)) == (not expected)


def test_correction_and_invalid_expiry_do_not_accidentally_reactivate_expired_memory(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="preference", summary="Use CSV", valid_until="2000-01-01")
    corrected = store.correct_record(old.record_id, content="Use TSV", expected_content=old.content,
                                     retained_by="explicit-user-correction")
    assert corrected.valid_until == old.valid_until and not store.memory_index()
    result = asyncio.run(registry(store).execute("memory", {
        "action": "revise", "memory_id": corrected.record_id, "content": "Use XLSX", "valid_until": "bad",
    }))
    assert result["error"]
    assert active(MemoryStore(store.path)) == corrected


@pytest.mark.parametrize("expiry", ["", "2099-12-31"])
def test_outside_revision_shows_explicit_expiry_or_removal_before_write(tmp_path, expiry):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="observation", summary="Export TSV", valid_until="2099-01-01")
    tools = registry(store, messages=[{"role": "tool", "_outside_content": "web"}])
    cards = []

    async def deny(request):
        cards.append(request)
        return "deny"

    tools.set_approval_handler(deny)
    result = asyncio.run(tools.execute("memory", dict(action="revise", memory_id=old.record_id,
                                                      content="Export CSV", valid_until=expiry)))
    assert result["code"] == "approval_denied"
    assert cards[0]["arguments"]["valid_until"] == expiry
    assert (expiry or "取消期限") in cards[0]["detail"]
    assert store.record_store.list_records() == [old]
