"""Exercise /goal and the ordinary post-turn hook with an isolated local model endpoint."""

import json
import sys
import threading
from http.server import ThreadingHTTPServer

from test_backend_late_steering import Provider
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend


class GoalEndpoint(Provider):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "messages" not in body:
            self._json({})
            return
        judging = any("Executable acceptance receipts from this check:" in str(m["content"]) for m in body["messages"])
        if judging:
            self.server.judges.append(body["messages"])
        text = ('{"met":true,"evidence":"The selected file is nonempty and the test exited zero."}' if judging else
                "I checked the requested output.")
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self._chunk({"role": "assistant", "content": text})
            self._chunk({}, "stop")
            self.wfile.write(b"data: [DONE]\n\n")
        else:
            self._json({"object": "chat.completion", "model": "Qwen3.6-35B-A3B", "choices": [
                {"index": 0, "message": {"role": "assistant", "content": text if judging else "{}"}, "finish_reason": "stop"}]})


def test_slash_goal_runs_checks_before_independent_judgment(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "report.txt").write_text("expected report", encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), GoalEndpoint)
    server.judges = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proc, _, seen, wait = _start_question_protocol_backend(tmp_path, server.server_port, "gated-goal", workdir=workspace,
        env_overrides={"GOAL_MODE_ENABLED": "true", "ASTRA_CHANNEL_CONFIG": str(tmp_path / "no-channels.json")})

    def send(event):
        proc.stdin.write(json.dumps(event) + "\n")
        proc.stdin.flush()

    def command(text):
        send({"type": "command", "cmd": text})

    def terminal():
        while True:
            event = wait(lambda e: e.get("type") == "tool_approval_request" or (
                e.get("type") == "goal_status" and e["goal"]["status"] in {"completed", "exhausted"}), timeout=15)
            if event["type"] == "goal_status":
                return event["goal"]
            assert event["tool_name"] == "execute_shell" and event["arguments"]["command"] == "echo checking"
            send({"type": "tool_approval_response", "request_id": event["request_id"], "decision": "once"})

    try:
        wait(lambda e: e.get("type") == "model_info")
        if sys.platform != "win32":
            bad = {"objective": "Check version", "checks": [
                {"type": "command", "command": 'test -z "$(cat NOFILE)"'}]}
            command("/goal gated " + json.dumps(bad))
            rejection = wait(lambda e: e.get("name") == "goal", timeout=10)
            assert "variable" in rejection["error"] and not server.judges
            command("/goal")
            status = wait(lambda e: e.get("name") == "goal", timeout=10)
            assert "No active session goal" in status["output"]
            assert not any(e["type"] in {"goal_status", "tool_approval_request"} for e in seen)
        definition = {"objective": "Verify report.txt", "max_rounds": 1, "checks": [
            {"type": "artifact", "path": "missing.txt"}, {"type": "command", "command": "echo checking"}]}
        command("/goal gated " + json.dumps(definition))
        first = terminal()
        assert first["status"] == "exhausted" and not server.judges
        assert [r["state"] for r in first["check_receipts"]] == ["failed", "passed"]
        definition["checks"][0]["path"] = "report.txt"
        command("/goal gated " + json.dumps(definition))
        second = terminal()
        assert second["status"] == "completed" and second["round"] == 1 and len(server.judges) == 1
        assert [r["state"] for r in second["check_receipts"]] == ["passed", "passed"]
        assert any(e.get("name") == "goal" and "report.txt" in e.get("output", "") for e in seen)
        command("/goal gated " + json.dumps(definition))
        approval = wait(lambda e: e.get("type") == "tool_approval_request")
        send({"type": "tool_approval_response", "request_id": approval["request_id"], "decision": "deny"})
        pending = wait(lambda e: e.get("stage") == "checks_pending")["goal"]
        assert pending["round"] == 0 and pending["status"] == "active" and len(server.judges) == 1
        command("/goal check")
        rechecked = terminal()
        assert rechecked["id"] == pending["id"] and rechecked["status"] == "completed" and len(server.judges) == 2
        command("/goal history")
        history = wait(lambda e: e.get("name") == "goal" and "verification round(s)" in e.get("output", ""))["output"]
        assert "report.txt" in history and "Exit code 0" in history
    finally:
        _stop_protocol_backend(proc)
        server.shutdown()
        server.server_close()


