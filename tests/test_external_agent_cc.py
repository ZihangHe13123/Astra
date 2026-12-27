"""Exercise the CLI filter through the real worker, versioned mailbox and UI query."""
import contextlib
import json
import os
import signal
import sqlite3
import sys
from pathlib import Path

import pytest
from test_external_agents import Desk, eventually

from agent.cli import sessions
from agent.runtime.external_agents import AGENTS, process_mark, still_running
from agent.runtime.peer_link import STOPPED
from agent.ui.queries import query
from agent.ui.today import task_detail

pytestmark = pytest.mark.skipif(os.name == "nt", reason="outside agents are not supported on Windows yet")
IDENTITY = "cc_abc012345678"


@pytest.fixture
def cc(tmp_path, monkeypatch):
    desk = Desk(tmp_path, versioned=True)
    fixture = (Path(__file__).parent / "fixtures/cc_stream.py").read_text()
    desk.command.write_text(fixture.replace("/usr/bin/env python3", sys.executable, 1))
    desk.command.chmod(0o755)
    monkeypatch.setenv("ASTRA_CLAUDE_CODE_COMMAND", str(desk.command))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("ASTRA_HOME", str(desk.mailbox.parent))
    monkeypatch.setenv("ASTRA_PEER_DB", str(desk.mailbox))
    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path / "sessions")
    desk.records = desk.mailbox.parent / "external-agents" / IDENTITY
    yield desk
    desk.go()
    for pid, mark in desk.marks.items():
        if still_running(mark):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
    eventually(lambda: not desk.processes())


def detail(task, **params):
    return query({"method": "today_task", "params": {"task_id": task, **params}})


def clean(cc, task):
    for f in cc.records.iterdir():
        assert b"HIDDEN_" not in f.read_bytes(), f.name
    assert "HIDDEN_" not in json.dumps(detail(task))
    assert "progress" not in task_detail(cc.mailbox.parent, task)["attempts"][0]
    with contextlib.closing(sqlite3.connect(cc.mailbox)) as db:
        assert "HIDDEN_" not in "".join(db.iterdump())


def test_only_the_last_result_and_safe_steps_survive_and_only_this_generation_is_visible(cc):
    peer = cc.start(identity=IDENTITY)
    task = cc.asker.send("WAIT HUGE", to=peer)["task_id"]
    cc.slow()
    assert not cc.asker.has_mail()
    live = detail(task)["attempts"][0]["progress"]
    assert live["running"] == 1 and live["denied"] == 1 and live["returned"] == 4
    assert live["current"]["category"] == "agent" and live["current"]["child"] == 1
    assert {(s.get("child"), s["category"], s["status"]) for s in live["steps"]} == {
        (None, "read", "returned"), (1, "agent", "launched"), (2, "agent", "returned"),
        (1, "read", "returned"), (2, "edit", "failed"), (None, "command", "denied"),
    }
    assert "PRELIMINARY" not in (cc.records / "001.stdout").read_text()
    clean(cc, task)
    cc.go()
    first = cc.answer()
    cc.ended(peer)
    assert first["body"] == "Final answer\n\n[0m 2s · $0.50 · denied operations: Bash(git push)]"
    old = detail(task)
    [run] = old["attempts"]
    assert run["cost"] == 0.5 and run["seconds"] == 2.3 and run["denials"] == ["Bash(git push)"]
    assert run["progress"]["returned"] == 5 and run["progress"]["running"] == 0
    assert cc.start(identity=IDENTITY) == peer
    cc.follow_up("One more.", task_id=task)
    assert cc.answer()["body"] == "Updated\n\n[0m 2s · $0.25 · denied operations: none]"
    cc.ended(peer)
    [new] = detail(task)["attempts"]
    assert new["recovery"] == "resumed" and new["cost"] == 0.25
    [step] = new["progress"]["steps"]
    assert step["category"] == "search" and step["status"] == "returned"
    assert detail(task, delivery_id=first["message_id"])["attempts"] == [run]
    one, two = cc.calls()
    assert one["session"] == two["session"] and two["resumed"]
    assert "HIDDEN_" not in str(two)
    clean(cc, task)


@pytest.mark.parametrize("failure, reason", [
    ("sys.exit('Error: Session ID 1234 is already in use.')", "Session ID 1234 is already in use"),
    ("os.kill(os.getpid(), 9)", "was ended by signal 9"),
])
def test_cli_startup_diagnostic_reaches_the_mailbox(cc, failure, reason):
    cc.command.write_text(f"#!{sys.executable}\nimport os, sys\nsys.stdin.read()\n"
                          f"sys.stderr.write('x' * 200000 + '\\naccess_token=HIDDEN_VALUE\\n')\n{failure}\n")
    peer = cc.start(identity=IDENTITY)
    cc.asker.send("Review", to=peer)
    stopped = cc.answer()
    cc.ended(peer)
    assert stopped["note"] == STOPPED and reason in stopped["body"]
    assert (cc.records / "001.stderr").stat().st_size < 10_000
    clean(cc, stopped["task_id"])


def test_long_startup_log_keeps_the_lost_session_signal(cc):
    cc.command.write_text(f"#!{sys.executable}\nimport sys\n"
                          "sys.exit('No conversation found with session ID: missing\\n' + 'z' * 20000)\n")
    peer = cc.start(identity=IDENTITY)
    cc.asker.send("Review", to=peer)
    stopped = cc.answer()
    cc.ended(peer)
    assert "no longer has the conversation" in stopped["body"]
    assert not cc.peer(peer)["agent_session"]


