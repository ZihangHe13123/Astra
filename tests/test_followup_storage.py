import asyncio
import json
import re
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.channels.base import ChannelMessage
from agent.channels.router import active_channel
from agent.cli import data_commands
from agent.runtime.auto_authorization import AutoDenials
from agent.runtime.jobs.store import SCHEMA_VERSION, JobStore
from agent.runtime.jobs.thread import thread_recorder
from test_backend_memory_consolidation import HeldModel
from test_backend_peer_branches import backend_functions
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from test_data_commands import install_root

DAY = 86400
TABLES = ("personal_messages", "followups", "followup_events", "followup_passes")


def store_at(home):
    from agent.runtime.followups.store import FollowupStore

    return FollowupStore(home)


def item_values(now, message=1):
    return dict(kind="event", what="复诊", event_at=now + DAY, all_day=False,
                evidence=[dict(message_id=message, at=now, place="weixin", text="周五复诊")],
                plan_at=now + 3600, plan_how="push")


def test_v5_upgrade_preserves_jobs_runs_and_push_receipts(tmp_path):
    home = tmp_path / "state"
    jobs = JobStore(home)
    job = jobs.add(kind="reminder", name="喝水", prompt="water", original_request="remind me",
                   next_at=600, now=500, workdir=tmp_path)
    run = jobs.claim_due(now=600)
    assert run and jobs.finish(run["id"], "completed", output="water", now=601)
    jobs.deliver_pending(now=602)
    jobs.mark_push(run["id"], "desktop", "sent", now=603)
    before = jobs.job(job["id"]), jobs.run(run["id"]), jobs.pushes(run["id"])
    with jobs.transaction() as db:
        for table in TABLES:
            db.execute(f"DROP TABLE IF EXISTS {table}")
        db.execute("ALTER TABLE runs DROP COLUMN meta")
        db.execute("PRAGMA user_version=5")
    for _ in range(2):
        jobs = JobStore(home)
        with jobs.connect() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            assert set(TABLES) <= {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert before == (jobs.job(job["id"]), jobs.run(run["id"]), jobs.pushes(run["id"]))


def test_messages_prune_at_fourteen_days_and_preserve_the_raw_prefix(tmp_path):
    store = store_at(tmp_path)
    store.record_message("personal", "old", at=10)
    before = store.record_message("weixin", "boundary", at=11)
    last = store.record_message("personal", " 写\n" * 500, at=14 * DAY + 11)
    assert [(r["id"], r["text"]) for r in store.messages(0)] == [
        (before, "boundary"), (last, (" 写\n" * 500)[:1200])]
    assert [r["id"] for r in store.messages(before)] == [last]


KEY = "sk-ant-api03-" + "Ab1" * 20


def test_a_message_is_kept_without_its_credential_even_across_the_cut(tmp_path):
    store = store_at(tmp_path)
    store.record_message("personal", f"key 是 {KEY}，帮我接上", at=100)
    # The limit falls inside the key. Cutting first would keep an unrecognizable half of it.
    store.record_message("weixin", "字" * 1180 + " " + KEY, at=101)
    first, second = (row["text"] for row in store.messages(0))
    assert first.startswith("key 是 ") and first.endswith("，帮我接上")
    assert "Ab1Ab1" not in first + second and second.startswith("字" * 1180)


def test_upgrade_hides_credentials_already_stored(tmp_path):
    store = store_at(tmp_path)
    clean = store.record_message("personal", "周五复诊", at=100)
    leaked = store.record_message("personal", "placeholder", at=101)
    values = {**item_values(100), "evidence": [dict(message_id=leaked, at=101, place="personal", text=f"用 {KEY}")]}
    with store.jobs.transaction() as db:
        kept = store.add_item(db, item_values(100, clean), 100)
        item = store.add_item(db, values, 101)
        db.execute("UPDATE personal_messages SET text=? WHERE id=?", (f"用 {KEY} 接上", leaked))
        db.execute("UPDATE followups SET known=? WHERE id=?", (f"已有 {KEY}", item))
        db.execute("PRAGMA user_version=15")
    before = store.item(kept)
    store = store_at(tmp_path)
    assert KEY not in json.dumps([store.messages(0), store.item(item)], ensure_ascii=False)
    assert store.messages(0)[1]["text"].endswith(" 接上") and store.item(item)["known"].startswith("已有 ")
    assert store.item(kept) == before and store.messages(0)[0]["text"] == "周五复诊"


def test_state_events_cursor_and_closed_evidence_retention(tmp_path):
    store = store_at(tmp_path)
    with store.jobs.transaction() as db:
        ident = store.add_item(db, item_values(100), 100)
        store.update_item(db, ident, {"what": "再复诊"}, 110)
        store.close_item(db, ident, "done", 120)
        store.record_pass(db, started_at=100, finished_at=120, outcome="ok", through=2)
        store.record_pass(db, started_at=130, finished_at=131, outcome="failed", through=9)
    assert re.fullmatch(r"f[0-9a-f]{12}", ident)
    assert store.cursor() == 2
    assert [i["id"] for i in store.list_items(120 + 7 * DAY)["closed"]] == [ident]
    assert store.list_items(121 + 7 * DAY)["closed"] == []
    store.record_message("weixin", "新消息", at=119 + 30 * DAY)
    assert store.item(ident)["evidence"][0]["text"] == "周五复诊"
    store.record_message("weixin", "新消息", at=120 + 30 * DAY)
    assert store.item(ident)["evidence"] == [{"message_id": 1, "at": 100}]
    with store.jobs.connect() as db:
        assert [tuple(r) for r in db.execute("SELECT event,reason FROM followup_events ORDER BY id")] == [
            ("added", ""), ("updated", ""), ("closed", "done")]
        assert all("复诊" not in r[0] for r in db.execute("SELECT detail FROM followup_events"))
    with pytest.raises(RuntimeError), store.jobs.transaction() as db:
        store.add_item(db, item_values(150), 150)
        raise RuntimeError("interrupt")
    assert store.list_items(150)["open"] == []


def test_wipe_removes_all_followup_tables_and_labels_the_job_data(tmp_path, monkeypatch):
    home = tmp_path / "state"
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    store = store_at(home)
    store.record_message("weixin", "周五复诊", at=100)
    with store.jobs.transaction() as db:
        store.add_item(db, item_values(100), 100)
        store.record_pass(db, started_at=100, finished_at=120, outcome="ok")
    assert next(i.label for i in data_commands.items() if i.key == "jobs") == "定时任务、跟进事项、结果和过程"
    result = data_commands.wipe("清除", root=install_root(tmp_path))
    assert not result["failed"] and not store.jobs.path.exists()
    with JobStore(home).connect() as db:
        assert all(not db.execute(f"SELECT 1 FROM {table}").fetchone() for table in TABLES)


@pytest.mark.parametrize(("session", "host", "mode", "expected"), [
    ("personal", "1", "on", ["周五复诊", "改到周六"]),
    ("project", "1", "on", []), ("personal", "0", "on", []), ("personal", "1", "off", []),
])
def test_only_personal_human_input_including_steering_is_recorded(tmp_path, session, host, mode, expected):
    home = tmp_path / "state"
    model = ThreadingHTTPServer(("127.0.0.1", 0), HeldModel)
    model.release = threading.Event()
    threading.Thread(target=model.serve_forever, daemon=True).start()
    proc, _, _, wait = _start_question_protocol_backend(
        tmp_path, model.server_port, session, settings_overrides={"followups": mode},
        env_overrides={"ASTRA_HOME": str(home), "ASTRA_CHANNEL_HOST": host, "ASTRA_PERSONAL_THREAD": "1",
                       "ASTRA_CHANNEL_CONFIG": str(tmp_path / "no-channels.json")})
    try:
        for msg, signal in [("周五复诊", "chunk"), ("改到周六", "steering")]:
            proc.stdin.write(json.dumps({"type": "message", "text": msg}) + "\n")
            proc.stdin.flush()
            wait(lambda event, signal=signal: event.get("type") == signal)
    finally:
        model.release.set()
        _stop_protocol_backend(proc)
        model.shutdown()
        model.server_close()
    assert [(r["place"], r["text"]) for r in store_at(home).messages(0)] == [("personal", t) for t in expected]


def test_only_owner_weixin_dm_counts_and_synthetic_turns_and_job_results_do_not(tmp_path, monkeypatch):
    from agent.cli import backend
    from agent.cli.followup_ingress import PersonalMessages

    home = tmp_path / "state"
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    context = SimpleNamespace(session_path=str(tmp_path / "personal.json"), branch_id="main",
                              messages=[], save_async=AsyncMock())
    context.add_assistant_raw = context.messages.append
    recorder = PersonalMessages(home)
    ns = dict(vars(backend), latest_human_messages={}, auto_denials=AutoDenials(), tools=Mock(), channel_host=True, personal_thread=True,
              personal_messages=recorder, channel_manager_holder={"manager": SimpleNamespace(
                  weixin=lambda: SimpleNamespace(owner=lambda: "me"))}, launching={"messages": 0},
              _launch_message_now=AsyncMock(return_value=True), _window=lambda: SimpleNamespace(context=context))
    backend_functions(ns, ["remember_human_message", "remember_weixin_message", "_launch_message"])

    async def turns():
        token = active_channel.set("weixin")
        try:
            for sender, group in [("me", False), ("someone", False), ("me", True)]:
                msg = ChannelMessage(
                    "weixin", "chat", sender, "私聊" if not group else "群聊",
                    is_group=group, local_tools=sender == "me" and not group)
                ns["remember_weixin_message"](context, msg)
        finally:
            active_channel.reset(token)
        for source in ("background_completion", "peer_message", "user_question_answer"):
            await ns["_launch_message"](SimpleNamespace(sender="scheduler", metadata={"source": source}), source)
        record = thread_recorder(SimpleNamespace(context=context), asyncio.Lock(), lambda _: None)
        await record({"job_id": "j", "run_id": "r", "run_state": "completed"}, "定时任务", "检查结果")
        await recorder.drain()

    asyncio.run(turns())
    context.save_async.assert_awaited_once()
    assert [m["provenance"] for m in context.messages] == ["job:r"]
    assert [(r["place"], r["text"]) for r in store_at(home).messages(0)] == [("weixin", "私聊")]
