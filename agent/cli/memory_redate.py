"""Preview or correct the evidence dates of active archived memories."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any

from agent.runtime.memory import MemoryStore, default_memory_path
from agent.runtime.memory_proposals import archived_message_time, evidence_dates, evidence_time
from agent.runtime.memory_records import MemoryRecord, MemoryRecordRepository
from agent.runtime.session_recall import configured_session_recall_path
from agent.runtime.sqlite_snapshot import backup_sqlite, preview_sqlite


@dataclass(frozen=True)
class DateChange:
    record: MemoryRecord
    valid_from: str
    last_confirmed_at: str

    def moved_more_than_a_day(self) -> bool:
        return any(abs(_utc(old) - _utc(new)) > timedelta(days=1) for old, new in (
            (self.record.valid_from, self.valid_from),
            (self.record.last_confirmed_at, self.last_confirmed_at),
        ))


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


EvidenceIndex = dict[tuple[int, str], list[tuple[str, list[dict[str, Any]]]]]


def _accepted_evidence(db: sqlite3.Connection) -> tuple[EvidenceIndex, EvidenceIndex]:
    by_summary: EvidenceIndex = {}
    by_replaced_memory: EvidenceIndex = {}
    for payload_json, evidence_json in db.execute(
        "SELECT payload_json, evidence_json FROM memory_proposals WHERE status = 'accepted'"
    ):
        payload, evidence = json.loads(payload_json), json.loads(evidence_json)
        if not evidence or payload["action"] not in {"remember", "revise"}:
            continue
        first_id = evidence[0].get("message_id")
        if type(first_id) is not int:
            continue
        action = payload["action"]
        summary = payload.get("summary")
        if isinstance(summary, str):
            by_summary.setdefault((first_id, summary), []).append((action, evidence))
        memory_id = payload.get("memory_id")
        if action == "revise" and isinstance(memory_id, str) and memory_id:
            by_replaced_memory.setdefault((first_id, memory_id), []).append((action, evidence))
    return by_summary, by_replaced_memory


def _plan(
    db: sqlite3.Connection, archive: sqlite3.Connection | None,
) -> tuple[list[DateChange], list[MemoryRecord]]:
    db.row_factory = sqlite3.Row
    by_summary, by_replaced_memory = _accepted_evidence(db)
    lookup = partial(archived_message_time, archive) if archive is not None else None
    changes, missing = [], []
    now = datetime.now(timezone.utc)
    for row in db.execute(
        "SELECT * FROM memory_records WHERE status = 'active' AND kind != 'page' AND source_message_id GLOB 'archive:*' ORDER BY id"
    ):
        source = row["source_message_id"].removeprefix("archive:")
        if not source.isascii() or not source.isdecimal():
            continue
        record = MemoryRecordRepository._from_row(row)
        message_id = int(source)
        proposals = by_replaced_memory.get((message_id, record.supersedes_id), []) if record.supersedes_id else []
        if len(proposals) != 1:
            proposals = by_summary.get((message_id, MemoryStore.memory_summary(record)), [])
        if len(proposals) == 1:
            action, evidence = proposals[0]
            times = [evidence_time(ref, lookup) for ref in evidence]
        else:
            action = "remember"
            times = [lookup(message_id) if lookup is not None else None]
        known = [at for at in times if at is not None]
        if not known or len(known) != len(times):
            missing.append(record)
            continue
        # Reconstruct the dates as of the original write. A future archive
        # timestamp must not move forward on every maintenance run.
        start, confirmed = evidence_dates(action, known, now=min(now, _utc(record.created_at)))
        if (_utc(start), _utc(confirmed)) != (_utc(record.valid_from), _utc(record.last_confirmed_at)):
            changes.append(DateChange(record, start, confirmed))
    return changes, missing


def _apply(path: Path, archive: sqlite3.Connection | None) -> tuple[list[DateChange], list[MemoryRecord]]:
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        changes, missing = _plan(db, archive)
        if changes:
            # A separate read connection backs up the committed state while
            # this transaction prevents any other SQLite writer changing it.
            backup = backup_sqlite(path, label="redate")
            print(f"Backup: {backup}", flush=True)
            db.executemany(
                "UPDATE memory_records SET valid_from = ?, last_confirmed_at = ? WHERE id = ?",
                [(change.valid_from, change.last_confirmed_at, change.record.record_id) for change in changes],
            )
    return changes, missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="back up the memory database and write the corrections")
    apply = parser.parse_args(argv).apply
    path = default_memory_path().resolve()
    archive_path = configured_session_recall_path().resolve()
    try:
        with preview_sqlite(archive_path) as archive:
            if apply:
                changes, missing = _apply(path, archive)
            else:
                with preview_sqlite(path) as db:
                    if db is None:
                        raise FileNotFoundError(path)
                    changes, missing = _plan(db, archive)
        print(f"{'Updated' if apply else 'Would update'}: {len(changes)}")
        if not apply:
            for change in changes:
                if change.moved_more_than_a_day():
                    record = change.record
                    print(f"{record.record_id} {MemoryStore.memory_summary(record)} | "
                          f"valid_from {record.valid_from} -> {change.valid_from} | "
                          f"last_confirmed_at {record.last_confirmed_at} -> {change.last_confirmed_at}")
        print(f"Missing evidence: {len(missing)}")
        for record in missing:
            print(f"{record.record_id} {MemoryStore.memory_summary(record)}")
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Memory redate stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
