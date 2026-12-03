import pytest

from agent.runtime import memory
from agent.runtime.memory import MemoryStore
from agent.ui import memory_page
from agent.ui.queries import query


@pytest.fixture
def home(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("ASTRA_HOME", str(state))
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(state / "memory.db"))
    return state


def test_empty_page_has_zero_standing_usage_without_creating_storage(home):
    view = query({"method": "memory"})
    assert view["critical"] == [] and view["standing_usage"] == {"used": 0, "limit": memory.STANDING_SECTION_CHARS, "hidden": 0}
    assert not home.exists()


@pytest.mark.parametrize("migrated", [False, True])
def test_overview_deduplicates_scoped_critical_and_reports_saved_groups(home, monkeypatch, migrated):
    store = MemoryStore()
    monkeypatch.setattr(memory, "current_workspace_key", lambda: "here")
    if migrated:
        store.migrate_core(apply=True)
    keep, _ = store.remember(kind="user_fact", summary="Critical", standing="critical")
    here, _ = store.remember(kind="user_fact", summary="Project critical", scope="project", workspace_key="here", standing="critical")
    away, _ = store.remember(kind="user_fact", summary="Other critical", scope="project", workspace_key="away", standing="critical")
    marked, _ = store.remember(kind="preference", summary="Current note", standing="notes")
    plain, _ = store.remember(kind="observation", summary="普通记录")
    store.record_store.add_proposals([({"action": "standing", "previous_standing": "notes", "standing": "none"}, []),
                                     ({"action": "remember", "standing": "notes"}, [])], model="fixture")
    view = memory_page.memory_overview()
    assert {r["record_id"] for r in view["critical"]} == {keep.record_id, here.record_id}
    assert all(r == {"id": r["record_id"][:8], "record_id": r["record_id"], "scope": "critical",
                     "content": store.record_store.get(r["record_id"]).content, "standing": True} for r in view["critical"])
    block, shown = store.standing_block("here")
    assert view["standing_usage"] == {"used": len(block), "limit": memory.STANDING_SECTION_CHARS, "hidden": 0}
    assert away.record_id not in shown
    saved = {r["id"]: r for r in view["saved"]}
    assert not saved.keys() & {keep.record_id, here.record_id}
    assert (saved[plain.record_id]["standing"], saved[plain.record_id]["standing_shown"]) == ("", False)
    if migrated:
        assert marked.record_id not in saved and any(i["record_id"] == marked.record_id for s in view["core"] for i in s["entries"])
    else:
        assert (saved[marked.record_id]["standing"], saved[marked.record_id]["standing_shown"]) == ("notes", True)
    first, second = view["proposals"]
    assert (first["standing"], first["previous_standing"]) == ("none", "notes")
    assert "standing" not in second and "previous_standing" not in second


def test_standing_change_messages_errors_and_demotion_at_capacity(home, monkeypatch):
    store = MemoryStore()
    plain, _ = store.remember(kind="user_fact", summary="可分组")
    other, _ = store.remember(kind="observation", summary="另一条")
    episode, _ = store.remember(kind="episode", summary="某天发生的事")
    for group, label in [("notes", "长期笔记"), ("about_user", "关于你"), ("critical", "必须知道")]:
        assert memory_page.apply("standing", [plain.record_id, group]) == f"已设为常驻（{label}）"
        assert store.record_store.get(plain.record_id).metadata["lifecycle_events"][-1]["source"] == "user"
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", len(store.standing_block()[0]))
    used = len(store.standing_block()[0])
    with pytest.raises(ValueError) as failure:
        memory_page.apply("standing", [other.record_id, "notes"])
    assert str(failure.value) == f"常驻段已满（{used}/{memory.STANDING_SECTION_CHARS} 字），先取消或合并一些常驻记忆。"
    with pytest.raises(ValueError, match="经历类记忆不能设为常驻。"):
        memory_page.apply("standing", [episode.record_id, "notes"])
    with pytest.raises(ValueError):
        memory_page.apply("standing", [other.record_id, "bogus"])
    hidden = store.add_record(kind="observation", content="Legacy hidden note", metadata={"standing": "notes"})
    view = memory_page.memory_overview()
    assert view["standing_usage"]["hidden"] == 1
    assert next(r for r in view["saved"] if r["id"] == hidden.record_id)["standing_shown"] is False
    assert memory_page.apply("standing", [plain.record_id, "none"]) == "已取消常驻"
    assert store.record_store.get(plain.record_id).status == "active"
