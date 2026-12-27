"""Exercise approval persistence through real backend processes, using only local fixtures."""

import json
import re
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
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
from turn_fixture import wait_for_completed_task
from weixin_fixture import APPROVAL_DELIVERY_BOOTSTRAP, BOT_ID, BOT_TOKEN, OWNER, FakeIlink, wait_for_weixin_turn

WRITE_REQUEST = "write the fixture"

# Observe the database from inside the registered tool, before its first side effect.
# The transport, approval handler, SQLite commit, registry and tool are otherwise real.
BOOTSTRAP = APPROVAL_DELIVERY_BOOTSTRAP + """
import json, os, sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from agent.channels import approvals
from agent.runtime.approval_inbox import ApprovalInbox
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.grants import GrantLedger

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

remember = GrantLedger.remember
def observed_grant(ledger, decision, *args, **kwargs):
    if decision in {'session', 'task', 'always'}:
        with Path(os.environ['TEST_APPROVAL_GRANTS']).open('a') as stream:
            print(decision, file=stream)
    return remember(ledger, decision, *args, **kwargs)
GrantLedger.remember = observed_grant

call_under_test = ContextVar("fixture_call_id")
register = ToolRegistry.register
def observe(registry, tool, **kwargs):
    if tool.name == 'write_file' or (os.environ.get('TEST_PARALLEL_READS') and tool.name in {'read_file', 'search_text'}):
        original = tool.fn
        async def write(*args, **kwargs):
            with sqlite3.connect(os.environ['ASTRA_APPROVAL_DB']) as db:
                row = db.execute("SELECT request_id, state, decision FROM approval_requests "
                                 "WHERE json_extract(request_json, '$.call_id') = ?", (call_under_test.get(),)).fetchone()
            with Path(os.environ['TEST_APPROVAL_TRACE']).open('a') as stream:
                stream.write(json.dumps(row) + '\\n')
            return await original(*args, **kwargs)
        tool.fn = write
    return register(registry, tool, **kwargs)
ToolRegistry.register = observe
execute = ToolRegistry.execute
async def observe_result(registry, name, *args, **kwargs):
    token = call_under_test.set(kwargs.get("call_id", ""))
    try:
        result = await execute(registry, name, *args, **kwargs)
    finally:
        call_under_test.reset(token)
    if name == 'write_file' or (os.environ.get('TEST_PARALLEL_READS') and name in {'read_file', 'search_text'}):
        backend._send({'type': 'fixture_registry_result', 'call_id': kwargs.get('call_id'), **{k: result.get(k) for k in ('code', 'error_type', 'error')}})
    return result
ToolRegistry.execute = observe_result
approvals.APPROVAL_SECONDS = float(os.environ.get('TEST_APPROVAL_SECONDS', '300'))
backend.await_chat_approval = partial(backend.await_chat_approval, timeout=approvals.APPROVAL_SECONDS)
raise SystemExit(backend.run())
"""


def _send(proc, data):
    proc.stdin.write(json.dumps(data) + "\n")
    proc.stdin.flush()


class _WorkerApprovalHandler(_ApprovalOpenAIHandler):
    """Parent and background worker ask independently, using the same provider call id."""

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        parent = request.get("stream", False)
        reply = {"role": "assistant", "content": "finished"}
        if parent:
            self.server.call_number += 1
        if parent and self.server.call_number == 1:
            name, args = "delegate_task", {"goal": "write the worker fixture", "mode": "worker", "tools": ["write_file"],
                                           "background": True, "timeout": 3}
        elif (parent and self.server.call_number == 2) or (not parent and request.get("tools")):
            name, args = "write_file", {"path": str(self.server.target_path), "content": "parent" if parent else "worker"}
        else:
            name, args = "", {}
        if name:
            reply = {"role": "assistant", "content": "", "tool_calls": [{
                "id": "delegate" if name == "delegate_task" else "shared", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }]}
        base = {"id": "approval-fixture", "model": "Qwen3.6-35B-A3B", "created": int(time.time())}
        finish = "tool_calls" if name else "stop"
        if parent:
            if name:
                reply["tool_calls"][0]["index"] = 0
            self._sse([{**base, "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": reply, "finish_reason": finish}]}])
        else:
            self._json({**base, "object": "chat.completion",
                        "choices": [{"index": 0, "message": reply, "finish_reason": finish}]})


