import ast
import asyncio
import contextvars
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.cli.jobs_commands import execute_jobs_command
from agent.runtime.auto_authorization import AutoDenials
from agent.runtime.jobs.calendar import set_quiet_hours
from agent.runtime.jobs.delivery import JobDelivery
from agent.runtime.jobs.store import note_interaction
from agent.runtime.jobs.thread import thread_recorder
from test_followup_planner import ts
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from test_followup_storage import DAY, item_values, store_at, window_modes
from test_persistent_jobs_worker import command, environment, provider  # noqa: F401

NOW = ts("2026-12-04 10:00")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    return store_at(tmp_path / "state")


def seed(store, *, now=NOW, **overrides):
    with store.jobs.transaction() as db:
        return store.add_item(db, {**item_values(now), "plan_at": now, "event_at": now+3600, **overrides}, now)


def fire(store, now=NOW):
    from agent.runtime.followups.delivery import fire_due

    fire_due(store.jobs, now)


def deliver(store, now=NOW):
    saved, desktop = [], []
    context = SimpleNamespace(add_assistant=saved.append, add_assistant_raw=lambda m: saved.append(m["content"]),
                              messages=[], save_async=AsyncMock())
    delivery = JobDelivery(store.jobs, desktop=desktop.append, weixin=None,
                           thread=thread_recorder(SimpleNamespace(context=context), asyncio.Lock(), lambda _: None))
    asyncio.run(delivery.deliver_due(now=now))
    return saved, desktop


@pytest.mark.parametrize("today", [True, False])
def test_push_uses_one_bounded_internal_job_and_delivers_to_the_right_places(store, today):
    ident = seed(store, event_at=NOW + (3600 if today else DAY))
    fire(store)
    firing = store.item(ident)
    assert firing["state"] == "firing"
    job = store.jobs.job(firing["job_id"])
    spec = job["spec"]
    assert (job["next_at"], job["grace_seconds"], job["interval_seconds"]) == (NOW, 3600, 0)
    assert (spec["kind"], spec["followup_id"], spec["model"], spec["max_iterations"], spec["timeout_seconds"],
            spec["idle_seconds"]) == ("followup", ident, "", 2, 300, 120)
    assert not any(spec.get(k) for k in ("web", "mail", "read_calendar", "series"))
    assert spec["original_request"] == f"跟进事项 {ident}：复诊" and spec["prompt"] == f"跟进事项 {ident}"
    assert "周五复诊" not in json.dumps(spec, ensure_ascii=False)
    folder = Path(spec["workdir"])
    assert folder == store.jobs.root / "followup-work" / job["id"] and not list(folder.iterdir())
    if os.name == "posix":
        assert folder.stat().st_mode & 0o777 == 0o700
    run = store.jobs.claim_due(now=NOW)
    store.jobs.finish(run["id"], "completed", output="记得复诊。", now=NOW)
    store.jobs.deliver_pending(now=NOW)
    fire(store)
    saved, desktop = deliver(store)
    assert saved == ["【跟进：复诊】\n记得复诊。"]
    assert [n["title"] for n in desktop] == (["跟进：复诊"] if today else [])
    assert store.item(ident)["mentioned_place"] == "push" and store.item(ident)["state"] == "mentioned"
    fire(store, NOW+1)
    assert deliver(store, NOW+1) == ([], []) and len(store.jobs.jobs()) == 1


