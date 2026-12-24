"""Read Astra's own structured SQLite memories without provider/network calls."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from ..activity_store import _redact_text
from ..learning_scope import learning_scope_matches
from ..memory_records import MemoryRecordRepository, holds_at, instant
from ..wiki.read import check_readable_page, cited_messages, format_page, outside_label

from .models import EvidenceResult, RecommendationCandidate, SourceLocator, SourceResult
from .lexical import LexicalQuery, idf_enabled, time_only_recent
from .query import QueryPlan
from .session_source import content_fingerprint
from .sqlite_reader import database_error_category, open_readonly, open_readonly_with_deadline, remaining_read_ms
from .workspace import WorkspaceIdentity


_IN_IDS = "id IN (SELECT value FROM json_each(?))"


def record_kind_sql(pages_only: bool) -> str:
    return "kind = 'page'" if pages_only else "kind != 'page'"


def has_active_pages(path: Path) -> bool:
    """Avoid starting page retrieval lanes on an archive with no active pages."""
    try:
        with open_readonly(path) as db:
            return db.execute("SELECT 1 FROM memory_records WHERE kind='page' AND status='active' LIMIT 1").fetchone() is not None
    except (OSError, sqlite3.DatabaseError):
        return False


def _epoch(value: str) -> float:
    try:
        return instant(str(value))
    except (ValueError, OSError, OverflowError):
        return 0.0


def _revision(row: sqlite3.Row) -> str:
    fields = ("content", "kind", "status", "created_at", "last_confirmed_at", "valid_from", "valid_until", "metadata_json")
    return hashlib.sha256(json.dumps([row[name] for name in fields], ensure_ascii=False).encode()).hexdigest()


def _eligible_metadata(raw: str, workspace: str | None = None, *, respect_scope: bool = True,
                       workspace_key: str = "", page_record_id: str | None = None) -> bool:
    try:
        metadata = json.loads(raw)
    except (TypeError, ValueError):
        metadata = None
    return (
        (page_record_id is None or check_readable_page(page_record_id, metadata))
        and isinstance(metadata, dict)
        and metadata.get("pinned") is not True
        and metadata.get("conflict_state") != "pending"
        and (not respect_scope or (
            learning_scope_matches(metadata, workspace)
            # A saved memory scoped to a project belongs to that checkout only.
            and (metadata.get("scope") != "project"
                 or (bool(workspace_key) and metadata.get("workspace_key") == workspace_key))))
    )


def _record_preview(content: str, page_metadata: dict | None) -> str:
    text = content if page_metadata is None else f"{page_metadata['title']} · {page_metadata['summary']}"
    return " ".join(_redact_text(text).split())[:240]


def searchable_record(row: sqlite3.Row, workspace: WorkspaceIdentity, cutoff: float, *, pages_only: bool = False) -> bool:
    """Check a canonical record's eligibility at the time it is being used."""
    return (
        (row["kind"] == "page") == pages_only and row["status"] == "active"
        and _eligible_metadata(row["metadata_json"], workspace.root or None, workspace_key=workspace.key,
                               page_record_id=str(row["id"]) if pages_only else None)
        and _epoch(row["valid_from"]) <= cutoff
        and holds_at(row["valid_until"], cutoff)
    )


