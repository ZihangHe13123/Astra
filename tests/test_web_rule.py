"""What a looser rule for public web reads would have released. It is recorded and changes no decision."""

import json
import sqlite3
from contextlib import closing, contextmanager

import pytest

from agent.cli.auto_review_report import make_report
from agent.runtime.approval_inbox import ApprovalInbox
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.web import register_web_tools
from test_approval_policy import POLICY, control
from test_auto_review import VALID_OUTPUT, _call, _grant_reviewer, _poll, _send
from test_auto_trial import _assert_no_card_denied, _no_card_outcome, _trial
from test_git_read_egress import repository

ALLOW = {**VALID_OUTPUT, "decision": "allow", "quote": None, "risk_tags": ["public"]}
READ = _call("git_status", id="read", path=".")  # marks the conversation, so the web call is reviewed


def search(query="weather tomorrow", **args):
    return _call("search_web", id="web", query=query, **args)


def pages(*urls):
    return _call("web_extract", id="web", urls=list(urls))


@contextmanager
def trial(tmp_path, call, output=ALLOW, **options):
    with _trial(tmp_path, no_card=True, policy="permissive", mock_web=True, calls=[READ, call], output=output, **options) as run:
        repository(run.project)
        yield run


def recorded(run):
    row, = (row for row in run.completed() if row["tool"] in {"search_web", "web_extract"})
    return row


def report(run):
    with closing(sqlite3.connect(run.db)) as db:
        return make_report(db)["auto"]["web_rule"]


@pytest.mark.parametrize("call,tags", [
    (search(), ["public"]), (search(max_results=3, category="news"), ["remote", "public"]),
    (pages("https://example.invalid/a", "https://example.invalid/b"), ["remote"]),
], ids=["search", "search-options", "pages"])
def test_an_agreed_public_read_is_counted_and_still_refused(tmp_path, call, tags):
    with trial(tmp_path, call, {**ALLOW, "risk_tags": tags}) as run:
        run.start()
        result = _no_card_outcome(run, "web")
        _assert_no_card_denied(run, result, "risk_tag")
        assert run.executions() == ["read"] and "没有给出用户的原话" in result["error"]
        row = recorded(run)
        assert row["web_rule"] == "would_allow"
        assert report(run) == {
            "calls": 1, "auto_allowed": 0, "denied_by_reason": {"risk_tag": 1}, "risk_tag_denials": {"would_allow": 1},
            "would_allow_request_ids": [row["request_id"]],
        }


@pytest.mark.parametrize("call,output,expected", [
    (search(), {"quote": "  "}, "quote_mismatch"),
    (search(), {"quote": "words nobody said"}, "quote_mismatch"),
    (search(), {"risk_tags": ["public", "credential"]}, "other_tag"),
    (search("weather " * 100), {}, "arguments_incomplete"),
    (pages(*(f"https://example.invalid/{'a' * 200}/{n}" for n in range(4))), {}, "arguments_incomplete"),
    (search("weather api_key=sk-fixture0123456789abcdefghijkl"), {}, "arguments_incomplete"),
], ids=["blank-quote", "invented-quote", "other-tag", "long-query", "long-pages", "hidden-secret"])
def test_a_read_outside_the_rule_says_which_condition_failed(tmp_path, call, output, expected):
    with trial(tmp_path, call, {**ALLOW, **output}) as run:
        run.start()
        _assert_no_card_denied(run, _no_card_outcome(run, "web"), "risk_tag")
        assert run.executions() == ["read"] and recorded(run)["web_rule"] == expected
        assert report(run)["risk_tag_denials"] == {expected: 1} and report(run)["would_allow_request_ids"] == []


def test_another_tool_with_the_same_name_is_not_a_candidate(tmp_path):
    with trial(tmp_path, search(), other_web=True) as run:
        run.start()
        _assert_no_card_denied(run, _no_card_outcome(run, "web"), "risk_tag")
        assert recorded(run)["web_rule"] == "other_tool"


@pytest.mark.parametrize("output,reason", [
    ({"decision": "deny", "risk_tags": ["public"]}, "reviewer_deny"), ({"risk_tags": []}, None), ({"quote": "测试"}, None),
], ids=["model-denied", "no-tag", "verified-quote"])
def test_nothing_is_recorded_when_the_tag_did_not_decide(tmp_path, output, reason):
    with trial(tmp_path, search(), {**ALLOW, **output}) as run:
        run.start("测试")
        result = _no_card_outcome(run, "web") if reason else run.result("web")
        assert (run.executions() == ["read", "web"]) == (reason is None) and bool(result["code"]) == bool(reason)
        assert recorded(run)["web_rule"] is None
        assert report(run)["auto_allowed"] == (reason is None) and report(run)["risk_tag_denials"] == {}


