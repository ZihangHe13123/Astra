import asyncio
import json
from datetime import datetime, timezone

import pytest

from agent.runtime import memory, memory_proposals as mp
from agent.runtime.memory import MemoryStore
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry
from test_memory_proposals import ScriptedModel


@pytest.fixture
def store(tmp_path):
    return MemoryStore(tmp_path / "memory.db")


def move(record, group):
    return {"action": "standing", "memory_id": record.record_id, "standing": group}


def test_normal_review_keeps_evidence_first_and_orders_standing(store):
    note, about, critical = [store.add_record(kind="observation", content=f"Fixture {i}") for i in range(3)]
    records = {r.record_id[:8]: r for r in (note, about, critical)}
    msg = mp.ArchiveMessage(1, "s", "user", "A lasting fact", datetime.now(timezone.utc).timestamp(), "")
    remember = {"action": "remember", "summary": "A lasting fact", "kind": "user_fact", "evidence": [1]}
    reply = [move(note, "notes"), move(about, "about_user"), remember, move(critical, "critical")]
    parsed = mp.parse_proposals(json.dumps({"proposals": reply}), records, [msg], store)
    assert [(p["action"], p.get("standing")) for p, _ in parsed] == [
        ("remember", None),
        ("standing", "critical"),
        ("standing", "about_user"),
        ("standing", "notes"),
    ]


def test_standing_review_applies_cancellation_then_highest_priorities_with_stable_ties(store, tmp_path, monkeypatch):
    critical, first, second, note, last, old = [
        store.add_record(kind="user_fact", content=label.ljust(100, "."))
        for label in ("Critical", "First about", "Second about", "First note", "Second note", "Old note")
    ]
    store.set_standing(critical.record_id, "critical", source="user")
    store.set_standing(first.record_id, "about_user", source="user")
    capacity = len(store.standing_block()[0])
    for record in (critical, first):
        store.set_standing(record.record_id, None, source="user")
    store.set_standing(old.record_id, "notes", source="user")
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", capacity)
    model = ScriptedModel(
        {
            "proposals": [
                move(note, "notes"),
                move(first, "about_user"),
                move(last, "notes"),
                move(second, "about_user"),
                move(critical, "critical"),
                move(old, "none"),
            ]
        }
    )
    scheduler = mp.ConsolidationScheduler(
        store, tmp_path / "archive", lambda: (model, "scripted"), mode="auto", notify=lambda _: None
    )

    async def review():
        scheduler.request_standing_review()
        scheduler.tick(busy=False)
        await scheduler.task

    asyncio.run(review())
    assert len(model.requests) == 1 and not store.record_store.proposals()
    assert [p["memory_id"] for p in store.record_store.proposals(status="accepted")] == [
        old.record_id,
        critical.record_id,
        first.record_id,
    ]
    assert [p["memory_id"] for p in store.record_store.proposals(status="dismissed")] == [
        second.record_id,
        note.record_id,
        last.record_id,
    ]
    assert store.standing_block()[1] == {critical.record_id, first.record_id}
    assert "standing" not in store.record_store.get(old.record_id).metadata


@pytest.mark.parametrize("action", ["standing", "remember", "revise"])
def test_accept_full_section_decides_proposal_and_preserves_content_changes(store, monkeypatch, action):
    keep, _ = store.remember(kind="user_fact", summary="Must stay visible", standing="critical")
    old, _ = store.remember(kind="observation", summary="Original convention")
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", len(store.standing_block()[0]))
    payload = {
        "action": action,
        "standing": "notes",
        "scope": "global",
        "kind": "observation",
        "memory_id": old.record_id,
        "content": "New convention",
        "summary": "New summary",
    }
    [pid] = store.record_store.add_proposals([(payload, [])], model="scripted")
    [proposal] = store.record_store.proposals()
    message = mp.accept_proposal(store, proposal)
    assert not store.record_store.proposals() and store.standing_block()[1] == {keep.record_id}
    if action == "standing":
        assert message == f"P{pid} was not applied: the standing section is full."
        assert [p["id"] for p in store.record_store.proposals(status="dismissed")] == [pid]
        assert store.record_store.get(old.record_id) == old
    else:
        assert message.endswith(" (saved without standing: the standing section is full)")
        assert [p["id"] for p in store.record_store.proposals(status="accepted")] == [pid]
        [saved] = [r for r in store.record_store.list_records(status="active") if r.content == "New convention"]
        assert "standing" not in saved.metadata and saved.metadata["summary"] == "New summary"
        assert store.record_store.get(old.record_id).status == ("superseded" if action == "revise" else "active")


def test_review_requests_explain_the_standing_budget(store):
    store.remember(kind="user_fact", summary="A lasting fact")
    ordinary = mp.build_request({}, [], store)[0]["content"]
    assert 'setting less important ones to "none". A promotion that does not fit is not applied.' in ordinary
    model = ScriptedModel({"proposals": []})
    asyncio.run(mp.review_standing(store, lambda: (model, "scripted")))
    assert "6,000 characters. Promotions that do not fit are not applied." in model.requests[0][0]["content"]


@pytest.mark.parametrize("action", ["remember", "revise"])
def test_memory_tool_explains_why_saved_memory_is_not_in_view(store, monkeypatch, action):
    keep, _ = store.remember(kind="user_fact", summary="Keep visible", standing="critical")
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", len(store.standing_block()[0]))
    registry = ToolRegistry()
    register_memory_tools(registry, store, session_id=lambda: "s")
    args = {"action": action, "summary": "New convention", "content": "Actual new content", "standing": "notes"}
    if action == "revise":
        original, _ = store.remember(kind="observation", summary="Old convention")
        args["memory_id"] = original.record_id
    else:
        args["kind"] = "observation"
    message = "Saved, but not kept in view: the standing section is full. Remove or merge standing memories first."
    result = asyncio.run(registry.execute("memory", args))
    assert not result["error"] and message in result["output"]
    [saved] = [r for r in store.record_store.list_records(status="active") if r.record_id != keep.record_id]
    assert saved.content == args["content"] and saved.metadata["summary"] == args["summary"]
    assert "standing" not in saved.metadata and saved.record_id[:8] in result["output"]
    if action == "remember":
        duplicate = asyncio.run(registry.execute("memory", args))
        assert "Already saved" in duplicate["output"] and message in duplicate["output"]