def test_orphan_tool_result_disables_startup_diagnostics(cc):
    # Even a replay or an unpaired result can include file contents without producing any visible step.
    event = {"type": "user", "isReplay": True, "message": {"content": [
        {"type": "tool_result", "tool_use_id": "old", "content": "HIDDEN_BODY"}]}}
    cc.command.write_text(f"#!{sys.executable}\nimport sys\nprint({json.dumps(event)!r})\n"
                          "sys.exit('HIDDEN_BODY Please run /login')\n")
    peer = cc.start(identity=IDENTITY)
    task = cc.asker.send("Review", to=peer)["task_id"]
    stopped = cc.answer()
    cc.ended(peer)
    assert "Please run /login" in stopped["body"]
    clean(cc, task)


@pytest.mark.parametrize("withdraw", [True, False], ids=["withdraw", "stop-worker"])
def test_stop_allows_the_cli_to_save_but_never_publishes_a_late_result(cc, withdraw):
    peer = cc.start(identity=IDENTITY)
    task = cc.asker.send("WAIT DRAIN_ON_STOP", to=peer)["task_id"]
    cc.slow()
    [call] = cc.calls()
    if withdraw:
        cc.asker.update(task, "canceled", "Withdraw", version=cc.version(task))
    else:
        os.kill(cc.peer(peer)["pid"], signal.SIGTERM)
        assert cc.answer()["note"] == STOPPED
    cc.ended(peer)
    saved = cc.bin / "saved"
    assert saved.is_file() and saved.read_text() == call["session"]
    rows = (cc.records / "001.stdout").read_text().splitlines()
    assert not any(json.loads(row).get("type") == "result" for row in rows)
    assert not detail(task)["deliveries"] and not cc.asker.claim_inbox()
    clean(cc, task)


def test_filter_can_finish_without_the_mailbox_process(cc):
    peer = cc.start(identity=IDENTITY)
    task = cc.asker.send("WAIT", to=peer)["task_id"]
    cc.slow()
    known = cc.peer(peer)
    os.kill(known["pid"], signal.SIGKILL)
    eventually(lambda: not still_running(cc.marks[known["pid"]]))
    assert still_running(known["agent_process"])
    cc.go()
    eventually(lambda: not still_running(known["agent_process"]))
    raw = (cc.records / "001.stdout").read_text()
    saved = AGENTS["cc"].read(raw, "", 0)
    assert saved.ok and saved.reply == "Final answer" and saved.cost == .5
    assert saved.session == cc.calls()[0]["session"] and saved.denials == ("Bash(git push)",)
    assert raw.count('"type": "result"') == 1 and "PRELIMINARY" not in raw and "HIDDEN_" not in raw
    clean(cc, task)


def test_withdrawal_kills_both_the_cli_and_filter_and_cannot_publish_a_partial_result(cc):
    peer = cc.start(identity=IDENTITY)
    task = cc.asker.send("WAIT", to=peer)["task_id"]
    cc.slow()
    [call] = cc.calls()
    mark = cc.peer(peer)["agent_process"]
    cli = process_mark(call["pid"])
    assert int(mark.split()[0]) == call["group"] != call["pid"] and still_running(cli)
    cc.asker.update(task, "canceled", "Withdraw", version=cc.version(task))
    cc.ended(peer)
    eventually(lambda: not still_running(mark) and not still_running(cli))
    assert not cc.asker.claim_inbox() and not detail(task)["deliveries"]
    assert len(cc.calls()) == 1 and "PRELIMINARY" not in (cc.records / "001.stdout").read_text()
    clean(cc, task)


def test_cut_result_does_not_publish_the_earlier_background_answer(cc):
    peer = cc.start(identity=IDENTITY)
    task = cc.asker.send("CUT", to=peer)["task_id"]
    assert cc.answer()["note"] == STOPPED
    cc.ended(peer)
    assert not detail(task)["deliveries"] and "PRELIMINARY" not in (cc.records / "001.stdout").read_text()
    clean(cc, task)


def test_pre_stream_json_and_verbose_archives_are_still_readable():
    saved = {"type": "result", "session_id": "saved", "is_error": False, "result": "Answer", "duration_ms": 60,
             "total_cost_usd": 1.25, "permission_denials": [{"tool_name": "Read", "tool_input": {"file_path": "x"}}]}
    for archive in [saved, [{"type": "user", "message": {"content": "HIDDEN_BODY"}}, saved]]:
        result = AGENTS["cc"].read(json.dumps(archive, indent=2), "", 0)
        assert result.ok and result.reply == "Answer" and result.session == "saved"
        assert result.cost == 1.25 and result.seconds == .06 and result.denials == ("Read(x)",)

def test_only_launch_evidence_stays_a_launch_and_a_tool_waits_for_its_own_return(capsys):
    from agent.runtime.cc_run import Turn

    turn = Turn()
    turn.receive({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Agent", "id": "child"}]}})
    turn.receive({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "child",
                                                            "content": "HIDDEN_BODY"}]}})
    for _ in range(2):
        turn.receive({"type": "system", "subtype": "task_progress", "tool_use_id": "child"})
        turn.receive({"type": "user", "parent_tool_use_id": "child", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "late", "content": "HIDDEN_BODY"}]}})
    turn.receive({"type": "assistant", "parent_tool_use_id": "child",
                  "message": {"content": [{"type": "tool_use", "name": "Read", "id": "late"}]}})
    lines = capsys.readouterr().out
    assert "HIDDEN_" not in lines and "late" not in lines
    steps = [json.loads(line) for line in lines.splitlines()]
    assert [(s["child"], s["category"], s["status"]) for s in steps] == [
        (1, "agent", "launched"), (1, "read", "requested"), (1, "read", "returned")]
    assert steps[1]["call"] == steps[2]["call"] != steps[0]["call"]
