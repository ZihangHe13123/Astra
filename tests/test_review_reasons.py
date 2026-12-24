"""A denial says why in fixed categories; the reviewer's own words go nowhere."""

import json
import os
import sqlite3
from contextlib import closing

import pytest

from agent.cli.auto_review_report import make_report
from agent.runtime.approval_inbox import ApprovalInbox
from agent.runtime.peer_link import PeerLink
from test_approval_policy import POLICY, control
from test_auto_review import VALID_OUTPUT, _call, _grant_reviewer, _poll, _send
from test_auto_trial import _assert_no_card_denied, _no_card_outcome, _push, _trial

PRIVATE = "PRIVATE_RATIONALE_27182"
DENY = {**VALID_OUTPUT, "decision": "deny", "reason": PRIVATE}


def _nowhere(run, text):
    """Not in the database files, the events, the report or the backend's own output."""
    for path in run.root.rglob("*"):
        if path.is_file() and path.name != "fixture.json" and path.stat().st_size < 50_000_000:
            assert text.encode() not in path.read_bytes(), path
    assert text not in json.dumps(run.seen, ensure_ascii=False)
    with closing(sqlite3.connect(run.db)) as db:
        assert text not in json.dumps(make_report(db), ensure_ascii=False)


@pytest.mark.parametrize("policy", [False, True], ids=["plain", "preferences-sent"])
def test_a_denial_shows_and_stores_only_the_category(tmp_path, policy):
    with _trial(tmp_path, no_card=True, calls=[_call()], output={**DENY, "reason_code": "out_of_scope"}) as run:
        if policy:
            assert not control(run, "/approval review policy set " + json.dumps(POLICY))["error"]
            assert not control(run, "/approval review policy auto on")["error"]
            _grant_reviewer(run.proc, run.wait, "auto")
        run.start()
        result = _no_card_outcome(run, "candidate")
        _assert_no_card_denied(run, result, "reviewer_deny")
        assert "审查模型没有同意，原因是超出任务范围。" in result["error"]
        assert "reviewer_" not in result["error"] and "out_of_scope" not in result["error"]
        row, = run.completed()
        assert (row["reason_code"], row["reason"], row["model_decision"]) == ("out_of_scope", None, "deny")
        assert row["turn_origin"] == "person"
        with closing(sqlite3.connect(run.db)) as db:
            assert make_report(db)["auto"]["reason_codes"] == {"out_of_scope": 1}
        _nowhere(run, PRIVATE)


def test_a_shadow_review_stores_only_the_category(tmp_path):
    with _trial(tmp_path, tier="manual", shadow=True, calls=[_call()], output={**DENY, "reason_code": "destructive"}) as run:
        run.start()
        card = run.card()
        row, = run.completed()
        run.vote(card, "deny")
        run.result()
        assert (row["mode"], row["reason_code"], row["reason"], row["final_verdict"]) == ("shadow", "destructive", None, "deny")
        _nowhere(run, PRIVATE)


@pytest.mark.parametrize("extra", [{}, {"reason_code": PRIVATE}, {"reason_code": ["unclear"]}, {"reason_code": None}],
                         ids=["missing", "unknown", "list", "null"])
@pytest.mark.parametrize("decision", ["allow", "deny"])
def test_a_missing_or_unknown_category_never_changes_the_verdict(tmp_path, extra, decision):
    with _trial(tmp_path, no_card=True, calls=[_call()], output={**VALID_OUTPUT, "decision": decision, **extra}) as run:
        run.start()
        result = _no_card_outcome(run, "candidate")
        row, = run.completed()
        assert (row["error"], row["final_verdict"]) == (None, decision)
        if decision == "allow":
            assert run.executions() == ["candidate"] and row["reason_code"] is None
        else:
            _assert_no_card_denied(run, result, "reviewer_deny")
            assert row["reason_code"] == "unspecified" and "没有说明原因" in result["error"]
        _nowhere(run, PRIVATE)


@pytest.mark.parametrize("quote,status,said", [
    (None, "absent", "没有给出用户的原话"), ("  ", "mismatch", "和用户说的对不上"), (PRIVATE, "mismatch", "和用户说的对不上"),
    ("测试", "verified", ""),
], ids=["none", "blank", "invented", "verified"])
def test_an_approval_with_a_risk_tag_says_what_is_missing(tmp_path, quote, status, said):
    output = {**VALID_OUTPUT, "quote": quote, "risk_tags": ["remote", "delete"]}
    with _trial(tmp_path, no_card=True, calls=[_call()], output=output) as run:
        run.start("测试")
        result = _no_card_outcome(run, "candidate")
        row, = run.completed()
        assert row["quote_status"] == status and row["quote"] is None  # the words themselves are not kept
        if status == "verified":
            assert run.executions() == ["candidate"]
        else:
            _assert_no_card_denied(run, result, "risk_tag")
            assert "审查模型同意了" in result["error"] and said in result["error"]
            assert "远程" in result["error"] and "删除" in result["error"]
        _nowhere(run, PRIVATE)


def test_a_tightening_preference_is_named_without_its_content(tmp_path):
    output = {**VALID_OUTPUT, "reason_code": "private_data", "matched_policy": [POLICY["deny_guidance"][0]["id"]]}
    with _trial(tmp_path, no_card=True, calls=[_call()], output=output) as run:
        assert not control(run, "/approval review policy set " + json.dumps(POLICY))["error"]
        run.start()
        unsent = _no_card_outcome(run, "candidate")
        assert unsent["card_reason"] == "user_policy" and "没有送审" in unsent["error"] and not run.server.posts
        run.wait(lambda e: e.get("type") == "done")
        assert not control(run, "/approval review policy auto on")["error"]
        _grant_reviewer(run.proc, run.wait, "auto")
        run.start("再来一次")
        run.seen.clear()
        result = run.result()
        assert "收紧偏好" in result["error"] and "没有送审" not in result["error"] and len(run.server.posts) == 1
        assert not any(item["text"] in result["error"] for item in POLICY["deny_guidance"])


