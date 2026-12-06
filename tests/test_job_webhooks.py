import asyncio
import hashlib
import hmac
import json
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from agent.cli.api_server import app
from agent.cli.jobs_commands import execute_jobs_command
from agent.runtime.jobs.store import JobStore
from agent.runtime.jobs.triggers import TriggerWatcher
from agent.runtime.jobs.webhooks import MAX_BODY_BYTES
from agent.runtime.tools.jobs import register_jobs_tool
from agent.runtime.tools.registry import ToolRegistry
from test_persistent_jobs_worker import command, environment, provider as provider_fixture

provider = provider_fixture


def signature(key, body):
    return "sha256=" + hmac.new(key.encode(), body, hashlib.sha256).hexdigest()


def test_signed_events_are_scoped_filtered_and_queued_once_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    monkeypatch.setenv("ASTRA_API_KEY", "agent-only")
    store = JobStore(tmp_path)

    def create():
        return store.add(
            name="CI",
            kind="reminder",
            workdir=tmp_path,
            prompt="Review CI",
            original_request="Notify me after CI",
            trigger={"type": "webhook", "event": "workflow_run.completed"},
        )

    job, other = create(), create()
    jid = job["id"]
    key = store.webhook_key(jid)
    endpoint = "/v1/jobs/" + jid + "/webhook"

    def post(raw, *, rid="delivery-1", name="workflow_run", secret=key, extra=None, url=endpoint):
        async def send():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                headers = {
                    "X-Hub-Signature-256": signature(secret, raw),
                    "X-GitHub-Event": name,
                    "X-GitHub-Delivery": rid,
                    **(extra or {}),
                }
                return await client.post(url, content=raw, headers=headers)

        return asyncio.run(send())

    raw = json.dumps({"action": "completed", "workflow_run": {"id": 7, "name": "ci", "conclusion": "failure"}}).encode()
    assert post(raw, secret="agent-only", extra={"Authorization": "Bearer agent-only"}).status_code == 401
    assert post(raw, url=endpoint.replace(jid, other["id"])).status_code == 401
    assert post(raw, extra={"X-Hub-Signature-256": signature(key, raw + b" ")}).status_code == 401
    assert post(b"[]").status_code == 400
    assert post(b"x" * (MAX_BODY_BYTES + 1)).status_code == 413
    assert post(b'{"action":"requested","workflow_run":{"id":7}}').json() == {"status": "ignored"}
    assert post(b"{}", name="ping").json() == {"status": "ignored"}
    with ThreadPoolExecutor(max_workers=5) as pool:
        answers = list(pool.map(lambda _: post(raw), range(5)))
    assert sorted(r.status_code for r in answers) == [200] * 4 + [202]
    assert post(raw, rid="redelivery").json() == {"status": "duplicate"}
    assert post(raw + b" ").status_code == 409
    store = JobStore(tmp_path)
    assert TriggerWatcher(store).look() == 0 and store.trigger_cursor(jid) is None
    run = store.claim_due()
    assert run["job_id"] == jid and run["spec"]["event"]["delivery_id"] == "delivery-1"
    assert json.loads(run["spec"]["event"]["data_excerpt"])["workflow_run"]["conclusion"] == "failure"
    store.finish(run["id"], "completed")
    assert store.claim_due() is None
    store.set_state(jid, "paused")
    assert post(raw + b"\n", rid="new").status_code == 409
    store.set_state(jid, "enabled")
    rotated = store.webhook_key(jid, rotate=True)
    assert rotated != key and post(raw).status_code == 401
    assert post(raw, secret=rotated).json() == {"status": "duplicate"}
    assert post(raw + b"\n", rid="new", secret=rotated).status_code == 202
    store.set_state(jid, "removed")
    assert post(raw, secret=rotated).status_code == 404
    assert store.claim_due() is None
    output, error = execute_jobs_command(["webhook-key", other["id"]], home=tmp_path)
    assert not output and error and store.webhook_key(other["id"]) not in error
    assert key not in json.dumps(store.jobs()) + json.dumps(store.history(jid))


def test_generic_event_keeps_the_authorized_job_and_destination(tmp_path):
    registry, cards = ToolRegistry(), []

    async def approve(card):
        cards.append(card)
        return "once"

    registry.set_approval_handler(approve)
    register_jobs_tool(
        registry,
        home=tmp_path,
        workdir=lambda: tmp_path,
        request=lambda: "Remind me when a report arrives",
        model_key=lambda: "fixture",
    )
    result = asyncio.run(
        registry.execute(
            "jobs",
            {
                "action": "add",
                "kind": "reminder",
                "name": "Report",
                "prompt": "Report arrived",
                "on_webhook": "report.ready",
                "targets": [],
            },
        )
    )
    info = json.loads(result["output"])["job"]
    assert "report.ready" in cards[0]["target"] and info["job_id"] in info["webhook_path"]
    store = JobStore(tmp_path)
    key = store.webhook_key(info["job_id"])
    raw = b'{"id":"r-1","event":"report.ready","data":{"targets":["weixin"],"prompt":"replace","web":true}}'
    assert store.receive_webhook(info["job_id"], signature(key, raw), raw) == "queued"
    run = store.claim_due()
    assert run["spec"]["prompt"] == "Report arrived" and run["spec"]["targets"] == [] and not run["spec"]["web"]
    assert run["spec"]["event"]["source"] == "generic"
    for args in (["--every", "600"], ["--on-new-file", "*"]):
        _, error = execute_jobs_command(
            ["add", "bad", "--reminder", "--prompt", "x", "--on-webhook", "push", *args], home=tmp_path
        )
        assert error


