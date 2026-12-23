"""Memory surfaces must agree on the user's calendar without rewriting the evidence."""

import asyncio
from datetime import datetime
import json
import time

import pytest

from agent.cli.memory_commands import execute_memory_command
from agent.runtime import memory_proposals as mp, memory_records
from agent.runtime.memory import MemoryStore
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.wiki.read import page_date
from agent.ui.memory_page import memory_overview


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(tmp_path / "memory.db"))
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_EMBEDDING", "off")
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Shanghai")
    return MemoryStore()


@pytest.mark.parametrize("zone,stamp,day", [
    ("Asia/Shanghai", "2024-03-05T16:00:00Z", "2024-03-06"),
    ("America/Los_Angeles", "2024-03-06T07:59:59+00:00", "2024-03-05"),
    ("America/Los_Angeles", "2024-07-06T07:00:00+00:00", "2024-07-06"),
    ("UTC", "2024-01-01T01:00:00+08:00", "2023-12-31"),
    ("America/Los_Angeles", "2024-03-06", "2024-03-06"),
    ("Asia/Shanghai", "2024-03-06T23:30:00", "2024-03-06"),
    ("Pacific/Honolulu", "20240306T123000", "2024-03-06"),
    ("Pacific/Kiritimati", "2024-03-06T12:30:00", "2024-03-06"),
])
def test_memory_and_wiki_share_calendar_day(store, monkeypatch, zone, stamp, day):
    monkeypatch.setenv("AGENT_TIMEZONE", zone)
    monkeypatch.setattr(memory_records, "_now", lambda: stamp)
    record, _ = store.remember(kind="preference", summary="青岚周报格式", valid_from=stamp, last_confirmed_at=stamp)
    registry = ToolRegistry()
    register_memory_tools(registry, store, session_id=lambda: "test")
    assert page_date(record) == day
    assert f"#{record.record_id[:8]} {day} " in store.memory_index()
    for args in ({"action": "list"}, {"action": "search", "query": f"{day} 青岚周报格式"}):
        result = asyncio.run(registry.execute("memory", args))
        assert not result["error"]
        assert any(day in line and record.record_id[:8] in line for line in result["output"].splitlines())
    assert store.record_store.get(record.record_id).valid_from == stamp


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="requires a process-local time zone switch")
def test_date_search_uses_the_system_offset_on_the_day_in_question(store, monkeypatch):
    registry = ToolRegistry()
    register_memory_tools(registry, store, session_id=lambda: "test")
    try:
        with monkeypatch.context() as env:
            env.delenv("AGENT_TIMEZONE")
            env.setenv("TZ", "America/Los_Angeles")
            time.tzset()
            # The same UTC hour falls on different local days in winter and summer.
            for stamp, day in (("2024-01-06T07:30:00Z", "2024-01-05"), ("2024-07-06T07:30:00Z", "2024-07-06")):
                env.setattr(memory_records, "_now", lambda stamp=stamp: stamp)
                record = store.add_record(kind="episode", content="海盐会议", valid_from=stamp, last_confirmed_at=stamp)
                result = asyncio.run(registry.execute("memory", {"action": "search", "query": f"{day} 海盐会议"}))
                assert f"#{record.record_id[:8]} {day}" in result["output"]
    finally:
        time.tzset()


def test_detail_and_desktop_keep_instant_and_date_only_expiry(store, monkeypatch):
    at = "2024-03-05T16:15:00+00:00"
    monkeypatch.setattr(memory_records, "_now", lambda: at)
    record, _ = store.remember(kind="observation", summary="黄昏", valid_from="2024-03-01", valid_until="2099-12-31")
    store.record_store.note_use([record.record_id], now=at)
    text = store.read_memory(record.record_id)
    assert "Saved 2024-03-06T00:15:00+08:00" in text
    assert "until 2099-12-31" in text and "last 2024-03-06" in text
    saved, = memory_overview()["saved"]
    for field in ("created_at", "last_used_at"):
        assert saved[field].startswith("2024-03-06")
        assert datetime.fromisoformat(saved[field]) == datetime.fromisoformat(at)
    assert saved["valid_until"] == "2099-12-31"
    assert store.record_store.get(record.record_id) == record


def test_unreadable_legacy_expiry_is_not_reported_as_open(store):
    record, _ = store.remember(kind="observation", summary="旧记忆")
    with store.record_store._connection() as db:
        db.execute("UPDATE memory_records SET valid_until='invalid' WHERE id=?", (record.record_id,))
    text, error = execute_memory_command(store, ["inspect", record.record_id], session_id="test")
    assert not error and "valid_until: invalid" in text
    assert memory_overview(history=True)["saved"][0]["valid_until"] == "invalid"
    assert record.record_id[:8] not in store.memory_index()


