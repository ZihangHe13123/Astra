import pytest

from agent.runtime.approval_inbox import ApprovalInbox, safe_approval_request
from agent.runtime.event_stream import safe_replay_event


@pytest.mark.parametrize("source,eligible", [("auto_deny", True), ("gui", False)])
def test_no_card_rule_eligibility(tmp_path, source, eligible):
    import sqlite3
    from contextlib import closing

    with closing(ApprovalInbox(tmp_path / "approvals.db")) as inbox:
        for index, decision in enumerate(["once"] * 5 + ["deny"]):
            rec = inbox.create({"grant_key": "fixture"}, session_id="s", task_id="", surface="gui")
            inbox.resolve(rec.request_id, decision, source=source if decision == "deny" else "gui")
            with closing(sqlite3.connect(inbox.path)) as db:
                db.execute("UPDATE approval_requests SET created_at=? WHERE request_id=?",
                           (f"2026-11-{index + 10}T10:00:00Z", rec.request_id))
                db.commit()
        assert inbox.rule_eligible("fixture") is eligible


def test_inbox_persists_only_bounded_frontend_request(tmp_path):
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    record = inbox.create(
        {
            "request_id": "approval-1",
            "tool_name": "write_file",
            "risk": "write",
            "reason": "needs permission",
            "agent_reason": "需要读取这份文件来核对当前配置。",
            "reason_source": "agent",
            "target": "allowed.txt",
            "approval_title": "Read host file",
            "approval_summary": "Read the requested file",
            "approval_effect": "Read only",
            "approval_boundary": "This file only",
            "scope_kind": "file",
            "workspace": "C:/workspace",
            "outside_workspace": True,
            "targets": ["allowed.txt"],
            "compound_command_count": 20,
            "arguments": {"path": "allowed.txt", "secret": "x" * 5_000},
            "raw_arguments": {"api_key": "must-not-persist"},
            "preview": "p" * 30_000,
        },
        session_id="session-1",
        task_id="task-1",
        surface="channel",
        channel="qq",
    )

    assert record.state == "pending"
    assert record.request["tool_name"] == "write_file"
    assert record.request["approval_title"] == "Read host file"
    assert record.request["agent_reason"] == "需要读取这份文件来核对当前配置。"
    assert record.request["reason_source"] == "agent"
    assert record.request["approval_boundary"] == "This file only"
    assert record.request["scope_kind"] == "file"
    assert record.request["outside_workspace"] is True
    assert record.request["targets"] == ["allowed.txt"]
    assert record.request["compound_command_count"] == 20
    assert "raw_arguments" not in record.request
    assert len(record.request["arguments"]["secret"]) <= 4_001
    assert len(record.request["preview"]) <= 24_001
    assert ApprovalInbox(tmp_path / "approvals.db").get("approval-1") == record


@pytest.mark.parametrize(("field", "limit"), [("to", 500), ("subject", 500), ("via", 500), ("text", 8_000)])
def test_send_draft_inbox_marks_clipping_not_a_literal_ellipsis(field, limit):
    for value, clipped in [("x" * (limit - 1) + "…", False), ("x" * limit + "…", True),
                           ("x" * limit + "PRIVATE-TAIL", True)]:
        draft = safe_approval_request({"draft": {"text": "body", field: value}})["draft"]
        assert draft[field] == (value[:limit] + "…" if clipped else value)
        assert draft.get("truncated", False) is clipped
        assert safe_approval_request({"draft": draft})["draft"] == draft


def test_send_draft_preserves_upstream_marker_through_inbox_and_replay(tmp_path):
    draft = {"text": "producer's bounded prefix", "truncated": True}
    path = tmp_path / "approvals.db"
    record = ApprovalInbox(path).create({"draft": draft})
    stored = ApprovalInbox(path).get(record.request_id)
    assert stored.request["draft"] == draft
    event = safe_replay_event({"type": "tool_approval_request", **stored.public()})
    assert event["draft"] == draft


