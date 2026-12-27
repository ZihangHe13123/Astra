"""Real external worker and mailbox, with a local CLI speaking codex exec's JSONL protocol."""

import contextlib
import json
import os
import signal
import sys
import tempfile
import tomllib
from pathlib import Path

import pytest
from test_external_agents import Desk, eventually

from agent.runtime import codex_run
from agent.runtime.external_agents import ExternalAgentError, still_running
from agent.runtime.peer_link import STOPPED

pytestmark = pytest.mark.skipif(os.name == "nt", reason="outside agents are not supported on Windows yet")


def install_codex(folder):
    command = folder / "codex"
    cli = (Path(__file__).parent / "fixtures" / "codex_exec.py").read_text()
    command.write_text(cli.replace("/usr/bin/env python3", sys.executable, 1))
    command.chmod(0o755)
    return command


@pytest.fixture
def codex(tmp_path, monkeypatch):
    desk = Desk(tmp_path, versioned=True)
    monkeypatch.setenv("ASTRA_CODEX_COMMAND", str(install_codex(desk.bin)))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "cli home"))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_THREAD_ID", "ASTRA_EXAMPLE", "AGENT_EXAMPLE"):
        monkeypatch.setenv(key, "do-not-inherit")
    yield desk
    desk.go()
    for pid, mark in desk.marks.items():
        if still_running(mark):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
    eventually(lambda: not desk.processes())


def launch(desk, **options):
    return desk.start(agent="codex", model="default", **options)


def exercise(desk, **options):
    peer = launch(desk, **options)
    task = desk.asker.send("Review one.", to=peer)["task_id"]
    answer = desk.answer()
    desk.ended(peer)
    return peer, task, answer


@pytest.mark.parametrize("read_only", [False, True])
def test_codex_uses_the_copy_and_only_the_right_conversation_through_rework(codex, read_only):
    peer, task, first = exercise(codex, **({"read_only": True} if read_only else {}))
    assert first["state"] == "completed" and first["body"].startswith("review 🚀\n")
    assert "sandbox" in first["body"].lower() and "$" not in first["body"] and "SECRET" not in first["body"]
    assert launch(codex) == peer  # the original access mode survives a new worker
    codex.follow_up("Check again.", task_id=task)
    second = codex.answer()
    codex.ended(peer)
    assert second["state"] == "completed" and second["body"].startswith("updated report")
    one, two = codex.calls()
    assert not one["resumed"] and two["resumed"]
    assert one["session"] == two["session"] == codex.peer(peer)["agent_session"]
    assert "Review one." in one["text"] and "Review one." not in two["text"] and "Check again." in two["text"]
    for call in (one, two):
        assert call["mode"] == ("read-only" if read_only else "workspace-write")
        assert call["cwd"] == str(codex.copy.resolve()) and call["model"] == ""
        assert call["home"] == str(codex.root / "cli home")
        assert not set(call["env"]) & {"OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_THREAD_ID", "ASTRA_EXAMPLE",
                                       "AGENT_EXAMPLE", "ASTRA_CODEX_COMMAND", "PYTHONPATH"}
        assert all(not value.startswith("--dangerously-") for value in call["args"])
        assert not any(arg in call["args"] for arg in ("--last", "--trust", "--add-dir", "--skip-git-repo-check"))
        assert not any("Review one." in arg for arg in call["args"])
        assert "sandbox_workspace_write.writable_roots=[]" in call["args"]
        assert "sandbox_workspace_write.network_access=false" in call["args"]
        assert "sandbox_workspace_write.exclude_slash_tmp=true" in call["args"]
        assert not Path(call["temporary"]).exists() and call["temporary"] != str(codex.root)
    for record in codex.records.glob("*.stdout"):
        raw = record.read_text()
        assert "SECRET" not in raw and "interim" not in raw
        steps = [json.loads(line) for line in raw.splitlines()]
        assert any(step.get("type") == "command" and step["status"] == "denied" for step in steps)
    version = codex.version(task)
    codex.asker.update(task, "accepted", "Reviewed the work.", version=version)


