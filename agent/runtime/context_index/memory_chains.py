"""Read consolidation provenance without treating an entire archive message as obsolete."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import sqlite3
from time import perf_counter

from ..memory import MemoryStore
from ..memory_records import MemoryRecordRepository, holds_at, instant
from .models import MemoryChainNote
from .record_source import _eligible_metadata, _epoch, _revision, searchable_record
from .sqlite_reader import database_error_category, open_readonly_with_deadline, remaining_read_ms
from .workspace import WorkspaceIdentity

logger = logging.getLogger(__name__)
chain_observer: ContextVar[Callable[[dict[str, int]], None] | None] = ContextVar("memory_chain_observer", default=None)


def enabled() -> bool:
    return os.getenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS") == "on"


@dataclass
class ChainResult:
    notes: dict[int, tuple[MemoryChainNote, ...]] = field(default_factory=dict)
    counts: Counter[str] = field(default_factory=Counter)


def _ineligible(row: sqlite3.Row, workspace: WorkspaceIdentity, cutoff: float) -> str:
    if row["status"] == "forgotten":
        return "forgotten"
    if not _eligible_metadata(row["metadata_json"], workspace.root or None, workspace_key=workspace.key):
        try:
            data = json.loads(row["metadata_json"])
        except (TypeError, ValueError):
            return "invalid_metadata"
        if not isinstance(data, dict):
            return "invalid_metadata"
        if data.get("pinned") is True:
            return "pinned"
        if data.get("conflict_state") == "pending":
            return "conflict_pending"
        return "scope_mismatch"
    if _epoch(row["valid_from"]) > cutoff:
        return "future_valid_from"
    return ""


@dataclass(frozen=True)
class ChainReader:
    memory_path: Path
    archive_path: Path
    workspace: WorkspaceIdentity
    now: datetime

    def resolve(self, message_ids: Iterable[int], budget_ms: int) -> ChainResult:
        ids = tuple(dict.fromkeys(n for n in message_ids if type(n) is int and n > 0))
        if not ids:
            return ChainResult()
        deadline = perf_counter() + budget_ms / 1000
        try:
            keys = {f"archive:{n}": n for n in ids}
            with open_readonly_with_deadline(self.memory_path, remaining_read_ms(deadline), register_window=False) as (
                db,
                _,
            ):
                db.execute("BEGIN")
                roots = db.execute(
                    "SELECT * FROM memory_records WHERE source_message_id <> '' "
                    "AND source_message_id IN (SELECT value FROM json_each(?)) ORDER BY id",
                    (json.dumps(list(keys)),),
                ).fetchall()
                with open_readonly_with_deadline(
                    self.archive_path, remaining_read_ms(deadline), register_window=False
                ) as (archive, _):
                    anchors = {
                        r["id"]: (r["origin"], r["timestamp"])
                        for r in archive.execute(
                            "SELECT m.id, m.timestamp, coalesce(s.source_session_key,s.id) AS origin FROM messages m "
                            "JOIN sessions s ON s.id=m.session_id WHERE m.role='user' AND m.timestamp<=? "
                            "AND m.id IN (SELECT value FROM json_each(?))",
                            (self.now.timestamp(), json.dumps(ids)),
                        )
                    }
                result = self._records(db, roots, keys, anchors, deadline)
                remaining_read_ms(deadline)
                return result
        except FileNotFoundError:
            return ChainResult(counts=Counter({"absent": 1}))
        except (TimeoutError, sqlite3.DatabaseError, OSError, ValueError, TypeError, OverflowError) as exc:
            return ChainResult(counts=Counter({database_error_category(exc): 1}))

    def _records(
        self,
        db: sqlite3.Connection,
        roots: list[sqlite3.Row],
        keys: dict[str, int],
        anchors: dict[int, tuple[str, float]],
        deadline: float,
    ) -> ChainResult:
        result = ChainResult()
        valid = []
        linked: set[int] = set()
        cutoff = self.now.timestamp()
        for root in roots:
            n = keys[root["source_message_id"]]
            if n not in anchors:
                continue
            origin, stamp = anchors[n]
            try:
                created = instant(root["created_at"])
            except (ValueError, OSError, OverflowError):
                created = float("nan")
            if root["source_session_id"] != origin or not stamp <= created <= cutoff:
                result.counts["invalid_origin"] += 1
                continue
            linked.add(n)
            if searchable_record(root, self.workspace, cutoff):
                result.counts["still_valid"] += 1
            else:
                valid.append((n, root))
        result.counts["unlinked"] = len(keys) - len(linked)
        # Read all successors at each depth together, using the supersedes_id index.
        children: dict[str, list[sqlite3.Row]] = defaultdict(list)
        frontier = {r["id"] for _, r in valid}
        seen: set[str] = set()
        for _ in range(33):
            if not frontier:
                break
            remaining_read_ms(deadline)
            seen.update(frontier)
            found = db.execute(
                "SELECT * FROM memory_records WHERE supersedes_id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(frontier)),),
            ).fetchall()
            for row in found:
                children[row["supersedes_id"]].append(row)
            frontier = {row["id"] for row in found if _epoch(row["created_at"]) <= cutoff} - seen
        notes: dict[int, list[tuple[float, MemoryChainNote]]] = defaultdict(list)
        for n, root in valid:
            try:
                stamp, note, reason = self._follow(root, children)
            except (ValueError, OSError, OverflowError):
                stamp, note, reason = 0, None, "broken_chain"
            result.counts[reason] += 1
            if note is not None:
                notes[n].append((stamp, note))
        result.notes = {
            n: tuple(v for _, v in sorted(items, key=lambda x: (-x[0], x[1].memory_id))[:2])
            for n, items in notes.items()
        }
        return result

    def _follow(
        self, root: sqlite3.Row, children: dict[str, list[sqlite3.Row]]
    ) -> tuple[float, MemoryChainNote | None, str]:
        end = root
        cutoff = self.now.timestamp()
        visited = {root["id"]}
        while end["id"] in children:
            if end["status"] == "forgotten":
                return 0, None, "forgotten"
            next_rows = children[end["id"]]
            if len(next_rows) != 1:
                return 0, None, "broken_chain"
            child = next_rows[0]
            if child["id"] in visited or len(visited) > 32:
                return 0, None, "broken_chain"
            if instant(child["created_at"]) > cutoff:
                return 0, None, "future_successor"
            visited.add(child["id"])
            end = child
        reason = _ineligible(end, self.workspace, cutoff)
        if reason:
            return 0, None, reason
        if end is not root and searchable_record(end, self.workspace, cutoff):
            stamp = instant(end["valid_from"])
            date = datetime.fromtimestamp(stamp, self.now.tzinfo).date().isoformat()
            summary = MemoryStore.memory_summary(MemoryRecordRepository._from_row(end))
            return stamp, MemoryChainNote("revised", date, end["id"], summary, _revision(end)), "revised"
        if end["status"] in {"active", "expired"} and end["valid_until"] and not holds_at(end["valid_until"], cutoff):
            stamp = instant(end["valid_until"])
            date = datetime.fromtimestamp(stamp, self.now.tzinfo).date().isoformat()
            return stamp, MemoryChainNote("ended", date, end["id"]), "ended"
        return 0, None, "broken_chain"


def opened_lines(notes: Iterable[MemoryChainNote]) -> list[str]:
    lines = []
    for note in notes:
        change = (f"changed on {note.date}; since then: {note.summary}" if note.change == "revised"
                  else f"applied until {note.date}")
        lines.append(f"↳ A memory saved from this message {change} (#{note.memory_id[:8]}). "
                     "It covers only that memory; earlier times are unaffected.")
    return lines
