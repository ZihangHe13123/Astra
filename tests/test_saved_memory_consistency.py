"""Check complete, live memory selection through the tool, prompt and desktop projections."""
from datetime import datetime, timedelta, timezone

import pytest

from agent.runtime.memory import MemoryStore
from agent.runtime.memory_consolidation import MemoryConsolidator
from agent.ui.memory_page import memory_overview
from test_saved_memories import _call, _setup


@pytest.mark.parametrize("standing", [None, "critical"])
@pytest.mark.parametrize("new_text", ["JSON Lines", ""])
def test_different_body_under_same_summary_does_not_change_a_saved_record(tmp_path, standing, new_text):
    store, registry, changes, history = _setup(tmp_path)
    old, _ = store.remember(kind="preference", summary="Delivery format", content="CSV", standing="notes")
    history.append({"role": "tool", "_outside_content": "fixture"})
    cards = []

    async def approve(card):
        cards.append(card)
        return "once"

    registry.set_approval_handler(approve)
    changes.clear()
    response = _call(registry, action="remember", kind="preference", summary="Delivery format",
                     **({"content": new_text} if new_text else {}), **({"standing": standing} if standing else {}))
    assert len(cards) == 1 and cards[0]["target"] == (new_text or "Delivery format")
    assert "revise" in response["error"] and old.record_id[:8] in response["error"]
    assert not changes
    reopened = MemoryStore(store.path)
    assert reopened.record_store.list_records() == [old]
    assert "CSV" in reopened.standing_block()[0]


def test_migrated_core_reuses_only_the_matching_full_entry(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    store.migrate_core(apply=True)
    prefix = "Delivery format " + "x" * 160
    first, second = (store.add_core("memory", prefix + ending) for ending in (" CSV", " JSON Lines"))
    assert first["record_id"] != second["record_id"]
    reopened = MemoryStore(store.path)
    assert reopened.add_core("memory", second["content"]) == second
    assert {row["content"] for row in reopened.list_core("memory")} == {first["content"], second["content"]}


def test_confirmation_cannot_promote_another_option_differing_only_in_case(tmp_path):
    store, registry, changes, history = _setup(tmp_path)
    old, _ = store.remember(kind="preference", summary="Report option", content="For reports use -S", standing="notes")
    history.append({"role": "tool", "_outside_content": "fixture"})
    cards = []

    async def approve(card):
        cards.append(card)
        return "once"

    registry.set_approval_handler(approve)
    changes.clear()
    response = _call(registry, action="remember", kind="preference", summary="REPORT OPTION",
                     content="For reports use -s", standing="critical")
    assert [card["target"] for card in cards] == ["For reports use -s"]
    assert "revise" in response["error"] and not changes
    assert MemoryStore(store.path).record_store.list_records() == [old]


def test_migrated_core_preserves_case_sensitive_options(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    store.migrate_core(apply=True)
    one, two = (store.add_core("memory", "For reports use " + flag) for flag in ("-s", "-S"))
    assert one["record_id"] != two["record_id"]
    assert MemoryStore(store.path).add_core("memory", "For  reports use -S") == two


def test_match_prefers_the_body_over_an_older_summary_collision(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    old, _ = store.remember(kind="preference", summary="Reports", content="Weekly reports")
    exact, _ = store.remember(kind="preference", summary="Daily", content="Daily reports")
    matched, created = store.remember(kind="preference", summary="Reports", content=exact.content, standing="notes")
    assert not created and matched.record_id == exact.record_id
    assert matched.metadata["standing"] == "notes" and store.record_store.get(old.record_id) == old


def test_selection_dedup_and_timeline_cover_records_on_both_sides_of_old_limits(tmp_path, monkeypatch):
    store, registry, _, _ = _setup(tmp_path)
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(store.path))
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "lexical")
    previous = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()

    def unrelated(count):
        with store.transaction():
            for n in range(count):
                store.add_record(kind="observation", content=f"Other project fixture {n}", last_confirmed_at=previous,
                                 metadata={"scope": "project", "workspace_key": "repo-b"})

    unrelated(999)
    args = dict(action="remember", kind="preference", scope="project")
    targets = ["Quartz reports", "Moonpie reports"]
    for title in targets:
        assert "Saved memory" in _call(registry, **args, summary=title)["output"]
    for title in targets:
        assert title in store.format_core_prompt("repo-a") and title not in store.format_core_prompt("repo-b")
        assert title in _call(registry, action="list")["output"]
        assert title in _call(registry, action="search", query=title)["output"]
        assert "Already saved" in _call(registry, **args, summary=title)["output"]
    unrelated(3998)
    old, _ = store.remember(kind="preference", summary="Earlier entry")
    newest = store.revise(old.record_id, content="Updated entry")
    reopened = MemoryStore(store.path)
    assert "Saved memories: 3 active" in reopened.status("s")
    assert len(reopened.record_store.list_records(limit=None)) == 5001
    for record in (old, newest):
        timeline = reopened.memory_timeline(record.record_id)
        assert old.content in timeline and newest.content in timeline
    assert memory_overview()["saved"][0]["id"] == newest.record_id
    assert {r["id"] for r in memory_overview(history=True)["saved"]} >= {old.record_id, newest.record_id}


def test_an_expired_record_no_longer_blocks_a_fresh_save_before_maintenance(tmp_path, monkeypatch):
    store, registry, _, _ = _setup(tmp_path)
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(store.path))
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "lexical")
    args = dict(action="remember", kind="observation", summary="Moonpie display format")
    assert not _call(registry, **args, valid_until="2000-01-01")["error"]
    [expired] = store.record_store.list_records()
    assert "Saved memory" in _call(registry, **args, valid_until="2099-12-31")["output"]
    assert "Already saved" in _call(registry, **args, valid_until="2099-12-31")["output"]
    [saved] = memory_overview()["saved"]
    assert saved["id"] != expired.record_id
    assert saved["id"][:8] in store.memory_index()
    assert args["summary"] in _call(registry, action="search", query="Moonpie")["output"]
    assert args["summary"] in _call(registry, action="list")["output"]
    assert MemoryConsolidator(store.record_store).expire_stale() == 1
    assert [r.record_id for r in store.record_store.list_records(status="active")] == [saved["id"]]