def test_standing_date_matches_latest_review_evidence(store, monkeypatch):
    first, last = "2024-03-05T16:30:00Z", "2024-03-06T16:30:00Z"
    monkeypatch.setattr(memory_records, "_now", lambda: "2024-03-07T16:30:00Z")
    record, _ = store.remember(kind="preference", summary="周报", standing="notes",
                               valid_from=first, last_confirmed_at=last)
    block, _ = store.standing_block("")
    assert f"#{record.record_id[:8]} 2024-03-07" in block
    msg = mp.ArchiveMessage(1, "s", "user", "关于周报", datetime.fromisoformat(last).timestamp(), "")
    payload = json.loads(mp.build_request({record.record_id[:8]: record}, [msg], store)[-1]["content"])
    saved, = payload["saved_memories"]
    assert saved["date"] == "2024-03-06"
    assert saved["confirmed"] == payload["messages"][0]["date"] == "2024-03-07"


def test_old_proposals_prefer_timestamp_and_retain_legacy_date(store):
    refs = [{"at": "2024-03-05T16:30:00Z", "date": "2024-03-05", "text": "更正"},
            {"date": "2024-03-01", "text": "旧记录"}]
    store.record_store.add_proposals([({"action": "remember", "kind": "preference",
                                      "scope": "global", "summary": "更正"}, refs)], model="fixture")
    text = mp.format_proposals(store.record_store.proposals())
    assert "据 03-06" in text and "2024-03-06 you said" in text
    shown, = memory_overview()["proposals"]
    assert [ref["date"] for ref in shown["evidence"]] == ["2024-03-06", "2024-03-01"]
    assert store.record_store.proposals()[0]["evidence"] == refs


@pytest.mark.parametrize("days", [(3, 11), (11, 3)])
def test_accepted_proposal_keeps_save_time_separate_from_evidence_and_search(store, monkeypatch, days):
    monkeypatch.setattr(memory_records, "_now", lambda: "2024-12-19T04:00:00+00:00")
    refs = [{"message_id": day, "session": "source", "role": "user",
             "at": f"2024-12-{day:02d}T04:00:00+00:00"} for day in days]
    data = dict(action="remember", kind="observation", scope="global", summary="Opal", content="Opal", standing="notes")
    store.record_store.add_proposals([(data, refs)], model="fixture")
    [proposal] = store.record_store.proposals()
    mp.accept_proposal(store, proposal)
    [saved] = store.record_store.list_records(status="active")
    registry = ToolRegistry()
    register_memory_tools(registry, store, session_id=lambda: "test")

    def call(action, **args):
        result = asyncio.run(registry.execute("memory", dict(action=action, **args)))
        assert not result["error"]
        return result.get("fresh_output") or result["output"]

    for rendered in (store.memory_index(), store.standing_block()[0], call("list"),
                     call("search", query="2024-12-11 Opal")):
        [line] = [line for line in rendered.splitlines() if saved.record_id[:8] in line]
        assert "2024-12-11" in line and "2024-12-19" not in line
    text = call("read", memory_id=saved.record_id)
    assert "Saved 2024-12-19T12:00:00+08:00" in text
    assert f"2024-12-19T12:00:00+08:00 #{saved.record_id}" in text
    assert f"Latest cited user message: 2024-12-11. First source: session source, message {days[0]}" in text
    assert "Verification date unknown" not in text
    assert store.record_store.get(saved.record_id) == saved
    assert saved.valid_from.startswith("2024-12-03") and saved.last_confirmed_at.startswith("2024-12-11")


def test_source_order_does_not_change_which_memory_fits(store, monkeypatch):
    from agent.runtime import memory

    monkeypatch.setattr(memory_records, "_now", lambda: "2024-05-18T12:00:00Z")
    first, _ = store.remember(kind="preference", summary="New fact", valid_from="2024-05-17",
                              last_confirmed_at="2024-05-17")
    monkeypatch.setattr(memory_records, "_now", lambda: "2024-05-20T12:00:00Z")
    second, _ = store.remember(kind="preference", summary="Old fact", valid_from="2024-05-01",
                               last_confirmed_at="2024-05-19")
    monkeypatch.setattr(memory, "MEMORY_INDEX_CHARS", len(f"- #{first.record_id[:8]} 2024-05-17 preference: New fact"))
    index = store.memory_index()
    assert f"#{first.record_id[:8]} 2024-05-17" in index and second.record_id[:8] not in index
    store.record_store.note_use([second.record_id], now="2024-05-22T12:00:00Z")
    index = store.memory_index()
    assert f"#{second.record_id[:8]} 2024-05-19" in index and first.record_id[:8] not in index


