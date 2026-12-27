"""The desktop's memory page: what it shows, and the person's own changes, through the same stores as the agent."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent.runtime.memory import MemoryStore
from agent.ui.memory_page import apply, memory_overview
from agent.ui.queries import query

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(tmp_path / "home" / "memory.db"))
    return tmp_path / "home"


def test_an_empty_home_shows_empty_memory_and_creates_nothing(home):
    view = memory_overview()
    assert [file["file"] for file in view["core"]] == ["USER.md", "MEMORY.md"]
    assert view["saved"] == [] and view["proposals"] == []
    assert not home.exists()


def test_overview_shows_core_room_saved_memories_their_use_and_history(home):
    store = MemoryStore()
    store.add_core("user", "称呼：小林")
    record, _ = store.remember(kind="preference", summary="喜欢简短的回答", content="回答尽量简短，先说结论。")
    old, _ = store.remember(kind="user_fact", summary="住在新加坡", content="住在新加坡。")
    store.revise(old.record_id, content="搬到了吉隆坡。", summary="住在吉隆坡")
    store.record_store.note_use([record.record_id], read=True)
    view = query({"method": "memory"})
    user = view["core"][0]
    assert user["entries"][0]["content"] == "称呼：小林" and user["usage"]["limit"] == 1375
    by_summary = {item["summary"]: item for item in view["saved"]}
    assert set(by_summary) == {"喜欢简短的回答", "住在吉隆坡"}
    assert by_summary["喜欢简短的回答"]["uses"] == 1 and by_summary["喜欢简短的回答"]["saved_by_astra"]
    history = {item["summary"]: item["status"] for item in query({"method": "memory", "params": {"history": True}})["saved"]}
    assert history["住在新加坡"] == "superseded" and history["住在吉隆坡"] == "active"


def test_the_persons_changes_reach_the_stores_the_agent_reads(home):
    store = MemoryStore()
    apply("core-add", ["user", "时区：Asia/Singapore"])
    [entry] = store.list_core("user")
    apply("core-edit", [entry["id"], entry["content"], "时区：Asia/Kuala_Lumpur"])
    assert [item["content"] for item in store.list_core("user")] == ["时区：Asia/Kuala_Lumpur"]
    with pytest.raises(ValueError, match="changed"):
        apply("core-edit", [entry["id"], entry["content"], "stale edit"])
    apply("core-remove", [store.list_core("user")[0]["id"]])
    assert store.list_core("user") == []
    record, _ = store.remember(kind="user_fact", summary="养了一只猫", content="养了一只猫，叫团子。")
    apply("correct", [record.record_id, "养了一只猫，叫豆子。"])
    current = [item for item in memory_overview()["saved"]]
    assert [item["content"] for item in current] == ["养了一只猫，叫豆子。"]
    apply("forget", [current[0]["id"]])
    assert memory_overview()["saved"] == []
    assert {item["status"] for item in memory_overview(history=True)["saved"]} == {"superseded", "forgotten"}
    with pytest.raises(ValueError):
        apply("core-add", ["user", "x" * 2000])
    with pytest.raises(ValueError):
        apply("drop-table", [])


def test_proposals_are_listed_and_decided_from_the_page(home):
    store = MemoryStore()
    ids = store.record_store.add_proposals([
        ({"action": "remember", "kind": "preference", "summary": "早上不喝咖啡", "content": "早上不喝咖啡。",
          "scope": "global", "reason": "said so"}, [{"date": "2026-10-25", "text": "我早上不喝咖啡"}]),
        ({"action": "remember", "kind": "preference", "summary": "喜欢跑步", "content": "喜欢跑步。",
          "scope": "global", "reason": "said so"}, [{"date": "2026-10-25", "text": "我喜欢跑步"}]),
    ], model="fixture")
    [first, second] = memory_overview()["proposals"]
    assert first["summary"] == "早上不喝咖啡" and first["evidence"] == [{"date": "2026-10-25", "text": "我早上不喝咖啡"}]
    apply("accept", [str(ids[0])])
    apply("dismiss", [str(ids[1])])
    assert memory_overview()["proposals"] == []
    assert [item["summary"] for item in memory_overview()["saved"]] == ["早上不喝咖啡"]


def test_the_command_line_reports_each_change_as_json(home, tmp_path):
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), ASTRA_HOME=str(home),
               AGENT_MEMORY_PATH=str(home / "memory.db"), PATH=os.defpath, PYTHONPATH=str(ROOT), PYTHONUTF8="1")
    ok = subprocess.run([sys.executable, "-m", "agent.ui.memory_page", "core-add", "memory", "Astra 在 Mac 上运行"],
                        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert ok.returncode == 0 and json.loads(ok.stdout.strip().splitlines()[-1])["ok"]
    bad = subprocess.run([sys.executable, "-m", "agent.ui.memory_page", "forget", "nope"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert bad.returncode == 1 and json.loads(bad.stdout.strip().splitlines()[-1])["ok"] is False


def test_accept_notice_follows_the_persisted_outcome_including_a_new_revision(home):
    store = MemoryStore()

    def suggest(content):
        [pid] = store.record_store.add_proposals([
            ({"action": "remember", "kind": "preference", "summary": "包管理器", "content": content,
              "scope": "global", "reason": "preference"}, [])
        ], model="fixture")
        return str(pid)

    first = suggest("用 yarn")
    assert "已保存" in apply("accept", [first])
    [saved] = memory_overview()["saved"]
    assert saved["content"] == "用 yarn"
    assert "已有相同记忆" in apply("accept", [suggest("用 yarn")])
    assert [record["id"] for record in memory_overview()["saved"]] == [saved["id"]]

    changed = suggest("用 pnpm")
    notice = apply("accept", [changed])
    assert "待确认" in notice and "已保存" not in notice
    view = memory_overview()
    assert [(record["id"], record["content"]) for record in view["saved"]] == [(saved["id"], "用 yarn")]
    assert [(p["id"], p["action"]) for p in view["proposals"]] == [(int(changed), "revise")]
    assert "已保存" in apply("accept", [view["proposals"][0]["decision"]])
    assert memory_overview()["proposals"] == []
    assert [record["content"] for record in memory_overview()["saved"]] == ["用 pnpm"]

    [stale] = store.record_store.add_proposals([
        ({"action": "revise", "memory_id": saved["id"], "content": "用 npm"}, [])
    ], model="fixture")
    [outdated] = memory_overview()["proposals"]
    assert outdated["id"] == stale
    for _ in range(2):
        notice = apply("accept", [outdated["decision"]])
        assert "已失效" in notice and "已保存" not in notice
        assert memory_overview()["proposals"] == []
        assert [record["content"] for record in memory_overview()["saved"]] == ["用 pnpm"]


def test_page_cannot_apply_an_outdated_standing_suggestion_or_report_it_as_saved(home):
    store = MemoryStore()
    record, _ = store.remember(kind="preference", summary="Use a table")
    [pending] = store.record_store.add_proposals([
        ({"action": "standing", "memory_id": record.record_id, "standing": "notes",
          "previous_standing": "", "previous_standing_at": "", "previous": record.content}, []),
    ], model="fixture")
    [shown] = memory_overview()["proposals"]
    assert shown["id"] == pending
    pinned = MemoryStore().set_standing(record.record_id, "critical", source="user")
    notice = apply("accept", [str(pending)])
    assert "已失效" in notice and "已保存" not in notice
    assert MemoryStore().record_store.get(record.record_id) == pinned
    assert not memory_overview()["proposals"]


@pytest.mark.parametrize("decision", ["accept", "dismiss"])
def test_stale_memory_card_cannot_decide_a_later_revision_under_the_same_id(home, decision):
    store = MemoryStore()
    old, _ = store.remember(kind="preference", summary="Reports", content="Use -S")
    store.record_store.add_proposals([
        ({"action": "remember", "kind": "preference", "scope": "global", "summary": "Reports",
          "content": "Use -s"}, []),
    ], model="fixture")
    [a] = memory_overview()["proposals"]
    [b] = memory_overview(history=True)["proposals"]
    assert a == b and a["action"] == "remember"
    assert "待确认" in apply("accept", [a["decision"]])
    [updated] = memory_overview()["proposals"]
    assert updated["action"] == "revise" and updated["id"] == b["id"]
    stale = apply(decision, [b["decision"]])
    assert "已失效" in stale and "已保存" not in stale and "已忽略" not in stale
    assert MemoryStore().record_store.list_records() == [old]
    assert memory_overview()["proposals"] == [updated]
    # Even an older page that sends only the number cannot decide a new revision.
    assert "已失效" in apply(decision, [str(b["id"])])
    assert memory_overview()["proposals"] == [updated]
    result = apply(decision, [updated["decision"]])
    [stored] = MemoryStore().record_store.list_records(status="active")
    assert stored.content == ("Use -s" if decision == "accept" else "Use -S")
    assert ("已保存" if decision == "accept" else "已忽略") in result
    assert not memory_overview()["proposals"]


def test_pending_revision_shows_the_full_difference_even_after_the_summary_limit(home):
    store = MemoryStore()
    common = "identical until the final option " * 12
    old, _ = store.remember(kind="preference", summary="Flags", content=common + "-S")
    store.record_store.add_proposals([
        ({"action": "remember", "kind": "preference", "scope": "global", "summary": "Flags",
          "content": common + "-s"}, []),
    ], model="fixture")
    [proposal] = memory_overview()["proposals"]
    assert "待确认" in apply("accept", [proposal["decision"]])
    [revision] = memory_overview()["proposals"]
    assert revision["previous"] == old.content and revision["content"] == common + "-s"
    assert MemoryStore().record_store.list_records() == [old]


def test_page_does_not_bind_a_new_revision_to_an_earlier_record_list(home, monkeypatch):
    store = MemoryStore()
    common = "shared notes " * 40
    store.record_store.add_proposals([
        ({"action": "remember", "kind": "preference", "scope": "global", "summary": "Flags",
          "content": common + "-s"}, []),
    ], model="fixture")
    [first] = memory_overview()["proposals"]
    repository = type(store.record_store)
    read = repository.proposals
    changed = False

    def transition(repo, **kwargs):
        nonlocal changed
        if not changed:
            changed = True
            MemoryStore().remember(kind="preference", summary="Flags", content=common + "-S")
            assert "待确认" in apply("accept", [first["decision"]])
        return read(repo, **kwargs)

    with monkeypatch.context() as concurrent:
        concurrent.setattr(repository, "proposals", transition)
        [shown] = memory_overview()["proposals"]
    [current] = memory_overview()["proposals"]
    assert changed and current["previous"] == common + "-S"
    if shown["decision"] == current["decision"]:
        assert shown["previous"] == current["previous"]
    else:
        assert "已失效" in apply("accept", [shown["decision"]])
    assert [row.content for row in store.record_store.list_records()] == [common + "-S"]


def test_changed_proposal_text_invalidates_an_earlier_choice_even_if_the_action_stays(home):
    store = MemoryStore()
    draft = {"action": "remember", "kind": "preference", "scope": "global",
             "summary": "Format", "content": "Original"}
    [pid] = store.record_store.add_proposals([(draft, [])], model="fixture")
    [before] = memory_overview()["proposals"]
    MemoryStore().record_store.update_pending_proposal(pid, {**draft, "content": "New preference"})
    assert "已失效" in apply("accept", [before["decision"]])
    [after] = memory_overview()["proposals"]
    assert after["content"] == "New preference" and not MemoryStore().record_store.list_records()
    assert "已保存" in apply("accept", [after["decision"]])
    assert [r.content for r in MemoryStore().record_store.list_records()] == ["New preference"]