@pytest.mark.parametrize("review", [True, False])
def test_codex_never_inherits_approval_rules_or_unsandboxed_extensions_in_either_turn(codex, review):
    servers = codex.bin / "servers"
    special = '笔记.🧪 "one"'
    servers.write_text(json.dumps([{"name": "notes", "enabled": True, "transport": {"env": {"key": "SECRET"}}},
                                   {"name": special, "enabled": True}]))
    peer, task, answer = exercise(codex, read_only=review)
    assert answer["state"] == "completed"
    servers.write_text(json.dumps([{"name": "second-server", "enabled": True}, {"name": "optional", "enabled": False}]))
    launch(codex)
    codex.follow_up("Review again.", task_id=task)
    assert codex.answer()["state"] == "completed"
    codex.ended(peer)
    one, two = codex.calls()
    for call, name in ((one, "notes"), (two, "second-server")):
        args = call["args"]
        flags = args[:args.index("resume")] if call["resumed"] else args
        assert "--ignore-rules" in flags and 'approval_policy="never"' in flags
        disabled = {flags[i+1] for i, arg in enumerate(flags) if arg == "--disable"}
        assert {"hooks", "plugins", "apps"} <= disabled
        config = tomllib.loads("\n".join(flags[i+1] for i, arg in enumerate(flags) if arg == "-c"))
        assert config["mcp_servers"][name]["enabled"] is False
        if not call["resumed"]:
            assert config["mcp_servers"][special]["enabled"] is False
        assert "SECRET" not in str(call)
        assert call["mode"] == ("read-only" if review else "workspace-write")
    assert one["session"] == two["session"] and two["resumed"]
    assert "Review one." in one["text"] and "Review again." in two["text"]


@pytest.mark.parametrize("data", ["SECRET not JSON", '[{"enabled": true}]', '{"name":"SECRET"}', r'[{"name":"\ud800"}]'])
def test_codex_refuses_to_run_if_it_cannot_isolate_mcp(codex, data):
    (codex.bin / "servers").write_text(data)
    _, _, stopped = exercise(codex)
    assert not codex.calls() and stopped["state"] == "input-required" and stopped["note"] == STOPPED
    assert "MCP" in stopped["body"] and "SECRET" not in stopped["body"]


def test_codex_does_not_retry_without_isolation_on_old_cli(codex):
    (codex.bin / "outdated").touch()
    _, _, stopped = exercise(codex)
    assert stopped["note"] == STOPPED and "update" in stopped["body"].lower() and "SECRET" not in stopped["body"]
    assert len(codex.calls()) == 1


@pytest.mark.parametrize("what", ["login", "fail", "partial", "missing", "badexit", "invalid", "unfinished"])
def test_codex_cannot_deliver_a_warning_interim_or_incomplete_report(codex, what):
    (codex.bin / what).touch()
    peer, task, first = exercise(codex, read_only=True)
    assert first["state"] == "input-required" and first["note"] == STOPPED
    assert "SECRET" not in first["body"] and "review 🚀" not in first["body"]
    assert len(codex.calls()) == 1
    (codex.bin / what).unlink()
    launch(codex)
    codex.follow_up("Try now.", task_id=task)
    assert codex.answer()["state"] == "completed"
    codex.ended(peer)
    one, two = codex.calls()
    assert two["resumed"] == (what not in {"login", "invalid"})
    assert "Review one." in two["text"] and "Try now." in two["text"]
    assert two["mode"] == "read-only"


@pytest.mark.parametrize(("error", "hint"), [
    ("You’ve hit your usage limit. Visit https://example.invalid/SECRET to purchase credits.", "usage limit"),
    ('{"error":{"type":"invalid_request_error","message":"The SECRET model is not supported for this account."}}',
     "model"),
    ("unexpected status 401 Unauthorized: Your authentication token has been invalidated., url: https://SECRET", "codex login"),
    ("Your refresh token has expired. Please log out and sign in again.", "codex login"),
    ("Your refresh token was already used. Please log out and sign in again.", "codex login"),
    ("Your refresh token was revoked. Please log out and sign in again.", "codex login"),
    ("Quota exceeded. Check your plan and billing details.", "usage limit"),
    ("To use Codex with your ChatGPT plan, upgrade to Plus: https://example.invalid/SECRET", "plan does not include Codex"),
    ("Your workspace is out of credits. Add credits to continue.", "workspace is out of credits"),
    ("Your workspace is out of credits. Ask your workspace owner to refill in order to continue.", "workspace owner"),
    ("You hit your spend cap set by the owner of your workspace.", "spend cap"),
    ("Selected model is at capacity. Please try a different model.", "at capacity"),
])
def test_codex_names_the_failure_without_forwarding_provider_text_or_retrying(codex, error, hint):
    (codex.bin / "fail").write_text(error, encoding="utf-8")
    peer, task, stopped = exercise(codex, read_only=True)
    assert stopped["state"] == "input-required" and stopped["note"] == STOPPED
    assert hint in stopped["body"] and error not in stopped["body"] and "SECRET" not in stopped["body"]
    output = (codex.records / "001.stdout").read_text()
    reason = json.loads(output.splitlines()[-1])["reason"]
    assert "SECRET" not in output and error not in reason and hint in reason
    assert len(codex.calls()) == 1
    (codex.bin / "fail").unlink()
    launch(codex)
    codex.follow_up("Continue now.", task_id=task)
    assert codex.answer()["state"] == "completed"
    codex.ended(peer)
    one, two = codex.calls()
    assert two["session"] == one["session"] and two["resumed"] and two["mode"] == "read-only"
    assert "Review one." in two["text"] and "Continue now." in two["text"]


