"""Compare the full rollback and current defaults on frozen synthetic Activity cases."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
from unittest.mock import patch

from agent.cli.context_index_preferences import ContextIndexPreferences
from agent.runtime.activity_store import ActivityStore, ActivitySummary
from agent.runtime.context_index import embedder
from agent.runtime.context_index.embedding_runtime import SharedMlxBackend, read_state, request
from agent.runtime.context_index.factory import create_context_index_broker
from agent.runtime.context_index.models import RecommendationCandidate, SourceResult
from agent.runtime.context_index.query import QueryPlan, plan_query
from agent.runtime.context_index.query_embedding import query_encoding_input
from agent.runtime.context_index.retrieval_config import RetrievalConfig, retrieval_config_metadata
from agent.runtime.context_index.semantic_index import canonical_items, rebuild_source
from agent.runtime.context_index.vector_indexer import SUMMARY_ENCODE_CHARS, _TRUNCATION_MARK, rebuild
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.memory import MemoryStore
from agent.runtime.session_recall import SessionRecall

from .quality import CachedEncoder

FIXTURE = Path(__file__).with_name("data") / "activity-v1.json"
FIXTURE_SHA256 = "75af1a0c909e79b1ae9e2b2cfc5478b2b3aba44e881c6ad0ef4f5bdb0c851917"
CATEGORIES = ("temporal", "resume", "recent", "competition")
SOURCES = ("activity", "session", "memory")
WORKSPACE = WorkspaceIdentity("activity-quality", "", "activity quality")
ROLLBACK = {
    "ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY": "0.75",
    "ASTRA_CONTEXT_INDEX_FUSION": "rrf",
    "ASTRA_CONTEXT_INDEX_FUSION_ALPHA": "0.7",
    "ASTRA_CONTEXT_INDEX_FUSION_THRESHOLD": "0",
}
Json = dict[str, Any]


def _timestamp(row: Json) -> datetime:
    return datetime.fromisoformat(row["at"])


def _activity_summary(row: Json) -> ActivitySummary:
    end = _timestamp(row)
    start = end - timedelta(minutes=10)
    path = f"synthetic/10min/{start:%Y%m%dT%H%M%S%z}.md"
    text = row["text"]
    return ActivitySummary(
        hashlib.sha256(path.encode()).hexdigest(), path, "10min",
        start.isoformat(), end.isoformat(), text, hashlib.sha256(text.encode()).hexdigest(),
        0, end.isoformat(),
    )


def _summary_encoding_input(summary: ActivitySummary) -> str:
    # The activity indexer prefixes the source ID and truncates the same body.
    head = summary.content[:SUMMARY_ENCODE_CHARS]
    if len(summary.content) > SUMMARY_ENCODE_CHARS:
        head += _TRUNCATION_MARK
    return f"title: {summary.summary_id}\n{head}"


@dataclass
class Archive:
    activity: Path
    session: Path
    memory: Path
    vectors: Path
    ids: dict[tuple[str, str, int], str]
    summaries: list[ActivitySummary]


def _archives(root: Path, fixture: Json, cutoff: datetime) -> Archive:
    root.mkdir()
    archive = Archive(root / "activity.sqlite3", root / "sessions.db", root / "memory.db",
                      root / "vectors.db", {}, [])

    with ActivityStore(archive.activity) as store:
        for row in fixture["activity"]:
            if _timestamp(row) <= cutoff:
                summary = _activity_summary(row)
                store.upsert_summary(summary)
                archive.summaries.append(summary)
                archive.ids["activity", summary.summary_id, 0] = row["id"]

    recall = SessionRecall(archive.session)
    try:
        recall.init_db()
        started = []
        for row in fixture["session"]:
            moment = _timestamp(row)
            if moment <= cutoff:
                session = recall.create_session("合成会话", workspace_key=WORKSPACE.key)
                message = recall.log_message(session, row["role"], row["text"], timestamp=moment.timestamp())
                archive.ids["session", session, message] = row["id"]
                started.append((moment.timestamp(), session))
    finally:
        recall.close()
    with closing(sqlite3.connect(archive.session)) as db, db:
        db.executemany("UPDATE sessions SET started_at=? WHERE id=?", started)

    memory = MemoryStore(archive.memory, core_dir=root / "core")
    dated = []
    for row in fixture["memory"]:
        if _timestamp(row) <= cutoff:
            record = memory.add_record(kind="observation", content=row["text"])
            archive.ids["memory", record.record_id, 0] = row["id"]
            dated.append((row["at"], row["at"], row["at"], record.record_id))
    with closing(sqlite3.connect(archive.memory)) as db, db:
        db.executemany(
            "UPDATE memory_records SET created_at=?, valid_from=?, last_confirmed_at=? WHERE id=?", dated,
        )
    return archive


def _case(archive: Archive, case: Json, planned: QueryPlan) -> Json:
    env = {
        "ASTRA_CONTEXT_INDEX_ACTIVITY_DB": str(archive.activity),
        "ASTRA_CONTEXT_INDEX_SESSIONS_DB": str(archive.session),
        "ASTRA_CONTEXT_INDEX_VECTORS_DB": str(archive.vectors),
        "ASTRA_CONTEXT_INDEX_FEEDBACK_DB": str(archive.activity.with_name("feedback.db")),
    }
    with patch.dict(os.environ, env):
        broker = create_context_index_broker(ContextIndexPreferences(mode="all", char_budget=900), archive.activity.parent)
        selected: dict[str, Json] = {}
        activity_candidates: list[str] = []
        select = broker._select_rows

        def identity(item: RecommendationCandidate) -> str:
            return archive.ids[item.source, item.locator.primary, item.locator.secondary]

        def observe(
            session_result: SourceResult, activity_result: SourceResult,
            plan: QueryPlan | None = None, memory_result: SourceResult | None = None,
            config: RetrievalConfig | None = None,
        ) -> tuple[RecommendationCandidate, ...]:
            if plan != planned:
                raise RuntimeError("Query plan changed during replay")
            activity_candidates.extend(identity(item) for item in activity_result.relevance)
            rows = select(session_result, activity_result, plan, memory_result, config)
            selected.update((item.slot, {"source": item.source, "id": identity(item)}) for item in rows)
            return rows

        broker._select_rows = observe
        pack = asyncio.run(broker.build(
            case["text"], case["id"], "synthetic-current", WORKSPACE, _timestamp(case),
            frozenset(), memory_path=archive.memory,
        ))
        trace = broker.last_trace
        if trace is None or trace.decision == "error" or trace.retrieval_strategy is None:
            raise RuntimeError(f"{case['id']}: Context Index failed")
        activity_warm = any(stage.name == "vector_wait" and not stage.error_category
                            for stage in trace.source_stages.get("activity", ()))
        if (trace.source_status != dict.fromkeys(SOURCES, "available")
                or trace.semantic_status != {"session": "available", "memory": "available"}
                or trace.source_errors or trace.semantic_errors or not activity_warm):
            raise RuntimeError(
                f"{case['id']}: warm replay incomplete "
                f"(sources={trace.source_status}, semantic={trace.semantic_status}, "
                f"source_errors={trace.source_errors}, semantic_errors={trace.semantic_errors}, "
                f"activity_vector_wait={activity_warm})"
            )
        injected = [selected[row.slot] for row in pack.rows]
        counts = Counter(hit["source"] for hit in injected)
        return {
            "hit": any(hit in case["gold"] for hit in injected),
            "injected": injected,
            "sources": {source: counts[source] for source in SOURCES},
            "activity_candidates": activity_candidates,
            "retrieval_strategy": trace.retrieval_strategy.metadata(),
        }


def _summary(rows: list[Json]) -> Json:
    loss = Counter(row["category"] for row in rows if row["rollback"]["hit"] and not row["default"]["hit"])
    gain = Counter(row["category"] for row in rows if row["default"]["hit"] and not row["rollback"]["hit"])
    groups = {key: {"lost": loss[key], "gained": gain[key], "net_lost": loss[key] - gain[key]} for key in CATEGORIES}
    total = {key: sum(group[key] for group in groups.values()) for key in ("lost", "gained", "net_lost")}
    systemic = total["net_lost"] >= 3 or any(group["net_lost"] >= 2 for group in groups.values())
    return {
        "by_category": groups, "total": total, "systemic_miss": systemic,
        "conclusion": "存在系统性漏召" if systemic else "没有明显的活动召回退步",
    }


def replay(fixture: Json, backend) -> Json:
    """Run both configurations with the same archived evidence and cached embeddings."""
    cases = fixture["queries"]
    with tempfile.TemporaryDirectory(prefix="astra-activity-quality-") as directory, patch.dict(os.environ):
        root = Path(directory)
        for key in tuple(os.environ):
            if key.startswith("ASTRA_CONTEXT_INDEX_"):
                del os.environ[key]
        os.environ.update({
            "ASTRA_HOME": str(root / "state"),
            "ASTRA_EMBEDDING_RUNTIME_DIR": str(root / "embedding-runtime"),
            embedder.ENV_SWITCH: "on",
        })
        plans = [plan_query(case["text"], _timestamp(case)) for case in cases]
        archives = [_archives(root / str(i), fixture, _timestamp(case)) for i, case in enumerate(cases)]
        texts = [query_encoding_input(plan.query) for plan in plans]
        for archive in archives:
            texts.extend(_summary_encoding_input(summary) for summary in archive.summaries)
            for source, path in (("session", archive.session), ("memory", archive.memory)):
                texts.extend(item.text for item in canonical_items(path, source))
        cached = CachedEncoder(backend, texts)
        dimensions = {len(vector) for vector in cached.vectors.values()}
        if len(dimensions) != 1 or 0 in dimensions:
            raise RuntimeError("Invalid cached embedding dimensions")
        observations = []
        with patch.object(embedder, "_instance", cached):
            for archive in archives:
                if rebuild(archive.activity, archive.vectors, force=False) != len(archive.summaries):
                    raise RuntimeError("Activity vectors were not fully built")
                for source, path in (("session", archive.session), ("memory", archive.memory)):
                    counts = rebuild_source(path, archive.vectors, source, backend=cached)
                    if counts["pending"] or not counts["retained"]:
                        raise RuntimeError(f"Incomplete {source} vector archive")
            for case, plan, archive in zip(cases, plans, archives, strict=True):
                tz = _timestamp(case).tzinfo
                row = {
                    "id": case["id"], "text": case["text"], "category": case["category"], "gold": case["gold"],
                    "intent": plan.intent, "include_recent": plan.include_recent, "cutoff": case["at"],
                    "time_start": datetime.fromtimestamp(plan.time_start, tz).isoformat() if plan.time_start else None,
                    "time_end": datetime.fromtimestamp(plan.time_end, tz).isoformat() if plan.time_end else None,
                }
                with patch.dict(os.environ, ROLLBACK):
                    row["rollback"] = _case(archive, case, plan)
                row["default"] = _case(archive, case, plan)
                observations.append(row)
    return {
        "embedding": {"identity": embedder.embedding_identity(), "dimensions": dimensions.pop(),
                      "cached_inputs": len(cached.vectors)},
        "mode": "all", "state": "warm", "settings": {"rollback": ROLLBACK, "default": {}},
        "meta": {"thresholds": {"rollback": retrieval_config_metadata(ROLLBACK),
                                "default": retrieval_config_metadata({})}},
        "cases": observations, **_summary(observations),
    }


@contextmanager
def _configured_backend():
    # The endpoint directory is independent of ASTRA_HOME in the shared runtime.
    # Keep the benchmark worker and its rendezvous entirely inside this run.
    with tempfile.TemporaryDirectory(prefix="astra-activity-embedding-") as directory:
        root = Path(directory)
        runtime = root / "embedding-runtime"
        with patch.dict(os.environ, {"ASTRA_HOME": str(root / "state"),
                                     "ASTRA_EMBEDDING_RUNTIME_DIR": str(runtime)}):
            backend = embedder._default_backend()
            try:
                backend.load()
                yield embedder.Embedder(backend)
            finally:
                if isinstance(backend, SharedMlxBackend):
                    backend.close()
                    with suppress(FileNotFoundError, embedder.EmbeddingUnavailable):
                        request(read_state(runtime), "/stop", {})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.output and ".astra" in args.output.resolve().parts:
            raise ValueError("Write the benchmark output outside .astra")
        source = FIXTURE.read_bytes()
        if hashlib.sha256(source).hexdigest() != FIXTURE_SHA256:
            raise ValueError("The frozen Activity fixture has changed")
        fixture = json.loads(source)
        with _configured_backend() as backend:
            result = replay(fixture, backend)
        result.update(schema_version=1, fixture_sha256=FIXTURE_SHA256, provenance=fixture["provenance"])
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as file:
                json.dump(result, file, ensure_ascii=False, indent=2)
                file.write("\n")
        print(json.dumps({key: result[key] for key in ("by_category", "total", "conclusion")}, ensure_ascii=False))
    except (OSError, RuntimeError, ValueError, SystemExit) as exc:
        parser.exit(1, f"Activity quality check failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
