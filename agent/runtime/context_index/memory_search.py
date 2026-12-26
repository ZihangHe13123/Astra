"""Local memory lookup for the explicit search tool."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
import os
from pathlib import Path
import sqlite3
from time import perf_counter
from typing import Literal

from ..memory_records import MemoryRecord, MemoryRecordRepository
from . import embedder
from .lexical import LexicalQuery
from .models import RecommendationCandidate, SourceResult
from .query import QueryPlan
from .query_embedding import encode_search_query
from .record_source import RecordSource, _revision, record_kind_sql, searchable_record
from .retrieval_config import Fusion, RetrievalConfig, apply_retrieval_overrides
from .selection import fuse_candidates, fusion_path, merge_source_hits, score_candidate
from .semantic_reader import SemanticReader
from .sqlite_reader import ReadDeadlineExceeded, database_error_category, open_readonly, remaining_read_ms
from .workspace import WorkspaceIdentity

PREFIX = "ASTRA_MEMORY_SEARCH_"
_DEFAULT = RetrievalConfig("memory_search", 0.75, "rrf", 0.7, 0.0)


@dataclass(frozen=True)
class SearchSettings:
    mode: Literal["lexical", "hybrid"]
    ranking: RetrievalConfig
    relaxation: Literal["r1", "r2"]


def search_settings(environ: Mapping[str, str]) -> SearchSettings:
    embedding_off = environ.get(embedder.ENV_SWITCH, "on").strip().lower() in embedder._FALSY
    mode = "lexical" if embedding_off or environ.get(PREFIX + "MODE") == "lexical" else "hybrid"
    ranking = apply_retrieval_overrides(_DEFAULT, environ, prefix=PREFIX, minimum_name="MIN_SIMILARITY")
    # R2 is the comparison arm. The normal hybrid recipe uses R1.
    relaxation = "r2" if mode == "hybrid" and environ.get(PREFIX + "RELAXATION") == "r2" else "r1"
    return SearchSettings(mode, ranking, relaxation)


@dataclass(frozen=True)
class SearchRead:
    result: SourceResult
    latency_ms: float
    query_vector: Sequence[float] | None = field(default=None, repr=False, compare=False)

    @property
    def status(self) -> str:
        if self.result.error_category in {"deadline", "timeout"}:
            return "timeout"
        return self.result.availability


@dataclass(frozen=True)
class RankedMemory:
    candidate: RecommendationCandidate
    score: float
    passed: bool = True


@dataclass(frozen=True)
class SearchLookup:
    settings: SearchSettings
    include_recent: bool
    strict: SearchRead
    relaxed: SearchRead | None
    vector: SearchRead | None
    ranked: tuple[RankedMemory, ...]
    fusion: Fusion | None

    @property
    def lexical(self) -> SearchRead:
        return self.relaxed or self.strict

    def top(self, limit: int) -> tuple[RecommendationCandidate, ...]:
        return tuple(item.candidate for item in self.ranked if item.passed)[:limit]


@dataclass(frozen=True)
class SearchVerification:
    records: tuple[MemoryRecord, ...] = ()
    invalid: int = 0
    unread: int = 0
    error: str = ""


search_observer: ContextVar[Callable[[SearchLookup, SearchVerification], None] | None] = ContextVar(
    "memory_search_observer", default=None,
)


async def _read(
    reader: Callable[[], SourceResult | tuple[SourceResult, Sequence[float]]],
    deadline: float | None,
) -> SearchRead:
    started = perf_counter()
    try:
        if deadline is None:
            result = await asyncio.to_thread(reader)
        else:
            result = await asyncio.wait_for(asyncio.to_thread(reader), max(0.0, deadline - started))
            if perf_counter() >= deadline:
                raise TimeoutError
    except (TimeoutError, ReadDeadlineExceeded):
        result = SourceResult("error", error_category="timeout")
    except FileNotFoundError:
        result = SourceResult("absent")
    except (OSError, sqlite3.DatabaseError):
        result = SourceResult("error", error_category="database_error")
    elapsed = (perf_counter() - started) * 1000
    if isinstance(result, tuple):
        return SearchRead(result[0], elapsed, result[1])
    return SearchRead(result, elapsed)


def _vector_read(
    path: Path, query: str, plan: QueryPlan, workspace: WorkspaceIdentity, config: RetrievalConfig, deadline: float,
    *, pages_only: bool = False, query_vector: Sequence[float] | None = None,
) -> SourceResult | tuple[SourceResult, Sequence[float]]:
    reader = SemanticReader(path)
    encoded = query_vector
    if encoded is None:
        # Nothing was ever indexed, as on a computer without an embedding model.
        if not reader.vector_path.is_file():
            return SourceResult("absent")
        backend = embedder.ready_embedder()
        if backend is None:
            return SourceResult("cold")
        if embedder.uses_external_endpoint(backend):
            return SourceResult("error", error_category="external_endpoint")
        try:
            encoded = encode_search_query(backend, query, deadline)
        except embedder.EmbeddingUnavailable as exc:
            if exc.reason in {"busy", "cold"}:
                return SourceResult(exc.reason)
            return SourceResult("error", error_category=exc.reason)
        except TimeoutError:
            raise
        except Exception:
            return SourceResult("error", error_category="encode_error")
        if encoded is None:
            return SourceResult("error", error_category="encode_error")
    remaining_read_ms(deadline)
    result = reader.recommend("memory", path, plan, workspace, "", frozenset(), config,
                              query_vector=encoded, deadline=deadline, exclude_original=False, pages_only=pages_only)
    return result, encoded


def _rank(
    lexical: SearchRead, vector: SearchRead | None, plan: QueryPlan, config: RetrievalConfig,
    *, pages_only: bool = False,
) -> tuple[tuple[RankedMemory, ...], Fusion | None]:
    words = lexical.result
    if vector is None or vector.status != "available":
        # Preserve the explicit lexical lookup's order, including its tie-breaks.
        return tuple(RankedMemory(item, -item.native_query_rank) for item in words.relevance), None
    merged = merge_source_hits("page" if pages_only else "memory", words, vector.result)
    weighted = words.lexical or LexicalQuery.from_text(plan.query, use_switches=True)
    path = fusion_path(config, merged)
    ranked = [RankedMemory(item, *score_candidate(item, merged, weighted, config, path))
              for item in fuse_candidates(merged.relevance)]
    ranked.sort(key=lambda item: (not plan.contains(item.candidate.timestamp), -item.score, item.candidate.identity))
    return tuple(ranked), path


async def lookup_records(
    path: Path, query: str, plan: QueryPlan, workspace: WorkspaceIdentity, *, deadline_ms: int, pages_only: bool = False,
    reuse_vector: SearchRead | None = None,
) -> SearchLookup:
    settings = search_settings(os.environ)
    source = RecordSource(path, deadline_ms=deadline_ms, pages_only=pages_only)
    deadline = perf_counter() + deadline_ms / 1000 if settings.mode == "hybrid" else None

    async def read_words(minimum: int | None = None) -> SearchRead:
        def run() -> SourceResult:
            if deadline is not None:
                source.deadline_ms = remaining_read_ms(deadline)
            return source.recommend(plan, workspace, frozenset(), minimum=minimum)

        return await _read(run, deadline)

    async def read_lexical() -> tuple[SearchRead, SearchRead | None]:
        strict = await read_words()
        if settings.relaxation == "r1" and strict.status == "available" and not any(
                plan.contains(item.timestamp) for item in strict.result.relevance):
            return strict, await read_words(1)
        return strict, None

    async def read_vector(vector_deadline: float) -> SearchRead:
        # A single memory(search) embeds the exact query once, even when it
        # reads two ranked populations. Errors and cold encoders also carry over.
        if reuse_vector is not None and reuse_vector.query_vector is None:
            state = reuse_vector.result
            return SearchRead(SourceResult(state.availability, error_category=state.error_category), 0)
        return await _read(
            lambda: _vector_read(path, query, plan, workspace, settings.ranking, vector_deadline,
                                 pages_only=pages_only, query_vector=reuse_vector.query_vector if reuse_vector else None),
            vector_deadline,
        )

    if deadline is None:
        strict, relaxed = await read_lexical()
        vector = None
    else:
        (strict, relaxed), vector = await asyncio.gather(
            read_lexical(), read_vector(deadline),
        )
    ranked, fusion = _rank(relaxed or strict, vector, plan, settings.ranking, pages_only=pages_only)
    if settings.relaxation == "r2" and strict.status == "available" and not any(item.passed for item in ranked):
        relaxed = await read_words(1)
        ranked, fusion = _rank(relaxed, vector, plan, settings.ranking, pages_only=pages_only)
    return SearchLookup(settings, plan.include_recent, strict, relaxed, vector, ranked, fusion)


def verify_records(
    path: Path, candidates: tuple[RecommendationCandidate, ...], workspace: WorkspaceIdentity, cutoff: float,
    *, deadline_ms: int, pages_only: bool = False,
) -> SearchVerification:
    """Look up all selected revisions together after the external recall completes."""
    if not candidates:
        return SearchVerification()
    ids = [item.locator.primary for item in candidates]
    try:
        with open_readonly(path, deadline_ms) as db:
            rows = db.execute(
                f"SELECT * FROM memory_records WHERE {record_kind_sql(pages_only)} AND id IN ("
                + ",".join("?" for _ in ids) + ")", ids,
            ).fetchall()
        canonical = {str(row["id"]): row for row in rows}
        records = tuple(
            MemoryRecordRepository._from_row(row)
            for item in candidates
            if (row := canonical.get(item.locator.primary)) is not None
            and _revision(row) == item.revision and searchable_record(row, workspace, cutoff, pages_only=pages_only)
        )
    except (OSError, sqlite3.DatabaseError, ValueError, TypeError) as exc:
        error = "timeout" if database_error_category(exc) == "deadline" else "error"
        return SearchVerification(unread=len(candidates), error=error)
    return SearchVerification(records, invalid=len(candidates) - len(records))