def _eligible_ids(
    db: sqlite3.Connection, plan: QueryPlan, workspace: WorkspaceIdentity, deadline: float,
    *, recent: bool, idf_active: frozenset[str], pages_only: bool = False,
) -> tuple[list[str], list[str], list[str]]:
    """Eligible ids, those that weigh the query's terms, and those from the plan's window."""
    # Fetch one aggregate: stepping a cursor or calling a Python SQL function
    # for every record makes concurrent readers contend for the interpreter.
    columns = "id, created_at, last_confirmed_at, valid_from, valid_until, metadata_json"
    if idf_active:
        columns += ", content"
    packed = db.execute(f"SELECT json_group_array(json_array({columns})) FROM memory_records "
                        f"WHERE status = 'active' AND {record_kind_sql(pages_only)}").fetchone()[0]
    ids: list[str] = []
    idf_ids: list[str] = []
    window_ids: list[str] = []
    dated: list[tuple[float, str]] = []
    for index, row in enumerate(json.loads(packed)):
        if index % 256 == 0:
            remaining_read_ms(deadline)
        key, created, confirmed, valid_from, valid_until, metadata = row[:6]
        timestamp = _epoch(confirmed)
        in_window = plan.contains(timestamp)
        if not (_epoch(created) <= plan.cutoff and (in_window if recent else plan.allows(timestamp))
                and _epoch(valid_from) <= plan.cutoff and holds_at(valid_until, plan.cutoff)
                and _eligible_metadata(metadata, workspace.root or None, workspace_key=workspace.key,
                                       page_record_id=key if pages_only else None)):
            continue
        if recent:
            dated.append((-timestamp, key))
        else:
            ids.append(key)
            if in_window:
                window_ids.append(key)
            if idf_active and content_fingerprint(row[6]) not in idf_active:
                idf_ids.append(key)
    if recent:
        dated.sort()
        ids = [key for _, key in dated[:40]]
    remaining_read_ms(deadline)
    return ids, idf_ids if idf_active else ids, window_ids


