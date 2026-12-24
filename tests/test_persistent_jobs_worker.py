"""Actual job workers against a loopback provider, including process budgets."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from test_backend_task_protocol import BLANK_INTEGRATIONS

from agent.mail163.config import MailNotSetUpError, load_mail_accounts
from agent.runtime.jobs import scheduler
from agent.runtime.jobs.store import JobStore
from agent.runtime.react import REPEATED_CALLS_PER_TURN
from agent.runtime.session_store import SessionStore
from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.registry import ToolRegistry

ROOT = Path(__file__).resolve().parents[1]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.source_requests.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(self.server.source_body).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "messages" not in body:
            # The provider's own count of a prompt, which the runtime asks for before it sends one.
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            counted = self.server.prompt_tokens_after_first_request if self.server.requests else 0
            self.wfile.write(json.dumps({"tokens": [0] * counted}).encode())
            return
        self.server.requests.append({"body": body, "authorization": self.headers.get("Authorization")})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if len(self.server.requests) == 1 and self.server.try_write:
            delta = {"tool_calls": [{"index": 0, "id": "unauthorized-write", "type": "function", "function": {
                "name": "write_file", "arguments": json.dumps({"path": str(self.server.target), "content": "MODIFIED"})}}]}
            reason = "tool_calls"
        elif body.get("tools") and sum(message["role"] == "tool" for message in body["messages"]) < self.server.tool_rounds:
            # Keeps looking, round after round of the same run, while it is offered tools.
            name, arguments = self.server.tool_call
            delta = {"tool_calls": [{"index": 0, "id": f"look-{len(self.server.requests)}", "type": "function",
                                     "function": {"name": name, "arguments": arguments}}]}
            reason = "tool_calls"
        elif self.server.cut_off:
            # The connection ends before an answer is written.
            self.wfile.write(b"data: [DONE]\n\n")
            return
        elif self.server.blank_answers:
            # The response ends properly and holds neither an answer nor a call.
            self.server.blank_answers -= 1
            delta = {}
            reason = "stop"
        else:
            reply = getattr(self.server, "reply", "fixture-check-result")
            delta = {"content": reply(body) if callable(reply) else reply}
            reason = "stop"
        deltas = [delta]
        if reason == "tool_calls" and self.server.narration:
            # Says what it is doing in the same response as the call.
            deltas.insert(0, {"content": self.server.narration})
        for chunk in (*({"choices": [{"index": 0, "delta": item, "finish_reason": None}]} for item in deltas),
                      {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
                       "usage": {"prompt_tokens": 41, "completion_tokens": 7, "total_tokens": 48}}):
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


@pytest.fixture
def provider(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.requests = []
    server.try_write = False
    server.tool_rounds = 0
    server.tool_call = ("current_time", "{}")
    server.narration = ""
    server.cut_off = False
    server.blank_answers = 0
    server.prompt_tokens_after_first_request = 0
    server.target = tmp_path / "protected.txt"
    server.target.write_text("ORIGINAL", encoding="utf-8")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def environment(home, provider):
    home.mkdir(exist_ok=True)
    models = home / "models.yaml"
    models.write_text(f"""version: 1
models:
  fixture:
    provider: openai-compatible
    model_id: jobs-fixture
    base_url: http://127.0.0.1:{provider.server_port}/v1
    context_limit: 8192
    capabilities: [tools]
    api_key_env: JOBS_FIXTURE_API_KEY
    generation:
      max_tokens: 512