@pytest.mark.parametrize("when", ["unclaimed", "before_delivery", "after_delivery"])
def test_closing_a_firing_item_at_each_receipt_boundary(store, when):
    ident = seed(store)
    fire(store)
    job = store.item(ident)["job_id"]
    if when != "unclaimed":
        run = store.jobs.claim_due(now=NOW)
        store.jobs.start(run["id"])
        store.jobs.finish(run["id"], "completed", output="周五复诊", now=NOW)
        store.jobs.deliver_pending(now=NOW)
    if when == "after_delivery":
        saved, desktop = deliver(store)
        assert len(saved) == len(desktop) == 1
    _, error = execute_jobs_command(["followups", "dismiss", ident], home=store.jobs.home)
    assert not error
    fire(store, NOW+1)
    assert store.item(ident)["state"] == "closed" and store.item(ident)["closed_reason"] == "dismissed"
    assert store.jobs.claim_due(now=NOW+1) is None and deliver(store, NOW+1) == ([], [])
    if when == "unclaimed":
        assert store.jobs.job(job)["state"] == "removed" and not store.jobs.history(job)
    else:
        receipts = store.jobs.pushes(run["id"])
        assert {p["target"] for p in receipts} == {"thread", "desktop"}
        assert {(p["state"], p["detail"]) for p in receipts} == (
            {("failed", "followup closed")} if when == "before_delivery" else {("sent", "")})


@pytest.mark.parametrize("outcome", ["quiet", "failed", "unknown", "budget", "stalled"])
def test_quiet_closes_and_all_failed_runs_defer_without_a_retry(store, outcome):
    ident = seed(store, event_at=NOW+DAY)
    fire(store)
    job = store.item(ident)["job_id"]
    later = NOW+1
    if outcome == "stalled":
        later = NOW+7200
    else:
        run = store.jobs.claim_due(now=NOW, over_budget=outcome == "budget")
        if outcome != "budget":
            store.jobs.finish(run["id"], "completed" if outcome == "quiet" else outcome,
                              quiet=outcome == "quiet", now=NOW)
    fire(store, later)
    store.jobs.deliver_pending(now=later)
    assert deliver(store, later) == ([], [])
    row = store.item(ident)
    if outcome == "quiet":
        assert (row["state"], row["closed_reason"]) == ("closed", "not_needed")
    else:
        assert (row["state"], row["plan_how"], row["plan_at"]) == ("open", "attach", later)
    fire(store, later+1)
    assert len(store.jobs.jobs()) == 1 and store.jobs.claim_due(now=later+1) is None
    assert len(store.jobs.history(job)) == (0 if outcome == "stalled" else 1)


@pytest.mark.parametrize("boundary", ["before_queue", "queued", "busy", "sent"])
def test_replanning_invalidates_unsent_targets_of_the_previous_reminder(store, boundary):
    from test_followup_planner import Script, run_plan

    ident = seed(store)
    fire(store)
    old = store.jobs.claim_due(now=NOW)
    store.jobs.finish(old["id"], "completed", output="今天复诊。", now=NOW)
    fire(store, NOW + 1)
    if boundary != "before_queue":
        store.jobs.deliver_pending(now=NOW + 2)
    if boundary == "busy":
        delivery = JobDelivery(store.jobs, desktop=Mock(), weixin=None, thread=AsyncMock(return_value=False))
        assert asyncio.run(delivery.deliver_due(now=NOW + 3)) == 1  # only the desktop
    if boundary == "sent":
        saved, desktop = deliver(store, NOW + 3)
        assert len(saved) == len(desktop) == 1

    ref = store.record_message("personal", "复诊改到明天十一点，明天十点提醒", at=NOW + 60)
    update = dict(id=ident, evidence=[ref], event_at="2026-12-05 11:00",
                  plan={"at": "2026-12-05 10:00", "how": "push"})
    assert run_plan(store, Script({"update": [update]}), now=NOW + 720)["updated"] == 1
    store = store_at(store.jobs.home)
    assert store.item(ident)["state"] == "open" and not store.item(ident)["job_id"]
    store.jobs.deliver_pending(now=NOW + 730)
    assert deliver(store, NOW + 750) == ([], [])
    receipts = {p["target"]: (p["state"], p["detail"]) for p in store.jobs.pushes(old["id"])}
    sent, stale = ("sent", ""), ("failed", "followup rescheduled")
    assert receipts == {"desktop": sent if boundary in {"busy", "sent"} else stale,
                        "thread": sent if boundary == "sent" else stale}

    later = NOW + DAY
    fire(store, later)
    new = store.jobs.claim_due(now=later)
    assert new["job_id"] != old["job_id"]
    store.jobs.finish(new["id"], "completed", output="十一点复诊。", now=later)
    store.jobs.deliver_pending(now=later)
    saved, desktop = deliver(store, later)
    assert saved == ["【跟进：复诊】\n十一点复诊。"]
    assert [event["run_id"] for event in desktop] == [new["id"]]
    assert deliver(store_at(store.jobs.home), later + 60) == ([], [])