@contextmanager
def running_backend(root, *, channel=False, channel_timeout=0.5, deferred_check=False,
                    storage_unavailable=False, surface="tui", parallel_reads=False, drop_first_approval_ack=False,
                    ilink_options=None, provider=_ApprovalOpenAIHandler):
    state = root / "state"
    workspace = root / "project"
    workspace.mkdir()
    db = root / "approvals.db"
    trace = root / "invocations.jsonl"
    grants = root / "grants.txt"
    if storage_unavailable:
        db.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), provider)
    server.call_number = 0
    server.target_path = workspace / "fixture.txt"
    server.target_content = "allowed only after commit"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ilink = FakeIlink(drop_first_approval_ack=drop_first_approval_ack, **(ilink_options or {})) if channel else None
    env = {"ASTRA_HOME": str(state), "TEST_APPROVAL_TRACE": str(trace), "AGENT_TOOL_POLICY": "locked",
           "TEST_APPROVAL_GRANTS": str(grants), "ASTRA_UI_SURFACE": surface}
    if parallel_reads:
        env["TEST_PARALLEL_READS"] = "1"
        read_target = root / "queue-read.txt"
        read_target.write_text("read fixture")
        search_target = root / "queue-search"
        search_target.mkdir()
        (search_target / "sample.txt").write_text("search fixture")
        server.approval_calls = [
            {"index": i, "id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
            for i, (call_id, name, args) in enumerate([
                ("queue-read", "read_file", {"path": str(read_target)}),
                ("queue-search", "search_text", {"pattern": "fixture", "path": str(search_target)}),
            ])
        ]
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
        bootstrap = ilink.clock_bootstrap(root / "ilink-clock") + BOOTSTRAP if ilink else BOOTSTRAP
        proc, _, seen, wait = _start_question_protocol_backend(
            root, server.server_port, "approval_owner_fixture",
            env_overrides=env, workdir=workspace, bootstrap_code=bootstrap,
        )
        wait(lambda e: e.get("type") == "model_info", timeout=35)
        if ilink:
            ilink.inbound.put(ilink.text_message(WRITE_REQUEST, context_token="fixture", message_id="req"))
        else:
            _send(proc, {"type": "message", "text": WRITE_REQUEST})
        card = {} if storage_unavailable else wait(lambda e: e.get("type") == "tool_approval_request", timeout=35)
        yield SimpleNamespace(proc=proc, wait=wait, seen=seen, db=db, trace=trace, target=server.target_path,
                              card=card, ilink=ilink, rid=card.get("request_id"), sessions=root / "sessions",
                              grants=grants, server=server)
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


def approval_audit(run, session):
    path = SessionStore(run.sessions / f"{session}.json").approval_audit_path
    entries = (json.loads(line) for line in path.read_text().splitlines())
    return [event for event in entries if event["request_id"] == run.rid]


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


@pytest.mark.parametrize("storage_failure", [False, True])
def test_worker_timeout_retires_only_its_own_approval(tmp_path, monkeypatch, storage_failure):
    monkeypatch.setenv("LLM_MAX_CONCURRENT_REQUESTS", "2")
    with running_backend(tmp_path, provider=_WorkerApprovalHandler) as run:
        other = run.wait(lambda e: e.get("type") == "tool_approval_request")
        worker, parent = sorted((run.card, other), key=lambda e: e["owner_task"])
        assert worker["owner_task"] == "" and parent["owner_task"]
        assert worker["call_id"] == parent["call_id"] == "shared"
        inbox = ApprovalInbox(run.db)
        assert all(inbox.get(card["request_id"]).state == "pending" for card in (worker, parent))
        if storage_failure:
            with sqlite3.connect(run.db) as db:
                db.execute("CREATE TRIGGER fixture_failure BEFORE UPDATE ON approval_requests "
                           "WHEN NEW.state = 'cancelled' BEGIN SELECT RAISE(ABORT, 'unavailable'); END")
        run.wait(lambda e: e.get("type") == "delegate_status" and e.get("status") in {"completed", "timed_out"})
        record = inbox.get(worker["request_id"])
        assert inbox.get(parent["request_id"]).state == "pending"
        terminal, = [e for e in run.seen if e["type"] in {"approval_resolved", "approval_response_rejected"}]
        assert terminal["request_id"] == worker["request_id"]
        if storage_failure:
            assert (record.state, record.decision) == ("pending", "")
            assert (terminal["type"], terminal["code"]) == ("approval_response_rejected", "approval_storage_error")
        else:
            assert (record.state, record.decision, record.decision_source) == ("cancelled", "", "backend")
            assert (terminal["type"], terminal["state"], terminal["decision"]) == ("approval_resolved", "cancelled", "")
        _send(run.proc, {"type": "event_replay", "after_cursor": worker["cursor"]})
        run.wait(lambda e: e.get("type") == "event_replay_complete")
        recovered, = [e for e in run.seen if e.get("replayed") and e["event_id"] == terminal["event_id"]]
        assert (recovered["type"], recovered["request_id"]) == (terminal["type"], worker["request_id"])
        run.rid = parent["request_id"]
        answer(run, "deny")
        run.wait(lambda e: e.get("type") == "approval_resolved" and e["request_id"] == run.rid)
        assert row(run)[:2] == ("denied", "deny")
        assert not invocations(run) and not run.target.exists()


def test_stopping_weixin_with_an_unanswered_card_retires_the_desktop_copy(tmp_path):
    with running_backend(tmp_path, channel=True, channel_timeout=30, surface="gui") as run:
        if not any(e["type"] == "fixture_offer_delivered" for e in run.seen):
            run.wait(lambda e: e["type"] == "fixture_offer_delivered")
        assert run.card["channel"] == "weixin" and run.card["owner_task"] == ""
        assert row(run) == ("pending", "", None)
        _send(run.proc, {"type": "command", "cmd": "/weixin off"})
        run.wait(lambda e: e["type"] == "weixin_status" and e["state"] == "off")
        assert row(run)[:2] == ("cancelled", "")
        _send(run.proc, {"type": "event_replay", "after_cursor": run.card["cursor"]})
        run.wait(lambda e: e["type"] == "event_replay_complete")
        receipts = [e for e in run.seen if e["type"] == "approval_resolved" and e["request_id"] == run.rid]
        assert [(e["state"], e["decision"], bool(e.get("replayed"))) for e in receipts] == [
            ("cancelled", "", False), ("cancelled", "", True),
        ]
        assert receipts[0]["event_id"] == receipts[1]["event_id"]
        assert not invocations(run) and not run.target.exists()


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
        task_id, = (e["task"]["id"] for e in run.seen if e.get("type") == "task_started")
        wait_for_completed_task(run.seen, run.wait, task_id)
        message, = agent_tool_messages(run, "approval_owner_fixture")
        assert "Error code: approval_already_closed" in message


@pytest.mark.parametrize("choice", ["timeout", "deny", "once"])
def test_channel_deadline_and_manual_decision_are_distinct(tmp_path, choice):
    with running_backend(tmp_path, channel=True, channel_timeout=3 if choice == "deny" else 0.5) as run:
        if choice == "deny":
            run.wait(lambda e: e.get("type") == "fixture_offer_delivered" and e["message_id"] == "req")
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

        wait_chat(run, lambda texts: "saved" in texts, timeout=10)
        wait_for_weixin_turn(tmp_path / "tasks.db", origin, WRITE_REQUEST)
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


def wait_chat(run, predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while not predicate(run.ilink.replies_to(OWNER)):
        assert time.monotonic() < deadline, "expected simulated iLink delivery"
        time.sleep(0.01)


def test_weixin_bare_consent_without_date_executes_once_then_chats(tmp_path):
    with running_backend(tmp_path, channel=True, channel_timeout=12) as run:
        run.wait(lambda event: event.get("type") == "fixture_offer_delivered")
        run.ilink.inbound.put(run.ilink.text_message("同意", message_id="approve", advance_ms=5000))
        wait_chat(run, lambda texts: "saved" in texts or any("无法确定答复" in text for text in texts))
        assert "saved" in run.ilink.replies_to(OWNER)
        assert not tool_result(run)["error"]
        run.ilink.inbound.put(run.ilink.text_message("好的", message_id="followup"))
        wait_chat(run, lambda texts: texts.count("saved") == 2)
        texts = run.ilink.replies_to(OWNER)
        assert not any("无法确定答复" in text or "这张审批已经结束" in text for text in texts)
        record = ApprovalInbox(run.db).get(run.rid)
        assert (record.state, record.decision, record.decision_source) == ("approved", "once", "weixin")
        assert invocations(run) == [[run.rid, "approved", "once"]] and run.target.is_file()
        assert run.server.call_number == 3
        assert not any(e["type"] == "approval_late_response_rejected" for e in approval_audit(run, record.session_id))


@pytest.mark.parametrize("date_at_start", [True, False], ids=["request-start", "response"])
@pytest.mark.parametrize("skew", [-2, 0, 2], ids=["minus-2s", "no-skew", "plus-2s"])
def test_bare_consent_to_delivered_card_with_long_poll_clock_skew(tmp_path, date_at_start, skew):
    with running_backend(tmp_path, channel=True, channel_timeout=15,
                         ilink_options={"include_date": True, "poll_date_at_start": date_at_start,
                                        "date_skew_seconds": skew}) as run:
        run.wait(lambda event: event.get("type") == "fixture_offer_delivered")
        started, respond = threading.Event(), threading.Event()
        run.ilink.pause_next_poll = started, respond
        try:
            assert started.wait(4), "the HTTP request must already be in flight"
            # Let the actual HTTP poll run before composing the message. Virtual
            # server time advances by the same number of whole seconds.
            time.sleep(3.2)
            message = run.ilink.text_message("同意", message_id="bare-consent", advance_ms=3000)
            run.ilink.inbound.put(message)
        finally:
            respond.set()

        wait_chat(run, lambda texts: "saved" in texts or any("无法确定答复" in text for text in texts))
        request_second, date_second = run.ilink.poll_receipts["bare-consent"]
        written_second = message["create_time_ms"] // 1000
        assert written_second - request_second == 3
        assert date_second == (request_second if date_at_start else written_second) + skew
        assert not any("无法确定答复" in text for text in run.ilink.replies_to(OWNER))
        assert not tool_result(run)["error"]
        record = ApprovalInbox(run.db).get(run.rid)
        assert (record.state, record.decision, record.decision_source) == ("approved", "once", "weixin")
        assert invocations(run) == [[run.rid, "approved", "once"]] and run.target.is_file()
        assert not run.grants.exists()


@pytest.mark.parametrize("send_skew", [-2, 2], ids=["sendmessage-behind", "sendmessage-ahead"])
def test_weixin_bare_consent_respects_local_margin_with_date(tmp_path, send_skew):
    with running_backend(tmp_path, channel=True, channel_timeout=12,
                         ilink_options={"include_date": True, "send_date_skew_seconds": send_skew}) as run:
        run.wait(lambda event: event.get("type") == "fixture_offer_delivered")
        # Both edges of the local margin still require a numbered reply.
        between = run.ilink.text_message("同意", message_id="in-card-margin", advance_ms=0)
        between["create_time_ms"] += send_skew * 1000
        run.ilink.inbound.put(between)
        wait_chat(run, lambda texts: any("无法确定答复" in text for text in texts))
        assert row(run) == ("pending", "", None) and not invocations(run)

        run.ilink.inbound.put(run.ilink.text_message("同意", message_id="after-card-margin"))
        assert not tool_result(run)["error"]
        assert row(run)[:2] == ("approved", "once")
        assert invocations(run) == [[run.rid, "approved", "once"]] and not run.grants.exists()


@pytest.mark.parametrize("message_skew", [-2, 2], ids=["message-behind", "message-ahead"])
def test_weixin_bare_consent_with_message_clock_skew_then_normal_chat(tmp_path, message_skew):
    with running_backend(tmp_path, channel=True, channel_timeout=12) as run:
        run.wait(lambda event: event.get("type") == "fixture_offer_delivered")
        run.ilink.clock_ms += 4_000
        consent = run.ilink.text_message("同意", message_id="skewed-consent")
        consent["create_time_ms"] += message_skew * 1000
        followup = run.ilink.text_message("好的", message_id="normal-chat", advance_ms=100)
        followup["create_time_ms"] += message_skew * 1000
        run.ilink.update_answers.put({"ret": 0, "msgs": [consent, followup], "get_updates_buf": f"cursor-{run.ilink._cursor}"})
        wait_chat(run, lambda texts: texts.count("saved") == 2 or any("无法确定答复" in text for text in texts))
        texts = run.ilink.replies_to(OWNER)
        assert texts.count("saved") == 2
        assert not any("无法确定答复" in text or "这张审批已经结束" in text for text in texts)
        record = ApprovalInbox(run.db).get(run.rid)
        assert (record.state, record.decision, record.decision_source) == ("approved", "once", "weixin")
        assert invocations(run) == [[run.rid, "approved", "once"]] and run.server.call_number == 3
        assert not any(e["type"] == "approval_late_response_rejected" for e in approval_audit(run, record.session_id))


def test_lower_bound_rejects_bare_consent_written_before_the_card(tmp_path):
    with running_backend(tmp_path, channel=True, channel_timeout=12) as run:
        run.wait(lambda event: event.get("type") == "fixture_offer_delivered")
        old_message = run.ilink.text_message("同意", message_id="before-card", advance_ms=0)
        old_message["create_time_ms"] -= 5000
        run.ilink.inbound.put(old_message)
        store = WeixinStore(tmp_path / "state" / "channels" / "weixin")

        def old_word_queued():
            return any(entry["message"].get("message_id") == "before-card" for entry in store.pending())

        wait_chat(run, lambda texts: old_word_queued() or any("无法确定答复" in text for text in texts))
        assert old_word_queued()
        assert row(run) == ("pending", "", None) and not invocations(run) and not run.grants.exists()
        run.ilink.inbound.put(run.ilink.text_message("同意", message_id="after-card"))
        assert not tool_result(run)["error"]
        assert row(run)[:2] == ("approved", "once") and invocations(run) == [[run.rid, "approved", "once"]]


def test_lost_weixin_http_ack_expires_without_executing_or_resending(tmp_path):
    with running_backend(tmp_path, channel=True, drop_first_approval_ack=True, channel_timeout=1) as run:
        wait_chat(run, lambda texts: any(text.startswith("需要你批准") for text in texts))
        run.ilink.inbound.put(run.ilink.text_message("好的", message_id="chat-with-lost-ack"))
        result = run.wait(lambda e: e.get("type") == "fixture_registry_result", timeout=3)
        assert result["code"] == result["error_type"] == "approval_timeout"
        record = ApprovalInbox(run.db).get(run.rid)
        assert (record.state, record.decision, record.decision_source) == ("timed_out", "", "timer")
        assert not invocations(run) and not run.target.exists() and not run.grants.exists()
        assert sum(t.startswith("需要你批准") for t in run.ilink.replies_to(OWNER)) == 1
        wait_chat(run, lambda texts: texts.count("saved") == 2)
        assert not any(e["type"] == "approval_late_response_rejected" for e in approval_audit(run, record.session_id))


def test_second_card_refused_by_ilink_after_first_card_approved_on_desktop(tmp_path):
    with running_backend(tmp_path, channel=True, surface="gui", parallel_reads=True, channel_timeout=2) as run:
        other = run.wait(lambda e: e.get("type") == "tool_approval_request")
        cards = {e["call_id"]: e["request_id"] for e in (run.card, other)}
        wait_chat(run, lambda texts: "后面还有 1 张待批" in texts)
        first, = [key for key in cards if any(key in t for t in run.ilink.replies_to(OWNER))]
        second, = [key for key in cards if key != first]
        run.ilink.send_answers.put({"ret": -2, "errmsg": "unknown error"})
        _send(run.proc, {"type": "tool_approval_response", "request_id": cards[first], "decision": "once"})
        assert tool_result(run)["call_id"] == first
        wait_chat(run, lambda texts: any(second in t for t in texts))
        assert any(code == -2 and second in msg["item_list"][0]["text_item"]["text"]
                   for msg, code in run.ilink.send_results)
        assert ApprovalInbox(run.db).get(cards[second]).state == "pending"
        run.ilink.inbound.put(run.ilink.text_message("好的", message_id="chat-after-ret-2"))
        result = tool_result(run)
        assert (result["call_id"], result["code"]) == (second, "approval_timeout")
        wait_chat(run, lambda texts: texts.count("saved") == 2)
        record = ApprovalInbox(run.db).get(cards[second])
        assert (record.state, record.decision, record.decision_source) == ("timed_out", "", "timer")
        assert invocations(run) == [[cards[first], "approved", "once"]] and not run.grants.exists()
        assert not any("这张审批已经结束" in text for text in run.ilink.replies_to(OWNER))
        run.rid = cards[second]
        assert not [e for e in approval_audit(run, record.session_id) if e["type"] == "approval_late_response_rejected"]


def test_late_response_reports_pending_missing_and_closed_with_unwritable_audit(tmp_path):
    with running_backend(tmp_path) as run, second_backend(run) as (peer, wait):
        def submit(rid):
            _send(peer, {"type": "tool_approval_response", "request_id": rid, "decision": "once"})
            return wait(lambda e: e.get("type") == "approval_response_rejected" and e["request_id"] == rid)

        pending = submit(run.rid)
        assert pending["code"] == "approval_pending_elsewhere"
        assert pending["reason"] == "这张审批正在另一个 Astra 里等待处理，请在那边作答。"
        assert row(run)[:2] == ("pending", "") and not invocations(run)
        assert submit("does-not-exist")["code"] == "approval_storage_error"
        answer(run, "deny")
        assert tool_result(run)["code"] == "approval_denied"
        with sqlite3.connect(run.db) as db:
            db.execute("UPDATE approval_requests SET audit_branch=? WHERE request_id=?", ("deleted-branch", run.rid))
        closed = submit(run.rid)
        assert (closed["code"], closed["reason"]) == ("approval_already_closed", "这张审批已经结束，需要重新请求")
        assert row(run)[:2] == ("denied", "deny") and not invocations(run)


@pytest.mark.parametrize(("surface", "choice"), [
    ("weixin", "once"), ("weixin", "deny"), ("gui", "once"), ("gui", "deny"),
])
def test_plain_words_after_human_resolution_reach_channel_model(tmp_path, surface, choice):
    with running_backend(tmp_path, channel=True, channel_timeout=15, surface="gui") as run:
        run.wait(lambda e: e.get("type") == "fixture_offer_delivered")
        if surface == "weixin":
            run.ilink.inbound.put(run.ilink.text_message("同意" if choice == "once" else "拒绝", message_id="answer"))
        else:
            answer(run, choice)
        result = tool_result(run)
        assert result["code"] == (None if choice == "once" else "approval_denied")
        wait_chat(run, lambda texts: "saved" in texts)
        record = ApprovalInbox(run.db).get(run.rid)
        assert (record.state, record.decision, record.decision_source) == (
            "approved" if choice == "once" else "denied", choice, surface)
        terminal = row(run)
        initial_calls = run.server.call_number
        # Both phrases are ordinary messages after the model has reported the result.
        followups = ["好的", "不"]
        for number, word in enumerate(followups, start=1):
            run.ilink.inbound.put(run.ilink.text_message(word, message_id=f"chat-{number}"))
            wait_chat(run, lambda texts, n=number: texts.count("saved") == n + 1 or any("这张审批已经结束" in t for t in texts))
            assert not any("这张审批已经结束" in t for t in run.ilink.replies_to(OWNER))
        assert run.server.call_number == initial_calls + 2
        wait_for_weixin_turn(tmp_path / "tasks.db", record.session_id, followups[-1])
        history = SessionStore(run.sessions / f"{record.session_id}.json").load(readonly=True)["messages"]
        assert [m["content"] for m in history if m["role"] == "user"][-2:] == followups
        events = approval_audit(run, record.session_id)
        assert [e["type"] for e in events] == ["approval_asked", "approval_decided"]
        assert row(run) == terminal and len(invocations(run)) == int(choice == "once") and not run.grants.exists()


def test_numbered_reply_to_answered_card_still_audits_the_original(tmp_path):
    with running_backend(tmp_path, channel=True, channel_timeout=15, surface="gui") as run:
        run.wait(lambda e: e.get("type") == "fixture_offer_delivered")
        undated = run.ilink.text_message("同意", message_id="undated")
        del undated["create_time_ms"]
        run.ilink.inbound.put(undated)
        wait_chat(run, lambda texts: any("重新回复" in t for t in texts))
        code = re.search(r"#[0-9]{4}\b", run.ilink.replies_to(OWNER)[-1]).group()
        answer(run, "deny")
        assert tool_result(run)["code"] == "approval_denied"
        wait_chat(run, lambda texts: "saved" in texts)
        initial_calls = run.server.call_number
        numbered = run.ilink.text_message(f"同意 {code}", message_id="numbered-after-deny")
        run.ilink.inbound.put(numbered)
        run.ilink.inbound.put(numbered)
        run.wait(lambda e: e.get("type") == "approval_response_rejected" and e["request_id"] == run.rid)
        run.ilink.inbound.put(run.ilink.text_message("好的", message_id="ordinary"))
        wait_chat(run, lambda texts: texts.count("saved") == 2)
        assert sum("这张审批已经结束" in t for t in run.ilink.replies_to(OWNER)) == 1
        assert run.server.call_number == initial_calls + 1 and row(run)[:2] == ("denied", "deny")
        origin = ApprovalInbox(run.db).get(run.rid).session_id
        events = approval_audit(run, origin)
        assert [e["delivery_id"] for e in events if e["type"] == "approval_late_response_rejected"] == ["numbered-after-deny"]
        assert not invocations(run) and not run.grants.exists()


def test_plain_word_after_unanswered_timeout_is_audited_once(tmp_path):
    with running_backend(tmp_path, channel=True, channel_timeout=0.6) as run:
        run.wait(lambda e: e.get("type") == "fixture_offer_delivered")
        delayed = run.ilink.text_message("同意", message_id="after-timeout")
        run.ilink.clock_ms += 5000  # Written before the next chat reply, delivered after it.
        assert tool_result(run)["code"] == "approval_timeout"
        wait_chat(run, lambda texts: "saved" in texts)
        next_message_ms = run.ilink.clock_ms
        calls = run.server.call_number
        run.ilink.inbound.put(delayed)
        run.ilink.inbound.put(delayed)
        wait_chat(run, lambda texts: texts.count("saved") > 1 or any("这张审批已经结束" in t for t in texts))
        assert any("这张审批已经结束" in t for t in run.ilink.replies_to(OWNER))
        run.wait(lambda e: e.get("type") == "approval_response_rejected" and e["request_id"] == run.rid)
        # Followups drain the queue, including the duplicate, and exercise both edges of the margin.
        run.ilink.clock_ms += 5000
        for index, offset_ms in enumerate((-2000, 0, 2000, 5000), start=1):
            chat = run.ilink.text_message("好的", message_id=f"near-cutoff-{index}", advance_ms=0)
            chat["create_time_ms"] = next_message_ms + offset_ms
            run.ilink.inbound.put(chat)
            wait_chat(run, lambda texts, expected=1 + index: texts.count("saved") == expected)
        assert run.server.call_number == calls + 4 and row(run)[:2] == ("timed_out", "")
        origin = ApprovalInbox(run.db).get(run.rid).session_id
        events = approval_audit(run, origin)
        assert [e["delivery_id"] for e in events if e["type"] == "approval_late_response_rejected"] == ["after-timeout"]
        assert sum("这张审批已经结束" in t for t in run.ilink.replies_to(OWNER)) == 1
        assert not invocations(run) and not run.grants.exists()


def test_timeout_notice_itself_keeps_late_window_until_a_chat_reply(tmp_path):
    with running_backend(tmp_path, channel=True, channel_timeout=1) as run:
        run.server.allow_followup = threading.Event()
        try:
            assert tool_result(run)["code"] == "approval_timeout"
            wait_chat(run, lambda texts: any("没等到回复" in text for text in texts))
            assert "saved" not in run.ilink.replies_to(OWNER)
            word = run.ilink.text_message("同意", message_id="after-timeout-notice")
            run.ilink.inbound.put(word)
            run.ilink.inbound.put(word)
            run.wait(lambda e: e.get("type") == "approval_response_rejected" and e["request_id"] == run.rid)
            wait_chat(run, lambda texts: "这张审批已经结束，需要重新请求。" in texts)
        finally:
            run.server.allow_followup.set()
        wait_chat(run, lambda texts: "saved" in texts)
        run.ilink.inbound.put(run.ilink.text_message("好的", message_id="after-next-chat"))
        wait_chat(run, lambda texts: texts.count("saved") == 2)
        record = ApprovalInbox(run.db).get(run.rid)
        assert record.state == "timed_out" and not invocations(run)
        assert [e["delivery_id"] for e in approval_audit(run, record.session_id)
                if e["type"] == "approval_late_response_rejected"] == ["after-timeout-notice"]
        assert run.ilink.replies_to(OWNER).count("这张审批已经结束，需要重新请求。") == 1


@pytest.mark.parametrize("first_outcome", ["timeout", "deny"])
@pytest.mark.parametrize("send_skew", [None, -2], ids=["no-date", "date-minus-2s"])
def test_delayed_weixin_reply_is_audited_on_original_card(tmp_path, first_outcome, send_skew):
    with running_backend(tmp_path, channel=True, channel_timeout=3,
                         ilink_options={"include_date": send_skew is not None, "send_date_skew_seconds": send_skew}) as run:
        run.wait(lambda e: e.get("type") == "fixture_offer_delivered" and e["message_id"] == "req")
        first = run.rid
        # The user composed this during A. The transport holds it until B is visible.
        code = re.search(r"卡号 (#[0-9]{4})$", run.ilink.replies_to(OWNER)[-1]).group(1)
        delayed = run.ilink.text_message(f"同意{code}" if first_outcome == "deny" else "同意", message_id="late-A")
        run.ilink.clock_ms += 3000
        if first_outcome == "deny":
            answer(run, "deny")
        assert tool_result(run)["code"] == ("approval_timeout" if first_outcome == "timeout" else "approval_denied")
        wait_chat(run, lambda texts: "saved" in texts)
        first_terminal = row(run)
        run.server.call_number = 0
        run.server.call_id = "call-write-B"
        if first_outcome == "deny":
            run.ilink.hold_approval_ack = threading.Event()
        run.ilink.inbound.put(run.ilink.text_message("write the second fixture", message_id="req-B"))
        second = run.wait(lambda e: e.get("type") == "tool_approval_request")
        wait_chat(run, lambda texts: sum("需要你批准" in text for text in texts) == 2)
        if not run.ilink.hold_approval_ack:
            run.wait(lambda e: e.get("type") == "fixture_offer_delivered" and e["message_id"] == "req-B")
        run.ilink.inbound.put(delayed)
        run.ilink.inbound.put(delayed)  # redelivery of the same inbound message
        rejected = run.wait(lambda e: e.get("type") in {"approval_response_rejected", "fixture_registry_result"})
        assert rejected.get("type") == "approval_response_rejected" and rejected["request_id"] == first
        assert row(run) == first_terminal
        run.rid = second["request_id"]
        assert row(run) == ("pending", "", None) and not run.grants.exists()
        assert invocations(run) == [] and not run.target.exists()
        wait_chat(run, lambda texts: any("这张审批已经结束" in text for text in texts))
        if run.ilink.hold_approval_ack:
            run.ilink.hold_approval_ack.set()
            run.wait(lambda e: e.get("type") == "fixture_offer_delivered" and e["message_id"] == "req-B")
            uncertain = run.ilink.text_message("本会话", message_id="undated-B")
            del uncertain["create_time_ms"]
            run.ilink.inbound.put(uncertain)
            wait_chat(run, lambda texts: any("末尾加上" in text for text in texts))
            assert row(run) == ("pending", "", None) and not run.grants.exists() and not invocations(run)
        run.ilink.inbound.put(run.ilink.text_message("同意", message_id="valid-B"))
        assert not tool_result(run)["error"]
        assert row(run)[:2] == ("approved", "once")
        assert invocations(run) == [[run.rid, "approved", "once"]] and run.target.exists()
        # A's older window must not claim either a fresh or an undated follow-up
        # after B was answered, even while A's 300 seconds have not yet expired.
        wait_chat(run, lambda texts: texts.count("saved") == 2)
        chat_count = run.server.call_number
        for delivered, word in enumerate(("好的", "不"), start=1):
            followup = run.ilink.text_message(word, message_id=f"after-B-{delivered}")
            if word == "不":
                del followup["create_time_ms"]
            run.ilink.inbound.put(followup)
            wait_chat(run, lambda texts, n=delivered: texts.count("saved") == 2 + n)
        assert run.server.call_number == chat_count + 2
        audits = [json.loads(line) for f in run.sessions.rglob("*.approvals.jsonl") for line in f.read_text().splitlines()]
        assert [(e["request_id"], e["delivery_id"]) for e in audits if e["type"] == "approval_late_response_rejected"] == [
            (first, "late-A")]


@pytest.mark.parametrize(("surface", "channel"), [("gui", False), ("tui", False), ("gui", True)])
def test_unopenable_inbox_announces_and_fails_closed(tmp_path, surface, channel):
    with running_backend(tmp_path, surface=surface, channel=channel, storage_unavailable=True) as run:
        assert tool_result(run)["code"] == "approval_storage_error"
        notices = [e for e in run.seen if e.get("type") == "approval_storage_unavailable"]
        assert len(notices) == 1 and "审批库" in notices[0]["message"] and "不会执行" in notices[0]["message"]
        assert not any(e.get("type") == "tool_approval_request" for e in run.seen)
        if channel:
            assert not any("需要你批准" in text for text in run.ilink.replies_to(OWNER))
        assert not run.grants.exists() and not invocations(run) and not run.target.exists()


def test_old_and_new_backends_share_inbox_without_releasing_orphaned_call(tmp_path):
    # Boot the real historical program, from the immutable source object. The two
    # backends share approval storage; all fixture state is private to this test.
    revision = "60945f3e4ea2fa0a12fdc4542bfecbacd077eb89"
    repo = Path(__file__).resolve().parents[1]
    if subprocess.run(["git", "cat-file", "-e", revision], cwd=repo, capture_output=True).returncode:
        pytest.skip(f"historical backend {revision[:9]} is unavailable in this checkout")
    old = tmp_path / "old"
    old.mkdir()
    archive = tmp_path / "old.zip"
    subprocess.run(["git", "archive", "--format=zip", "-o", str(archive), revision, "agent", "config"],
                   cwd=repo, check=True)
    with zipfile.ZipFile(archive) as tree:
        tree.extractall(old)
    with running_backend(tmp_path, channel=True, channel_timeout=40) as run:
        session = ApprovalInbox(run.db).get(run.rid).session_id
        assert row(run) == ("pending", "", None)
        old_root = tmp_path / "old-state"
        old_root.mkdir()
        proc, _, seen, wait = _start_question_protocol_backend(
            old_root, 9, session, workdir=old_root,
            env_overrides={"ASTRA_HOME": str(old_root / "state"), "ASTRA_APPROVAL_DB": str(run.db)},
            bootstrap_code=f"import sys; sys.path.insert(0, {str(old)!r}); "
                           f"from agent.cli import backend; assert backend.__file__.startswith({str(old)!r}); "
                           "raise SystemExit(backend.run())",
        )
        try:
            wait(lambda e: e.get("type") == "model_info", timeout=30)
            assert any(e.get("type") == "approval_resolved" and e.get("request_id") == run.rid
                       and e.get("state") == "orphaned" for e in seen)
            before = row(run)
            assert proc.poll() is None and run.proc.poll() is None and before[:2] == ("orphaned", "")
            answer(run, "once", delivery_id="new UI")
            result = tool_result(run)
            assert result["code"] == result["error_type"] == "approval_already_closed"
            wait_chat(run, lambda texts: "saved" in texts)
            wait_for_weixin_turn(tmp_path / "tasks.db", session, WRITE_REQUEST)
            message, = agent_tool_messages(run, session)
            assert "Error code: approval_already_closed" in message
            assert row(run) == before and not invocations(run) and not run.target.exists() and not run.grants.exists()
            run.ilink.inbound.put(run.ilink.text_message("好的", message_id="chat-after-orphan"))
            wait_chat(run, lambda texts: texts.count("saved") >= 2)
            code = re.search(r"卡号 (#[0-9]{4})$", next(t for t in run.ilink.replies_to(OWNER)
                                                      if t.startswith("需要你批准"))).group(1)
            run.ilink.inbound.put(run.ilink.text_message(f"好的{code}", message_id="late-orphan"))
            run.wait(lambda e: e.get("type") == "approval_response_rejected" and e["request_id"] == run.rid)
            wait_chat(run, lambda texts: any("这张审批已经结束" in t for t in texts))
            events = approval_audit(run, session)
            assert [e["delivery_id"] for e in events if e["type"] == "approval_late_response_rejected"] == [
                "new UI", "late-orphan"]
            assert row(run) == before and not invocations(run) and not run.grants.exists()
        finally:
            _stop_protocol_backend(proc)


@pytest.mark.parametrize("desktop_answers_follower", [False, True])
def test_parallel_read_calls_share_a_weixin_approval_queue(tmp_path, desktop_answers_follower):
    with running_backend(tmp_path, channel=True, channel_timeout=20, surface="gui", parallel_reads=True) as run:
        other = run.wait(lambda e: e.get("type") == "tool_approval_request")
        cards = {e["call_id"]: e["request_id"] for e in (run.card, other)}
        assert set(cards) == {"queue-read", "queue-search"}
        wait_chat(run, lambda texts: any("后面还有 1 张待批" in t for t in texts), timeout=3)
        prompts = lambda: [s for s in run.ilink.replies_to(OWNER) if s.startswith("需要你批准")]
        first_prompt, = prompts()
        first_code = re.search(r"卡号 (#[0-9]{4})$", first_prompt).group(1)
        first, = [call for call in cards if call in first_prompt]
        second, = [call for call in cards if call != first]
        inbox = ApprovalInbox(run.db)
        assert all(inbox.get(rid).state == "pending" for rid in cards.values())
        assert not invocations(run)

        if desktop_answers_follower:
            _send(run.proc, {"type": "tool_approval_response", "request_id": cards[second], "decision": "once"})
            result = tool_result(run)
            assert result["call_id"] == second and not result["error"]
            assert inbox.get(cards[second]).decision_source == "gui" and inbox.get(cards[first]).state == "pending"
        # An unnumbered answer composed for the first card is held in transit.
        old = run.ilink.text_message(f"同意{first_code}", message_id="delayed-for-first")
        run.ilink.inbound.put(run.ilink.text_message("同意", message_id="first-yes"))
        result = tool_result(run)
        assert result["call_id"] == first and not result["error"]
        if not desktop_answers_follower:
            wait_chat(run, lambda texts: len(prompts()) == 2)
            assert second in prompts()[1] and inbox.get(cards[second]).state == "pending"
            second_code = re.search(r"卡号 (#[0-9]{4})$", prompts()[1]).group(1)
            assert second_code != first_code
            run.ilink.inbound.put(old)
            run.wait(lambda e: e.get("type") == "approval_response_rejected" and e["request_id"] == cards[first])
            assert invocations(run) == [[cards[first], "approved", "once"]]
            ambiguous = run.ilink.text_message("同意", message_id="undated")
            del ambiguous["create_time_ms"]
            run.ilink.inbound.put(ambiguous)
            wait_chat(run, lambda texts: any("重新回复" in t and "#" in t for t in texts))
            code = re.search(r"#[0-9]{4}\b", run.ilink.replies_to(OWNER)[-1]).group()
            assert code == second_code and inbox.get(cards[second]).state == "pending"
            run.ilink.inbound.put(run.ilink.text_message(f"同意 {code}", message_id="second-yes"))
            result = tool_result(run)
            assert result["call_id"] == second and not result["error"]
            assert inbox.get(cards[second]).decision_source == "weixin"

        wait_chat(run, lambda texts: "saved" in texts)
        assert len(prompts()) == (1 if desktop_answers_follower else 2)
        assert sorted(invocations(run)) == sorted([[rid, "approved", "once"] for rid in cards.values()])
        assert not run.grants.exists()
