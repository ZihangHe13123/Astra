"""Real backend IPC: /memory consolidation is a setting answered with a status, even during a reply."""
import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from contextlib import ExitStack, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent.runtime.memory import MemoryStore
from agent.runtime.session_recall import SessionRecall
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend


class HeldModel(BaseHTTPRequestHandler):
    """Streams one piece, then waits until the test lets the reply finish."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = json.dumps({"object": "list", "data": [{"id": "Qwen3.6-35B-A3B"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.stream_reply()

    def stream_reply(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for index, piece in enumerate(["好的，", None]):
            if piece is None:
                self.server.release.wait(10)
            delta = {"content": piece} if piece is not None else {}
            if index == 0:
                delta["role"] = "assistant"
            chunk = {"id": "chatcmpl-held", "object": "chat.completion.chunk", "created": int(time.time()),
                     "model": "Qwen3.6-35B-A3B",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": "stop" if piece is None else None}]}
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def test_the_mode_is_switched_during_a_reply_without_entering_the_conversation(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    model = ThreadingHTTPServer(("127.0.0.1", 0), HeldModel)
    model.release = threading.Event()
    threading.Thread(target=model.serve_forever, daemon=True).start()
    proc, _, seen, wait = _start_question_protocol_backend(
        tmp_path, model.server_address[1], "consolidation", settings_overrides={"memory_consolidation": True})
    settings = tmp_path / "settings.json"

    def send(event: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(event, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def status(event: dict) -> bool:
        return event.get("type") == "memory_consolidation_status"

    try:
        # A setting saved as on before the three modes reads as review.
        startup = wait(status)
        assert (startup["mode"], startup["pending"], startup["proposals"]) == ("review", 0, []) and "message" not in startup

        send({"type": "message", "text": "你好"})
        wait(lambda event: event.get("type") == "chunk")
        start = len(seen)
        send({"type": "command", "cmd": "/memory consolidation auto"})
        switched = wait(status)
        assert switched["mode"] == "auto" and switched["message"].startswith("Memory consolidation: auto")
        assert json.loads(settings.read_text(encoding="utf-8"))["memory_consolidation"] == "auto"
        refused = (send({"type": "command", "cmd": "/memory consolidation always"}), wait(status))[1]
        assert refused["error"].startswith("Usage: /memory consolidation") and refused["mode"] == "auto"
        # Answered while the reply runs: no conversation message, and the reply is not ended early.
        assert not [event for event in seen[start:] if event.get("type") in {"tool_result", "done"}]
        model.release.set()
        wait(lambda event: event.get("type") == "done")

        # Another window saved a different mode: this backend reports the saved one.
        data = json.loads(settings.read_text(encoding="utf-8"))
        settings.write_text(json.dumps({**data, "memory_consolidation": "off"}), encoding="utf-8")
        send({"type": "command", "cmd": "/memory consolidation status"})
        assert wait(status)["mode"] == "off"
        assert not [event for event in seen if event.get("type") == "error"]
    finally:
        model.release.set()
        _stop_protocol_backend(proc)
        model.shutdown()
        model.server_close()


def test_waiting_proposals_are_listed_and_accepting_one_updates_the_list(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "state" / "core")
    first, second = store.record_store.add_proposals([
        ({"action": "remember", "kind": "preference", "scope": "global", "summary": "前端项目用 pnpm",
          "content": "前端项目用 pnpm。"}, [{"session": "chat-1", "message_id": 1, "date": "2026-10-16", "text": "用 pnpm"}]),
        ({"action": "remember", "kind": "user_fact", "scope": "global", "summary": "车位在 B2 层 47 号",
          "content": "车位在 B2 层 47 号。"}, [{"session": "chat-1", "message_id": 2, "date": "2026-10-16", "text": "车位换了"}]),
    ], model="scripted")
    model = ThreadingHTTPServer(("127.0.0.1", 0), HeldModel)
    model.release = threading.Event()
    model.release.set()
    threading.Thread(target=model.serve_forever, daemon=True).start()
    proc, _, _, wait = _start_question_protocol_backend(tmp_path, model.server_address[1], "proposals")

    def status(event: dict) -> bool:
        return event.get("type") == "memory_consolidation_status"

    try:
        startup = wait(status)
        assert startup["pending"] == 2
        assert startup["proposals"] == [{"id": first, "action": "remember", "summary": "前端项目用 pnpm"},
                                        {"id": second, "action": "remember", "summary": "车位在 B2 层 47 号"}]
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"type": "command", "cmd": f"/memory accept {first}"}) + "\n")
        proc.stdin.flush()
        accepted = wait(lambda event: event.get("type") == "tool_result" and event.get("name") == "memory")
        assert accepted["output"].startswith("Saved #") and not accepted["error"]
        after = wait(status)
        assert after["pending"] == 1 and [item["id"] for item in after["proposals"]] == [second]
    finally:
        _stop_protocol_backend(proc)
        model.shutdown()
        model.server_close()


MODEL = "test::Qwen3.6-35B-A3B"
OTHER_MODEL = "other::other-model"
MODE = "memory_consolidation"
MODEL_SETTING = "memory_consolidation_model"
EGRESS = "memory_consolidation_egress"
THROUGH = "consolidation_through"
REVIEW_PREFIX = "You maintain the saved memories"
BOOTSTRAP = """
import asyncio
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from agent.cli import backend, connections
from agent.runtime import llm, memory_proposals
from agent.runtime.usage import _SOURCE

