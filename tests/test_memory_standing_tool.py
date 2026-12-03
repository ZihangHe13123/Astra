import asyncio

import pytest

from agent.runtime.memory import MemoryStore
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry
from test_memory_approval_boundary import _human_card, _memory_call, _start, _trial


@pytest.fixture
def memory(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    tools = ToolRegistry()
    register_memory_tools(tools, store, session_id=lambda: "s")
    return store, tools


def test_tool_schema_and_standing_writes(memory):
    store, tools = memory
    tool = tools.get("memory")
    standing = tool.parameters["properties"]["standing"]
    assert standing["enum"] == ["critical", "about_user", "notes", "none"]
    assert standing["description"].endswith(
        " Only for lasting facts that change how to help the user; "
        "standing memories are listed in full in <standing-memories>."
    )
    assert "<standing-memories>" not in tool.description

    def call(**args):
        result = asyncio.run(tools.execute("memory", args))
        assert not result.get("error"), result
        [record] = store.record_store.list_records(status="active")
        return record

    first = call(action="remember", kind="preference", summary="Always use metric units", standing="notes")
    assert first.metadata["standing"] == "notes"
    second = call(
        action="revise", memory_id=first.record_id, content="Use metric units for length", standing="critical"
    )
    assert second.supersedes_id == first.record_id and second.metadata["standing"] == "critical"
    last = call(action="revise", memory_id=second.record_id, content="Use metres", standing="none")
    assert "standing" not in last.metadata and last.metadata["lifecycle_events"][-1]["source"] == "memory_tool"


@pytest.mark.parametrize(
    ("action", "kind", "standing"),
    [
        ("remember", "episode", "notes"),
        ("remember", "user_fact", "none"),
        ("revise", "episode", "none"),
        ("revise", "episode", "critical"),
        ("revise", "preference", "unknown"),
    ],
)
def test_invalid_standing_arguments_leave_storage_untouched(memory, action, kind, standing):
    store, tools = memory
    original, _ = store.remember(kind=kind, summary="Original memory")
    args = {"action": action, "standing": standing}
    if action == "remember":
        args.update(kind=kind, summary="New memory")
    else:
        args.update(memory_id=original.record_id, content="Changed")
    result = asyncio.run(tools.execute("memory", args))
    assert result.get("code") == "invalid_arguments", result
    assert store.record_store.list_records() == [original]
    assert not store.record_store.meta("standing_last_change")


def test_delivered_content_approval_carries_group_and_demotion(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="preference", summary="Current preference")
    calls = [
        _memory_call("remember", "save", kind="user_fact", summary="Lasting detail", standing="about_user"),
        _memory_call("revise", "edit", memory_id=old.record_id, content="New preference", standing="none"),
    ]
    with _trial(tmp_path, tier="manual", policy="permissive", calls=calls, delivered=True) as run:
        _start(run, "manual")
        for call_id, group, label in [("save", "about_user", "关于你"), ("edit", "none", "取消")]:
            card = _human_card(run, "memory_outside_write", call_id)
            assert card["arguments"]["standing"] == group
            assert f"常驻：{label}" in card["detail"].splitlines()
            run.vote(card, "once" if call_id == "save" else "deny")
            result = run.result(call_id)
            assert (result["code"] == "approval_denied") == (call_id == "edit")
        [saved] = [r for r in store.record_store.list_records() if r.record_id != old.record_id]
        assert saved.metadata["standing"] == "about_user" and store.record_store.get(old.record_id) == old