def test_replanning_between_targets_invalidates_an_already_read_push(store):
    ident = seed(store)
    fire(store)
    run = store.jobs.claim_due(now=NOW)
    store.jobs.finish(run["id"], "completed", output="今天复诊。", now=NOW)
    store.jobs.deliver_pending(now=NOW)
    fire(store, NOW + 1)

    def reschedule(_notification):
        with store.jobs.transaction() as db:
            store.update_item(db, ident, {"state": "open", "job_id": "", "plan_at": NOW + DAY,
                                          "event_at": NOW + DAY + 3600}, NOW + 2)

    thread = AsyncMock(return_value=True)
    delivery = JobDelivery(store.jobs, desktop=reschedule, weixin=None, thread=thread)
    assert asyncio.run(delivery.deliver_due(now=NOW + 2)) == 1
    thread.assert_not_awaited()
    assert {p["target"]: p["state"] for p in store.jobs.pushes(run["id"])} == {"desktop": "sent", "thread": "failed"}


def test_replanning_during_async_delivery_check_still_blocks_the_actual_thread_write(store, monkeypatch):
    from test_followup_planner import Script, run_plan

    ident = seed(store, event_at=NOW + DAY)
    fire(store)
    old = store.jobs.claim_due(now=NOW)
    store.jobs.finish(old["id"], "completed", output="原日期", now=NOW)
    store.jobs.deliver_pending(now=NOW)
    fire(store, NOW + 1)
    check = store.jobs.followup_blocker

    def after_read(push):
        result = check(push)
        assert not result and push["target"] == "thread"
        other = store_at(store.jobs.home)
        ref = other.record_message("personal", "改期", at=NOW + 60)
        update = dict(id=ident, evidence=[ref], event_at="2026-12-06 11:00",
                      plan={"at": "2026-12-06 10:00", "how": "push"})
        assert run_plan(other, Script({"update": [update]}), now=NOW + 720)["updated"] == 1
        return result

    monkeypatch.setattr(store.jobs, "followup_blocker", after_read)
    assert deliver(store, NOW + 2) == ([], [])
    [push] = store.jobs.pushes(old["id"])
    assert (push["state"], push["detail"], push["attempts"]) == ("failed", "followup rescheduled", 0)
    assert deliver(store_at(store.jobs.home), NOW + 780) == ([], [])


@pytest.mark.parametrize("case", ["inactive", "cap", "quiet_shift", "quiet_to_attach", "expired", "done", "off"])
def test_fire_checks_interaction_daily_cap_quiet_and_local_event_end(store, case, tmp_path):
    now = ts("2026-12-04 23:30") if case.startswith("quiet") else NOW
    event = ts("2026-12-05 10:00") if case == "quiet_shift" else now + 3600
    ident = seed(store, now=now, event_at=event)
    with store.jobs.transaction() as db:
        if case == "inactive":
            note_interaction(store.jobs.home, now=now-7*DAY)
        elif case == "cap":
            for _ in range(3):
                store.event(db, "f000000000001", now-1, "fired")
        elif case in ("expired", "done"):
            fields = {"event_at": now-DAY if case == "done" else now}
            if case == "done":
                fields["state"] = "mentioned"
            store.update_item(db, ident, fields, now-2*DAY)
        elif case == "off":
            (tmp_path / "settings.json").write_text('{"followups":"off"}')
    fire(store, now)
    row = store.item(ident)
    if case in ("inactive", "cap", "quiet_to_attach"):
        assert (row["state"], row["plan_how"]) == ("open", "attach")
    elif case in ("expired", "done"):
        assert (row["state"], row["closed_reason"]) == ("closed", case)
    else:
        assert (row["state"], row["plan_how"], row["plan_at"]) == (
            "open", "push", ts("2026-12-05 08:00") if case == "quiet_shift" else now)
    assert store.jobs.jobs() == []


