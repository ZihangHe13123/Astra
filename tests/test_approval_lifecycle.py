"""Exercise approval persistence through real backend processes, using only local fixtures."""

import json
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.channels.weixin import WeixinAccount, WeixinStore
from agent.runtime.approval_inbox import ApprovalInbox
from agent.runtime.session_store import SessionStore
from test_backend_task_protocol import (
    _ApprovalOpenAIHandler, _start_question_protocol_backend, _stop_protocol_backend,
)
from weixin_fixture import BOT_ID, BOT_TOKEN, OWNER, FakeIlink


# Observe the database from inside the registered tool, before its first side effect.
# The transport, approval handler, SQLite commit, registry and tool are otherwise real.
BOOTSTRAP = """
import json, os, sqlite3
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from agent.cli import backend
from agent.channels import approvals
from agent.runtime.approval_inbox import ApprovalInbox
from agent.runtime.tools.registry import ToolRegistry

if proof := os.environ.get('TEST_APPROVAL_DEFERRED_CHECK'):
    connect = ApprovalInbox._connection
    @contextmanager
    def checked_connection(inbox):
        with connect(inbox) as db:
            db.execute("PRAGMA foreign_keys=ON")
            yield db
            if db.in_transaction and db.execute("PRAGMA foreign_key_check").fetchone():
                Path(proof).touch()  # UPDATE succeeded; SQLite will reject its COMMIT.
    ApprovalInbox._connection = checked_connection

register = ToolRegistry.register
def observe(registry, tool, **kwargs):
    if tool.name == 'write_file':
        original = tool.fn
        async def write(*args, **kwargs):
            with sqlite3.connect(os.environ['ASTRA_APPROVAL_DB']) as db:
                row = db.execute("SELECT request_id, state, decision FROM approval_requests "
                                 "WHERE json_extract(request_json, '$.call_id') = 'call-write-approval'").fetchone()
            with Path(os.environ['TEST_APPROVAL_TRACE']).open('a') as stream:
                stream.write(json.dumps(row) + '\\n')
            return await original(*args, **kwargs)
        tool.fn = write
    return register(registry, tool, **kwargs)
ToolRegistry.register = observe
execute = ToolRegistry.execute
async def observe_result(registry, name, *args, **kwargs):
    result = await execute(registry, name, *args, **kwargs)
    if name == 'write_file':
        backend._send({'type': 'fixture_registry_result', **{k: result.get(k) for k in ('code', 'error_type', 'error')}})
    return result
ToolRegistry.execute = observe_result
approvals.APPROVAL_SECONDS = float(os.environ.get('TEST_APPROVAL_SECONDS', '300'))
backend.await_chat_approval = partial(backend.await_chat_approval, timeout=approvals.APPROVAL_SECONDS)
raise SystemExit(backend.run())
"""


def _send(proc, data):
    proc.stdin.write(json.dumps(data) + "\n")
    proc.stdin.flush()