def test_repository_filters_scope_and_expiry_before_applying_a_limit(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    store.remember(kind="preference", summary="Other", scope="project", workspace_key="other")
    store.remember(kind="preference", summary="Expired", valid_until="2000-01-01")
    here, _ = store.remember(kind="preference", summary="Here", scope="project", workspace_key="here")
    common, _ = store.remember(kind="preference", summary="Everywhere")
    now = datetime.now(timezone.utc).timestamp()
    repo = store.record_store
    assert repo.list_records(status="active", limit=1, workspace_key="here", valid_at=now) == [here]
    assert repo.list_records(status="active", limit=1, workspace_key="", valid_at=now) == [common]


@pytest.mark.parametrize("core_only", [False, True])
def test_standing_and_index_share_one_revision_snapshot(tmp_path, monkeypatch, core_only):
    reader = MemoryStore(tmp_path / "memory.db")
    writer = MemoryStore(reader.path)
    previous, _ = reader.remember(kind="preference", summary="Use indigo", standing="notes",
                                  scope="project", workspace_key="here")
    ordinary, _ = reader.remember(kind="preference", summary="Keep footnotes")
    reader.remember(kind="preference", summary="Other project", scope="project", workspace_key="there")
    captured = reader.record_store.list_records
    revisions = []

    def revise_after_read(**kwargs):
        records = captured(**kwargs)
        if not revisions and any(record.record_id == previous.record_id for record in records):
            revisions.append(writer.revise(previous.record_id, content="Use vermilion"))
        return records

    monkeypatch.setattr(reader.record_store, "list_records", revise_after_read)

    def prompt():
        return reader.format_core_prompt("here") if core_only else reader.format_prompt("s", "here")

    first = prompt()
    revised, = revisions
    second = prompt()
    for body, current, absent in ((first, previous, revised), (second, revised, previous)):
        standing, index = body.split("<memory-index>")
        assert current.content in standing and current.record_id[:8] not in index
        assert absent.content not in body and absent.record_id[:8] not in body
        assert ordinary.record_id[:8] in index and "Other project" not in body