root = Path(os.environ["CONSOLIDATION_TEST_ROOT"])
options = json.loads(os.environ["CONSOLIDATION_TEST_OPTIONS"])
local = connections.is_local_url
connections.is_local_url = lambda url: urlsplit(url).port not in options["cloud_ports"] and local(url)

original_chat = llm.LLMClient.chat_limited
async def observed_chat(self, messages, *args, **kwargs):
    if messages and str(messages[0]["content"]).startswith("You maintain the saved memories"):
        backend._send({"type": "fixture_consolidation_sending", "options": kwargs})
        if options.get("timeout"):
            # Room for a cold client on a loaded runner to send the request; the fixture holds its reply for
            # 12 s, so the review still times out.
            kwargs["request_timeout"] = 3.0
    return await original_chat(self, messages, *args, **kwargs)
llm.LLMClient.chat_limited = observed_chat

def gate(stage):
    backend._send({"type": "fixture_consolidation_gate", "stage": stage})
    until = time.monotonic() + 12
    while not (root / ("release-" + stage)).exists():
        if time.monotonic() >= until:
            raise TimeoutError("The test did not release " + stage)
        time.sleep(0.01)

if options.get("gate") == "prepare":
    original_memories = memory_proposals.reviewed_memories
    def held_memories(*args, **kwargs):
        gate("prepare")
        return original_memories(*args, **kwargs)
    memory_proposals.reviewed_memories = held_memories

if options.get("gate") == "warmup":
    original_warmup = llm.OpenAICompatibleProvider._warm_client_if_needed
    async def held_warmup(self):
        if self._client_instance is None:
            await asyncio.to_thread(gate, "warmup")
        await original_warmup(self)
    llm.OpenAICompatibleProvider._warm_client_if_needed = held_warmup

if options.get("gate") == "dispatch":
    original_budget_run = llm._RequestBudget.run
    async def held_dispatch(self, *args, **kwargs):
        if _SOURCE.get() == "memory":
            await asyncio.to_thread(gate, "dispatch")
        return await original_budget_run(self, *args, **kwargs)
    llm._RequestBudget.run = held_dispatch

if options.get("idle"):
    memory_proposals.IDLE_SECONDS = 0.4

original_pass = memory_proposals.ConsolidationScheduler._pass
async def observed_pass(self, forced, **kwargs):
    await original_pass(self, forced, **kwargs)
    backend._send({"type": "fixture_consolidation_pass", "skipped": self.last_result.skipped, "forced": forced})