@contextmanager
def running_backend(root, *, channel=False, channel_timeout=0.5, deferred_check=False):
    state = root / "state"
    workspace = root / "project"
    workspace.mkdir()
    db = root / "approvals.db"
    trace = root / "invocations.jsonl"
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ApprovalOpenAIHandler)
    server.call_number = 0
    server.target_path = workspace / "fixture.txt"
    server.target_content = "allowed only after commit"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ilink = FakeIlink() if channel else None
    env = {"ASTRA_HOME": str(state), "TEST_APPROVAL_TRACE": str(trace), "AGENT_TOOL_POLICY": "locked"}
    proc = None
    if deferred_check:
        env["TEST_APPROVAL_DEFERRED_CHECK"] = str(root / "before-commit")
    try:
        if ilink:
            WeixinStore(state / "channels" / "weixin").save_account(WeixinAccount(BOT_ID, BOT_TOKEN, ilink.base, OWNER))
            config = root / "channels.json"
            config.write_text(json.dumps({"weixin": {"enabled": True, "keep_awake": False}}))
            env.update(ASTRA_CHANNEL_CONFIG=str(config), ASTRA_WEIXIN_BASE_URL=ilink.base,
                       ASTRA_WEIXIN_CDN_URL=ilink.cdn, TEST_APPROVAL_SECONDS=str(channel_timeout))
        proc, _, seen, wait = _start_question_protocol_backend(
            root, server.server_port, "approval_owner_fixture",
            env_overrides=env, workdir=workspace, bootstrap_code=BOOTSTRAP,
        )
        wait(lambda e: e.get("type") == "model_info", timeout=35)
        if ilink:
            ilink.inbound.put(ilink.text_message("write the fixture", context_token="fixture", message_id="req"))
        else:
            _send(proc, {"type": "message", "text": "write the fixture"})
        card = wait(lambda e: e.get("type") == "tool_approval_request", timeout=35)
        yield SimpleNamespace(proc=proc, wait=wait, seen=seen, db=db, trace=trace, target=server.target_path,
                              card=card, ilink=ilink, rid=card["request_id"], sessions=root / "sessions")
    finally:
        if proc:
            _stop_protocol_backend(proc)
        server.shutdown()
        server.server_close()
        if ilink:
            ilink.close()


def row(run):
    with sqlite3.connect(run.db) as db:
        return db.execute("SELECT state, decision, resolved_at FROM approval_requests WHERE request_id=?",
                          (run.rid,)).fetchone()


def invocations(run):
    return [json.loads(line) for line in run.trace.read_text().splitlines()] if run.trace.exists() else []


def answer(run, choice, **extra):
    _send(run.proc, {"type": "tool_approval_response", "request_id": run.rid, "decision": choice, **extra})


def tool_result(run):
    return run.wait(lambda e: e.get("type") == "fixture_registry_result")


def agent_tool_messages(run, session):
    messages = SessionStore(run.sessions / f"{session}.json").load(readonly=True).get("messages", [])
    return [m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == run.card["call_id"]]


def recovery(path, session):
    # Another process checks the actual SQLite inbox. Session writer contention must
    # not short-circuit this check. The real GUI continue flow is also accepted separately.
    script = ("import sys,json; from pathlib import Path; from agent.runtime.approval_inbox import ApprovalInbox; "
              "print(json.dumps([r.request_id for r in ApprovalInbox(Path(sys.argv[1])).recover_orphaned("
              "session_id=sys.argv[2])]))")
    return json.loads(subprocess.check_output([sys.executable, "-c", script, str(path), session],
                                              cwd=Path(__file__).resolve().parents[1], text=True))


@contextmanager
def second_backend(run):
    other = run.db.parent / "second"
    other.mkdir()
    proc, _, _, wait = _start_question_protocol_backend(
        other, 9, "other_session", workdir=other,
        env_overrides={"ASTRA_HOME": str(other / "state"), "ASTRA_APPROVAL_DB": str(run.db),
                       "AGENT_SESSION_DIR": str(run.sessions)},
    )
    try:
        wait(lambda e: e.get("type") == "model_info")
        yield proc, wait
    finally:
        _stop_protocol_backend(proc)


@pytest.mark.parametrize("choice", ["once", "deny"])
def test_live_owner_survives_session_recovery(tmp_path, choice):
    with running_backend(tmp_path) as run:
        with second_backend(run):
            assert row(run) == ("pending", "", None)
        assert recovery(run.db, "different-session") == []
        assert recovery(run.db, "approval_owner_fixture") == []
        assert row(run) == ("pending", "", None)
        assert invocations(run) == []
        answer(run, choice)
        result = tool_result(run)
        if choice == "once":
            assert not result.get("error") and run.target.is_file()
            assert invocations(run) == [[run.rid, "approved", "once"]]
            assert row(run)[:2] == ("approved", "once")
        else:
            assert result["code"] == "approval_denied"
            assert row(run)[:2] == ("denied", "deny")
            assert not run.target.exists() and invocations(run) == []


