import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier

import pytest

from agent.runtime import memory
from agent.runtime.memory import MemoryStore


@pytest.fixture
def store(tmp_path):
    return MemoryStore(tmp_path / "memory.db")


def test_budget_keeps_all_migrated_records_in_a_42_record_section(store):
    expected, migrated, omitted = set(), set(), set()
    lengths = iter([114] * 32 + [132] * 7 + [202] * 3)
    for group, count in (("critical", 3), ("about_user", 20), ("notes", 19)):
        for i in range(count):
            tail = group == "notes" and i >= 16
            meta = {"standing": group}
            if group == "notes" and i < 13:
                meta["migrated_from"] = "MEMORY.md"
            if group == "about_user" and i < 14:
                meta["migrated_from"] = "USER.md"
            record = store.add_record(
                kind="user_fact",
                content=f"{group}-{i}".ljust(next(lengths), "."),
                last_confirmed_at=(date(2026, 11, 30) - timedelta(days=i)).isoformat(),
                metadata=meta,
            )
            (omitted if tail else expected).add(record.record_id)
            if "migrated_from" in meta:
                migrated.add(record.record_id)
    text, shown = store.standing_block()
    assert sum(len(r.content) for r in store.standing_candidates({""})) == 5178
    assert len(shown) == 39 and shown == expected
    assert len(migrated) == 27 and migrated <= shown
    assert len(omitted) == 3 and "(3 more standing memories did not fit;" in text
    assert len(text) <= memory.STANDING_SECTION_CHARS


@pytest.mark.parametrize(
    ("full_view", "target_project", "group"),
    [
        ("", "", "about_user"),
        ("current", "", "notes"),
        ("other", "other", "about_user"),
    ],
)
def test_promotion_cannot_displace_existing_records_in_any_required_view(
    store, monkeypatch, full_view, target_project, group
):
    monkeypatch.setattr(memory, "current_workspace_key", lambda: "current")
    existing, _ = store.remember(
        kind="observation",
        summary="Protected long-term note",
        content="P" * 180,
        scope="project" if full_view else "global",
        workspace_key=full_view,
        standing="notes",
    )
    target, _ = store.remember(
        kind="preference",
        summary="New lasting preference",
        scope="project" if target_project else "global",
        workspace_key=target_project,
    )
    block, shown = store.standing_block(full_view)
    assert shown == {existing.record_id}
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", len(block))
    marker = store.record_store.meta("standing_last_change")
    events = []
    store.on_change = events.append
    with pytest.raises(memory.StandingSectionFull):
        store.set_standing(target.record_id, group, source="user")
    assert store.record_store.get(target.record_id) == target
    assert store.record_store.meta("standing_last_change") == marker and not events
    assert store.standing_block(full_view) == (block, shown)
    if full_view == "current":
        remote, _ = store.remember(
            kind="preference",
            summary="Only in another project",
            scope="project",
            workspace_key="other",
            standing="notes",
        )
        assert remote.metadata["standing"] == "notes" and store.standing_block(full_view) == (block, shown)


def test_existing_overflow_blocks_even_a_regroup_that_would_fit(store, monkeypatch):
    one, _ = store.remember(kind="observation", summary="First fixture", standing="notes")
    two, _ = store.remember(kind="observation", summary="Second fixture", standing="notes")
    size = len(store.standing_block()[0])
    store.set_standing(one.record_id, "about_user", source="user")
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", size)
    assert len(store.standing_block()[1]) < 2
    with pytest.raises(memory.StandingSectionFull):
        store.set_standing(one.record_id, "notes", source="user")
    assert store.set_standing(one.record_id, "critical", source="user").metadata["standing"] == "critical"
    with pytest.raises(memory.StandingSectionFull):
        store.set_standing(one.record_id, "notes", source="user")
    assert "standing" not in store.set_standing(two.record_id, None, source="user").metadata
    assert store.set_standing(one.record_id, "about_user", source="user").metadata["standing"] == "about_user"