def test_failed_first_turn_keeps_codex_identity_even_after_the_record_is_removed(codex):
    (codex.bin / "fail").write_text("usage_limit_reached")
    peer, task, stopped = exercise(codex, read_only=True)
    assert stopped["note"] == STOPPED
    (codex.bin / "fail").unlink()
    (codex.records / "001.stdout").unlink()
    launch(codex)
    codex.follow_up("Now continue.", task_id=task)
    assert codex.answer()["state"] == "completed"
    codex.ended(peer)
    one, two = codex.calls()
    assert two["resumed"] and two["session"] == one["session"] == codex.peer(peer)["agent_session"]
    assert two["mode"] == "read-only" and "Review one." in two["text"]


@pytest.mark.parametrize("outcome", [{"ok": True, "result": "The finished report."}, {"reason": "No remaining allowance."}])
def test_codex_cleanup_racing_a_background_write_preserves_the_outcome(tmp_path, monkeypatch, capsys, outcome):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["codex_run", "--command=unused", "--model=default", "--session=", "--folder=."])
    monkeypatch.setattr(codex_run, "run", lambda options, directory: outcome)
    remove = os.rmdir
    written = []

    def late_write(path, *args, **kwargs):
        # A child writes after the final directory scan, just before rmdir.
        if Path(path).parent == tmp_path:
            marker = Path(path) / "late"
            marker.touch()
            written.append(marker)
        return remove(path, *args, **kwargs)

    monkeypatch.setattr(os, "rmdir", late_write)
    codex_run.main()
    assert written
    result = json.loads(capsys.readouterr().out)
    assert result["type"] == "result" and result["ok"] == outcome.get("ok", False)
    assert outcome.items() <= result.items()


@pytest.mark.parametrize("what", ["lost", "wrong"])
def test_missing_or_mismatched_codex_thread_never_delivers_to_another_task(codex, what):
    peer, task, _ = exercise(codex, read_only=True)
    (codex.bin / what).touch()
    launch(codex)
    codex.follow_up("Second.", task_id=task)
    stopped = codex.answer()
    codex.ended(peer)
    assert stopped["state"] == "input-required" and len(codex.calls()) == 2
    (codex.bin / what).unlink()
    launch(codex)
    codex.follow_up("Third.", task_id=task)
    assert codex.answer()["state"] == "completed"
    codex.ended(peer)
    first, _, third = codex.calls()
    assert third["mode"] == "read-only" and "Second." in third["text"] and "Third." in third["text"]
    if what == "lost":
        assert not third["resumed"] and "Review one." in third["text"]
    else:
        assert third["resumed"] and third["session"] == first["session"]


def test_interleaved_commands_keep_the_cli_item_id_but_not_the_command_or_output(codex):
    peer = launch(codex)
    codex.asker.send("INTERLEAVED", to=peer)
    answer = codex.answer()
    codex.ended(peer)
    raw = (codex.records / "001.stdout").read_text()
    events = [json.loads(line) for line in raw.splitlines()]
    assert [(e.get("item_id"), e["status"]) for e in events if e.get("type") == "command"] == [
        ("item_7", "started"), ("item_8", "started"), ("item_8", "returned"), (None, "started"), ("item_7", "denied")]
    assert "SECRET" not in raw and "item_7" not in answer["body"] and answer["state"] == "completed"