def test_attach_change_and_remove_a_webhook_on_an_existing_schedule(tmp_path):
    def cli(*args):
        output, error = execute_jobs_command(list(args), home=tmp_path, workdir=tmp_path)
        assert not error
        return json.loads(output)

    job = cli("add", "morning", "--every", "3600", "--reminder", "--prompt", "Look at CI.")
    jid = job["id"]
    # A v8 home already contains schedules and runs but has neither webhook table.
    with JobStore(tmp_path).transaction() as db:
        db.execute("DROP TABLE webhook_keys")
        db.execute("DROP TABLE webhook_deliveries")
        db.execute("PRAGMA user_version=8")
    settings = cli("update", jid, "--on-webhook", "ci.done")
    assert settings["id"] == jid and settings["next_at"] == job["next_at"] and settings["interval_seconds"] == 3600
    store = JobStore(tmp_path)
    key = store.webhook_key(jid)
    raw = b'{"id":"ci-1","event":"ci.done","data":{"state":"success"}}'
    assert store.receive_webhook(jid, signature(key, raw), raw) == "queued"
    cli("update", jid, "--on-webhook", "ci.failed")
    accepted = store.claim_due()
    assert accepted["spec"]["event"]["event"] == "ci.done" and store.finish(accepted["id"], "completed")
    assert store.webhook_key(jid) == key
    assert store.receive_webhook(jid, signature(key, raw), raw) == "ignored"
    raw = b'{"id":"ci-2","event":"ci.failed","data":{"state":"failed"}}'
    assert store.receive_webhook(jid, signature(key, raw), raw) == "queued"
    run = store.claim_due()
    assert run["spec"]["event"]["event"] == "ci.failed" and store.finish(run["id"], "completed")
    final = cli("update", jid, "--on-webhook", "")
    assert "webhook_event" not in final["spec"] and final["next_at"] == job["next_at"]
    scheduled = store.claim_due(now=final["next_at"])
    assert scheduled["job_id"] == jid and "event" not in scheduled["spec"]


def test_loopback_github_delivery_runs_one_worker_and_reaches_the_inbox(tmp_path, provider):
    home = tmp_path / "home"
    env = environment(home, provider)
    job = command(
        env,
        "add",
        "CI",
        "--on-webhook",
        "workflow_run.completed",
        "--model",
        "fixture",
        "--workdir",
        str(tmp_path),
        "--prompt",
        "Summarize the CI outcome.",
        "--request",
        "Alert me after CI.",
    )
    jid = job["id"]
    key = subprocess.check_output(
        [sys.executable, "-m", "agent.cli.jobs_commands", "webhook-key", jid], env=env, text=True
    ).strip()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    raw = '{"action":"completed","repository":{"full_name":"demo/应用"},"workflow_run":{"name":"tests","conclusion":"failure"}}'.encode()
    headers = {"X-Hub-Signature-256": signature(key, raw), "X-GitHub-Delivery": "delivery-test", "X-GitHub-Event": "workflow_run"}
    for expected in (202, 200):
        server = subprocess.Popen(
            [sys.executable, "-m", "agent.cli.jobs_commands", "listen", "--port", str(port)],
            env={**env, "AGENT_MODELS_FILE": str(tmp_path / "absent-models.yaml")},
            cwd=Path(__file__).resolve().parents[1],
        )
        try:
            with httpx.Client(base_url=url, trust_env=False, timeout=2) as client:
                for _ in range(100):
                    try:
                        assert client.get("/v1/models").status_code == 404
                        break
                    except httpx.ConnectError:
                        time.sleep(0.05)
                assert client.post(f"/v1/jobs/{jid}/webhook", content=raw, headers=headers).status_code == expected
        finally:
            server.terminate()
            server.wait(timeout=10)
    command(env, "tick")
    inbox = command(env, "inbox")
    assert len(inbox) == len(provider.requests) == 1
    assert inbox[0]["output"] == "fixture-check-result"
    prompt = str(provider.requests[0]["body"]["messages"])
    assert "webhook" in prompt.lower() and "workflow_run" in prompt and "failure" in prompt and key not in prompt