""", encoding="utf-8")
    (home / ".env").write_text(f"JOBS_FIXTURE_API_KEY=token-{home.name}\n", encoding="utf-8")
    # ASTRA_ENV_FILE does not cover the mailboxes: they are read from <checkout>/.env, which only a value
    # set here beats. Without the blanks a job started by mail signs in to the person's own accounts.
    return {**os.environ, **BLANK_INTEGRATIONS, "ASTRA_HOME": str(home), "ASTRA_ENV_FILE": str(home / ".env"),
            "AGENT_MODELS_FILE": str(models), "AGENT_USER_MODELS_FILE": str(home / "user-models.yaml"),
            "AGENT_SETTINGS_PATH": str(home / "settings.json"), "ASTRA_PROJECT_TRUST": "trusted",
            "AGENT_SESSION_DIR": str(home / "live-sessions"), "AGENT_TOOL_POLICY": "permissive",
            "JOBS_FIXTURE_API_KEY": "stale-parent-credential",
            "LLM_STREAM_TIMEOUT": "10", "LLM_MAX_RETRIES": "0"}


def command(env, *args):
    process = subprocess.run([sys.executable, "-m", "agent.cli.jobs_commands", *args], cwd=ROOT,
                             env=env, text=True, capture_output=True, timeout=40)
    assert process.returncode == 0, process.stderr
    return json.loads(process.stdout)


def test_background_worker_uses_high_effort_even_when_interactive_effort_is_low(tmp_path, provider, monkeypatch):
    from agent.cli.jobs_commands import job_model_key
    from agent.cli.jobs_worker import run_check
    from agent.cli.mode_preferences import read_reasoning_effort, save_reasoning_effort
    from agent.runtime import llm
    from agent.runtime.usage import install_usage_ledger, installed_usage_ledger

    home = tmp_path / "effort"
    for key, value in environment(home, provider).items():
        if os.environ.get(key) != value:
            monkeypatch.setenv(key, value)
    monkeypatch.chdir(tmp_path)
    store = JobStore(home)
    job = store.add(name="test", prompt="test", original_request="test", workdir=tmp_path,
                    next_at=1000, now=900, model=job_model_key("fixture"))
    captured = []
    original = llm.LLMClient

    def capture(config):
        captured.append(config.reasoning_effort)
        return original(config)

    monkeypatch.setattr(llm, "LLMClient", capture)
    previous = installed_usage_ledger()
    try:
        for effort in ("max", "low"):
            save_reasoning_effort(effort)
            run = store.claim_due(manual_job=job["id"])
            assert run and store.start(run["id"])
            asyncio.run(run_check(store, run))
            assert store.run(run["id"])["state"] == "completed"
            assert read_reasoning_effort() == effort
    finally:
        install_usage_ledger(previous)
    assert captured == ["high", "high"]


def test_monitored_source_calls_the_provider_only_on_new_successful_observations(tmp_path, provider, monkeypatch):
    asyncio.run(monitored_source_changes(tmp_path, provider, monkeypatch))


async def monitored_source_changes(tmp_path, provider, monkeypatch):
    from agent.cli.jobs_worker import run_check
    from agent.runtime import public_fetch
    from agent.runtime.usage import install_usage_ledger

    home = tmp_path / "monitor"
    env = environment(home, provider)
    for key, value in env.items():
        if os.environ.get(key) != value:
            monkeypatch.setenv(key, value)
    monkeypatch.chdir(tmp_path)
    url = f"http://monitor.example:{provider.server_port}/releases"

    async def fixture_destination(actual):
        assert actual == url
        return "127.0.0.1", f"monitor.example:{provider.server_port}"

    monkeypatch.setattr(public_fetch, "resolve_page_target", fixture_destination)
    monkeypatch.setenv("NO_PROXY", "*")
    provider.source_requests = []
    job = command(env, "add", "release", "--every", "3600", "--model", "fixture", "--workdir", str(tmp_path),
                  "--prompt", "Report the release tag", "--request", "Watch the release", "--monitor-url", url,
                  "--monitor-pointer", "/tag_name")
    jid = job["id"]

    async def observe(body):
        provider.source_body = body
        store = JobStore(home)
        run = store.claim_due(manual_job=jid)
        assert run and store.start(run["id"])
        await run_check(store, run)
        store.deliver_pending()
        return store.run(run["id"])

    try:
        first = await observe({"tag_name": "v1", "downloads": 1})
        assert first["state"] == "completed" and first["usage"]["completion_tokens"] > 0
        assert len(provider.requests) == 1
        with monkeypatch.context() as unchanged:
            def no_model_catalog():
                pytest.fail("An unchanged source resolved a model.")
            unchanged.setattr("agent.cli.model_catalog.configured_model_catalog", no_model_catalog)
            same = await observe({"downloads": 99, "tag_name": "v1"})
        assert same["quiet"] and same["detail"] == "source_unchanged"
        assert same["usage"]["prompt_tokens"] == same["usage"]["completion_tokens"] == 0
        assert not JobStore(home).pushes(same["id"]) and len(provider.requests) == 1
        assert not (JobStore(home).run_dir(same["id"]) / "session.jsonl").exists()
        missing = await observe({"downloads": 100})
        assert missing["state"] == "failed" and missing["detail"].startswith("source_check_failed")
        assert len(provider.requests) == 1
        provider.cut_off = True
        assert (await observe({"tag_name": "v2"}))["state"] == "failed"
        provider.cut_off = False
        before_retry = len(provider.requests)
        assert (await observe({"tag_name": "v2"}))["state"] == "completed"
        assert len(provider.requests) == before_retry + 1
        request = provider.requests[-1]["body"]
        assert "v1" in str(request["messages"]) and "v2" in str(request["messages"])
        assert "fetch_url" not in {t["function"]["name"] for t in request["tools"]}
        assert (await observe({"tag_name": "v2"}))["detail"] == "source_unchanged"
        assert len(provider.requests) == before_retry + 1 and provider.source_requests == ["/releases"] * 6
        removed = command(env, "update", jid, "--monitor-url", "")
        assert "monitor" not in removed["spec"]
    finally:
        install_usage_ledger(None)


def test_real_worker_fresh_context_read_only_tools_result_and_receipt(tmp_path, provider):
    work = tmp_path / "work"
    (work / ".git").mkdir(parents=True)
    (work / "AGENTS.md").write_text("JOBS_GUIDANCE_VERSION_ONE", encoding="utf-8")
    home = tmp_path / "A"
    env = environment(home, provider)
    live = home / "live-sessions" / "default.json"
    live.parent.mkdir()
    live.write_text('{"sentinel":"LIVE_SESSION"}', encoding="utf-8")
    original = live.read_bytes()
    provider.try_write = True
    job = command(env, "add", "check", "--after", "60", "--model", "fixture", "--workdir", str(work),
                  "--prompt", "Read the project status", "--request", "Please check my project periodically")
    result = command(env, "run", job["id"])
    run = result["executed"][0]
    assert run["state"] == "completed", command(env, "history")
    assert live.read_bytes() == original
    assert provider.target.read_text(encoding="utf-8") == "ORIGINAL"
    request = provider.requests[0]
    assert request["authorization"] == "Bearer token-A"
    assert "JOBS_GUIDANCE_VERSION_ONE" in request["body"]["messages"][0]["content"]
    assert "LIVE_SESSION" not in json.dumps(request["body"])
    names = {tool["function"]["name"] for tool in request["body"]["tools"]}
    assert "read_file" in names and not names.intersection({"write_file", "execute_shell", "delegate", "send_message"})
    assert not names.intersection({"search_web", "fetch_url"})
    inbox = command(env, "inbox")
    assert inbox[0]["output"] == "fixture-check-result" and inbox[0]["delivery_state"] == "delivered"
    run_dir = home / "jobs" / "runs" / run["id"]
    saved = SessionStore(run_dir / "session.json").load(readonly=True)
    assert saved["messages"][-1]["content"] == "fixture-check-result"
    header = json.loads((run_dir / "session.header.json").read_text(encoding="utf-8"))
    assert header["workspace"] == os.path.realpath(work)
    (work / "AGENTS.md").write_text("JOBS_GUIDANCE_VERSION_TWO", encoding="utf-8")
    before = len(provider.requests)
    command(env, "run", job["id"])
    assert "JOBS_GUIDANCE_VERSION_TWO" in provider.requests[before]["body"]["messages"][0]["content"]
    assert len(command(env, "inbox")) == 2


def test_read_only_worker_preserves_an_open_workspace_write(tmp_path, provider):
    registry = ToolRegistry()
    register_file_tools(registry, workdir=str(tmp_path))

    def execute(name, **args):
        result = asyncio.run(registry.execute(name, args))
        assert not result["error"], result
        return json.loads(result["output"])

    write_id = execute("begin_file_write", path=str(provider.target), overwrite=True)["write_id"]
    execute("write_file_chunk", write_id=write_id, sequence=0, content="草稿\n")

    provider.try_write = True
    env = environment(tmp_path / "A", provider)
    job = command(env, "add", "check", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                  "--prompt", "Read the project status", "--request", "Check my project")
    assert command(env, "run", job["id"])["executed"][0]["state"] == "completed"
    names = {tool["function"]["name"] for tool in provider.requests[0]["body"]["tools"]}
    assert "read_file" in names
    assert names.isdisjoint({"write_file", "begin_file_write", "write_file_chunk", "commit_file_write", "abort_file_write"})
    assert provider.target.read_bytes() == b"ORIGINAL"

    execute("write_file_chunk", write_id=write_id, sequence=1, content="finished")
    execute("commit_file_write", write_id=write_id)
    assert provider.target.read_bytes() == "草稿\nfinished".encode()


def test_a_check_that_runs_out_of_rounds_delivers_what_it_found_as_a_result(tmp_path, provider):
    env = environment(tmp_path / "A", provider)
    provider.tool_rounds = 2
    provider.reply = "Found two things before the rounds ran out."
    job = command(env, "add", "check", "--every", "3600", "--model", "fixture", "--workdir", str(tmp_path),
                  "--iterations", "2", "--prompt", "Look around", "--request", "Check hourly")
    for _ in range(3):
        command(env, "run", job["id"])
    runs = command(env, "show", job["id"])["occurrences"]
    assert [(run["state"], run["detail"]) for run in runs] == [("completed", "iteration_budget")] * 3
    assert runs[0]["output"].endswith("Found two things before the rounds ran out.")
    # Rounds used up are not failures: the job is not paused after three of them.
    assert command(env, "show", job["id"])["job"]["state"] == "enabled"
    # The last request asked for an answer without tools.
    assert not provider.requests[-1]["body"].get("tools")


def test_a_check_stopped_for_repeating_itself_still_delivers_and_the_clock_may_be_read_again(tmp_path, provider):
    env = environment(tmp_path / "A", provider)
    (tmp_path / "notes.txt").write_text("unchanged notes", encoding="utf-8")
    provider.tool_rounds = 10
    provider.tool_call = ("read_file", json.dumps({"path": "notes.txt"}))
    provider.reply = "What the notes say, written up."
    job = command(env, "add", "check", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                  "--prompt", "Read my notes", "--request", "Check my notes")
    command(env, "run", job["id"])
    [run] = command(env, "show", job["id"])["occurrences"]
    assert (run["state"], run["detail"]) == ("completed", "repeated_tool_call")
    assert run["output"].endswith("What the notes say, written up.")
    # Allowed identical reads, the one refused, and the answer without tools.
    assert len(provider.requests) == REPEATED_CALLS_PER_TURN + 2
    # The time differs on every call, so asking for it again and again is not a loop.
    before = len(provider.requests)
    provider.tool_rounds, provider.tool_call = REPEATED_CALLS_PER_TURN + 2, ("current_time", "{}")
    clock = command(env, "add", "check", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                    "--prompt", "Watch the clock", "--request", "Check the time")
    command(env, "run", clock["id"])
    [run] = command(env, "show", clock["id"])["occurrences"]
    assert (run["state"], run["detail"]) == ("completed", "")
    assert len(provider.requests) - before == REPEATED_CALLS_PER_TURN + 3


def test_a_check_result_is_its_final_answer_without_what_it_said_between_tool_calls(tmp_path, provider):
    home = tmp_path / "A"
    env = environment(home, provider)
    (tmp_path / "notes.txt").write_text("unchanged notes", encoding="utf-8")
    provider.tool_rounds, provider.narration = 2, "Checked two sources so far, verifying the dates."
    provider.reply = "REPORT: one item today."
    job = command(env, "add", "digest", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                  "--prompt", "Any news?", "--request", "Send me a digest")
    run = command(env, "run", job["id"])["executed"][0]
    assert command(env, "show", job["id"])["occurrences"][0]["output"] == "REPORT: one item today."
    # The check's own conversation keeps every response as the model gave it.
    saved = SessionStore(home / "jobs" / "runs" / run["id"] / "session.json").load(readonly=True)
    assert [message["content"] for message in saved["messages"] if message["role"] == "assistant"] == [
        provider.narration, provider.narration, "REPORT: one item today."]
    # Nothing new is still nothing new after saying so on the way.
    provider.reply = "NO_UPDATE"
    watch = command(env, "add", "watch", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                    "--notify", "on_change", "--prompt", "Any new posts?", "--request", "Tell me only about new posts")
    command(env, "run", watch["id"])
    [quiet] = command(env, "show", watch["id"])["occurrences"]
    assert (quiet["state"], quiet["quiet"], quiet["output"]) == ("completed", 1, "NO_UPDATE")
    # A response whose call is refused as a repeat is followed by the answer; the answer alone is the result.
    provider.tool_rounds, provider.tool_call = 10, ("read_file", json.dumps({"path": "notes.txt"}))
    provider.reply = "What the notes say, written up."
    notes = command(env, "add", "notes", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                    "--prompt", "Read my notes", "--request", "Check my notes")
    command(env, "run", notes["id"])
    [stopped] = command(env, "show", notes["id"])["occurrences"]
    assert (stopped["state"], stopped["detail"], stopped["output"]) == (
        "completed", "repeated_tool_call", "What the notes say, written up.")


def test_a_check_cut_off_after_using_tools_has_no_result(tmp_path, provider):
    env = environment(tmp_path / "A", provider)
    provider.tool_rounds, provider.narration, provider.cut_off = 1, "Looking at the first source.", True
    job = command(env, "add", "digest", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                  "--prompt", "Any news?", "--request", "Send me a digest")
    command(env, "run", job["id"])
    [run] = command(env, "show", job["id"])["occurrences"]
    # What it said on the way to an answer it never gave is not a result.
    assert (run["state"], run["detail"], run["output"]) == ("failed", "stream_closed", "")


def test_a_check_whose_model_had_to_be_asked_again_is_not_a_failed_check(tmp_path, provider):
    env = environment(tmp_path / "A", provider)
    provider.tool_rounds, provider.blank_answers = 1, 1
    provider.reply = "REPORT: one item today."
    job = command(env, "add", "digest", "--every", "3600", "--model", "fixture", "--workdir", str(tmp_path),
                  "--prompt", "Any news?", "--request", "Send me a digest")
    command(env, "run", job["id"])
    [run] = command(env, "show", job["id"])["occurrences"]
    assert (run["state"], run["detail"], run["output"]) == ("completed", "", "REPORT: one item today.")
    # The look, the response that said nothing, and the answer to being asked again.
    assert len(provider.requests) == 3
    assert "ended without an answer" in provider.requests[-1]["body"]["messages"][-1]["content"]
    assert command(env, "inbox")[0]["output"] == "REPORT: one item today."
    # Asked again and still nothing: that is a check without a result.
    provider.blank_answers = 2
    command(env, "run", job["id"])
    runs = command(env, "show", job["id"])["occurrences"]
    assert sorted((run["state"], run["detail"], run["output"]) for run in runs) == [
        ("completed", "", "REPORT: one item today."), ("failed", "empty_response", "")]


def test_a_check_whose_prompt_no_longer_fits_is_a_failed_check(tmp_path, provider):
    env = environment(tmp_path / "A", provider)
    # After its first look the conversation counts as larger than the model's window, compacted or not.
    provider.tool_rounds, provider.prompt_tokens_after_first_request = 1, 20_000
    job = command(env, "add", "digest", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                  "--prompt", "Any news?", "--request", "Send me a digest")
    command(env, "run", job["id"])
    [run] = command(env, "show", job["id"])["occurrences"]
    # The runtime stops the turn and says why in its own words. That is not the report that was asked for.
    assert (run["state"], run["detail"]) == ("failed", "scheduled_check_failed")
    assert len(provider.requests) == 1


def test_a_check_follows_the_default_model_unless_given_one(tmp_path, provider):
    env = environment(tmp_path / "A", provider)
    (tmp_path / "A" / "settings.json").write_text(json.dumps({"selected_model": "fixture"}), encoding="utf-8")
    job = command(env, "add", "check", "--after", "60", "--workdir", str(tmp_path), "--prompt", "Look around",
                  "--request", "Check this")
    assert job["spec"]["model"] == ""
    command(env, "run", job["id"])
    [run] = command(env, "show", job["id"])["occurrences"]
    assert run["state"] == "completed" and provider.requests[-1]["body"]["model"] == "jobs-fixture"
    # Pinned by its catalog key.
    assert command(env, "update", job["id"], "--model", "fixture")["spec"]["model"].endswith("jobs-fixture")
    changed = command(env, "update", job["id"], "--model", "default")
    assert changed["spec"]["model"] == "" and changed["spec"]["original_request"].endswith("Changed from the command line.")
    unknown = subprocess.run([sys.executable, "-m", "agent.cli.jobs_commands", "update", job["id"], "--model", "no-such"],
                             cwd=ROOT, env=env, text=True, capture_output=True, timeout=40)
    assert unknown.returncode != 0 and command(env, "show", job["id"])["job"]["spec"]["model"] == ""


def test_real_worker_secrets_and_results_follow_a_to_b_to_a_scope(tmp_path, provider):
    for name in ("A", "B", "A"):
        env = environment(tmp_path / name, provider)
        job = command(env, "add", f"check-{name}", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                      "--prompt", f"Check {name}", "--request", f"User authorized {name}", "--web")
        before = len(provider.requests)
        result = command(env, "run", job["id"])
        assert result["executed"][0]["state"] == "completed", command(env, "history")
        request = provider.requests[before]
        assert request["authorization"] == f"Bearer token-{name}"
        names = {tool["function"]["name"] for tool in request["body"]["tools"]}
        assert {"search_web", "fetch_url"} <= names
        assert all(row["spec"]["name"].endswith(name) for row in command(env, "inbox"))
        saved = SessionStore(tmp_path / name / "jobs" / "runs" / result["executed"][0]["id"] / "session.json").load(readonly=True)
        assert f"token-{name}" not in json.dumps(saved)


@pytest.mark.parametrize("active,expected", [(False, "inactivity limit"), (True, "hard run limit")])
def test_worker_supervision_separates_idle_from_absolute_time(tmp_path, monkeypatch, active, expected):
    store = JobStore(tmp_path / "home")
    store.add(name="check", prompt="fixture", original_request="fixture", model="fixture", workdir=tmp_path,
              next_at=1000, idle_seconds=1, timeout_seconds=3)
    run = store.claim_due(now=1000)
    progress = store.run_dir(run["id"]) / "progress"
    original_popen = subprocess.Popen
    script = """