class RecordSource:
    """Request-scoped records with canonical version checks for evidence opens."""

    def __init__(
        self, path: Path, *, deadline_ms: int = 75, pages_only: bool = False, archive_path: Path | None = None,
    ):
        """``deadline_ms`` bounds one read; a search the model asked for can afford longer than a turn's recall."""
        self.path = path
        self.deadline_ms = deadline_ms
        self.pages_only = pages_only
        self.archive_path = archive_path
        self._versions: dict[str, str] = {}
        self._workspace: str | None = None
        self._workspace_key = ""
        self._idf: tuple[tuple[QueryPlan, WorkspaceIdentity, frozenset[str], LexicalQuery], LexicalQuery] | None = None

    def recommend(self, plan: QueryPlan, workspace: WorkspaceIdentity, active: frozenset[str], *,
                  minimum: int | None = None) -> SourceResult:
        """``minimum`` lowers how many query terms a record must contain, for a search the model asked for."""
        self._workspace = workspace.root or None
        self._workspace_key = workspace.key
        lexical = LexicalQuery.from_text(plan.query, use_switches=True)
        recent = time_only_recent(plan, lexical)
        if not plan.should_recall or not (lexical.terms or recent) or (recent and self.pages_only):
            return SourceResult("available")
        try:
            with open_readonly_with_deadline(self.path, self.deadline_ms, register_window=False) as (db, deadline):
                db.execute("BEGIN")
                use_idf = not recent and idf_enabled()
                ids, idf_ids, window_ids = _eligible_ids(db, plan, workspace, deadline, recent=recent,
                                                         idf_active=active if use_idf else frozenset(),
                                                         pages_only=self.pages_only)
                packed_ids = json.dumps(ids)
                if recent:
                    rows = db.execute(
                        "SELECT r.*, 0 AS query_coverage FROM json_each(?) AS ids "
                        "JOIN memory_records AS r ON r.id = ids.value AND r.kind != 'page' ORDER BY ids.key",
                        (packed_ids,),
                    ).fetchall()
                else:
                    if use_idf:
                        # A tool's one-term fallback uses the same request and population.
                        key = (plan, workspace, active, lexical)
                        if minimum is not None and self._idf is not None and self._idf[0] == key:
                            lexical = self._idf[1]
                        else:
                            population = json.dumps(idf_ids) if active else packed_ids
                            lexical = lexical.with_idf(db, "memory_records", "content", _IN_IDS, (population,))
                            self._idf = (key, lexical)
                    mask, params = lexical.mask_sql("content")
                    anchors, anchor_params = lexical.anchor_sql("content")
                    rows = db.execute(
                        f"""WITH matched AS MATERIALIZED (
                            SELECT *, ({mask}) AS query_match_mask FROM memory_records
                            WHERE {record_kind_sql(self.pages_only)} AND {_IN_IDS}
                            AND ({anchors}) AND query_match_mask != 0)
                            SELECT *, ({lexical.coverage_sql('query_match_mask')}) AS query_coverage
                            FROM matched WHERE ({lexical.count_sql('query_match_mask')}) >= ?
                            ORDER BY {_IN_IDS} DESC, query_coverage DESC, salience DESC, last_confirmed_at DESC, id ASC
                            LIMIT 40""",
                        (*params, packed_ids, *anchor_params, lexical.minimum if minimum is None else minimum,
                         json.dumps(window_ids if len(window_ids) < len(ids) else [])),
                    ).fetchall()
            candidates = []
            for row in rows:
                content = str(row["content"])
                if content_fingerprint(content) in active:
                    continue
                timestamp = _epoch(row["last_confirmed_at"])
                if not plan.allows(timestamp):
                    continue
                key = str(row["id"])
                revision = _revision(row)
                page_metadata = json.loads(row["metadata_json"]) if self.pages_only else None
                self._versions[key] = revision
                candidates.append(
                    RecommendationCandidate(
                        source="memory",
                        identity=key,
                        description=_record_preview(content, page_metadata),
                        timestamp=timestamp,
                        workspace_tier=1 if workspace.label.casefold() in content.casefold() else 2,
                        native_query_rank=-float(row["query_coverage"]),
                        topic_key=str(row["kind"]),
                        trust_label="historical_context",
                        locator=SourceLocator("memory_record", key, revision=revision if self.pages_only else "",
                                              wiki_page=self.pages_only),
                        private_text=content[:6000],
                        revision=revision,
                        available_at=_epoch(row["created_at"]),
                        cited_messages=cited_messages(page_metadata) if page_metadata is not None else (),
                    )
                )
            candidates.sort(key=lambda item: (not plan.contains(item.timestamp), item.native_query_rank,
                                              -item.timestamp, item.identity))
            ranked = tuple(candidates[:12])
            if recent:
                return SourceResult("available", recency=ranked)
            return SourceResult("available", relevance=ranked, lexical=lexical if lexical.idf_positions else None)
        except FileNotFoundError:
            return SourceResult("absent")
        except sqlite3.DatabaseError as exc:
            return SourceResult("error", error_category=database_error_category(exc))

    def open(self, locator: SourceLocator, window: int, plan: QueryPlan | None = None) -> EvidenceResult:
        empty = EvidenceResult("memory", "historical_context", "Astra memory unavailable", ())
        expected = locator.revision or self._versions.get(locator.primary)
        if locator.kind != "memory_record" or not expected:
            return empty
        pages_only = locator.wiki_page or self.pages_only
        try:
            with open_readonly(self.path, self.deadline_ms) as db:
                row = db.execute(
                    f"SELECT * FROM memory_records WHERE id = ? AND status = 'active' AND {record_kind_sql(pages_only)}",
                    (locator.primary,),
                ).fetchone()
            if (
                row is None
                or _revision(row) != expected
                or not _eligible_metadata(row["metadata_json"], self._workspace, workspace_key=self._workspace_key,
                                          page_record_id=locator.primary if pages_only else None)
            ):
                return empty
            if pages_only:
                if plan is not None and not holds_at(row["valid_until"], plan.cutoff):
                    return empty
                record = MemoryRecordRepository._from_row(row)
                return EvidenceResult("memory", "historical_context", "Astra wiki page",
                                      (format_page(record, self.archive_path)[:6000],), record.record_id,
                                      outside_label(record.metadata))
            return EvidenceResult(
                "memory", "historical_context", "Astra " + str(row["kind"]), (_redact_text(str(row["content"]))[:6000],)
            )
        except (FileNotFoundError, sqlite3.DatabaseError):
            return empty