def test_send_draft_redacted_takeover_replays_only_an_incomplete_marker(tmp_path):
    base = {"kind": "computer_foreground_takeover", "choices": ["once", "deny"]}
    assert "draft" not in safe_approval_request(base)
    path = tmp_path / "approvals.db"
    record = ApprovalInbox(path).create({**base, "draft": {
        "to": "PRIVATE-TO", "subject": "PRIVATE-SUBJECT", "via": "PRIVATE-APP", "text": "PRIVATE-BODY",
    }})
    stored = ApprovalInbox(path).get(record.request_id)
    assert stored.offered_choices is None
    assert stored.request == {**base, "choices": ["deny"], "draft": {"truncated": True}}
    event = safe_replay_event({"type": "tool_approval_request", **stored.public()})
    assert event["draft"] == {"truncated": True}
    assert "PRIVATE-" not in repr(event)


@pytest.mark.parametrize("draft", [
    {"text": "approved words", "unsupported_recipients": "PRIVATE-EXTRA"},
    {"text": "approved words", "subject": {"internal": "PRIVATE-SUBJECT"}},
    ["PRIVATE-WRONG-SHAPE"],
])
def test_send_draft_replay_cannot_turn_unsupported_disclosure_into_a_complete_draft(draft):
    safe = safe_approval_request({"draft": draft})
    replay = safe_replay_event({"type": "tool_approval_request", **safe})
    assert replay["draft"]["truncated"] is True
    assert "PRIVATE-" not in repr(replay)


def test_resolve_is_atomic_and_pending_only(tmp_path):
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    inbox.create({"tool_name": "shell", "risk": "execute"}, request_id="approval-1")

    approved = inbox.resolve("approval-1", "session")

    assert approved is not None
    assert approved.state == "approved"
    assert approved.decision == "session"
    assert inbox.resolve("approval-1", "deny") is None
    assert inbox.get("approval-1") == approved


def test_restart_marks_waiting_requests_orphaned_without_granting(tmp_path):
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    inbox.create({"tool_name": "write_file", "risk": "write"}, request_id="approval-1")
    inbox.create({"tool_name": "shell", "risk": "execute"}, request_id="approval-2")
    inbox.resolve("approval-2", "deny")

    assert inbox.recover_orphaned() == []
    inbox.close()  # the original waiting backend is gone
    orphaned = ApprovalInbox(inbox.path).recover_orphaned()

    assert [item.request_id for item in orphaned] == ["approval-1"]
    assert orphaned[0].state == "orphaned"
    assert orphaned[0].decision == ""
    assert inbox.get("approval-2").state == "denied"


def test_safe_request_drops_unknown_fields():
    safe = safe_approval_request(
        {
            "tool_name": "git_commit",
            "reason": "requested",
            "arguments": {"message": "safe summary"},
            "internal_token": "hidden",
        }
    )

    assert safe == {
        "tool_name": "git_commit",
        "reason": "requested",
        "arguments": {"message": "safe summary"},
    }


def test_takeover_action_classes_survive_durable_roundtrip_without_private_fields(tmp_path):
    path = tmp_path / "approvals.db"
    record = ApprovalInbox(path).create(
        {
            "request_id": "takeover-1",
            "choices": ["once", "session", "deny"],
            "tool_name": "computer_act",
            "risk": "write",
            "kind": "computer_foreground_takeover",
            "reason": "Background mode cannot perform this fragment.",
            "detail": "/Users/private/detail.docx",
            "target": "PID 4242 private target",
            "operation": "Type DO-NOT-PERSIST",
            "preview": "private screenshot ref",
            "scope": "opaque-session-hash",
            "arguments": {
                "application": "WPS Office",
                "window": "Annual report",
                "reason": "Foreground input is required.",
                "action_classes": ["scroll", "click", "unknown-private-class", 7],
                "expected_effect": "Scroll and select one paragraph.",
                "pid": 4242,
                "path": "/Users/private/report.docx",
                "text": "DO-NOT-PERSIST",
                "plan_ref": "private-plan-ref",
                "takeover_ref": "private-takeover-ref",
                "digest": "private-digest",
            },
        },
        request_id="takeover-1",
    )

    replayed = ApprovalInbox(path).get("takeover-1")

    assert replayed == record
    assert replayed.request["choices"] == ["once", "session", "deny"]
    assert replayed.request["arguments"] == {
        "application": "WPS Office",
        "window": "Annual report",
        "reason": "Foreground input is required.",
        "action_classes": ["scroll", "click"],
        "expected_effect": "Scroll and select one paragraph.",
    }
    encoded = repr(replayed.request)
    for private in (
        "opaque-session-hash", "4242", "/Users/private", "DO-NOT-PERSIST", "private screenshot ref",
        "private-plan-ref", "private-takeover-ref", "private-digest", "unknown-private-class",
    ):
        assert private not in encoded