def test_oversized_critical_section_blocks_optional_promotion_in_other_view(store, monkeypatch):
    monkeypatch.setattr(memory, "current_workspace_key", lambda: "current")
    keep, _ = store.remember(
        kind="user_fact",
        summary="Keep visible",
        content="C" * 300,
        scope="project",
        workspace_key="current",
        standing="critical",
    )
    target, _ = store.remember(kind="preference", summary="Short remote fact", scope="project", workspace_key="other")
    block, shown = store.standing_block("current")
    assert shown == {keep.record_id}
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", len(block) - 1)
    assert store.standing_block("current") == (block, shown)
    with pytest.raises(memory.StandingSectionFull):
        store.set_standing(target.record_id, "notes", source="user")
    assert store.set_standing(target.record_id, "critical", source="user").metadata["standing"] == "critical"


def test_full_section_saves_unmarked_and_preserves_duplicates(store, monkeypatch, caplog):
    store.remember(kind="user_fact", summary="First fact", standing="critical")
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", len(store.standing_block()[0]))
    marker = store.record_store.meta("standing_last_change")
    events = []
    store.on_change = events.append
    caplog.clear()  # an INFO level left by an earlier test would also capture the setup promotion above
    with caplog.at_level(logging.INFO, logger=memory.__name__):
        record, created = store.remember(
            kind="preference",
            summary="Private summary",
            content="Private full text",
            standing="notes",
            standing_source="user",
        )
        assert created and not record.metadata.get("standing") and not record.metadata.get("lifecycle_events")
        duplicate, created = store.remember(
            kind="preference", summary="Private summary", content=record.content, standing="about_user"
        )
    assert duplicate == record and not created
    assert [event["event"] for event in events] == ["saved"] and store.record_store.meta(
        "standing_last_change"
    ) == marker
    assert caplog.messages == [
        f"Standing memory not set (section full): #{record.record_id[:8]} -> {group}"
        for group in ("notes", "about_user")
    ]
    assert store.record_store.get(record.record_id).content == "Private full text"


def test_duplicate_promotion_uses_requested_source(store):
    record, _ = store.remember(kind="user_fact", summary="Existing user preference")
    promoted, created = store.remember(
        kind="user_fact", summary=record.content, standing="about_user", standing_source="consolidation"
    )
    assert not created and promoted.record_id == record.record_id
    assert promoted.metadata["lifecycle_events"][-1]["source"] == "consolidation"


def test_migrated_add_core_refuses_before_saving(store, monkeypatch):
    store.migrate_core(apply=True)
    added = store.add_core("memory", "Keep this note in view")
    text, shown = store.standing_block()
    assert shown == {added["record_id"]}
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", len(text))
    records = store.record_store.list_records()
    marker = store.record_store.meta("standing_last_change")
    events = []
    store.on_change = events.append
    with pytest.raises(ValueError) as error:
        store.add_core("user", "A new lasting profile")
    assert str(error.value) == (
        f"The standing section is full ({len(text)}/{memory.STANDING_SECTION_CHARS} chars); "
        "remove or merge standing memories first"
    )
    assert store.record_store.list_records() == records and store.record_store.meta("standing_last_change") == marker
    assert store.standing_block() == (text, shown) and not events


@pytest.mark.parametrize("strict", [False, True], ids=["remember", "migrated-add-core"])
def test_two_stores_cannot_claim_the_same_remaining_space(store, monkeypatch, strict):
    store.migrate_core(apply=True)
    sample = store.add_core("memory", "Sample".ljust(100, "."))
    capacity = len(store.standing_block()[0])
    assert store.remove_core(sample["record_id"])
    monkeypatch.setattr(memory, "STANDING_SECTION_CHARS", capacity)
    second = MemoryStore(store.path, core_dir=store.core_dir)
    start = Barrier(2)

    def save(writer, name):
        start.wait(timeout=5)
        content = name.ljust(100, ".")
        if strict:
            try:
                writer.add_core("memory", content)
            except ValueError as error:
                assert "The standing section is full" in str(error)
                return False
            return True
        record, created = writer.remember(kind="observation", summary=name, content=content, standing="notes")
        assert created
        return record.metadata.get("standing") == "notes"

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(save, (store, second), ("First", "Second")))
    assert sorted(results) == [False, True]
    active = store.record_store.list_records(status="active")
    assert len(active) == (1 if strict else 2)
    assert store.standing_block()[1] == {r.record_id for r in active if r.metadata.get("standing") == "notes"}
