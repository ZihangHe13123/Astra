"""Request-scoped retrieval settings and their use in an all-mode broker."""

import asyncio
from datetime import datetime
import json
from math import sqrt
import os

import pytest

from agent.cli.context_index_preferences import ContextIndexPreferences
from agent.evals.context_index_benchmark.activity_quality import ROLLBACK, WORKSPACE, _archives
from agent.runtime.context_index import embedder
from agent.runtime.context_index.factory import create_context_index_broker
from agent.runtime.context_index.query import plan_query
from agent.runtime.context_index.retrieval_config import RetrievalConfig, resolve_retrieval_config
from agent.runtime.context_index.semantic_index import rebuild_source
from agent.runtime.context_index.vector_indexer import rebuild

NOW = datetime.fromisoformat("2026-11-30T09:00:00+08:00")
DEFAULT_QUERY = "ranking"
DATED_TOPIC_QUERY = "today ranking"
TIME_QUERY = "刚才的 ranking"
DEFAULT = RetrievalConfig("default", 0.60, "score", 0.8, 0.55)
TIME = RetrievalConfig("time_anchored", 0.75, "rrf", 0.7, 0.0)


def test_retrieval_tier_follows_the_plan_without_changing_environment():
    before = dict(os.environ)
    assert resolve_retrieval_config(None, os.environ) == DEFAULT
    for text, expected in ((DEFAULT_QUERY, DEFAULT), (DATED_TOPIC_QUERY, DEFAULT), (TIME_QUERY, TIME),
                           ("昨天我们聊了什么", TIME), ("接着刚才那个做", TIME), ("刚才的报错", TIME)):
        assert resolve_retrieval_config(plan_query(text, NOW), os.environ) == expected
    assert dict(os.environ) == before


@pytest.mark.parametrize(("name", "raw", "field", "value"), [
    ("ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY", "0.68", "minimum_similarity", 0.68),
    ("ASTRA_CONTEXT_INDEX_FUSION", "score", "fusion", "score"),
    ("ASTRA_CONTEXT_INDEX_FUSION_ALPHA", "0.4", "fusion_alpha", 0.4),
    ("ASTRA_CONTEXT_INDEX_FUSION_THRESHOLD", "0.65", "fusion_threshold", 0.65),
])
def test_each_override_applies_to_both_tiers(name, raw, field, value):
    from dataclasses import replace
    overrides = {name: raw}
    for text, base in ((DEFAULT_QUERY, DEFAULT), (TIME_QUERY, TIME)):
        expected = replace(base, overrides=(name,), **{field: value})
        assert resolve_retrieval_config(plan_query(text, NOW), overrides) == expected
    assert overrides == {name: raw}


def test_full_rollback_restores_the_same_values_in_both_tiers():
    for text in (DEFAULT_QUERY, TIME_QUERY):
        config = resolve_retrieval_config(plan_query(text, NOW), ROLLBACK)
        assert (config.minimum_similarity, config.fusion, config.fusion_alpha, config.fusion_threshold) == (0.75, "rrf", 0.7, 0)
        assert config.overrides == tuple(ROLLBACK)


def test_invalid_overrides_revert_to_the_tier_values():
    invalid = {
        "ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY": "nan",
        "ASTRA_CONTEXT_INDEX_FUSION": "unknown",
        "ASTRA_CONTEXT_INDEX_FUSION_ALPHA": "inf",
        "ASTRA_CONTEXT_INDEX_FUSION_THRESHOLD": "",
    }
    assert resolve_retrieval_config(plan_query(DEFAULT_QUERY, NOW), invalid) == DEFAULT
    assert resolve_retrieval_config(plan_query(TIME_QUERY, NOW), invalid) == TIME


def test_similarity_keeps_the_existing_range():
    assert resolve_retrieval_config(None, {"ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY": "0.19"}).minimum_similarity == 0.3
    assert resolve_retrieval_config(None, {"ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY": "2"}).minimum_similarity == 1.0


class FixedEncoder:
    def encode(self, texts):
        vectors = []
        for text in texts:
            if "notebook margin" in text:
                cosine = 0.5
            elif "ranking override" in text:
                cosine = 0.9
            elif "porcelain" in text or "cedar" in text:
                cosine = 0.72
            else:
                cosine = 1.0
            vectors.append((cosine, sqrt(1 - cosine * cosine)))
        return vectors


