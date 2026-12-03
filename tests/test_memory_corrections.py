"""Corrections through each entry point preserve the record's scope and show the new summary."""

import asyncio
from types import SimpleNamespace

import pytest

from agent.cli.conversation_commands import register_conversation_tools
from agent.cli.memory_commands import execute_memory_command
from agent.runtime.memory import MEMORY_SUMMARY_CHARS, MemoryStore
from agent.runtime.memory_proposals import accept_proposal
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.ui.memory_page import apply


@pytest.mark.parametrize("kind", ["observation", "episode"])
@pytest.mark.parametrize("entry_point,retained_by", [
    ("command", "explicit-user-correction"),
    ("desktop", "explicit-user-correction"),
    ("tool", "user-reviewed-correction"),
])
def test_correct_project_record_preserves_metadata_and_index(tmp_path, monkeypatch, kind, entry_point, retained_by):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(tmp_path / "memory.db"))
    store = MemoryStore()
    workspace = str(tmp_path / "project")
    metadata = {"scope": "project", "workspace_key": workspace, "origin": "memory_tool", "probe": "x"}
    old = store.add_record(kind=kind, content="Meet in the north building.",
                           metadata={**metadata, "summary": "North building"})
    content = "Meet in the south building."
    if entry_point == "command":
        _, error = execute_memory_command(store, ["correct", old.record_id, content], session_id="review")
        assert not error
    elif entry_point == "desktop":
        apply("correct", [old.record_id, content])
    else:
        registry = ToolRegistry()
        context = SimpleNamespace(session_path="review.json", messages=[])
        register_conversation_tools(SimpleNamespace(memory_store=store, tools=registry, context=context))
        result = asyncio.run(registry.execute("memory_correct", {
            "memory_id": old.record_id, "expected_content": old.content, "content": content,
        }))
        assert not result["error"], result

    [new] = store.record_store.list_records(status="active")
    assert new.metadata == {**metadata, "retained_by": retained_by}
    assert new.supersedes_id == old.record_id and new.content == content
    assert store.memory_summary(new) == content
    assert store.record_store.get(old.record_id).metadata == old.metadata
    line = f"#{new.record_id[:8]}"
    index = store.memory_index(workspace)
    assert line in index and content in index and "North building" not in index
    assert line not in store.memory_index(str(tmp_path / "other-project"))


def test_correct_record_checks_reviewed_content_and_announces_the_explicit_summary(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old = store.add_record(kind="preference", content="Use green.", metadata={"probe": "x", "summary": "Green"})
    changes = []
    store.on_change = changes.append
    with pytest.raises(ValueError, match="changed"):
        store.correct_record(old.record_id, content="Use blue.", expected_content="A stale review.",
                             retained_by="reviewer")
    assert store.record_store.list_records(status="") == [old]
    assert changes == []

    new = store.correct_record(old.record_id, content="Use blue.", expected_content=old.content,
                               retained_by="reviewer", source_session_id="review", summary="Blue")
    assert new.metadata == {"probe": "x", "summary": "Blue", "retained_by": "reviewer"}
    assert new.source_session_id == "review"
    assert changes == [{"event": "revised", "memory_id": new.record_id, "previous_id": old.record_id,
                        "summary": "Blue", "scope": "global", "kind": "preference"}]


@pytest.mark.parametrize("entry_point", ["memory-tool", "proposal"])
def test_revise_without_summary_indexes_the_new_content(tmp_path, entry_point):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="observation", summary="North building", content="Meet in the north building.")
    content = "Meet in the south building. " + "The workshop is upstairs. " * 9
    if entry_point == "memory-tool":
        registry = ToolRegistry()
        register_memory_tools(registry, store, session_id=lambda: "review")
        result = asyncio.run(registry.execute("memory", {
            "action": "revise", "memory_id": old.record_id, "content": content,
        }))
        assert not result["error"], result
    else:
        store.record_store.add_proposals([
            ({"action": "revise", "memory_id": old.record_id, "content": content, "summary": ""}, []),
        ], model="fixture")
        [proposal] = store.record_store.proposals()
        accept_proposal(store, proposal)
        assert [p["id"] for p in store.record_store.proposals(status="accepted")] == [proposal["id"]]

    [new] = store.record_store.list_records(status="active")
    expected = content[:MEMORY_SUMMARY_CHARS - 1] + "…"
    assert new.supersedes_id == old.record_id and new.content == content.strip()
    assert store.memory_summary(new) == expected
    assert expected in store.memory_index() and "North building" not in store.memory_index()


def test_revise_keeps_the_summary_when_the_stored_content_is_unchanged(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="observation", summary="Workshop location", content="Meet in the north building.")
    new = store.revise(old.record_id, content="  Meet in the north  building.  ")
    assert new.content == old.content
    assert store.memory_summary(new) == "Workshop location"