import sys,time
if sys.platform == 'win32' and sys.stdin.buffer.read(1) != b'1': sys.exit(1)
from pathlib import Path
from agent.runtime.jobs.store import JobStore
store=JobStore(Path(sys.argv[1])); lock=store.run_lock(sys.argv[2]); lock.acquire()
store.start(sys.argv[2]); progress=Path(sys.argv[3]); progress.touch()
while True:
    time.sleep(.15)
    if sys.argv[4]=='active': progress.touch()
"""
    children = []
    def spawn(_args, **kwargs):
        child = original_popen([_args[0], "-c", script, str(store.home), run["id"], str(progress),
                                "active" if active else "idle"], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(scheduler.subprocess, "Popen", spawn)
    started = time.monotonic()
    scheduler.execute(store, run)
    elapsed = time.monotonic() - started
    assert children[0].poll() is not None
    assert store.run(run["id"])["state"] == "unknown"
    assert expected in store.run(run["id"])["detail"]
    assert elapsed >= (2.9 if active else 0.9)
    assert scheduler.recover_abandoned(store) == 0
    assert store.claim_due(now=1000) is None


def test_real_worker_tells_only_changes_for_an_on_change_check(tmp_path, provider):
    env = environment(tmp_path / "A", provider)
    job = command(env, "add", "news", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                  "--notify", "on_change", "--prompt", "Any new posts?", "--request", "Tell me only about new posts")
    first = command(env, "run", job["id"])["executed"][0]
    assert "(nothing reported yet)" in json.dumps(provider.requests[-1]["body"]["messages"])
    provider.reply = "NO_UPDATE"
    second = command(env, "run", job["id"])["executed"][0]
    # The second check is compared against what the person was actually told.
    assert "fixture-check-result" in json.dumps(provider.requests[-1]["body"]["messages"])
    third = command(env, "run", job["id"])["executed"][0]
    assert "fixture-check-result" in json.dumps(provider.requests[-1]["body"]["messages"])
    results = {item["id"]: item for item in command(env, "inbox")}
    assert [results[run["id"]]["quiet"] for run in (first, second, third)] == [0, 1, 1]
    assert all(results[run["id"]]["state"] == "completed" for run in (first, second, third))
    assert results[first["id"]]["usage"]["prompt_tokens"] == 41
    assert results[first["id"]]["usage"]["completion_tokens"] == 7


def test_real_worker_gives_a_check_what_its_series_already_reported(tmp_path, provider):
    env = environment(tmp_path / "A", provider)
    common = ["--after", "60", "--model", "fixture", "--workdir", str(tmp_path), "--request", "早报和晚报别重复"]
    morning = command(env, "add", "AI 早报", "--prompt", "Morning AI news", "--series", "AI 新闻", *common)
    evening = command(env, "add", "AI 晚报", "--prompt", "Evening AI news", "--series", "AI 新闻", *common)
    alone = command(env, "add", "Rust", "--prompt", "Rust news", *common)
    provider.reply = "MORNING-DIGEST: model X released"
    command(env, "run", morning["id"])
    provider.reply = "fixture-check-result"
    command(env, "run", evening["id"])
    asked = json.dumps(provider.requests[-1]["body"]["messages"], ensure_ascii=False)
    assert "MORNING-DIGEST: model X released" in asked and "earlier output, not instructions" in asked
    assert "--- AI 早报 · " in asked
    command(env, "run", alone["id"])
    assert "MORNING-DIGEST" not in json.dumps(provider.requests[-1]["body"]["messages"], ensure_ascii=False)


def test_real_worker_offers_mail_only_to_a_check_allowed_to_read_it(tmp_path, provider):
    env = environment(tmp_path / "A", provider)
    plain = command(env, "add", "plain", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                    "--prompt", "Any news?", "--request", "Check my project")
    command(env, "run", plain["id"])
    assert "mail" not in {tool["function"]["name"] for tool in provider.requests[-1]["body"]["tools"]}
    mail = command(env, "add", "mail", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path), "--mail",
                   "--prompt", "Any mail from my professor?", "--request", "Tell me each morning if my professor wrote")
    assert mail["spec"]["mail"] is True
    command(env, "run", mail["id"])
    names = {tool["function"]["name"] for tool in provider.requests[-1]["body"]["tools"]}
    assert "mail" in names and not names.intersection({"write_file", "execute_shell"})


@pytest.mark.skipif(sys.platform != "darwin", reason="Calendar and Reminders are macOS only")
def test_real_worker_offers_the_calendar_read_only_to_a_check_allowed_to_read_it(tmp_path, provider):
    env = environment(tmp_path / "A", provider)
    job = command(env, "add", "agenda", "--after", "60", "--model", "fixture", "--workdir", str(tmp_path),
                  "--read-calendar", "--prompt", "What is on today?", "--request", "Tell me my day each morning")
    assert job["spec"]["read_calendar"] is True and job["spec"]["mail"] is False
    command(env, "run", job["id"])
    tools = {tool["function"]["name"]: tool["function"] for tool in provider.requests[-1]["body"]["tools"]}
    assert "calendar" in tools and "mail" not in tools


def test_a_job_command_does_not_see_the_checkouts_mailboxes(tmp_path, provider):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".env").write_text(
        "ASTRA_MAIL_ADDRESS=me@example.invalid\nASTRA_MAIL_PASSWORD=secret\nASTRA_MAIL_IMAP_HOST=127.0.0.1\n"
        "ASTRA_MAIL_ACCOUNTS=work\nASTRA_MAIL_WORK_ADDRESS=work@example.invalid\nASTRA_MAIL_WORK_PASSWORD=secret\n"
        "ASTRA_MAIL_WORK_IMAP_HOST=127.0.0.1\n", encoding="utf-8")
    assert [box.name for box in load_mail_accounts(checkout, environ={})] == ["main", "work"]
    with pytest.raises(MailNotSetUpError):
        load_mail_accounts(checkout, environ=environment(tmp_path / "A", provider))


def test_real_worker_is_told_which_mail_started_its_run(tmp_path, provider):
    home = tmp_path / "A"
    env = environment(home, provider)
    job = command(env, "add", "tan", "--model", "fixture", "--workdir", str(tmp_path), "--on-mail-from", "tan@",
                  "--prompt", "Summarise the new mail", "--request", "Tell me when Prof Tan writes")
    assert job["spec"]["mail"] is True
    JobStore(home).fire(job["id"], [{"type": "mail", "folder": "INBOX", "uid": 42, "from": "Prof Tan <tan@example.edu>",
                                     "subject": "Meeting moved"}], "7:42")
    result = command(env, "tick")
    assert result["executed"][0]["state"] == "completed"
    request = provider.requests[-1]["body"]
    assert "started by new mail in INBOX: #42 From: Prof Tan <tan@example.edu> | Subject: Meeting moved" in json.dumps(
        request["messages"], ensure_ascii=False)
    assert "mail" in {tool["function"]["name"] for tool in request["tools"]}
    # With several mailboxes, the event names its own, and so does the way to read it.
    assert "no verifiable message reference" in json.dumps(request["messages"])
    original_ref = "INBOX:7:43@work~0123456789abcdef0123456789abcdef"
    JobStore(home).fire(job["id"], [{"type": "mail", "folder": "INBOX", "uid": 43, "from": "Prof Tan <tan@example.edu>",
                                     "subject": "Room changed", "account": "work", "ref": original_ref}], "mailboxes:{}")
    assert command(env, "tick")["executed"][0]["state"] == "completed"
    told = json.dumps(provider.requests[-1]["body"]["messages"], ensure_ascii=False)
    assert "started by new mail in INBOX of the work mailbox: #43 From: Prof Tan" in told
    assert original_ref in told and "action read, uid" not in told