memory_proposals.ConsolidationScheduler._pass = observed_pass
raise SystemExit(backend.run())
"""


class RecordingModel(HeldModel):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.posts.append((self.path, body))
        system = body.get("system") or body.get("systemInstruction", {}).get("parts") or [
            {"text": message["content"]} for message in body.get("messages", []) if message.get("role") == "system"
        ]
        if isinstance(system, str):
            system = [{"text": system}]
        if not any(part.get("text", "").startswith(REVIEW_PREFIX) for part in system):
            self.stream_reply()
            return
        self.server.reviews.append((self.path, body))
        self.server.arrived.set()
        if not self.server.review_release.wait(12):
            return
        response = self.server.response
        if response == "redirect":
            self.send_response(307)
            self.send_header("Location", self.server.redirect)
            self.end_headers()
            return
        if response == "unavailable":
            self.reply_json(503, {"error": {"message": "Fixture temporarily unavailable"}})
            return
        if response in {"thinking", "anthropic", "gemini"} and len(self.server.reviews) == 1:
            messages = {
                "thinking": "chat_template_kwargs.enable_thinking must be true",
                "anthropic": "fallbacks and block_binding are unsupported",
                "gemini": "thinkingLevel xhigh is unsupported",
            }
            self.reply_json(400, {"error": {"message": messages[response], "type": "invalid_request_error"}})
            return

        if response == "gemini":
            batch = json.loads(body["contents"][-1]["parts"][0]["text"])
        elif response == "anthropic":
            batch = json.loads(body["messages"][-1]["content"][0]["text"])
        else:
            batch = json.loads(body["messages"][-1]["content"])
        user = next(message for message in batch["messages"] if message["role"] == "user")
        proposal = {"action": "remember", "scope": "global", "kind": "preference",
                    "summary": "Prefers quiet mornings", "content": "The user prefers quiet mornings.",
                    "evidence": [user["id"]]}
        content = "not JSON" if response == "invalid" else json.dumps({"proposals": [proposal]})
        if response == "anthropic":
            from test_anthropic_provider import finish, sse, start, text
            return self.reply_sse(sse(start(body["model"]), *text(0, content), *finish("end_turn")))
        if response == "gemini":
            from test_gemini_provider import sse
            return self.reply_sse(sse({"candidates": [{"content": {"role": "model", "parts": [{"text": content}]},
                                                        "finishReason": "STOP"}]}))
        self.reply_json(200, {"id": "fixture-review", "object": "chat.completion", "created": 0, "model": body["model"],
                              "choices": [{"index": 0, "finish_reason": "stop",
                                           "message": {"role": "assistant", "content": content}}]})

    def reply_sse(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(body)

    def reply_json(self, status, payload):
        body = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # The timeout test intentionally closes the connection before the reply.


class ReviewBackend:
    def __init__(self, proc, wait):
        self.proc, self.wait = proc, wait

    def send(self, **event):
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(event) + "\n")
        self.proc.stdin.flush()

    def command(self, action="status"):
        self.send(type="command", cmd=f"/memory consolidation {action}")
        return self.wait(lambda event: event["type"] == "memory_consolidation_status" and "message" in event)

    def completed(self):
        return self.wait(lambda event: event["type"] == "fixture_consolidation_pass")

    def now(self):
        self.command("now")
        return self.completed()

    def wait_stage(self, stage):
        event = self.wait(lambda event: event["type"] in {stage, "fixture_consolidation_pass"})
        assert event["type"] == stage, event
        return event

    def chat(self, text):
        self.send(type="message", text=text)
        self.wait(lambda event: event["type"] == "task_status" and event["task"]["status"] == "completed")


class ReviewFixture:
    def __init__(self, root, resources):
        self.root, self.resources = root, resources
        self.servers = []
        self.primary, self.other = self.server(), self.server()
        self.project = root / "project"
        self.project.mkdir()
        self.settings = root / "shared-settings.json"
        self.archive = root / "archive.db"
        self.models = root / "catalog.yaml"
        self.store = MemoryStore(root / "memory.db", core_dir=root / "state" / "core")
        self.initial_through = self.store.record_store.meta(THROUGH)
        self.initial_last_run = self.store.record_store.meta("consolidation_last_run")
        self.configure()
        self.save()

    def server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), RecordingModel)
        server.release = threading.Event()
        server.release.set()
        server.review_release = threading.Event()
        server.review_release.set()
        server.arrived = threading.Event()
        server.posts, server.reviews = [], []
        server.response = "proposal"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.resources.callback(server.server_close)
        self.resources.callback(server.shutdown)
        self.servers.append(server)
        return server

    @staticmethod
    def url(server, path="/v1"):
        return f"http://127.0.0.1:{server.server_port}{path}"

    def configure(self, *, primary=None):
        def provider(server, *, path="/v1", kind="openai-compatible", api_key_env="CONSOLIDATION_TEST_KEY"):
            return {"base_url": self.url(server, path), "provider": kind, "api_key_env": api_key_env,
                    "context_limit": 32768, "capabilities": ["tools", "streaming"]}

        self.models.write_text(json.dumps({"version": 1, "providers": {
            "test": {"label": "Test provider", **provider(primary or self.primary)},
            "other": {"label": "Other provider", **provider(self.other)},
            "claude": {"label": "Claude API fixture", **provider(self.other, path="/anthropic", kind="anthropic-api")},
            "gemini": {"label": "Gemini fixture", **provider(self.other, path="/gemini", kind="google-gemini"),
                       "reasoning_levels": ["xhigh"]},
            "test-codex": provider(self.other, path="/codex", kind="openai-codex"),
            "test-claude-code": provider(self.other, path="/claude-code", kind="claude-code"),
            "missing-key": provider(self.other, path="/missing-key", api_key_env="CONSOLIDATION_MISSING_KEY"),
        }, "models": {
            "Qwen3.6-35B-A3B": provider(primary or self.primary),
            "other-model": provider(self.other),
        }}), encoding="utf-8")

    def save(self, **values):
        self.settings.write_text(json.dumps({"selected_model": MODEL, MODE: "review", **values}), encoding="utf-8")

    @staticmethod
    def consent(provider_id, url, provider="openai-compatible"):
        return {"provider_id": provider_id, "provider": provider, "base_url": url, "consent": "1" * 32}

    def start(self, name="first", *, cloud=False, **options):
        run = self.root / name
        run.mkdir()
        if cloud:
            options["cloud_ports"] = [server.server_port for server in self.servers]
        else:
            options["cloud_ports"] = []
        proc, _, _, wait = _start_question_protocol_backend(
            run, self.primary.server_port, name, workdir=self.project, bootstrap_code=BOOTSTRAP, env_overrides={
                "ASTRA_HOME": str(self.root / "state"),
                "AGENT_SETTINGS_PATH": str(self.settings),
                "AGENT_MODELS_FILE": str(self.models),
                "AGENT_USER_MODELS_FILE": str(self.root / "no-user-catalog"),
                "AGENT_CONNECTIONS_DIR": str(self.root / "no-connections"),
                "AGENT_MEMORY_PATH": str(self.store.path),
                "ASTRA_SESSION_RECALL_DB": str(self.archive),
                "CONSOLIDATION_TEST_ROOT": str(self.root),
                "CONSOLIDATION_TEST_OPTIONS": json.dumps(options),
                "CONSOLIDATION_TEST_KEY": "" if not cloud else "fixture-only",
                "CONSOLIDATION_MISSING_KEY": "",
                "DEEPSEEK_API_KEY": "",
            },
        )
        self.resources.callback(_stop_protocol_backend, proc)
        return ReviewBackend(proc, wait)

    def seed(self, count=1):
        recall = SessionRecall(self.archive)
        recall.init_db()
        session = recall.get_or_create_session("fixture-archived", title="Fixture archived chat")
        for index in range(count):
            recall.log_message(session, "user", f"Fixture message {index} about quiet mornings")
        recall.close()

    def effects(self, posts=(), *, advanced=False, pending=0, changes=0):
        actual = [(server.server_port, path) for server in self.servers for path, _ in server.reviews]
        assert actual == list(posts)
        through = self.store.record_store.meta(THROUGH)
        if advanced:
            with closing(sqlite3.connect(self.archive.as_uri() + "?mode=ro", uri=True)) as db:
                assert through == str(db.execute("SELECT max(id) FROM messages").fetchone()[0])
        else:
            assert through == self.initial_through
            assert self.store.record_store.meta("consolidation_last_run") == self.initial_last_run
        assert len(self.store.record_store.proposals()) == pending
        assert len(self.store.record_store.list_records(status="active")) == changes

    def release(self, stage):
        (self.root / f"release-{stage}").touch()


@pytest.fixture
def review(tmp_path):
    with ExitStack() as resources:
        fixture = ReviewFixture(tmp_path, resources)
        try:
            yield fixture
        finally:
            for server in fixture.servers:
                server.review_release.set()
            for stage in ("prepare", "warmup", "dispatch"):
                fixture.release(stage)


def _dest_id(egress):
    return hashlib.sha256("\n".join(egress[field] for field in ("provider_id", "provider", "base_url")).encode()).hexdigest()[:12]


def _review_post(server, path="/v1/chat/completions"):
    return (server.server_port, path)



def test_default_review_pauses_without_a_selected_model(review):
    run = review.start()
    run.chat("Fixture exchange")
    run.now()
    state = run.command()
    assert (state.get("ready"), state.get("reason")) == (False, "no_model")
    review.effects()


def test_consolidation_reasoning_command_reports_saved_level(review):
    run = review.start()
    assert "reasoning off|high" in run.command("reasoning")["error"]
    for level in ("high", "off"):
        state = run.command(f"reasoning {level}")
        assert not state["error"] and state["reasoning"] == level
        assert f"Thinking: {level}" in state["message"].splitlines()
        assert json.loads(review.settings.read_bytes())["memory_consolidation_reasoning"] == level


def test_backend_sends_high_reasoning_to_the_review_client(review):
    review.save(**{MODEL_SETTING: MODEL, "memory_consolidation_reasoning": "high"})
    review.seed()
    run = review.start()
    run.command("now")
    sent = run.wait_stage("fixture_consolidation_sending")
    assert run.completed()["skipped"] == ""
    review.effects([_review_post(review.primary)], advanced=True, pending=1)
    assert sent["options"] == {
        "max_tokens": 1500, "temperature": 0.1, "disable_thinking": False, "reasoning_effort": "high",
        "request_timeout": 300, "max_retries": 0,
    }


def test_local_consolidation_needs_no_key_or_consent(review):
    review.save(**{MODEL_SETTING: MODEL})
    review.seed()
    run = review.start()
    assert run.now()["skipped"] == ""
    state = run.command()
    assert (state["destination"], state["endpoint_host"], state["egress"], state["ready"]) == (
        "local", f"127.0.0.1:{review.primary.server_port}", "not_needed", True)
    assert "may forward through a proxy" in state["message"]
    review.effects([_review_post(review.primary)], advanced=True, pending=1)


def test_cloud_consolidation_requires_the_displayed_destination_consent(review):
    review.save(**{MODEL_SETTING: MODEL})
    review.seed()
    run = review.start(cloud=True)
    run.now()
    state = run.command()
    assert (state.get("ready"), state.get("reason")) == (False, "consent_needed")
    destination_id = state["destination_id"]
    assert destination_id == _dest_id(review.consent("test", review.url(review.primary)))
    assert f"/memory consolidation allow {destination_id}" in state["message"]
    review.effects()

    allowed = run.command(f"allow {destination_id}")
    assert (allowed["egress"], allowed["ready"], allowed["reason"]) == ("allowed", True, "")
    assert run.now()["skipped"] == ""
    review.effects([_review_post(review.primary)], advanced=True, pending=1)


def test_endpoint_change_invalidates_consent_for_the_same_model_key(review):
    review.save(**{MODEL_SETTING: MODEL, EGRESS: review.consent("test", review.url(review.primary))})
    review.seed()
    first = review.start(cloud=True)
    before = first.command()
    _stop_protocol_backend(first.proc)
    review.configure(primary=review.other)
    run = review.start("after-edit", cloud=True)
    run.now()
    state = run.command()
    assert state.get("reason") == "consent_needed"
    assert state["model"] == MODEL and state["destination_id"] != before["destination_id"]
    assert state["endpoint_host"] == f"127.0.0.1:{review.other.server_port}"
    review.effects()


@pytest.mark.parametrize("stage", ["prepare", "dispatch"])
@pytest.mark.parametrize(("change", "reason"), [
    ("revoke", "consent_revoked"), ("renew", "consent_revoked"), ("off", "mode_off"),
    ("model", "model_changed"),
])
def test_settings_change_before_sending_preserves_the_batch(review, change, reason, stage):
    consent = review.consent("test", review.url(review.primary))
    review.save(**{MODEL_SETTING: MODEL, EGRESS: consent})
    review.seed()
    run = review.start(cloud=True, gate=stage)
    run.command("now")
    assert run.wait_stage("fixture_consolidation_gate")["stage"] == stage

    other = review.start("changes", cloud=True)
    command = {"revoke": "revoke", "renew": "revoke", "off": "off", "model": f"model {OTHER_MODEL}"}[change]
    assert not other.command(command)["error"]
    if change == "renew":
        assert not other.command(f"allow {_dest_id(consent)}")["error"]
    review.release(stage)
    assert run.completed()["skipped"] == reason
    review.effects()
    if change == "renew":
        assert run.now()["skipped"] == ""
        review.effects([_review_post(review.primary)], advanced=True, pending=1)


@pytest.mark.parametrize(("key", "reason"), [("removed::formerly-present", "model_unavailable"),
                                           ("missing-key::fixture", "key_missing")])
def test_unavailable_selected_route_does_not_fall_back(review, key, reason):
    review.save(**{MODEL_SETTING: key})
    review.seed()
    run = review.start(cloud=True)
    run.now()
    assert run.command().get("reason") == reason
    review.effects()


@pytest.mark.parametrize("response", ["timeout", "unavailable", "invalid"])
def test_unsuccessful_review_sends_once_and_preserves_the_batch(review, response):
    review.save(**{MODEL_SETTING: MODEL})
    review.seed()
    if response == "timeout":
        review.primary.review_release.clear()
    else:
        review.primary.response = response
    run = review.start(timeout=response == "timeout")
    result = run.now()
    review.effects([_review_post(review.primary)])
    if response == "invalid":
        assert "could not be read" in result["skipped"]
    else:
        assert result["skipped"].startswith("failed:")


def test_backends_share_fresh_consent_and_revocation(review):
    review.save(**{MODEL_SETTING: MODEL})
    review.seed()
    sender = review.start(cloud=True)
    manager = review.start("manager", cloud=True)
    status = manager.command()
    assert status.get("reason") == "consent_needed"
    assert not manager.command(f"allow {status['destination_id']}")["error"]
    assert sender.now()["skipped"] == ""
    review.effects([_review_post(review.primary)], advanced=True, pending=1)

    # New messages remain available after a different backend revokes the grant.
    through = review.store.record_store.meta(THROUGH)
    review.seed()
    assert manager.command("revoke")["egress"] == "needed"
    assert sender.now()["skipped"] == "consent_needed"
    assert review.store.record_store.meta(THROUGH) == through
    assert [_review_post(review.primary)] == [_review_post(review.primary, path) for path, _ in review.primary.reviews]
    assert not review.other.reviews
    assert len(review.store.record_store.proposals()) == 1
    assert not review.store.record_store.list_records(status="active")


@pytest.mark.parametrize("manual", [True, False], ids=["now", "idle"])
def test_unapproved_cloud_is_paused_on_both_entry_points(review, manual):
    review.save(**{MODEL_SETTING: MODEL})
    review.seed(4)
    run = review.start(cloud=True, idle=not manual)
    result = run.now() if manual else run.completed()
    assert (result["forced"], result["skipped"]) == (manual, "consent_needed")
    review.effects()


def test_an_inflight_review_respects_another_backends_switch_from_auto_to_review(review):
    consent = review.consent("test", review.url(review.primary))
    review.save(**{MODEL_SETTING: MODEL, EGRESS: consent, MODE: "auto"})
    review.seed()
    review.primary.review_release.clear()
    run = review.start(cloud=True)
    run.command("now")
    run.wait_stage("fixture_consolidation_sending")
    assert review.primary.arrived.wait(8)
    assert review.start("reviewer", cloud=True).command("review")["mode"] == "review"
    review.primary.review_release.set()

    assert run.completed()["skipped"] == ""
    assert run.command()["mode"] == "review"
    review.effects([_review_post(review.primary)], advanced=True, pending=1)


def test_a_reply_received_after_revocation_is_still_kept_locally(review):
    consent = review.consent("test", review.url(review.primary))
    review.save(**{MODEL_SETTING: MODEL, EGRESS: consent})
    review.seed()
    review.primary.review_release.clear()
    run = review.start(cloud=True)
    run.command("now")
    run.wait_stage("fixture_consolidation_sending")
    assert review.primary.arrived.wait(8)
    assert not review.start("revoker", cloud=True).command("revoke")["error"]
    review.primary.review_release.set()

    assert run.completed()["skipped"] == ""
    assert run.command()["egress"] == "needed"
    review.effects([_review_post(review.primary)], advanced=True, pending=1)


def test_model_commands_validate_and_preserve_only_same_destination_consent(review):
    consent = review.consent("test", review.url(review.primary))
    review.save(**{MODEL_SETTING: MODEL, EGRESS: consent})
    run = review.start(cloud=True)
    before = review.settings.read_bytes()
    assert "model_unavailable" in run.command("model removed::missing")["error"]
    assert review.settings.read_bytes() == before

    same = run.command("model test::same-destination")
    assert (same["model"], same["egress"]) == ("test::same-destination", "allowed")
    assert json.loads(review.settings.read_bytes())[EGRESS] == consent
    different = run.command(f"model {OTHER_MODEL}")
    assert not different["error"] and different["reason"] == "consent_needed"
    assert EGRESS not in json.loads(review.settings.read_bytes())
    assert json.loads(review.settings.read_bytes())[MODEL_SETTING] == OTHER_MODEL

    assert not run.command(f"allow {different['destination_id']}")["error"]
    cleared = run.command("model none")
    assert cleared["model"] == "" and cleared["reason"] == "no_model"
    assert not {MODEL_SETTING, EGRESS} & json.loads(review.settings.read_bytes()).keys()
    review.effects()


def test_local_allow_leaves_settings_bytes_untouched(review):
    review.save(**{MODEL_SETTING: MODEL})
    run = review.start()
    state = run.command()
    before = review.settings.read_bytes()
    assert state.get("destination_id")
    local = run.command(f"allow {state['destination_id']}")
    assert "do not require" in local["message"] and not local["error"]
    assert review.settings.read_bytes() == before
    review.effects()


@pytest.mark.parametrize("route", ["test-codex", "test-claude-code"])
def test_subscription_provider_values_are_unsupported(review, route):
    key = f"{route}::fixture"
    review.save(**{MODEL_SETTING: key})
    review.seed()
    run = review.start(cloud=True)
    run.now()
    assert run.command().get("reason") == "model_unsupported"
    before = review.settings.read_bytes()
    assert "model_unsupported" in run.command(f"model {key}")["error"]
    assert review.settings.read_bytes() == before
    review.effects()


def test_allow_requires_the_destination_shown_before_another_backend_changes_it(review):
    review.save(**{MODEL_SETTING: MODEL})
    first = review.start(cloud=True)
    shown = first.command()
    other = review.start("changes", cloud=True)
    current = other.command(f"model {OTHER_MODEL}")
    assert not current["error"]
    assert shown["destination_id"] != current["destination_id"]
    before = review.settings.read_bytes()

    stale = first.command(f"allow {shown['destination_id']}")
    assert stale["error"] == "整理目的地已经变化，请重新查看后再允许"
    assert first.command("allow")["error"] == stale["error"]
    assert review.settings.read_bytes() == before
    allowed = first.command(f"allow {current['destination_id']}")
    assert allowed["ready"] and allowed["egress"] == "allowed"
    saved = json.loads(review.settings.read_bytes())[EGRESS]
    assert set(saved) == {"provider_id", "provider", "base_url", "consent"}
    assert _dest_id(saved) == current["destination_id"]
    assert len(bytes.fromhex(saved["consent"])) == 16
    assert not first.command("revoke")["error"]
    assert EGRESS not in json.loads(review.settings.read_bytes())
    review.effects()



def test_standing_review_rechecks_consent_before_sending_saved_memories(review):
    review.save(**{MODEL_SETTING: MODEL, EGRESS: review.consent("test", review.url(review.primary))})
    review.store.remember(kind="user_fact", summary="Fixture for standing review")
    run = review.start(cloud=True, gate="dispatch")
    assert not run.command("standing-review")["error"]
    assert run.wait_stage("fixture_consolidation_gate")["stage"] == "dispatch"
    assert not run.command("revoke")["error"]
    review.release("dispatch")
    result = run.completed()
    assert not any(server.posts for server in review.servers)
    assert result["skipped"] == "consent_revoked"
    review.effects(changes=1)


@pytest.mark.parametrize("stage", ["warmup", "dispatch"])
def test_revocation_while_waiting_prevents_the_first_post(review, stage):
    consent = review.consent("test", review.url(review.primary))
    review.save(**{MODEL_SETTING: MODEL, EGRESS: consent})
    review.seed()
    run = review.start(cloud=True, gate=stage)
    run.command("now")
    assert run.wait_stage("fixture_consolidation_gate")["stage"] == stage
    assert not review.primary.reviews
    assert not run.command("revoke")["error"]
    review.release(stage)
    result = run.completed()
    review.effects()
    assert result["skipped"] == "consent_revoked"


def test_revoking_a_waiting_review_does_not_block_chat_on_the_same_model(review):
    review.save(**{MODEL_SETTING: MODEL, EGRESS: review.consent("test", review.url(review.primary))})
    review.seed()
    run = review.start(cloud=True, gate="dispatch")
    run.command("now")
    assert run.wait_stage("fixture_consolidation_gate")["stage"] == "dispatch"
    assert not run.command("revoke")["error"]
    run.chat("ordinary chat during review")
    review.release("dispatch")
    assert run.completed()["skipped"] == "consent_revoked"
    review.effects()
    assert any("ordinary chat during review" in json.dumps(body) for _, body in review.primary.posts)


@pytest.mark.parametrize("revoke", [True, False], ids=["revoked", "still-authorized"])
@pytest.mark.parametrize(("key", "provider", "url_path", "post_path", "error"), [
    (MODEL, "openai-compatible", "/v1", "/v1/chat/completions", "thinking"),
    ("claude::claude-sonnet-5-5", "anthropic-api", "/anthropic", "/anthropic/messages", "anthropic"),
    ("gemini::gemini-4-neon", "google-gemini", "/gemini",
     "/gemini/models/gemini-4-neon:streamGenerateContent?alt=sse", "gemini"),
], ids=["openai-compatible", "anthropic", "gemini"])
def test_compatibility_fallback_requires_current_consent(review, key, provider, url_path, post_path, error, revoke):
    server = review.primary if key == MODEL else review.other
    consent = review.consent(key.split("::")[0], review.url(server, url_path), provider)
    review.save(**{MODEL_SETTING: key, EGRESS: consent})
    review.seed()
    server.response = error
    server.review_release.clear()
    run = review.start(cloud=True)
    run.command("now")
    run.wait_stage("fixture_consolidation_sending")
    assert server.arrived.wait(8)
    if revoke:
        assert not run.command("revoke")["error"]
    server.review_release.set()
    result = run.completed()
    first_post = _review_post(server, post_path)
    run.send(type="command", cmd="/memory diagnostics")
    report = run.wait(lambda event: event["type"] == "tool_result" and event["name"] == "memory")
    assert not report["error"]
    assert f"手动 · 触发 1 · 请求 {len(server.reviews)} · 重试 {len(server.reviews) - 1}" in report["output"]
    assert consent["consent"] not in json.dumps(server.reviews)
    if revoke:
        review.effects([first_post])
        assert result["skipped"] == "consent_revoked"
        return

    review.effects([first_post, first_post], advanced=True, pending=1)
    assert result["skipped"] == ""
    first, second = [body for _, body in server.reviews]
    if error == "thinking":
        assert first["chat_template_kwargs"]["enable_thinking"] is False
        assert "enable_thinking" not in second.get("chat_template_kwargs", {})
    elif error == "anthropic":
        assert first["fallbacks"] == "default" and "block_binding" in first["thinking"]
        assert "fallbacks" not in second and "block_binding" not in second["thinking"]
    else:
        assert first["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "xhigh"
        assert second["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "high"


@pytest.mark.parametrize(("options", "status", "target_posts"), [
    ({}, 503, 1), ({"follow_redirects": False}, 307, 0),
], ids=["default", "disabled"])
def test_llm_client_redirect_policy(review, options, status, target_posts):
    from openai import APIStatusError

    from agent.runtime.llm import LLMClient, LLMConfig

    review.primary.response = "redirect"
    review.primary.redirect = review.url(review.other, "/v1/chat/completions")
    review.other.response = "unavailable"
    client = LLMClient(LLMConfig(base_url=review.url(review.primary), api_key="fixture", **options))
    with pytest.raises(APIStatusError) as error:
        asyncio.run(client.chat_limited([{"role": "system", "content": REVIEW_PREFIX}], max_tokens=64, max_retries=0))
    assert error.value.status_code == status
    assert len(review.primary.posts) == 1
    assert len(review.other.posts) == target_posts


def test_transport_redirect_can_send_to_another_endpoint(review):
    consent = review.consent("test", review.url(review.primary))
    review.save(**{MODEL_SETTING: MODEL, EGRESS: consent})
    review.seed()
    review.primary.response = "redirect"
    review.primary.redirect = review.url(review.other, "/v1/chat/completions")
    run = review.start(cloud=True)
    result = run.now()
    assert review.other.reviews == []
    assert result["skipped"].startswith("failed:")
    review.effects([_review_post(review.primary)])