def test_closed_row_does_not_reach_tool_and_audits_late_answer(tmp_path):
    with running_backend(tmp_path) as run:
        # Model a previously persisted terminal record left by an older backend.
        with sqlite3.connect(run.db) as db:
            db.execute("UPDATE approval_requests SET state='orphaned',resolved_at=created_at WHERE request_id=?", (run.rid,))
        before = row(run)
        answer(run, "once", delivery_id="fixture-click")
        result = tool_result(run)
        assert result["code"] == result["error_type"] == "approval_already_closed"
        assert "这张审批已经结束，需要重新请求" in result["error"]
        assert row(run) == before
        assert invocations(run) == [] and not run.target.exists()
        answer(run, "once", delivery_id="fixture-click")
        run.wait(lambda e: e.get("type") == "approval_response_rejected")
        events = [json.loads(line) for f in run.sessions.rglob("*.approvals.jsonl") for line in f.read_text().splitlines()]
        rejected = [e for e in events if e.get("type") == "approval_late_response_rejected" and e["request_id"] == run.rid]
        assert len(rejected) == 1 and rejected[0]["call_id"] == run.card["call_id"]
        if not any(e.get("type") == "done" for e in run.seen):
            run.wait(lambda e: e.get("type") == "done")
        message, = agent_tool_messages(run, "approval_owner_fixture")
        assert "Error code: approval_already_closed" in message


@pytest.mark.parametrize("choice", ["timeout", "deny", "once"])
def test_channel_deadline_and_manual_decision_are_distinct(tmp_path, choice):
    with running_backend(tmp_path, channel=True, channel_timeout=3 if choice == "deny" else 0.5) as run:
        if choice == "deny":
            run.ilink.inbound.put(run.ilink.text_message("拒绝", context_token="reply", message_id="manual-deny"))
        if choice == "once":
            # Hold the writer until after the deadline. The accepted input must still
            # win, but the tool may not run until a different connection sees its commit.
            with sqlite3.connect(run.db) as blocker:
                blocker.execute("BEGIN IMMEDIATE")
                answer(run, choice)
                _send(run.proc, {"type": "command", "cmd": "/yolo status"})
                run.wait(lambda e: e.get("type") == "yolo_status")
                time.sleep(0.65)
                assert row(run) == ("pending", "", None) and not invocations(run)
        result = tool_result(run)
        origin = ApprovalInbox(run.db).get(run.rid).session_id
        audit_path = run.sessions / ".artifacts" / f"{origin}.approvals.jsonl"
        audit = [json.loads(line) for line in audit_path.read_text().splitlines()]
        assert [(r["type"], r.get("decision")) for r in audit if r["request_id"] == run.rid] == [
            ("approval_asked", None), ("approval_decided", "timed_out" if choice == "timeout" else choice),
        ]
        if choice == "once":
            assert not result.get("error")
            assert row(run)[:2] == ("approved", "once") and invocations(run) == [[run.rid, "approved", "once"]]
        else:
            expected = "approval_timeout" if choice == "timeout" else "approval_denied"
            assert result["code"] == result["error_type"] == expected
            if choice == "timeout":
                assert "用户在时限内未回复，并非拒绝，不要自动重试，等用户回来再问" in result["error"]
                assert row(run)[:2] == ("timed_out", "")
                saved = ApprovalInbox(run.db).get(run.rid)
                assert (saved.decision_source, saved.timeout_seconds) == ("timer", 0.5)
                answer(run, "once")
                run.wait(lambda e: e.get("type") == "approval_response_rejected")
                assert row(run)[:2] == ("timed_out", "")
            else:
                saved = ApprovalInbox(run.db).get(run.rid)
                assert (saved.state, saved.decision, saved.decision_source) == ("denied", "deny", "weixin")
            assert not run.target.exists() and not invocations(run)

        # Let the channel finish its turn before stopping the fixture backend. A registry
        # return alone does not show which result reached canonical conversation history.
        deadline = time.monotonic() + 10
        while "saved" not in run.ilink.replies_to(OWNER) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert "saved" in run.ilink.replies_to(OWNER)
        message, = agent_tool_messages(run, origin)
        if choice == "once":
            assert message.startswith("[Tool result: write_file | status: success]")
        else:
            code = "approval_timeout" if choice == "timeout" else "approval_denied"
            assert f"Error code: {code}" in message