@pytest.mark.parametrize("present_result", [True, False])
def test_takeover_presentation_flag_roundtrips_as_a_boolean(tmp_path, present_result):
    path = tmp_path / "approvals.db"
    record = ApprovalInbox(path).create({
        "kind": "computer_foreground_takeover", "choices": ["once", "deny"],
        "arguments": {"present_result": present_result, "plan_ref": "private"},
    })

    replayed = ApprovalInbox(path).get(record.request_id)
    assert replayed.request["arguments"] == {"present_result": present_result}
    assert replayed.request["arguments"]["present_result"] is present_result
    assert replayed.request["choices"] == ["once", "deny"]


@pytest.mark.parametrize("value", ["true", 1, 0, None, {"text": "private"}])
def test_takeover_drops_non_boolean_presentation_flags(value):
    safe = safe_approval_request({
        "kind": "computer_foreground_takeover", "arguments": {"present_result": value},
    })
    assert safe["arguments"] == {}


def test_takeover_rejects_non_list_action_classes():
    safe = safe_approval_request({
        "kind": "computer_foreground_takeover",
        "arguments": {"application": "WPS Office", "action_classes": "scroll"},
    })

    assert safe["arguments"] == {"application": "WPS Office"}


def test_non_takeover_action_classes_keep_legacy_string_bounding():
    safe = safe_approval_request({
        "kind": "custom_approval",
        "arguments": {"action_classes": "custom-action"},
    })

    assert safe["arguments"] == {"action_classes": "custom-action"}


def test_only_creating_instance_can_settle_a_pending_row(tmp_path):
    original = ApprovalInbox(tmp_path / "approvals.db")
    another = ApprovalInbox(original.path)
    record = original.create({"tool_name": "read_file"}, session_id="fixture")
    assert another.resolve(record.request_id, "once") is None
    assert another.cancel(record.request_id) is None
    assert another.get(record.request_id) == record
    assert original.resolve(record.request_id, "once").state == "approved"
    original.close()


def test_owner_and_source_never_enter_replay_or_user_options(tmp_path):
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    record = inbox.create({"owner_instance_id": "untrusted", "choices": ["once", "timed_out", "deny"]})
    assert record.owner_instance_id != "untrusted" and record.owner_file_id
    assert record.public()["choices"] == ["once", "deny"]
    assert not {"owner_instance_id", "owner_file_id", "audit_session", "audit_branch"} & record.public().keys()
    assert inbox.resolve(record.request_id, "timed_out").state == "denied"
    inbox.close()