def test_each_revision_shows_its_own_save_day_even_when_restoring_a_past_value(store, monkeypatch):
    def write(day):
        monkeypatch.setattr(memory_records, "_now", lambda: f"2024-12-{day}T04:00:00Z")

    write(10)
    first, _ = store.remember(kind="observation", summary="Opal", valid_from="2024-12-01")
    write(15)
    middle = store.revise(first.record_id, content="Jasper", valid_from="2024-12-02")
    write(19)
    latest = store.revise(middle.record_id, content="Opal", valid_from="2024-12-03",
                          source_session_id="writer", source_message_id="turn-archive:81")
    detail = store.read_memory(latest.record_id)
    assert "Saved during session writer, turn at message 81" in detail and "unknown" not in detail
    for record, day in [(first, 10), (middle, 15), (latest, 19)]:
        stamp = f"2024-12-{day}T12:00:00+08:00"
        assert f"Saved {stamp}" in store.read_memory(record.record_id)
        assert f"{stamp} #{record.record_id}" in detail
    assert [r.record_id for r in store.record_store.list_records(status="active")] == [latest.record_id]


def test_unknown_legacy_save_date_is_never_filled_from_validity(store):
    record, _ = store.remember(kind="preference", summary="旧条目", valid_from="2024-02-01",
                                last_confirmed_at="2024-02-10")
    with store.record_store._connection() as db:
        db.execute("UPDATE memory_records SET created_at='' WHERE id=?", (record.record_id,))
    text = store.read_memory(record.record_id)
    assert "Saved unknown" in text and "Verification date unknown" not in text
    assert "Source unknown" in text and "2024-02-01" not in text
    assert f"#{record.record_id[:8]} 2024-02-10" in store.memory_index()


def test_index_and_overview_order_by_source_instant_across_offsets(store, monkeypatch):
    monkeypatch.setattr(memory_records, "_now", lambda: "2024-05-20T03:00:00Z")
    later, _ = store.remember(kind="preference", summary="Later source", valid_from="2024-05-01",
                              last_confirmed_at="2024-05-17T17:00:00Z")
    monkeypatch.setattr(memory_records, "_now", lambda: "2024-05-21T03:00:00Z")
    earlier, _ = store.remember(kind="preference", summary="Earlier source", valid_from="2024-05-16",
                                last_confirmed_at="2024-05-18T02:00:00+12:00")
    index = store.memory_index()
    assert index.index("2024-05-18 preference: Later source") < index.index("2024-05-17 preference: Earlier source")
    assert "newest first" in index and "revise it if it is out of date" in index
    assert "when a question is about now and a later conversation may have changed it" in index
    visible = memory_overview()["saved"]
    assert [(r["id"], r["created_at"][:10]) for r in visible] == [
        (later.record_id, "2024-05-18"), (earlier.record_id, "2024-05-17")
    ]
    with store.record_store._connection() as db:
        db.execute("UPDATE memory_records SET last_confirmed_at='' WHERE id=?", (later.record_id,))
    assert store.memory_index().index("Earlier source") < store.memory_index().index("Later source")
    assert memory_overview()["saved"][-1]["id"] == later.record_id


def test_list_orders_ordinary_memories_by_displayed_source_not_validity(store, monkeypatch):
    from agent.runtime.tools import memory as tools

    monkeypatch.setattr(tools, "_LIST_PAGE_ENTRIES", 1)
    first, _ = store.remember(kind="preference", summary="First", valid_from="2024-05-01",
                              last_confirmed_at="2024-05-17T17:00:00Z")
    second, _ = store.remember(kind="preference", summary="Second", valid_from="2024-05-16",
                               last_confirmed_at="2024-05-18T02:00:00+12:00")
    registry = ToolRegistry()
    register_memory_tools(registry, store, session_id=lambda: "test")
    for number, (record, day) in enumerate(((first, "2024-05-18"), (second, "2024-05-17")), 1):
        result = asyncio.run(registry.execute("memory", {"action": "list", "page": number}))
        assert not result["error"]
        [line] = [s for s in result["output"].splitlines() if s.startswith("- #")]
        assert record.record_id[:8] in line and day in line


def test_detail_shows_lifecycle_fields_only_when_they_were_recorded(store):
    plain, _ = store.remember(kind="observation", summary="Plain save")
    text = store.read_memory(plain.record_id)
    assert "content: Plain save" in text
    assert not any(label in text for label in ("maturity", "legacy", "evidence=", "conflict="))
    tracked = store.add_record(kind="observation", content="Tracked fact",
                               metadata={"maturity": "stable", "evidence_count": 2, "conflict_state": "resolved"})
    assert "maturity=stable; evidence=2; conflict=resolved" in store.read_memory(tracked.record_id)