def test_recovery_requires_original_lock_and_exited_owner(tmp_path):
    # Only the temporary test child is terminated. Its kernel lease is released by process exit.
    with running_backend(tmp_path) as run:
        run.proc.kill()
        run.proc.wait(timeout=5)
        assert recovery(run.db, "approval_owner_fixture") == [run.rid]
        assert row(run)[:2] == ("orphaned", "") and invocations(run) == []
        assert recovery(run.db, "approval_owner_fixture") == []
        with second_backend(run) as (proc, wait):
            for _ in range(2):
                _send(proc, {"type": "tool_approval_response", "request_id": run.rid, "decision": "once",
                             "delivery_id": "cached-card"})
                event = wait(lambda e: e.get("type") == "approval_response_rejected")
                assert "这张审批已经结束，需要重新请求" in event["reason"]
            audit = [json.loads(line) for f in run.sessions.rglob("*.approvals.jsonl") for line in f.read_text().splitlines()]
            assert len([e for e in audit if e.get("delivery_id") == "cached-card" and e["request_id"] == run.rid]) == 1
            assert row(run)[:2] == ("orphaned", "") and not invocations(run) and not run.target.exists()


def test_legacy_pending_has_no_proof_of_owner_exit(tmp_path):
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    with sqlite3.connect(inbox.path) as db:
        db.execute("INSERT INTO approval_requests(request_id,session_id,state,request_json,created_at,updated_at)"
                   " VALUES ('legacy','old','pending','{}','then','then')")
    assert recovery(inbox.path, "old") == []
    assert inbox.get("legacy").state == "pending"


@pytest.mark.parametrize("change", ["missing", "replaced"])
def test_unverifiable_lease_leaves_request_pending(tmp_path, change):
    db = tmp_path / "approvals.db"
    script = ("import sys; from pathlib import Path; from agent.runtime.approval_inbox import ApprovalInbox; "
              "ApprovalInbox(Path(sys.argv[1])).create({'tool_name':'read_file'},request_id='r',session_id='s')")
    subprocess.run([sys.executable, "-c", script, str(db)], cwd=Path(__file__).resolve().parents[1], check=True)
    lock, = tmp_path.rglob("*.lock")
    lock.rename(lock.with_suffix(".original"))
    if change == "replaced":
        lock.write_bytes(b"replacement")
    assert recovery(db, "s") == []
    assert ApprovalInbox(db).get("r").state == "pending"
    assert lock.exists() == (change == "replaced")


@pytest.mark.parametrize("fault", ["update", "commit"])
def test_storage_failure_does_not_release_tool(tmp_path, fault):
    with running_backend(tmp_path, deferred_check=fault == "commit") as run:
        with sqlite3.connect(run.db) as db:
            if fault == "commit":
                db.executescript("""
                    CREATE TABLE fixture_parent(id INTEGER PRIMARY KEY);
                    CREATE TABLE fixture_child(parent_id INTEGER REFERENCES fixture_parent(id)
                                               DEFERRABLE INITIALLY DEFERRED);
                    CREATE TRIGGER fixture_failure AFTER UPDATE ON approval_requests
                    BEGIN INSERT INTO fixture_child VALUES (1); END;
                """)
            else:
                db.execute("CREATE TRIGGER fixture_failure BEFORE UPDATE ON approval_requests "
                           "BEGIN SELECT RAISE(ABORT, 'fixture write unavailable'); END")
        answer(run, "once")
        result = tool_result(run)
        assert result["code"] == "approval_storage_error"
        assert row(run) == ("pending", "", None)
        assert (tmp_path / "before-commit").exists() == (fault == "commit")
        assert not invocations(run) and not run.target.exists()