@pytest.fixture
def warm_archive(tmp_path, monkeypatch, unhurried_context_readers):
    fixture = {
        "activity": [
            {"id": "top", "at": "2026-11-30T08:40:00+08:00", "text": "ranking override notes"},
            {"id": "under-gate", "at": "2026-11-30T08:30:00+08:00", "text": "rough notebook margin"},
        ],
        "session": [{
            "id": "chat", "at": "2026-11-30T08:20:00+08:00",
            "role": "user", "text": "The cedar plank needs a shallow bevel.",
        }],
        "memory": [{
            "id": "fact", "at": "2026-11-30T08:10:00+08:00",
            "text": "Keep a porcelain cup on the top shelf.",
        }],
    }
    archive = _archives(tmp_path / "archives", fixture, NOW)
    encoder = FixedEncoder()
    monkeypatch.setattr(embedder, "_instance", encoder)
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_EMBEDDING", "on")
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_ACTIVITY_DB", str(archive.activity))
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_SESSIONS_DB", str(archive.session))
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_VECTORS_DB", str(archive.vectors))
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_FEEDBACK_DB", str(tmp_path / "feedback.sqlite3"))
    assert rebuild(archive.activity, archive.vectors, force=False) == 2
    for source, path in (("session", archive.session), ("memory", archive.memory)):
        assert rebuild_source(path, archive.vectors, source, backend=encoder)["encoded"] == 1
    return archive


@pytest.mark.parametrize(("text", "config"), [(DEFAULT_QUERY, DEFAULT), (DATED_TOPIC_QUERY, DEFAULT), (TIME_QUERY, TIME)])
@pytest.mark.parametrize("warm", [True, False])
def test_all_mode_uses_request_settings_and_records_the_actual_path(warm_archive, monkeypatch, text, config, warm):
    if not warm:
        monkeypatch.setattr(embedder, "_instance", None)
    archive = warm_archive
    broker = create_context_index_broker(ContextIndexPreferences(mode="all"), archive.activity.parent)
    select = broker._select_rows
    observed = {}

    def observe(session_result, activity_result, plan=None, memory_result=None, config=None):
        observed["config"] = config
        observed["activity"] = activity_result.vector_scores
        for source, result in (("session", session_result), ("memory", memory_result)):
            observed[source] = any(name == source + "-vector" for row in result.relevance
                                   for name, _ in row.channel_ranks)
        return select(session_result, activity_result, plan, memory_result, config)

    broker._select_rows = observe
    before = dict(os.environ)

    def forbid_write(*args):
        raise AssertionError("request wrote to os.environ")

    with monkeypatch.context() as guard:
        guard.setattr(type(os.environ), "__setitem__", forbid_write)
        guard.setattr(type(os.environ), "__delitem__", forbid_write)
        pack = asyncio.run(broker.build(text, "query", "current", WORKSPACE, NOW, frozenset(),
                                        memory_path=archive.memory))
    assert dict(os.environ) == before
    trace = broker.last_trace
    assert trace is not None and trace.decision == "selected"
    assert trace.source_status == dict.fromkeys(("activity", "session", "memory"), "available")
    assert not trace.source_errors and not trace.semantic_errors
    strategy = trace.retrieval_strategy
    expected_score = warm and config.fusion == "score"
    assert strategy.config == config and strategy.config is observed["config"]
    assert strategy.selection_path == ("score" if expected_score else "rrf")
    assert (observed["activity"] is not None) is expected_score
    assert observed["session"] is expected_score and observed["memory"] is expected_score
    assert "ranking override notes" in pack.rendered
    if warm:
        # Below the fusion threshold; only the question about today keeps it, as a record of today.
        assert ("rough notebook margin" in pack.rendered) is (text != DEFAULT_QUERY)
    why = broker.format_last_trace()
    assert f"Retrieval strategy {config.tier}" in why
    assert f"selection {strategy.selection_path}" in why
    assert "retrieval_strategy" not in json.dumps(json.loads(broker.inspect()))
