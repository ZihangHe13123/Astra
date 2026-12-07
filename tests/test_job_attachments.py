import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from agent.channels.base import FilePolicy
from agent.channels.job_push import weixin_job_push
from agent.channels.weixin import WeixinStore
from agent.cli.jobs_commands import execute_jobs_command
from agent.runtime.jobs.delivery import JobDelivery
from agent.runtime.jobs.store import JobStore
from agent.ui.activity import jobs_overview
from test_jobs_delivery import at, finish, reminder
from test_jobs_schedule import call, tool
from test_weixin_channel import adapter, logged_in
from weixin_fixture import OWNER, FakeIlink


@pytest.mark.parametrize("partial", ["none", "missing", "unconfirmed", "interrupted", "policy", "retry"])
def test_job_delivers_the_occurrence_snapshot_with_individual_receipts(tmp_path, partial):
    async def exercise():
        server = FakeIlink()
        store = JobStore(tmp_path / "state")
        login = WeixinStore(tmp_path / "login")
        channel = adapter(server, login, AsyncMock())
        try:
            channel._account, _, _ = await logged_in(server, login)
            channel._state = "online"
            root = tmp_path.resolve()
            policy = FilePolicy(partial != "policy", (OWNER,), (str(root),), 256)
            manager = SimpleNamespace(adapter=lambda _: channel, file_policy=lambda _: policy)
            now = at("2026-11-18T12:01")
            first, second = root / "one.txt", root / "two.txt"
            first.write_bytes(b"original")
            if partial != "missing":
                second.write_bytes(b"second")
            reminder(store, root, next_at=now, attachments=[first.name, second.name], targets=["weixin"])
            run = finish(store, now, output="Summary")
            first.write_bytes(b"later")
            second.unlink(missing_ok=True)
            store = JobStore(store.home)
            original = channel._send_items
            attempts = []

            async def handoff(client, account, to, items):
                if file := items[0].get("file_item"):
                    attempts.append(file["file_name"])
                    if partial == "retry" and attempts == ["one.txt", "two.txt"]:
                        raise httpx.ConnectError("fixture")
                    result = await original(client, account, to, items)
                    if partial == "unconfirmed" and file["file_name"] == "one.txt":
                        raise httpx.ReadTimeout("fixture")
                    if partial == "interrupted" and file["file_name"] == "one.txt":
                        raise asyncio.CancelledError()
                    return result
                return await original(client, account, to, items)

            channel._send_items = handoff
            history = AsyncMock()
            push = weixin_job_push(manager, SimpleNamespace(record_outbound=history))
            delivery = JobDelivery(store, desktop=None, weixin=push)
            if partial == "interrupted":
                with pytest.raises(asyncio.CancelledError):
                    await delivery.deliver_due(now=now)
                store = JobStore(store.home)
                assert store.attachments(run["id"])[0]["state"] == "sending"
                delivery = JobDelivery(store, desktop=None, weixin=push)
            else:
                await delivery.deliver_due(now=now)
            await delivery.deliver_due(now=now + 61)
            states = {"none": ["sent", "sent"], "missing": ["sent", "failed"], "unconfirmed": ["unknown", "sent"],
                      "interrupted": ["unknown", "sent"], "policy": ["failed", "failed"], "retry": ["sent", "sent"]}[partial]
            history.assert_awaited_once()
            receipts = store.inbox()[0]["attachments"]
            assert [r["state"] for r in receipts] == states
            assert [bool(r["confirmed_at"]) for r in receipts] == [s == "sent" for s in states]
            assert [r["state"] for r in jobs_overview(store.home)["inbox"][0]["attachments"]] == states
            assert [p["state"] for p in store.pushes(run["id"]) if p["target"] == "weixin"] == [
                "sent" if states == ["sent", "sent"] else "failed"]
            assert [m["item_list"][0]["type"] for m in server.sent].count(1) == 1
            documents = [item["file_item"] for m in server.sent for item in m["item_list"] if "file_item" in item]
            expected = [] if partial == "policy" else [b"original"] if partial == "missing" else [b"original", b"second"]
            assert all(m["to_user_id"] == OWNER for m in server.sent)
            assert len(documents) == len(expected)
            for doc, data in zip(documents, expected, strict=True):
                media = doc["media"]
                key = bytes.fromhex(base64.b64decode(media["aes_key"]).decode())
                decrypt = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
                plain = decrypt.update(server.uploads[media["encrypt_query_param"]]) + decrypt.finalize()
                assert plain[:-plain[-1]] == data
        finally:
            await channel.stop()
            server.close()
    asyncio.run(exercise())