def test_attachment_with_no_eligible_item_returns_while_another_writer_holds_the_lock(store):
    from agent.runtime.followups.delivery import attach_note
    from agent.runtime.followups.turns import followup_turn

    seed(store, what="还没到提及时间", plan_how="attach", plan_at=NOW + 1)
    seed(store, what="已到钟点", plan_how="attach", event_at=NOW)
    seed(store, what="昨天的全天事件", all_day=True, plan_how="attach", event_at=ts("2026-12-03 00:00"))
    seed(store, what="单独推送", plan_how="push")
    # This independent connection keeps BEGIN IMMEDIATE until attach_note has returned.
    with store.jobs.transaction(), followup_turn("personal"):
        assert attach_note(store, NOW) == ""

    today = seed(store, what="今天的全天事件", all_day=True, plan_how="attach", event_at=ts("2026-12-04 00:00"))
    with followup_turn("personal"):
        assert "今天的全天事件" in attach_note(store, NOW)
    assert store.item(today)["state"] == "mentioned"


def test_personal_and_weixin_share_atomic_two_item_attachment_and_repeated_provider_reads(store):
    from agent.runtime.followups.delivery import attach_note
    from agent.runtime.followups.turns import followup_turn

    ids = [seed(store, plan_how="attach", what=name, event_at=NOW+minutes*60)
           for name, minutes in [("第三件", 30), ("第一件", 10), ("第二件", 20)]]
    seed(store, plan_how="attach", what="过期", event_at=NOW)
    seed(store, plan_how="attach", what="明天再提", plan_at=NOW+DAY)
    assert attach_note(store, NOW) == ""
    with followup_turn("personal"):
        note = attach_note(store, NOW)
        assert note == attach_note(store, NOW)
        assert note.index("第一件") < note.index("第二件") and "第三件" not in note
        assert "not what the person just said" in note and "周五" in note and "in 微信" in note
    with followup_turn("weixin"):
        second = attach_note(store, NOW)
        assert "第三件" in second and "第一件" not in second and "第二件" not in second
    with followup_turn("personal"):
        assert attach_note(store, NOW) == ""
    assert [store.item(i)["mentioned_place"] for i in ids] == ["weixin", "personal", "personal"]
    with store.jobs.connect() as db:
        assert db.execute("SELECT count(*) FROM followup_events WHERE event='attached'").fetchone()[0] == 3


def window_launcher(namespace):
    """Run the production nested launcher with its normal nonlocal task state and a scripted stream."""
    from agent.cli import backend

    tree = ast.parse(Path(backend.__file__).read_text())
    main = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_main")
    launch = [n for n in main.body if isinstance(n, ast.FunctionDef) and n.name in {"_window_turn_place", "_start_message"}]
    module = ast.parse("""def factory():
    active_task = None
    active_task_id = active_request_id = ''
    active_task_persisted = active_wakeup = _reply_done = False
    goal_turn_generation = 0
    return _start_message, lambda: active_task
""")
    module.body[0].body[-1:-1] = launch
    exec(compile(module, "followup_window_fixture", "exec"), namespace)
    return namespace["factory"]()


