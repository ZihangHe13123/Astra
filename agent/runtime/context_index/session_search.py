"""Explicit ranked conversation search over the archive and its local vector index."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, replace
import os
from pathlib import Path
import sqlite3
from threading import Thread
from time import perf_counter

from . import embedder, semantic_index
from .lexical import LexicalQuery
from .models import RecommendationCandidate, SourceResult
from .query import QueryPlan
from .query_embedding import encode_search_query
from .retrieval_config import Fusion, RetrievalConfig, apply_retrieval_overrides
from .selection import fuse_candidates, fusion_path, merge_source_hits, score_candidate
from .semantic_reader import SemanticReader
from .session_source import SessionRecommendationSource, _IncompatibleSchema, _prepare_rows, _validate_schema
from .sqlite_reader import ReadDeadlineExceeded, database_error_category, open_readonly, remaining_read_ms, set_plan_window
from .workspace import WorkspaceIdentity

PREFIX = "ASTRA_SESSION_SEARCH_"
_DEFAULT = RetrievalConfig("session_search", 0.60, "rrf", 0.7, 0.0)
DEADLINE_MS = 2000
POOL_LIMIT = 60


@dataclass(frozen=True)
class VectorRead:
    result: SourceResult
    reason: str = ""
    latency_ms: float = 0.0
    scanned: int = 0
    complete: bool | None = None
    coverage_start: float | None = None
    incomplete_coverage: bool = False
    kept: int = 0


@dataclass(frozen=True)
class SessionLookup:
    mode: str
    config: RetrievalConfig
    lexical: SourceResult
    lexical_ms: float
    pool_size: int
    relaxed: bool
    vector: VectorRead
    ranked: tuple[RecommendationCandidate, ...]
    fusion: Fusion | None

    @property
    def lower_bound(self) -> bool:
        return (self.pool_size >= POOL_LIMIT or self.vector.kept >= POOL_LIMIT
                or self.vector.complete is False or self.vector.incomplete_coverage)

    @property
    def meaning_ids(self) -> tuple[int, ...]:
        """Final archive IDs with a revalidated vector vote, in result order."""
        return tuple(item.locator.secondary for item in self.ranked
                     if any(channel == "session-vector" for channel, _ in item.channel_ranks))

    @property
    def meaning_hits(self) -> int:
        return len(self.meaning_ids)


session_search_observer: ContextVar[Callable[[SessionLookup], None] | None] = ContextVar(
    "session_search_observer", default=None,
)


def _validate_sessions(
    path: Path, scan: semantic_index.SessionVectorScan, plan: QueryPlan, workspace: WorkspaceIdentity,
    lexical: LexicalQuery, source_type: str, hide: frozenset[int], deadline: float,
) -> tuple[tuple[RecommendationCandidate, ...], float | None]:
    reader = SessionRecommendationSource(path)
    candidates = []
    first = None
    with open_readonly(path, remaining_read_ms(deadline)) as db:
        set_plan_window(db, plan)
        columns = _validate_schema(db)
        first = db.execute(
            "SELECT m.timestamp FROM messages AS m JOIN sessions AS s ON s.id=m.session_id "
            "WHERE m.role IN ('user', 'assistant') AND length(trim(m.content)) > 1 "
            "ORDER BY m.timestamp, m.id LIMIT 1"
        ).fetchone()
        sql = reader._base_select("0", columns=columns).format(from_clause="messages m")
        guards, _ = reader._pool_guards()
        filters, hidden = reader._search_filters(source_type, hide)
        for start in range(0, len(scan.hits), 64):
            if perf_counter() >= deadline:
                break
            batch = scan.hits[start:start + 64]
            ids = [hit[0] for hit in batch]
            try:
                rows = db.execute(sql + " WHERE m.id IN (" + ",".join("?" for _ in ids) + ") "
                                  + "AND m.role IN ('user', 'assistant') " + guards + filters, (*ids, *hidden)).fetchall()
            except sqlite3.OperationalError:
                if perf_counter() >= deadline:
                    break
                raise
            canonical = {str(row["id"]): row for row in rows}
            ordered = [canonical[key] for key in ids if key in canonical]
            versions = {key: (score, revision) for key, score, revision in batch}
            for item in reader._candidates(_prepare_rows(ordered, workspace), workspace, limit=len(ordered)):
                if perf_counter() >= deadline:
                    break
                score, revision = versions[str(item.locator.secondary)]
                if item.revision == revision and lexical.matches_anchors(item.private_text):
                    candidates.append(replace(item, native_query_rank=-score,
                                              channel_ranks=(("session-vector", len(candidates) + 1),)))
    return tuple(candidates), float(first[0]) if first else None


def _degraded(reason: str) -> VectorRead:
    return VectorRead(SourceResult("unavailable", error_category=reason), reason=reason)


def _read_vectors(
    path: Path, query: str, plan: QueryPlan, workspace: WorkspaceIdentity, source_type: str,
    hide: frozenset[int], config: RetrievalConfig, deadline: float,
) -> VectorRead:
    if not embedder._enabled():
        return _degraded("off")
    try:
        vectors = SemanticReader(path).vector_path
        identity = semantic_index.session_vector_identity(vectors, path, deadline)
        if identity is None:
            return _degraded("no_index")
        backend = embedder.ready_embedder()
        if backend is None:
            return _degraded("loading")
        if embedder.uses_external_endpoint(backend):
            return _degraded("unavailable")
        if identity != embedder.embedding_identity():
            return _degraded("model_mismatch")
        try:
            encoded = encode_search_query(backend, query.strip(), deadline,
                                          wait_until=deadline - semantic_index.SESSION_VALIDATION_SECONDS)
        except embedder.EmbeddingUnavailable as exc:
            return _degraded("loading" if exc.reason == "cold" else exc.reason)
        except TimeoutError:
            raise
        except Exception:
            return _degraded("timeout" if perf_counter() >= deadline else "unavailable")
        remaining_read_ms(deadline)
        if encoded is None:
            return _degraded("unavailable")
        scan = semantic_index.scan_session_vectors(vectors, path, encoded, plan, minimum=config.minimum_similarity,
                                                  limit=POOL_LIMIT, all_scores=config.fusion == "score", deadline=deadline)
        lexical = LexicalQuery.from_text(plan.query, use_switches=True)
        candidates, first = _validate_sessions(path, scan, plan, workspace, lexical, source_type, hide, deadline)
        incomplete = (first is not None and scan.oldest is not None and scan.oldest - max(plan.time_start if plan.window_only else 0.0, first) > 86400)
        return VectorRead(SourceResult("available", relevance=candidates, vector_scores=scan.scores),
                          scanned=scan.scanned, complete=scan.complete, coverage_start=scan.oldest,
                          incomplete_coverage=incomplete, kept=len(scan.hits))
    except FileNotFoundError:
        return _degraded("no_index")
    except (TimeoutError, ReadDeadlineExceeded):
        return _degraded("timeout")
    except sqlite3.DatabaseError as exc:
        if "no such table" in str(exc):
            return _degraded("no_index")
        return _degraded("timeout" if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
                         or str(exc) == "interrupted" or perf_counter() >= deadline else "unavailable")
    except ValueError as exc:
        return _degraded("model_mismatch" if str(exc) == "Vector model identity mismatch" else "unavailable")
    except (OSError, TypeError, ImportError, _IncompatibleSchema):
        return _degraded("unavailable")


def lookup_sessions(
    path: Path, query: str, plan: QueryPlan, workspace: WorkspaceIdentity, *,
    source_type: str = "", hide: frozenset[int] = frozenset(), deadline: float | None = None,
    relaxed_words: LexicalQuery | None = None,
) -> SessionLookup:
    started = perf_counter()
    until = started + DEADLINE_MS / 1000 if deadline is None else deadline
    config = apply_retrieval_overrides(_DEFAULT, os.environ, prefix=PREFIX, minimum_name="MIN_SIMILARITY")
    future: Future[VectorRead] = Future()

    def vectors() -> None:
        try:
            result = _read_vectors(path, query, plan, workspace, source_type, hide, config, until)
        except Exception:
            result = _degraded("unavailable")
        future.set_result(replace(result, latency_ms=(perf_counter() - started) * 1000))

    context = copy_context()
    Thread(target=context.run, args=(vectors,), name="session-search-vector", daemon=True).start()
    reader = SessionRecommendationSource(path)
    # A substring search that already fell back to any term needs only one word pass.
    relaxed = relaxed_words is not None
    try:
        words = reader.search(plan, workspace, source_type, hide, deadline=until, limit=POOL_LIMIT,
                              minimum=1 if relaxed else None, lexical=relaxed_words)
        if not relaxed and not any(plan.contains(item.timestamp) for item in words.relevance):
            relaxed = True
            words = reader.search(plan, workspace, source_type, hide, deadline=until, limit=POOL_LIMIT, minimum=1)
    except FileNotFoundError:
        words = SourceResult("absent")
    except _IncompatibleSchema:
        words = SourceResult("error", error_category="incompatible_schema")
    except Exception as exc:
        words = SourceResult("error", error_category=database_error_category(exc))
    lexical_ms = (perf_counter() - started) * 1000
    try:
        vector = future.result(timeout=max(0, until - perf_counter()))
    except TimeoutError:
        vector = replace(_degraded("timeout"), latency_ms=(perf_counter() - started) * 1000)
    ranked = []
    fusion = None
    mode = "legacy"
    if words.availability == "available":
        mode = "lexical" if vector.reason else "hybrid"
        merged = merge_source_hits("session", words, vector.result)
        weighted = words.lexical or LexicalQuery.from_text(plan.query, use_switches=True)
        fusion = fusion_path(config, merged)
        for candidate in fuse_candidates(merged.relevance):
            score, passed = score_candidate(candidate, merged, weighted, config, fusion)
            if passed:
                ranked.append((score, candidate))
        ranked.sort(key=lambda pair: (not plan.contains(pair[1].timestamp), -pair[0], pair[1].identity))
    lookup = SessionLookup(mode, config, words, lexical_ms, len(words.relevance), relaxed, vector,
                           tuple(item for _, item in ranked), fusion)
    if observer := session_search_observer.get():
        observer(lookup)
    return lookup