def test_codex_withdrawal_stops_the_running_cli_without_publishing(codex):
    peer = launch(codex)
    task = codex.asker.send("WAIT", to=peer)["task_id"]
    codex.slow()
    codex.asker.update(task, "canceled", "Stop.", version=codex.version(task))
    codex.ended(peer)
    eventually(lambda: not codex.processes())
    assert not codex.asker.claim_inbox() and len(codex.calls()) == 1
    assert not Path(codex.calls()[0]["temporary"]).exists()


def test_codex_supplement_during_execution_has_one_delivery_and_two_private_runs(codex):
    peer = launch(codex, read_only=True)
    task = codex.asker.send("WAIT for correction", to=peer)["task_id"]
    codex.slow()
    codex.follow_up("Also inspect the appendix.", task_id=task)
    codex.go()
    report = codex.answer()
    codex.ended(peer)
    assert report["body"].startswith("updated report") and not codex.asker.claim_inbox()
    one, two = codex.calls()
    assert one["session"] == two["session"] and two["mode"] == "read-only" and "appendix" in two["text"]
    with codex.asker._db() as db:
        records = db.execute("SELECT status,delivery_id FROM peer_attempts WHERE task_id=? ORDER BY rowid", (task,))
        assert [tuple(r) for r in records] == [("continued", report["message_id"]), ("completed", report["message_id"])]


def test_codex_outlives_a_lost_worker_without_a_second_writer_or_a_lost_review_scope(codex):
    peer = launch(codex, read_only=True)
    task = codex.asker.send("WAIT", to=peer)["task_id"]
    codex.slow()
    running = codex.peer(peer)
    assert still_running(codex.marks[running["pid"]])
    os.kill(running["pid"], signal.SIGKILL)
    eventually(lambda: not still_running(codex.marks[running["pid"]]))
    with pytest.raises(ExternalAgentError, match="has not ended"):
        launch(codex)
    codex.go()
    eventually(lambda: not still_running(running["agent_process"]))
    launch(codex)
    assert codex.answer()["note"] == STOPPED
    codex.follow_up("Go on.", task_id=task)
    assert codex.answer()["state"] == "completed"
    codex.ended(peer)
    first, second = codex.calls()
    assert second["resumed"] and first["session"] == second["session"]
    assert second["mode"] == "read-only" and "WAIT" not in second["text"]

def test_live_commands_are_bound_to_the_current_codex_attempt_not_the_cli_session(codex, monkeypatch):
    from agent.cli import sessions
    from agent.ui.queries import query
    from agent.ui.today import task_detail

    home = codex.mailbox.parent
    identity = "codex_0123456789ab"
    codex.records = home / "external-agents" / identity
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("ASTRA_PEER_DB", str(codex.mailbox))
    monkeypatch.setattr(sessions, "SESSION_DIR", codex.root / "sessions")
    peer = launch(codex, identity=identity)
    task = codex.asker.send("REPLAY INTERLEAVED DUPLICATE OVERLONG", to=peer)["task_id"]
    first = codex.answer()
    codex.ended(peer)
    assert first["state"] == "completed"
    assert first["body"].startswith("review 🚀") and first["body"].endswith("denied operations: Command denied by sandbox]")

    def view(**params):
        return query({"method": "today_task", "params": {"task_id": task, **params}})

    data = view()
    [run] = data["attempts"]
    progress = run["progress"]
    assert (progress["returned"], progress["denied"], progress["running"]) == (3, 1, 0)
    assert [s["exit_code"] for s in progress["steps"] if s["status"] == "returned"] == [0, 0, 7]
    assert "item_" not in json.dumps(progress) and "SECRET" not in json.dumps(data)
    assert "progress" not in task_detail(home, task)["attempts"][0]
    assert "SECRET" not in "".join((codex.records / name).read_text() for name in ("001.stdout", "001.stderr"))
    assert launch(codex, identity=identity) == peer
    codex.follow_up("Use the same conversation.", task_id=task)
    assert codex.answer()["body"].startswith("updated report")
    codex.ended(peer)
    latest = view()["attempts"][0]
    assert latest["recovery"] == "resumed" and latest["progress"]["returned"] == 0
    assert len(latest["progress"]["steps"]) == 1 and latest["progress"]["denied"] == 1
    assert view(delivery_id=first["message_id"])["attempts"] == [run]
    one, two = codex.calls()
    assert one["session"] == two["session"] and two["resumed"]
