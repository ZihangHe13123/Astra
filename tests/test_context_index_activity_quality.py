"""Fixed-vector checks of the Activity replay wiring through the real broker."""

from math import sqrt

import pytest

from agent.evals.context_index_benchmark.activity_quality import ROLLBACK, replay
from agent.runtime.context_index.selection import score_fusion_enabled
from agent.runtime.context_index.semantic_reader import minimum_similarity

pytestmark = pytest.mark.usefixtures("unhurried_context_readers")


class FixedEncoder:
    def encode(self, texts):
        vectors = []
        for text in texts:
            if text == "ranking":
                cosine = 1.0
            elif "embedding recall" in text:
                cosine = 0.9
            elif "ranking override" in text:
                cosine = 0.8
            elif "notebook margin" in text:
                cosine = 0.5
            elif "grocery list" in text:
                cosine = 0.1
            else:
                cosine = -1.0
            vectors.append((cosine, sqrt(1 - cosine * cosine)))
        return vectors


@pytest.fixture
def configurations():
    fixture = {
        "activity": [
            {"id": "s-semantic", "at": "2026-11-30T08:40:00+08:00", "text": "Deep dive on embedding recall"},
            {"id": "s-both", "at": "2026-11-30T08:30:00+08:00", "text": "ranking override notes"},
            {"id": "s-gate", "at": "2026-11-30T08:20:00+08:00", "text": "rough notebook margin"},
            {"id": "s-noise", "at": "2026-11-30T08:10:00+08:00", "text": "Unrelated grocery list"},
        ],
        "session": [{
            "id": "earlier-chat", "at": "2026-11-29T10:10:00+08:00",
            "role": "user", "text": "Solid cedar grows near the school.",
        }],
        "memory": [{
            "id": "older-fact", "at": "2026-11-29T09:10:00+08:00",
            "text": "For tea, keep the porcelain cup at the top of the cupboard.",
        }],
        "queries": [{
            "id": "ranking-case", "category": "competition",
            "at": "2026-11-30T09:00:00+08:00", "text": "ranking",
            "gold": [{"id": "s-both", "source": "activity"}],
        }],
    }
    result = replay(fixture, FixedEncoder())
    assert result["mode"] == "all" and result["state"] == "warm"
    return result["cases"][0]


def test_all_mode_score_fusion_filters_a_below_threshold_activity_candidate(configurations):
    default = configurations["default"]
    assert set(default["activity_candidates"]) == {"s-semantic", "s-both", "s-gate"}
    assert {item["id"] for item in default["injected"]} == {"s-semantic", "s-both"}
    assert default["sources"] == {"activity": 2, "session": 0, "memory": 0}
    assert default["hit"]


def test_all_mode_full_rollback_keeps_activity_rrf_votes_and_cosine_floor(configurations):
    rollback = configurations["rollback"]
    identities = rollback["activity_candidates"]
    assert "s-semantic" in identities
    assert "s-both" in identities
    assert "s-noise" not in identities
    assert identities.count("s-both") == 1
    assert identities[0] == "s-both"
    assert [item["id"] for item in rollback["injected"]] == ["s-both", "s-semantic", "s-gate"]


def test_rrf_only_keeps_the_new_floor_and_full_rollback_restores_the_old_floor(monkeypatch):
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_FUSION", "rrf")
    assert not score_fusion_enabled()
    assert minimum_similarity() == 0.60

    for key, value in ROLLBACK.items():
        monkeypatch.setenv(key, value)
    assert not score_fusion_enabled()
    assert minimum_similarity() == 0.75