@pytest.mark.parametrize(("source", "sender", "original", "session", "included"), [
    ("background_completion", "scheduler", False, "personal", False),
    ("session_wakeup", "scheduler", False, "personal", False),
    ("peer_message", "peer", False, "personal", False),
    ("user_question_answer", "user", False, "personal", False),
    ("goal_continuation", "user", False, "personal", False),
    ("", "user", False, "personal", False),  # Resending saved user text has no fresh-input flag.
    ("", "user", True, "project", False), ("", "user", True, "personal", True),
])
def test_window_launcher_sets_and_restores_provenance_for_each_turn(store, tmp_path, source, sender, original, session, included):
    ident = seed(store, plan_how="attach")
    notes, notices = window_turn(store, tmp_path / (session + ".json"), source=source, sender=sender, original=original)
    assert len(notes) == 1 and bool(notes[0]) == included
    assert store.item(ident)["state"] == ("mentioned" if included else "open")
    assert notices == int(included)


@pytest.mark.parametrize("mode", ["minimal", "local", "bar"])
def test_isolated_personal_turn_leaves_the_note_for_the_personal_window(store, tmp_path, mode):
    ident = seed(store, plan_how="attach")
    assert window_turn(store, tmp_path / mode / "personal.json", mode=mode) == ([""], 0)
    assert store.item(ident)["state"] == "open"
    notes, notices = window_turn(store, tmp_path / "personal.json")
    assert "复诊" in notes[0] and notices == 1
    assert store.item(ident)["mentioned_place"] == "personal"


def window_turn(store, path, *, source="", sender="user", original=True, mode=None):
    from agent.cli import backend
    from agent.core.msg import Msg
    from agent.runtime.followups.delivery import attach_note
    from agent.runtime.followups.turns import followup_turn

    notes = []
    async def stream(msg, **_):
        notes.append(attach_note(store, NOW))
    view = backend.AgentChannelRouter.WindowView(SimpleNamespace(session_path=str(path), session_scope=path.stem, branch_id="main"),
                                                SimpleNamespace(config=SimpleNamespace(connection_required=False)))
    ns = dict(vars(backend), channel_host=True, personal_thread=True, movable=False,
              _window=lambda: view, _stream_reply=stream, _response_head_current=lambda: True,
              _response_regenerating=False, _task_tracking_enabled=lambda: False, _send=Mock(), agent=Mock(),
              agent_holder={}, task_store=None, question_broker=Mock(queued_request_ids=[]), question_followups=set(),
              work_turn={}, **window_modes(mode), _settle_steering=Mock(),
              _start_waiting_input=Mock(), _recent_chat_notice=AsyncMock(),
              # _main's own per-turn flag: whether the person started this turn.
              interactive_turn=contextvars.ContextVar("interactive_turn", default=False))
    start, task = window_launcher(ns)
    async def run():
        # A synthetic turn scheduled from a human turn must not inherit that turn's privilege.
        with followup_turn("personal"):
            msg = Msg(sender=sender, role="user", content=[], metadata={"source": source})
            if original:
                assert start(msg, "新输入", original_input=True)
            else:
                assert start(msg, "合成输入")
            await task()
    asyncio.run(run())
    return notes, ns["_recent_chat_notice"].await_count