def test_timed_out_goal_only_retries_after_explicit_check_even_after_restart(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    journal = workspace / "checks.txt"
    (workspace / "verify.py").write_text(
        "from pathlib import Path\nimport time\n"
        "p = Path('checks.txt')\nfirst = not p.exists()\n"
        "with p.open('a') as f: f.write('run\\n')\n"
        "if first: time.sleep(15)\n",
        encoding="utf-8",
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), GoalEndpoint)
    server.judges = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # The first check must record a real side effect before timing out. On Windows the
    # interpreter alone can take more than a second to start on a cold runner.
    command = "python -I -S verify.py"
    check_timeout = "5" if sys.platform == "win32" else "1"

    def launch(name):
        profile = tmp_path / name
        profile.mkdir()
        return _start_question_protocol_backend(
            profile, server.server_port, "gated-goal", workdir=workspace, env_overrides={
                "GOAL_MODE_ENABLED": "true", "ASTRA_CHANNEL_CONFIG": str(tmp_path / "unused.json"),
                "ASTRA_HOME": str(tmp_path / "state"), "AGENT_TASK_DB": str(tmp_path / "tasks.db"),
                "AGENT_SESSION_DIR": str(tmp_path / "sessions"), "ASTRA_GOAL_CHECK_TIMEOUT": check_timeout,
            },
        )

    def send(**event):
        proc.stdin.write(json.dumps(event) + "\n")
        proc.stdin.flush()

    def result(*, allow=True, decision="once"):
        while True:
            event = wait(lambda e: e["type"] == "tool_approval_request" or e.get("stage") == "checks_pending"
                         or (e["type"] == "goal_status" and e["goal"]["status"] in {"completed", "exhausted"}))
            if event["type"] == "goal_status":
                return event["goal"]
            assert allow, "An ordinary message must not prompt for or repeat a timed-out command"
            assert event["tool_name"] == "execute_shell" and event["arguments"]["command"] == command
            send(type="tool_approval_response", request_id=event["request_id"], decision=decision)

    proc, _, _, wait = launch("first")
    try:
        wait(lambda e: e["type"] == "model_info")
        goal = {"objective": "Check report", "checks": [{"type": "command", "command": command}]}
        send(type="command", cmd="/goal gated " + json.dumps(goal))
        pending = result()
        assert pending["check_receipts"][0]["timed_out"] and journal.read_text().splitlines() == ["run"]
        _stop_protocol_backend(proc)
        proc, _, _, wait = launch("reopened")
        wait(lambda e: e["type"] == "model_info")
        send(type="message", text="What is the status?")
        wait(lambda e: e["type"] == "chunk")
        after_chat = result(allow=False)
        assert after_chat["id"] == pending["id"] and after_chat["check_receipts"] == pending["check_receipts"]
        assert journal.read_text().splitlines() == ["run"] and not server.judges
        # Requesting a recheck does not mean its execution was approved.
        send(type="command", cmd="/goal check")
        refused = result(decision="deny")
        [receipt] = refused["check_receipts"]
        assert receipt.get("timed_out") and "approval_denied" in receipt["detail"]
        assert "/goal check" in receipt["detail"]
        send(type="message", text="Keep the current results.")
        wait(lambda e: e["type"] == "chunk")
        assert result(allow=False)["check_receipts"] == [receipt]
        assert journal.read_text().splitlines() == ["run"] and not server.judges
        send(type="command", cmd="/goal check")
        verified = result()
        assert verified["status"] == "completed" and verified["round"] == 1
        assert journal.read_text().splitlines() == ["run", "run"] and len(server.judges) == 1
    finally:
        _stop_protocol_backend(proc)
        server.shutdown()
        server.server_close()