def test_migration_adds_unseen_shadow_columns(tmp_path):
    import sqlite3
    from contextlib import closing
    from agent.cli.auto_review_report import make_report

    path = tmp_path / "legacy.db"
    with closing(ApprovalInbox(path)) as inbox:
        old = inbox.create({"tool_name": "execute_shell"})
    with sqlite3.connect(path) as db:
        db.executescript("""
            DROP TABLE auto_review_shadow;
            CREATE TABLE auto_review_shadow (
                request_id TEXT PRIMARY KEY REFERENCES approval_requests(request_id),
                created_at TEXT NOT NULL, tool TEXT NOT NULL, rule_verdict TEXT NOT NULL,
                hard_floor_kind TEXT, model_id TEXT, prompt_version TEXT, model_decision TEXT,
                reason TEXT, quote TEXT, quote_verified INTEGER NOT NULL DEFAULT 0,
                risk_tags TEXT NOT NULL DEFAULT '[]', final_verdict TEXT, skip_reason TEXT, error TEXT,
                snippet_metadata TEXT NOT NULL DEFAULT '[]', redaction_counts TEXT NOT NULL DEFAULT '{}',
                input_chars INTEGER NOT NULL DEFAULT 0, latency_ms REAL, input_tokens INTEGER,
                output_tokens INTEGER, cost_usd REAL, retry_count INTEGER NOT NULL DEFAULT 0,
                sent_at TEXT, completed_at TEXT, mode TEXT NOT NULL DEFAULT 'shadow', applied TEXT,
                card_reason TEXT, sampled INTEGER NOT NULL DEFAULT 0
            );
        """)
        db.execute("INSERT INTO auto_review_shadow(request_id,created_at,tool,rule_verdict,mode) VALUES (?,?,?,?,?)",
                   (old.request_id, old.created_at, "execute_shell", "none", "auto"))
        assert make_report(db)["auto"]["unseen"] == {
            "count": 0, "named": {"latest": 0, "earlier": 0, "none": 0}, "shadow_reviews": 0,
            "shadow_allows": 0, "card_human_results": {"approved": 0, "denied": 0}, "shadow_allow_human_denied": 0,
        }
    with closing(ApprovalInbox(path)) as inbox, sqlite3.connect(path) as db:
        columns = {column[1] for column in db.execute("PRAGMA table_info(auto_review_shadow)")}
        assert {"unseen_code", "unseen_named", "unseen_terms", "finish_reason", "reasoning_tokens"} <= columns
        query = "SELECT unseen_code, unseen_named, unseen_terms FROM auto_review_shadow WHERE request_id=?"
        assert db.execute(query, (old.request_id,)).fetchone() == (0, "", "[]")
        new = inbox.create({"tool_name": "execute_shell"})
        assert inbox.start_shadow_review(new.request_id, new.created_at, "execute_shell", rule_verdict="none",
                                         hard_floor_kind=None, prompt_version="v5", snippet_metadata="[]",
                                         redaction_counts="{}", input_chars=0, unseen_code=True,
                                         unseen_named="latest", unseen_terms='["strata"]')
        assert db.execute(query, (new.request_id,)).fetchone() == (1, "latest", '["strata"]')
        inbox.finish_shadow_review(new.request_id, {"finish_reason": "length", "reasoning_tokens": 512})
        report = make_report(db)
        assert report["finish_reasons"] == {"length": 1} and report["reasoning_tokens"] == 512
        assert report["auto"]["finish_reasons"] == {} and report["auto"]["reasoning_tokens"] is None


def test_migration_preserves_legacy_columns_values_and_terminal_states(tmp_path):
    import sqlite3

    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE approval_requests(
            request_id TEXT PRIMARY KEY, session_id TEXT NOT NULL DEFAULT '', task_id TEXT NOT NULL DEFAULT '',
            surface TEXT NOT NULL DEFAULT 'tui', channel TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
            decision TEXT NOT NULL DEFAULT '', request_json TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, resolved_at TEXT)""")
        for state in ("pending", "approved", "denied", "cancelled", "orphaned"):
            db.execute("INSERT INTO approval_requests(request_id,state,request_json,created_at,updated_at)"
                       " VALUES (?,?, '{}','past','past')", (state, state))
        old_columns = list(db.execute("PRAGMA table_info(approval_requests)"))
        old_rows = list(db.execute("SELECT * FROM approval_requests ORDER BY request_id"))
    inbox = ApprovalInbox(path)
    assert inbox.recover_orphaned() == []
    with sqlite3.connect(path) as db:
        columns = list(db.execute("PRAGMA table_info(approval_requests)"))
        assert columns[:len(old_columns)] == old_columns
        added = columns[len(old_columns):]
        assert added and all(not not_null and default is None for _, _, _, not_null, default, _ in added)
        rows = list(db.execute("SELECT * FROM approval_requests ORDER BY request_id"))
        assert [r[:len(old_columns)] for r in rows] == old_rows
        assert all(value is None for r in rows for value in r[len(old_columns):])