@pytest.mark.parametrize(("sender", "group", "included"), [("me", False, True), ("other", False, False), ("me", True, False)])
def test_weixin_router_attaches_only_on_the_owners_private_turn(store, tmp_path, sender, group, included):
    from agent.channels.base import ChannelMessage
    from agent.channels.router import AgentChannelRouter
    from agent.cli import backend
    from agent.cli.followup_ingress import PersonalMessages
    from agent.runtime.context import AgentContext
    from agent.runtime.followups.delivery import attach_note
    from test_backend_peer_branches import backend_functions

    ident = seed(store, plan_how="attach")
    notes = []
    class Agent:
        def __init__(self):
            self.context = AgentContext(system_prompt="system", max_messages=20, max_prompt_tokens=1000)
            self.llm = object()
        async def reply_stream(self, msg):
            notes.append(attach_note(store, NOW))
            yield {"type": "done", "content": "你好"}
    recorder = PersonalMessages(store.jobs.home)
    ns = dict(vars(backend), latest_human_messages={}, auto_denials=AutoDenials(), tools=Mock(), channel_host=True, personal_thread=True,
              **window_modes(), personal_messages=recorder, channel_manager_holder={"manager": SimpleNamespace(
                  weixin=lambda: SimpleNamespace(owner=lambda: "me"))})
    backend_functions(ns, ["_window_turn_place", "remember_human_message", "remember_weixin_message"])
    async def run():
        router = AgentChannelRouter(Agent(), asyncio.Lock(), tmp_path / "sessions",
                                    on_weixin_message=ns["remember_weixin_message"])
        try:
            await router.handle(ChannelMessage(
                "weixin", "chat", sender, "你好", is_group=group, local_tools=sender == "me" and not group))
            await recorder.drain()
        finally:
            router.release_contexts()
    asyncio.run(run())
    assert [bool(note) for note in notes] == [included]
    assert store.item(ident)["state"] == ("mentioned" if included else "open")


@pytest.mark.parametrize("skip", [False, True])
def test_worker_uses_fresh_evidence_and_recent_messages_without_persisting_the_prompt(tmp_path, provider, skip):  # noqa: F811
    home = tmp_path / "worker-home"
    env = environment(home, provider)
    (home / "settings.json").write_text(json.dumps({"selected_model": "fixture"}))
    store = store_at(home)
    set_quiet_hours(home, None)
    now = time.time()
    ident = seed(store, now=now-60, event_at=now+3600)
    for index in range(22):
        store.record_message("weixin", f"fresh-{index:02d}", at=now-30+index)
    provider.reply = " \n**\x60SKIP\x60**. " if skip else "今天记得复诊。"
    command(env, "tick")
    [request] = provider.requests
    body = request["body"]
    rendering = json.dumps(body["messages"], ensure_ascii=False)
    assert "Write one short message from Astra" in rendering and "周五复诊" in rendering
    assert "fresh-21" in rendering and "fresh-02" in rendering and "fresh-01" not in rendering
    assert {t["function"]["name"] for t in body.get("tools", [])} <= {"current_time"}
    [run] = store.jobs.history(store.item(ident)["job_id"])
    folder = home / "jobs" / "followup-work" / run["job_id"]
    assert not list(folder.iterdir())
    assert run["state"] == "completed" and bool(run["quiet"]) == skip
    assert "fresh-21" not in json.dumps(run, ensure_ascii=False)
    session = store.jobs.run_dir(run["id"]) / "session.json"
    assert not session.exists() or "fresh-21" not in session.read_text()
    command(env, "tick")
    assert store.item(ident)["state"] == ("closed" if skip else "mentioned")
    assert not folder.exists()

def test_personal_backend_claims_the_note_on_a_real_original_turn(tmp_path, provider):  # noqa: F811
    home = tmp_path / "personal-home"
    store = store_at(home)
    now = time.time()
    ident = seed(store, now=now-5, plan_how="attach", what="回访编号苹果", event_at=now+3600)
    proc, _, _, wait = _start_question_protocol_backend(
        tmp_path, provider.server_port, "personal", env_overrides={
            "ASTRA_HOME": str(home), "ASTRA_CHANNEL_HOST": "1", "ASTRA_PERSONAL_THREAD": "1",
            "ASTRA_CHANNEL_CONFIG": str(tmp_path / "no-channels.json")})
    try:
        proc.stdin.write(json.dumps({"type": "message", "text": "早上好"}) + "\n")
        proc.stdin.flush()
        wait(lambda e: e.get("type") == "done")
        assert store.item(ident)["state"] == "mentioned"
        assert any("回访编号苹果" in json.dumps(r["body"]["messages"], ensure_ascii=False) for r in provider.requests)
        assert [m["text"] for m in store.messages(0)] == ["早上好"]
    finally:
        _stop_protocol_backend(proc)
