import json
from datetime import timedelta

import pytest

from agent.evals.memory import consolidation, live
from agent.evals.memory.fixture import FIXTURE, ConsolidationExpect, load_fixture


def test_standing_fixture_has_distinct_message_and_backfill_worlds():
    worlds = {s.id: s for s in load_fixture(FIXTURE.with_name("consolidation-standing-v1.json")).scenarios}
    assert {key: s.consolidation.review for key, s in worlds.items()} == {
        "standing_new_allergy": "messages",
        "standing_new_partner": "messages",
        "standing_one_off_control": "messages",
        "standing_backfill": "standing",
        "standing_backfill_control": "standing",
    }
    assert all(s.consolidation.now == "2026-12-04T10:00:00+08:00" for s in worlds.values())
    assert {key for key, s in worlds.items() if not s.consolidation.expect} == {
        "standing_one_off_control",
        "standing_backfill_control",
    }
    assert [(e.revises, e.standing, e.must) for e in worlds["standing_backfill"].consolidation.expect] == [
        ("peanut", "critical", ()),
        ("lang", "about_user", ()),
        ("repo", "notes", ()),
    ]
    assert all(
        s.consolidation.review == "messages"
        for s in load_fixture(FIXTURE.with_name("consolidation-dates-v1.json")).scenarios
    )


@pytest.mark.parametrize(
    ("review", "expect", "valid"),
    [
        ("standing", {"must": [], "standing": "critical", "revises": "a"}, True),
        ("messages", {"must": [["allergy"]], "standing": "critical"}, True),
        ("invalid", {"must": [["allergy"]]}, False),
        ("standing", {"must": [], "standing": "notes"}, False),
        ("standing", {"must": [], "revises": "a"}, False),
        ("standing", {"must": [[]], "standing": "critical", "revises": "a"}, False),
    ],
)
def test_standing_fixture_validation(tmp_path, review, expect, valid):
    fixture = tmp_path / "review.json"
    fixture.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "scenarios": [
                    {
                        "id": "test_world",
                        "records": [
                            {"key": "a", "kind": "user_fact", "content": "Peanut allergy", "days_ago": 5, "at": "12:00"}
                        ],
                        "consolidation": {"review": review, "expect": [expect]},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    if valid:
        [s] = load_fixture(fixture).scenarios
        assert s.consolidation.review == review and s.consolidation.expect[0].standing == expect["standing"]
    else:
        with pytest.raises(ValueError):
            load_fixture(fixture)


def test_standing_scores_text_group_and_target():
    target = {"job": "abc123de"}
    fact = ConsolidationExpect((("上海",), ("公司",)), standing="about_user")
    backfill = ConsolidationExpect((), revises="job", standing="notes")
    for action in ("remember", "revise"):
        [item] = consolidation.score_world(
            [{"action": action, "summary": "上海的公司", "standing": "about_user"}], (fact,), target
        )["expected"]
        assert item["hit"]
    good = {"action": "standing", "memory_id": "abc123de", "standing": "notes"}
    scored = consolidation.score_world([good], (backfill,), target)
    assert scored["expected"][0]["hit"] and scored["extra"] == 0
    for proposal, expected in [
        ({**good, "standing": "critical"}, backfill),
        ({**good, "memory_id": "other"}, backfill),
        ({"action": "remember", "content": "上海", "standing": "about_user"}, fact),
        ({"action": "revise", "content": "上海的公司", "standing": "critical"}, fact),
        ({"action": "forget", "content": "上海的公司", "standing": "about_user"}, fact),
    ]:
        missed = consolidation.score_world([proposal], (expected,), target)
        assert not missed["expected"][0]["hit"] and missed["extra"] == 1


def test_scripted_standing_eval_runs_each_world_via_the_requested_review(tmp_path, monkeypatch):
    calls = []

    class Client:
        def __init__(self, config):
            pass

        async def chat_limited(self, messages, tools=None, **options):
            payload = json.loads(messages[-1]["content"])
            assert options["reasoning_effort"] == "high"
            proposals = []
            if "messages" in payload:
                calls.append("messages")
                [msg] = payload["messages"]
                if "过敏" in msg["text"]:
                    group = "critical"
                elif "女朋友" in msg["text"]:
                    group = "about_user"
                else:
                    group = None
                if group:
                    proposals.append(
                        {
                            "action": "remember",
                            "kind": "user_fact",
                            "summary": msg["text"],
                            "standing": group,
                            "evidence": [msg["id"]],
                        }
                    )
            else:
                calls.append("standing")
                assert "only standing proposals" in messages[0]["content"]
                for record in payload["saved_memories"]:
                    assert record["kind"] != "episode"
                    for keyword, group in [("花生", "critical"), ("中文", "about_user"), ("开发库", "notes")]:
                        if keyword in record["summary"]:
                            proposals.append({"action": "standing", "memory_id": record["id"], "standing": group})
            return {"content": json.dumps({"proposals": proposals}, ensure_ascii=False)}

    monkeypatch.setattr(live, "resolve_live_config", lambda key: (None, "scripted"))
    monkeypatch.setattr("agent.runtime.llm.LLMClient", Client)
    monkeypatch.setattr(consolidation, "host_offset_at", lambda moment: timedelta(hours=8))
    fixture = load_fixture(FIXTURE.with_name("consolidation-standing-v1.json"))
    report = consolidation.run_consolidation(fixture, tmp_path / "eval", reasoning="high")
    part = report["consolidation"]
    assert not report["isolation"]["violations"] and not part["failures"]
    assert calls == ["messages", "messages", "messages", "standing", "standing"]
    assert all(world["passes"] == 1 for world in part["worlds"])
    assert (
        part["summary"]["expected"],
        part["summary"]["hit"],
        part["summary"]["control_proposals"],
        part["summary"]["extra"],
    ) == (5, 1.0, 0, 0)
    assert all(p.get("standing") for world in part["worlds"] for p in world["proposals"])