def test_attachment_scope_and_revocation(tmp_path):
    store = JobStore(tmp_path / "state")
    now = at("2026-11-18T12:01")
    for path in ["../secret.txt", "/tmp/file", ".git/config", "id_rsa", "out/*.txt", "C:/secret"]:
        with pytest.raises(ValueError):
            reminder(store, tmp_path, next_at=now, attachments=[path])
    outside = tmp_path.parent / "outside.txt"
    (tmp_path / "link").symlink_to(outside)
    (tmp_path / "ok.txt").write_text("ok")
    job = reminder(store, tmp_path, next_at=now, interval_seconds=3600, attachments=["link", "ok.txt"])
    run = finish(store, now, output="Summary")
    assert [r["state"] for r in store.attachments(run["id"])] == ["failed", "ready"]
    store.update(job["id"], request="Remove all attachments", attachments=[])
    assert [r["state"] for r in store.attachments(run["id"])] == ["failed", "failed"]
    assert store.attachment_bytes(run["id"], 1) is None


def test_cli_and_model_approval_choose_exact_files(tmp_path):
    home = tmp_path / "jobs-cli"
    output, error = execute_jobs_command(["add", "report", "--reminder", "--prompt", "report", "--after", "90",
        "--targets", "weixin", "--attach", "daily.txt", "--attach", "out/data.csv"], home=home, workdir=tmp_path)
    assert not error
    job = json.loads(output)
    assert job["spec"]["attachments"] == ["daily.txt", "out/data.csv"]
    output, error = execute_jobs_command(["update", job["id"], "--clear-attachments"], home=home)
    assert not error and not json.loads(output)["spec"].get("attachments")
    registry, asked, answer = tool(tmp_path)
    args = dict(action="add", kind="reminder", name="验收", prompt="发送结果", after_minutes=5,
                targets=["weixin"], attachments=["out/report.txt"])
    answer["decision"] = "deny"
    assert call(registry, **args)["error"]
    assert not JobStore(tmp_path / "home").jobs()
    answer["decision"] = "once"
    result = call(registry, **args)
    assert not result["error"]
    assert json.loads(result["output"])["job"]["attachments"] == ["out/report.txt"]
    assert "out/report.txt" in asked[-1]["approval_summary"] and "本人微信" in asked[-1]["approval_summary"]


def test_quiet_result_stays_local_without_capturing_files(tmp_path):
    store = JobStore(tmp_path / "state")
    now = at("2026-11-18T12:01")
    reminder(store, tmp_path, next_at=now, attachments=["missing.txt"])
    run = finish(store, now, quiet=True)
    assert not store.attachments(run["id"]) and not store.pushes(run["id"])


def test_upgrade_keeps_a_pending_text_only_occurrence(tmp_path):
    store = JobStore(tmp_path / "state")
    now = at("2026-11-18T12:01")
    reminder(store, tmp_path, next_at=now, targets=["weixin"])
    run = finish(store, now, output="legacy")
    with store.transaction() as db:
        db.execute("DROP TABLE job_attachments")
        db.execute("PRAGMA user_version=9")
    reopened = JobStore(store.home)
    assert not reopened.attachments(run["id"])
    assert reopened.inbox()[0]["output"] == "legacy"
    assert [r["state"] for r in reopened.pushes(run["id"]) if r["target"] == "weixin"] == ["pending"]
