"""One-to-one consolidation scores on overlapping and ambiguous worlds."""

import pytest

from agent.evals.memory.consolidation import score_world
from agent.evals.memory.fixture import ConsolidationExpect


def test_one_proposal_cannot_cover_two_expected_changes():
    expected = (ConsolidationExpect((("rent",),)), ConsolidationExpect((("job",),)))
    scored = score_world([{"content": "rent and job"}], expected, {})
    assert sum(item["hit"] for item in scored["expected"]) == 1
    assert scored["extra"] == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_overlapping_keywords_leave_a_match_for_the_more_specific_expectation(reverse):
    expected = (ConsolidationExpect((("rent",),)), ConsolidationExpect((("rent",), ("May",))))
    rows = [{"summary": "May rent"}, {"summary": "June rent"}, {"summary": "dogs"}]
    scored = score_world(rows[::-1] if reverse else rows, expected, {})
    assert [item["hit"] for item in scored["expected"]] == [True, True]
    assert scored["extra"] == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_same_keywords_prefer_distinct_revisions_of_the_requested_targets(reverse):
    targets = {"job": "a", "home": "b"}
    expected = tuple(ConsolidationExpect((("move",),), revises=key) for key in targets)
    rows = [{"content": "move", "action": "revise", "memory_id": key} for key in ("b", "a")]
    scored = score_world(rows[::-1] if reverse else rows, expected, targets)
    assert [item["revised"] for item in scored["expected"]] == [True, True]
    assert scored["extra"] == 0


def test_reserving_a_correct_revision_must_not_cost_a_second_hit():
    expected = (ConsolidationExpect((("rent",),), revises="charge"), ConsolidationExpect((("May",),)))
    rows = [{"content": "May rent", "action": "revise", "memory_id": "x"},
            {"content": "June rent", "action": "remember"}]
    scored = score_world(rows, expected, {"charge": "x"})
    assert [(item["hit"], item["revised"]) for item in scored["expected"]] == [(True, False), (True, None)]
    assert scored["extra"] == 0


def test_matching_standing_backfill_gets_revision_credit_only_once():
    expected = ConsolidationExpect((), revises="job", standing="about_user")
    rows = [{"action": "standing", "memory_id": "x", "standing": "about_user"}]
    scored = score_world(rows, (expected, expected), {"job": "x"})
    assert sorted((item["hit"], item["revised"]) for item in scored["expected"]) == [(False, False), (True, True)]
    assert scored["extra"] == 0


def test_empty_target_cannot_count_as_a_successful_revision():
    expected = ConsolidationExpect((("rent",),), revises="missing")
    rows = [{"content": "rent", "action": "revise", "memory_id": ""}]
    [item] = score_world(rows, (expected,), {})["expected"]
    assert item["hit"] and item["revised"] is False


def test_controls_and_empty_outputs():
    expected = ConsolidationExpect((("rent",),))
    assert score_world([{"content": "unrelated"}], (), {}) == {"extra": 1, "expected": []}
    assert score_world([], (expected,), {})["expected"][0]["hit"] is False
