"""Link archived evidence and writing turns to subsequent memory revisions."""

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
from ..session_recall import configured_session_recall_path, turn_receipts
from ..wiki.read import logical_id
from .models import MemoryChainNote, WikiCitationNote
from .record_source import _eligible_metadata, _epoch, _revision, searchable_record
from .sqlite_reader import database_error_category, open_readonly_with_deadline, remaining_read_ms
from .workspace import WorkspaceIdentity

logger = logging.getLogger(__name__)
chain_observer: ContextVar[Callable[[dict[str, int]], None] | None] = ContextVar("memory_chain_observer", default=None)


def enabled_for(value: str | None) -> bool:
    return value != "off"


def enabled() -> bool:
    return enabled_for(os.getenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS"))


def log_source_error(entry: str, exc: Exception) -> None:
    logger.warning("%s memory chain source_error (%s)", entry, type(exc).__name__)


@dataclass
class ChainResult:
    notes: dict[int, tuple[MemoryChainNote, ...]] = field(default_factory=dict)
    counts: Counter[str] = field(default_factory=Counter)
    wiki_pages: dict[int, tuple[WikiCitationNote, ...]] = field(default_factory=dict)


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


def _matches_turn(row: sqlite3.Row, receipt: str | None) -> bool:
    if not receipt:
        return False
    try:
        metadata = json.loads(row["metadata_json"])
    except (TypeError, ValueError, RecursionError):
        return False
    return isinstance(metadata, dict) and metadata.get("turn_receipt") == receipt


@dataclass(frozen=True)
class ChainReader:
    memory_path: Path
    archive_path: Path
    workspace: WorkspaceIdentity
    now: datetime

    def resolve(
        self, message_ids: Iterable[int], budget_ms: int, *, include_wiki: bool = True,
        memory_message_ids: Iterable[int] | None = None,
    ) -> ChainResult:
        ids = tuple(dict.fromkeys(n for n in message_ids if type(n) is int and n > 0))
        if not ids:
            return ChainResult()
        memory_ids = ids if memory_message_ids is None else tuple(
            dict.fromkeys(n for n in memory_message_ids if type(n) is int and n > 0)
        )
        deadline = perf_counter() + budget_ms / 1000
        try:
            keys = {f"archive:{n}": n for n in memory_ids}
            # Context Index can point to a different archive with the same local IDs.
            if memory_ids and self.archive_path.resolve() == configured_session_recall_path().resolve():
                keys.update({f"turn-archive:{n}": n for n in memory_ids})
            with open_readonly_with_deadline(self.memory_path, remaining_read_ms(deadline), register_window=False) as (
                db,
                _,
            ):
                db.execute("BEGIN")
                roots = db.execute(
                    "SELECT * FROM memory_records WHERE kind != 'page' AND source_message_id <> '' "
                    "AND source_message_id IN (SELECT value FROM json_each(?)) ORDER BY id",
                    (json.dumps(list(keys)),),
                ).fetchall() if keys else []
                anchors = {}
                receipts = {}
                if keys:
                    with open_readonly_with_deadline(
                        self.archive_path, remaining_read_ms(deadline), register_window=False
                    ) as (archive, _):
                        archive.execute("BEGIN")
                        anchors = {
                            r["id"]: (r["origin"], r["timestamp"])
                            for r in archive.execute(
                                "SELECT m.id, m.timestamp, coalesce(s.source_session_key,s.id) AS origin FROM messages m "
                                "JOIN sessions s ON s.id=m.session_id WHERE m.role='user' AND m.timestamp<=? "
                                "AND m.id IN (SELECT value FROM json_each(?))",
                                (self.now.timestamp(), json.dumps(memory_ids)),
                            )
                        }
                        # Verify only actual foreground links, in the same snapshot
                        # as the session and time checks. Never backfill missing proof.
                        linked_turns = {keys[r["source_message_id"]] for r in roots
                                        if r["source_message_id"].startswith("turn-archive:")}
                        receipts = turn_receipts(archive, linked_turns.intersection(anchors))
                result = self._records(db, roots, keys, anchors, receipts, deadline) if keys else ChainResult()
                if include_wiki:
                    try:
                        remaining_read_ms(deadline)
                        result.wiki_pages = self._wiki_pages(db, ids, deadline)
                    except (TimeoutError, sqlite3.DatabaseError, OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
                        log_source_error("wiki citation", exc)
                        result.wiki_pages = {}
                        result.counts["source_error"] += 1
                else:
                    remaining_read_ms(deadline)
                return result
        except FileNotFoundError:
            return ChainResult(counts=Counter({"absent": 1}))
        except (TimeoutError, sqlite3.DatabaseError, OSError, ValueError, TypeError, OverflowError) as exc:
            return ChainResult(counts=Counter({database_error_category(exc): 1}))

    def _wiki_pages(
        self, db: sqlite3.Connection, ids: tuple[int, ...], deadline: float,
    ) -> dict[int, tuple[WikiCitationNote, ...]]:
        found: dict[int, list[tuple[float, WikiCitationNote]]] = defaultdict(list)
        cutoff = self.now.timestamp()
        try:
            rows = db.execute(
                "SELECT c.archive_message_id, r.* FROM wiki_citations c "
                "JOIN memory_records r ON r.id=c.page_id "
                "WHERE r.kind='page' AND r.status='active' AND c.archive_message_id IN (SELECT value FROM json_each(?))",
                (json.dumps(ids),),
            )
            for row in rows:
                remaining_read_ms(deadline)
                if searchable_record(row, self.workspace, cutoff, pages_only=True):
                    metadata = json.loads(row["metadata_json"])
                    note = WikiCitationNote(logical_id(metadata), metadata["title"])
                    found[row["archive_message_id"]].append((instant(row["valid_from"]), note))
        except sqlite3.OperationalError as exc:
            if "no such table: wiki_citations" not in str(exc):
                raise
        remaining_read_ms(deadline)
        return {
            mid: tuple(note for _, note in sorted(pages, key=lambda x: (-x[0], int(x[1].page[1:])))[:2])
            for mid, pages in found.items()
        }

    def _records(
        self,
        db: sqlite3.Connection,
        roots: list[sqlite3.Row],
        keys: dict[str, int],
        anchors: dict[int, tuple[str, float]],
        receipts: dict[int, str],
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
            if (root["source_session_id"] != origin or not stamp <= created <= cutoff
                    or (root["source_message_id"].startswith("turn-archive:")
                        and not _matches_turn(root, receipts.get(n)))):
                result.counts["invalid_origin"] += 1
                continue
            linked.add(n)
            if searchable_record(root, self.workspace, cutoff):
                result.counts["still_valid"] += 1
            else:
                valid.append((n, root))
        result.counts["unlinked"] = len(set(keys.values())) - len(linked)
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
                "SELECT * FROM memory_records WHERE kind != 'page' AND supersedes_id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(frontier)),),
            ).fetchall()
            for row in found:
                children[row["supersedes_id"]].append(row)
            frontier = {row["id"] for row in found if _epoch(row["created_at"]) <= cutoff} - seen
        notes: dict[int, dict[str, tuple[float, MemoryChainNote]]] = defaultdict(dict)
        for n, root in valid:
            try:
                stamp, note, reason = self._follow(root, children, keys, receipts.get(n))
            except (ValueError, OSError, OverflowError):
                stamp, note, reason = 0, None, "broken_chain"
            if note is not None:
                if note.memory_id in notes[n]:
                    continue
                notes[n][note.memory_id] = (stamp, note)
            result.counts[reason] += 1
        result.notes = {
            n: tuple(v for _, v in sorted(items.values(), key=lambda x: (-x[0], x[1].memory_id))[:2])
            for n, items in notes.items()
        }
        return result

    def _follow(
        self, root: sqlite3.Row, children: dict[str, list[sqlite3.Row]], keys: dict[str, int], receipt: str | None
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
            if (end["source_session_id"] == root["source_session_id"]
                    and keys.get(end["source_message_id"]) == keys[root["source_message_id"]]
                    and (not end["source_message_id"].startswith("turn-archive:") or _matches_turn(end, receipt))):
                return 0, None, "same_turn"
            stamp = instant(end["valid_from"])
            date = datetime.fromtimestamp(stamp, self.now.tzinfo).date().isoformat()
            summary = MemoryStore.memory_summary(MemoryRecordRepository._from_row(end))
            return stamp, MemoryChainNote(
                "revised", date, end["id"], summary, _revision(end),
                saved_in_turn=root["source_message_id"].startswith("turn-archive:"),
            ), "revised"
        if end["status"] in {"active", "expired"} and end["valid_until"] and not holds_at(end["valid_until"], cutoff):
            return 0, None, "ended"
        return 0, None, "broken_chain"


def opened_lines(notes: Iterable[MemoryChainNote], pages: Iterable[WikiCitationNote] = ()) -> list[str]:
    return [
        f"↳ A memory {note.link_description} changed on {note.date}; since then: {note.summary} (#{note.memory_id[:8]}). "
        "It covers only that memory; earlier times are unaffected."
        for note in notes
    ] + [f"↳ In wiki page #{note.page} 「{note.title}」." for note in pages]
