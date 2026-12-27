"""Semantic candidates revalidated against their canonical, read-only archives."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import time

from . import embedder, semantic_index
from .lexical import LexicalQuery, time_only_recent
from .models import RecommendationCandidate, RetrievalStage, SourceLocator, SourceResult
from .query import QueryPlan
from .query_embedding import current_embedding
from .record_source import _epoch, _record_preview, _revision, record_kind_sql, searchable_record
from .semantic_index import read_snapshot
from .session_source import (
    SessionRecommendationSource, _IncompatibleSchema, _eligible_rows, _validate_schema,
    content_fingerprint, session_revision,
)
from .sqlite_reader import database_error_category, observe_stage, open_readonly, remaining_read_ms, set_plan_window
from .vector_index import default_vectors_db_path, vector_search
from .retrieval_config import RetrievalConfig, resolve_retrieval_config
from .workspace import WorkspaceIdentity
from ..wiki.read import cited_messages


def minimum_similarity() -> float:
    return resolve_retrieval_config(None, os.environ).minimum_similarity


class SemanticReader:
    def __init__(self, session_path: Path, vectors_path: Path | None = None) -> None:
        self.session_path = Path(session_path)
        self.vectors_path = Path(vectors_path) if vectors_path is not None else None

    def ready(self) -> bool:
        return embedder.ready_embedder() is not None and self.vector_path.is_file()

    @property
    def vector_path(self) -> Path:
        return self.vectors_path or default_vectors_db_path()

    def recommend(self, source: str, path: Path, plan: QueryPlan, workspace: WorkspaceIdentity,
                  session_id: str, active: frozenset[str], config: RetrievalConfig | None = None, *,
                  query_vector: Sequence[float] | None = None, deadline: float | None = None,
                  exclude_original: bool = True, pages_only: bool = False) -> SourceResult:
        config = config or resolve_retrieval_config(plan, os.environ)
        stages: list[RetrievalStage] = []
        if pages_only and time_only_recent(plan, LexicalQuery.from_text(plan.query, use_switches=True)):
            return SourceResult("available")
        result = self._recommend(source, path, plan, workspace, session_id, active, stages, config,
                                 query_vector, deadline, exclude_original, pages_only)
        return replace(result, stages=tuple(stages))

    def _recommend(self, source, path, plan, workspace, session_id, active, stages, config: RetrievalConfig,
                   query_vector, deadline, exclude_original, pages_only) -> SourceResult:
        if query_vector is None:
            if not plan.should_recall or not any(char.isalpha() for char in plan.query):
                return SourceResult("disabled")
            if not self.ready():
                return SourceResult("cold")
        vector_scores = None
        try:
            with observe_stage(stages, "snapshot"):
                if deadline is None:
                    rows, matrix, norms = read_snapshot(self.vector_path, source, path, with_norms=True)
                else:
                    rows, matrix, norms = read_snapshot(
                        self.vector_path, source, path, with_norms=True, deadline_ms=remaining_read_ms(deadline),
                        cancelled=lambda: time.perf_counter() >= deadline,
                    )
            if not rows:
                return SourceResult("absent")
            kind_indices: Sequence[int] = range(len(rows))
            if source == "memory":
                # The same snapshot holds both kinds. Keep their populations
                # separate before assigning either vector ranks or fusion scores.
                with open_readonly(path, deadline_ms=60 if deadline is None else remaining_read_ms(deadline)) as db:
                    page_ids = {str(row[0]) for row in db.execute("SELECT id FROM memory_records WHERE kind='page'")}
                kind_indices = [i for i, row in enumerate(rows) if (row[0] in page_ids) == pages_only]
                if not kind_indices:
                    return SourceResult("absent")
                kind_indices = kind_indices[:semantic_index.ARCHIVE_LIMIT]
            encoded = query_vector
            if encoded is None:
                query = current_embedding.get()
                if query is None:
                    return SourceResult("cold")
                with observe_stage(stages, "encode"):
                    encoded, reason = query.result()
                if encoded is None:
                    if reason == "timeout":
                        return SourceResult("timeout", error_category="source_timeout")
                    if reason in {"encode_error", "external_endpoint"}:
                        return SourceResult("error", error_category=reason)
                    return SourceResult(reason)
            if config.fusion == "score":
                vector_scores = {}
            # Drop out-of-bounds vectors before top-k; later canonical checks also
            # reject changed/deleted evidence, and do not spend the result quota.
            indices = [i for i in kind_indices if plan.allows(rows[i][2]) and rows[i][3] <= plan.cutoff]
            if not indices:
                return SourceResult("available", vector_scores=vector_scores)
            with observe_stage(stages, "search"):
                # The ordered filter selects every row on ordinary unbounded
                # recall. Reuse the immutable snapshot instead of copying it.
                if len(indices) != len(rows):
                    matrix, norms = matrix[indices], norms[indices]
                metadata = {rows[i][0]: rows[i][1] for i in indices}
                hits = vector_search(encoded, matrix, list(metadata), k=len(metadata), norms=norms,
                                     include_nonpositive=vector_scores is not None)
                if vector_scores is not None:
                    vector_scores.update((key, (metadata[key], similarity)) for key, similarity in hits)
            times = {rows[i][0]: rows[i][2] for i in indices}
            hits = sorted(((key, score) for key, score in hits if score >= config.minimum_similarity),
                          key=lambda hit: not plan.contains(times[hit[0]]))
            lexical = LexicalQuery.from_text(plan.query, use_switches=True)
            if exclude_original:
                active = active | {content_fingerprint(plan.original)}
            with observe_stage(stages, "validate"):
                if source == "session":
                    candidates = self._sessions(path, hits, metadata, plan, workspace, session_id, active, lexical)
                else:
                    candidates = self._records(path, hits, metadata, plan, workspace, session_id, active, lexical,
                                               deadline=deadline, pages_only=pages_only)
            channel_source = "page" if pages_only else source
            return SourceResult("available", vector_scores=vector_scores, relevance=tuple(
                replace(item, channel_ranks=((f"{channel_source}-vector", rank),))
                for rank, item in enumerate(candidates, 1)
            ))
        except FileNotFoundError:
            return SourceResult("absent")
        except sqlite3.OperationalError as exc:
            # Old activity-only vector DBs have no evidence table yet.
            if "no such table" in str(exc):
                return SourceResult("absent", vector_scores=vector_scores)
            return SourceResult("error", error_category=database_error_category(exc), vector_scores=vector_scores)
        except ImportError as exc:
            return SourceResult("error", error_category=database_error_category(exc), vector_scores=vector_scores)
        except (sqlite3.DatabaseError, _IncompatibleSchema, ValueError, TypeError):
            return SourceResult("error", error_category="database_error", vector_scores=vector_scores)

    @staticmethod
    def _sessions(path, hits, revisions, plan, workspace, session_id, active, lexical):
        reader = SessionRecommendationSource(path)
        candidates = []
        with open_readonly(path, deadline_ms=60) as db:
            set_plan_window(db, plan)
            columns = _validate_schema(db)
            current = reader._resolve_current_session_id(db, session_id, has_source_session_key="source_session_key" in columns) or ""
            current_id = reader._current_message_id(db, current, content_fingerprint(plan.original))
            guards, _ = reader._pool_guards()
            until = time.perf_counter() + 0.06
            for offset in range(0, len(hits), 64):
                if time.perf_counter() >= until:
                    break
                batch = hits[offset:offset + 64]
                sql = reader._base_select("0", columns=columns).format(from_clause="messages m")
                rows = db.execute(sql + " WHERE m.id IN (" + ",".join("?" for _ in batch) + ") "
                                  "AND m.role IN ('user', 'assistant') " + guards,
                                  [key for key, _ in batch]).fetchall()
                canonical = {str(row["id"]): row for row in rows}
                for key, score in batch:
                    row = canonical.get(key)
                    if row is None:
                        continue
                    revision = session_revision(row["session_id"], row["id"], row["role"], row["content"], row["timestamp"])
                    if revision != revisions[key] or not lexical.matches_anchors(str(row["content"])):
                        continue
                    prepared = _eligible_rows([row], workspace, current, current_id, active, relevance=True)
                    for item in reader._candidates(prepared, workspace):
                        candidates.append(replace(item, native_query_rank=-score, revision=revision,
                                                  locator=replace(item.locator, revision=revision)))
                    if len(candidates) >= 12:
                        return candidates
        return candidates

    @staticmethod
    def _records(
        path, hits, revisions, plan, workspace, session_id, active, lexical,
        *, deadline: float | None = None, pages_only: bool = False,
    ):
        del session_id
        candidates = []
        with open_readonly(path, deadline_ms=60 if deadline is None else remaining_read_ms(deadline)) as db:
            until = time.perf_counter() + 0.06 if deadline is None else deadline
            for offset in range(0, len(hits), 64):
                if time.perf_counter() >= until:
                    break
                batch = hits[offset:offset + 64]
                rows = db.execute(f"SELECT * FROM memory_records WHERE {record_kind_sql(pages_only)} AND id IN (" +
                                  ",".join("?" for _ in batch) + ") AND status='active'",
                                  [key for key, _ in batch]).fetchall()
                canonical = {str(row["id"]): row for row in rows}
                for key, score in batch:
                    row = canonical.get(key)
                    if row is None or _revision(row) != revisions[key] or not searchable_record(
                        row, workspace, plan.cutoff, pages_only=pages_only,
                    ):
                        continue
                    timestamp = _epoch(row["last_confirmed_at"])
                    if not plan.allows(timestamp) or _epoch(row["created_at"]) > plan.cutoff:
                        continue
                    content = str(row["content"])
                    if content_fingerprint(content) in active or not lexical.matches_anchors(content):
                        continue
                    page_metadata = json.loads(row["metadata_json"]) if pages_only else None
                    candidates.append(RecommendationCandidate(
                        source="memory", identity=key, description=_record_preview(content, page_metadata),
                        timestamp=timestamp, workspace_tier=1 if workspace.label.casefold() in content.casefold() else 2,
                        native_query_rank=-score, topic_key=str(row["kind"]), trust_label="historical_context",
                        locator=SourceLocator("memory_record", key, revision=revisions[key], wiki_page=pages_only),
                        private_text=content[:6000], revision=revisions[key], available_at=_epoch(row["created_at"]),
                        cited_messages=cited_messages(page_metadata) if page_metadata is not None else (),
                    ))
                    if len(candidates) >= 12:
                        return candidates
        return candidates