def test_a_denial_after_consent_was_withdrawn_says_so(tmp_path):
    with _trial(tmp_path, no_card=True, calls=[_call()], hold=True) as run:
        run.start()
        _poll(lambda: run.server.posts)
        _send(run.proc, type="command", cmd="/approval review revoke auto")
        assert not run.wait(lambda event: event.get("type") == "approval_shadow_status")["error"]
        run.server.release.set()
        result = _no_card_outcome(run, "candidate")
        _assert_no_card_denied(run, result, "permission_revoked")
        assert "外发同意" in result["error"] and "没能给出结论" not in result["error"] and "没有送审" not in result["error"]
        row, = run.completed()
        assert row["sent_at"] and (row["model_decision"], row["reason_code"], row["quote_status"]) == (None, None, None)


def _requester(run):
    asker = PeerLink(os.environ["ASTRA_PEER_DB"])
    asker.join("personal", "个人对话")
    return asker, _poll(asker.peers)[0]["peer_id"]


@pytest.mark.parametrize("case", ["open", "ended", "subagent"])
def test_work_from_another_session_is_told_how_to_reach_the_person(tmp_path, case):
    (tmp_path / "delegate-work").mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("fixture")
    call = {**_call("read_file", path=str(outside)), "delegated": True, "worker": True} if case == "subagent" else _push("candidate")
    calls = [_call("peer_task_update", id="report", task_id="THE_TASK", state="completed", text="done"), call] if case == "ended" else [call]
    with _trial(tmp_path, no_card=True, policy="permissive", mock_shell_execution=True, turns={"peer_message": calls},
                output={**DENY, "reason_code": "no_request"}) as run:
        asker, target = _requester(run)
        task = asker.send("看看项目状态", to=target)["task_id"]
        result = _no_card_outcome(run, "candidate")
        _assert_no_card_denied(run, result, "reviewer_deny" if case == "subagent" else "hard_floor")
        assert "下一条消息" not in result["error"] and "在聊天里" not in result["error"]
        told = "peer_task_update" in result["error"], "input-required" in result["error"], task in result["error"]
        assert told == ((True,) * 3 if case == "open" else (False,) * 3)
        assert ("上级" in result["error"]) == (case == "subagent")
        row = next(r for r in run.completed(1) if r["card_reason"])
        assert row["turn_origin"] == "peer_task" and not row["handoff_attached"]


def test_what_started_the_turn_is_recorded(tmp_path):
    turns = {"交给别人": [_call("peer_send", id="hand", to="个人对话", text="端口是多少")], "peer_message": [_push("reply")],
             "session_wakeup": [_push("wake", "wake")]}
    with _trial(tmp_path, no_card=True, policy="permissive", mock_shell_execution=True, turns=turns, instant_wakeup=True) as run:
        asker, _ = _requester(run)
        run.start("交给别人")
        [question] = _poll(asker.claim_inbox)
        asker.update(question["task_id"], "completed", "8080")
        reply = _no_card_outcome(run, "reply")
        assert "下一条消息" in reply["error"] and "input-required" not in reply["error"]
        run.wait(lambda e: e.get("type") == "done")
        _send(run.proc, type="command", cmd="/wakeup after 0 check fixture")
        _no_card_outcome(run, "wake")
        with closing(sqlite3.connect(run.db)) as db:
            seen = dict(db.execute("SELECT json_extract(a.request_json, '$.call_id'), s.turn_origin FROM approval_requests a "
                                   "JOIN auto_review_shadow s USING (request_id)"))
            report = make_report(db)["auto"]["by_origin"]
        assert (seen["reply"], seen["wake"]) == ("peer_reply", "other")
        assert report["peer_reply"]["blocked_locally"] == report["other"]["blocked_locally"] == 1


def test_records_from_before_keep_their_reason_and_count_as_unknown(tmp_path):
    path = tmp_path / "approvals.db"
    ApprovalInbox(path).close()
    with closing(sqlite3.connect(path)) as db, db:
        for column in ("reason_code", "turn_origin", "handoff_attached", "quote_status"):
            db.execute(f"ALTER TABLE auto_review_shadow DROP COLUMN {column}")
        db.execute("INSERT INTO approval_requests (request_id, state, request_json, created_at, updated_at) "
                   "VALUES ('old', 'denied', '{}', '2026-12-20T00:00:00+00:00', '2026-12-20T00:00:00+00:00')")
        db.execute("INSERT INTO auto_review_shadow (request_id, created_at, tool, rule_verdict, mode, applied, card_reason, "
                   "model_decision, reason, sent_at, completed_at) VALUES ('old', '2026-12-20T00:00:00+00:00', 'x', 'none', 'auto', "
                   "'auto_denied', 'reviewer_deny', 'deny', 'old words', '2026-12-20T00:00:00+00:00', '2026-12-20T00:00:00+00:00')")
    with closing(sqlite3.connect(path)) as db:  # a report before the first start with this version
        assert make_report(db)["auto"]["reason_codes"] == {"unknown": 1}
    ApprovalInbox(path).close()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT reason, reason_code, turn_origin FROM auto_review_shadow").fetchone() == ("old words", None, None)
        report = make_report(db)["auto"]
    assert report["reason_codes"] == {"unknown": 1} and report["by_origin"]["unknown"]["model_denied"] == 1
    assert "old words" not in json.dumps(report)