def test_a_tightening_preference_or_withdrawn_consent_is_never_a_candidate(tmp_path):
    output = {**ALLOW, "matched_policy": [POLICY["deny_guidance"][0]["id"]]}
    with trial(tmp_path / "policy", search(), output) as run:
        assert not control(run, "/approval review policy set " + json.dumps(POLICY))["error"]
        assert not control(run, "/approval review policy auto on")["error"]
        _grant_reviewer(run.proc, run.wait, "auto")
        run.start()
        _assert_no_card_denied(run, _no_card_outcome(run, "web"), "user_policy")
        assert recorded(run)["web_rule"] is None
    with trial(tmp_path / "revoked", search(), hold=True) as run:
        run.start()
        _poll(lambda: run.server.posts)
        _send(run.proc, type="command", cmd="/approval review revoke auto")
        assert not run.wait(lambda event: event.get("type") == "approval_shadow_status")["error"]
        run.server.release.set()
        _assert_no_card_denied(run, _no_card_outcome(run, "web"), "permission_revoked")
        assert recorded(run)["web_rule"] is None


def test_other_tools_are_not_judged_by_the_web_rule(tmp_path):
    with _trial(tmp_path, no_card=True, calls=[_call()], output=ALLOW) as run:
        run.start()
        _assert_no_card_denied(run, _no_card_outcome(run, "candidate"), "risk_tag")
        assert run.completed()[0]["web_rule"] is None and report(run)["calls"] == 0


def test_only_the_built_in_readers_carry_the_mark():
    registry = ToolRegistry()
    register_web_tools(registry, None)
    assert {tool.name for tool in registry._tools.values() if tool.public_web_read} == {"search_web", "web_extract"}


def test_earlier_denials_count_as_unknown(tmp_path):
    path = tmp_path / "approvals.db"
    ApprovalInbox(path).close()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE auto_review_shadow DROP COLUMN web_rule")
        db.execute("INSERT INTO approval_requests (request_id, state, request_json, created_at, updated_at) "
                   "VALUES ('old', 'denied', '{}', '2026-12-23T00:00:00+00:00', '2026-12-23T00:00:00+00:00')")
        db.execute("INSERT INTO auto_review_shadow (request_id, created_at, tool, rule_verdict, mode, applied, card_reason, "
                   "model_decision, risk_tags, sent_at, completed_at) VALUES ('old', '2026-12-23T00:00:00+00:00', 'search_web', "
                   "'none', 'auto', 'auto_denied', 'risk_tag', 'allow', '[\"public\"]', '2026-12-23T00:00:00+00:00', "
                   "'2026-12-23T00:00:00+00:00')")
    expected = {"calls": 1, "auto_allowed": 0, "denied_by_reason": {"risk_tag": 1}, "risk_tag_denials": {"unknown": 1},
                "would_allow_request_ids": []}
    with closing(sqlite3.connect(path)) as db:  # a report before the first start with this version
        assert make_report(db)["auto"]["web_rule"] == expected
    ApprovalInbox(path).close()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT web_rule FROM auto_review_shadow").fetchone() == (None,)
        assert make_report(db)["auto"]["web_rule"] == expected


def test_auto_web_activity_includes_unreviewed_calls_and_keeps_approval_counts(tmp_path):
    plain = _call("search_web", id="plain", query="ordinary first query")
    extract = _call("web_extract", id="page", urls=["https://example.invalid/ordinary"])
    calls = [plain, extract, READ, search()]
    with _trial(tmp_path, no_card=True, policy="permissive", mock_web=True, calls=calls, output=ALLOW) as run:
        repository(run.project)
        run.start()
        _assert_no_card_denied(run, _no_card_outcome(run, "web"), "risk_tag")
        assert run.executions() == ["plain", "page", "read"]
        with closing(sqlite3.connect(run.db)) as db:
            auto = make_report(db)["auto"]
            assert auto["web_rule"]["calls"] == 1 and auto["web_rule"]["risk_tag_denials"] == {"would_allow": 1}
            assert auto["web_activity"] == {
                "search_web": {"attempted": 2, "executed": 1}, "web_extract": {"attempted": 1, "executed": 1},
            }
            assert not make_report(db, "2999-01-01")["auto"]["web_activity"]
            assert "ordinary first query" not in str(list(db.execute("SELECT * FROM review_web_activity")))


@pytest.mark.parametrize("mode", ["manual", "yolo", "other", "worker"])
def test_activity_only_counts_auto_builtins_including_workers(tmp_path, mode):
    (tmp_path / "delegate-work").mkdir()
    call = {**search(), "delegated": mode == "worker"}
    with _trial(tmp_path, tier="manual" if mode == "manual" else "auto", no_card=True,
                policy="permissive", mock_web=True, other_web=mode == "other", calls=[call]) as run:
        if mode == "yolo":
            assert run.command("/approval yolo")["tier"] == "yolo"
        run.start()
        assert not run.result("web")["code"]
        with closing(sqlite3.connect(run.db)) as db:
            assert make_report(db)["auto"]["web_activity"] == (
                {"search_web": {"attempted": 1, "executed": 1}} if mode == "worker" else {}
            )


def test_old_database_has_no_counts_for_calls_outside_review(tmp_path):
    path = tmp_path / "approvals.db"
    ApprovalInbox(path).close()
    with closing(sqlite3.connect(path)) as db:
        db.execute("DROP TABLE IF EXISTS review_web_activity")
        assert make_report(db)["auto"]["web_activity"] == {}
