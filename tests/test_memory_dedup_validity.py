"""Exact-duplicate merging uses the same validity rule as retrieval and expiry."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import agent.runtime.memory_consolidation as consolidation
from agent.runtime.memory_consolidation import MemoryConsolidator
from agent.runtime.memory_records import MemoryRecordRepository

SAVED_AT = "2026-11-20T00:00:00+00:00"


def _pair(tmp_path: Path, valid_until: str) -> MemoryRecordRepository:
    repo = MemoryRecordRepository(tmp_path / "memory.db")
    for _ in range(2):
        repo.add(kind="observation", content="周三下午在三号会议室开周会。", valid_until=valid_until)
    with closing(sqlite3.connect(repo.path)) as db, db:
        db.execute(
            "UPDATE memory_records SET created_at=?, last_confirmed_at=?, valid_from=?",
            (SAVED_AT, SAVED_AT, SAVED_AT),
        )
    return repo


@pytest.mark.parametrize(
    ("zone", "valid_until", "now", "merged"),
    [
        ("Asia/Singapore", "2026-12-01", "2026-12-01T04:00:00+00:00", 1),
        ("America/New_York", "2026-12-01", "2026-12-02T02:00:00+00:00", 1),
        ("Asia/Singapore", "2026-12-01T12:00:00-05:00", "2026-12-01T13:00:00+00:00", 1),
        ("Asia/Singapore", "2026-12-01T12:00:00+08:00", "2026-12-01T05:00:00+00:00", 0),
        ("Asia/Singapore", "2026-12-05T00:00:00+00:00", "2026-12-01T05:00:00+00:00", 1),
    ],
    ids=["singapore-date", "new-york-date", "negative-offset", "positive-offset", "utc-control"],
)
def test_duplicates_merge_exactly_while_their_validity_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zone: str, valid_until: str, now: str, merged: int,
):
    monkeypatch.setenv("AGENT_TIMEZONE", zone)
    repo = _pair(tmp_path, valid_until)
    monkeypatch.setattr(consolidation, "_now", lambda: now)

    assert MemoryConsolidator(repo).merge_duplicate_observations() == merged


def test_maintenance_merges_bare_date_duplicates_on_their_last_local_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    repo = _pair(tmp_path, "2026-12-01")
    monkeypatch.setattr(consolidation, "_now", lambda: "2026-12-01T12:00:00+00:00")  # 20:00 in Singapore

    assert MemoryConsolidator(repo).run_all() == {"expired": 0, "merged_observations": 1, "extracted_observations": 0}


def test_maintenance_leaves_an_unreadable_validity_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = _pair(tmp_path, "")
    # Older records may contain text that the current write path rejects.
    with closing(sqlite3.connect(repo.path)) as db, db:
        db.execute("UPDATE memory_records SET valid_until='next week'")
    monkeypatch.setattr(consolidation, "_now", lambda: "2026-12-01T05:00:00+00:00")

    assert MemoryConsolidator(repo).run_all() == {"expired": 0, "merged_observations": 0, "extracted_observations": 0}
    assert [record.status for record in repo.list_records()] == ["active", "active"]
