"""In-turn jobs controls, using the real tool registry, planner, worker and SQLite transactions."""

import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.cli import followup_preferences as prefs
from agent.runtime.followups import assistance, suggestions
from agent.runtime.followups.timing import local_zone
from agent.runtime.followups.store import DAY, FollowupStore
from agent.runtime.followups.turns import followup_turn
from agent.runtime.jobs.store import SCHEMA_VERSION
from agent.runtime.tools.jobs import register_jobs_tool
from agent.runtime.tools.registry import ToolRegistry
from test_followup_delivery import seed
from test_followup_planner import Script, run_plan, ts
from test_jobs_schedule import call
from test_proactive_assistance import claim, deliver, home as home, propose, provider as provider, worker
from test_proactive_suggestions import archive as archive, make_offer, project_planner


def tomorrow(now):
    return datetime.fromtimestamp(now+DAY, local_zone()).strftime("%Y-%m-%d 09:00")


def registry_for(home):
    registry = ToolRegistry()
    register_jobs_tool(registry, home=home.jobs.home, workdir=lambda: home.jobs.home,
                       request=lambda: "停止本次调研", model_key=lambda: "fixture")
    asked = []

    async def deny(request):
        asked.append(request)
        return "deny"

    registry.set_approval_handler(deny)
    return registry, asked


def listing(registry):
    result = call(registry, action="list")
    assert not result["error"]
    return json.loads(result["output"])["assistance"]


def pause_only(home, place="personal"):
    registry, asked = registry_for(home)
    with followup_turn(place):
        [item] = listing(registry)
        result = call(registry, action="pause", job_id=item["id"])
        assert not result["error"] and not asked
        assert json.loads(result["output"]) == dict(id=item["id"], state="silent", reason="stopped_in_chat")
        assert listing(registry) == []


def test_tool_is_turn_scoped_and_cannot_edit_or_resurrect(home, provider):
    now = time.time()
    regular = home.jobs.add(kind="reminder", name="水", prompt="喝水", original_request="喝水",
                            workdir=home.jobs.home, next_at=now+1000)
    home.record_message("weixin", "周五复诊", at=now-1200)
    followup = seed(home, what="复诊", now=now, event_at=now+DAY)
    assert propose(home, now)["assistance"] == "ready"
    registry, asked = registry_for(home)
    with home.jobs.connect() as db:
        goal = dict(db.execute("SELECT * FROM assistance_goals").fetchone())
    assert listing(registry) == []
    with followup_turn("personal"):
        [item] = listing(registry)
        identity = item["id"]
        assert identity.startswith("a:")
        assert item == dict(id=identity, goal=goal["goal"], step=goal["step"], state="ready")
        assert call(registry, action="pause", job_id="a:" + "0"*32)["error"]
        for action in ("resume", "run", "add", "update", "quiet", "remove", "list"):
            assert call(registry, action=action, job_id=identity)["error"]
        assert call(registry, action="pause", job_id=identity, prompt="do more")["error"]
    with followup_turn("personal"):
        assert call(registry, action="pause", job_id=identity)["error"]
        assert listing(registry) == [item]
        with followup_turn(""):
            assert listing(registry) == []
            assert call(registry, action="pause", job_id=identity)["error"]
        assert not call(registry, action="pause", job_id=identity)["error"]
        again = call(registry, action="pause", job_id=identity)
        assert not again["error"] and json.loads(again["output"])["message"] == "已停止"
    assert not asked
    assert home.item(followup)["state"] == "open" and home.jobs.job(regular["id"])["state"] == "enabled"
    with home.jobs.connect() as db:
        assert dict(db.execute("SELECT * FROM assistance_goals").fetchone()) == goal
        assert tuple(db.execute("SELECT state,reason,material,goal,step FROM assistance").fetchone()) == (
            "silent", "stopped_in_chat", "", "", "")
    assistance.dispatch(home.jobs, now+30, paused=False)
    assert not home.jobs.claim_due(now=now+30) and not provider.requests


@pytest.mark.parametrize("phase", ["waiting", "preparing", "prepared"])
def test_stop_before_dispatch_worker_or_publication(home, provider, phase):
    now = time.time()
    when = "明天再说" if phase == "waiting" else ""
    msg = home.record_message("personal", f"我想查查 Harness {when}", at=now-60)
    idea = dict(goal="Harness", step="整理结果", evidence=[msg])
    plan = dict(idea, recheck=tomorrow(now)) if when else idea
    assert run_plan(home, Script({"help": plan}), now=now)["assistance"] == (
        "waiting" if when else "ready")
    if phase != "waiting":
        run = claim(home, now)
        if phase == "prepared":
            assert worker(home, run)["detail"] == "prepared"
    registry, _ = registry_for(home)
    with followup_turn("weixin"):
        [item] = listing(registry)
        assert item == dict(id=item["id"], goal="Harness", step="整理结果", state=phase)
        assert not call(registry, action="pause", job_id=item["id"])["error"]
    if phase == "preparing":
        assert worker(home, run)["quiet"]
    if when:
        assert run_plan(home, Script({"help": idea}), now=now+2*DAY)["assistance"] == "stopped_in_chat"
    assistance.dispatch(home.jobs, now+200, paused=False)
    assert not home.jobs.claim_due(now=now+200)
    assert deliver(home, now+201) == ([], []) and not suggestions.listing(home.jobs.home)
    assert len(provider.requests) == int(phase == "prepared")
    with home.jobs.connect() as db:
        assert tuple(db.execute("SELECT state,reason FROM assistance").fetchone()) == ("silent", "stopped_in_chat")


@pytest.mark.parametrize("race", ["writing", "sent", "revoked", "expired", "offered"])
def test_pause_rechecks_authority_and_visibility_after_listing(home, provider, race):
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    assert worker(home, run)["detail"] == "prepared"
    registry, _ = registry_for(home)
    with followup_turn("personal"):
        [item] = listing(registry)
        if race == "sent":
            assert deliver(home)[0]
        elif race == "revoked":
            prefs.set_preference("assistance", "off")
            prefs.set_preference("assistance", "active")
        else:
            with home.jobs.transaction() as db:
                if race == "writing":
                    assert assistance.reserve_message(home.jobs, db, run["id"], now+1)
                elif race == "offered":
                    db.execute("INSERT INTO assistance_suggestions(run_id,created) VALUES (?,?)", (run["id"], now))
                else:
                    db.execute("UPDATE assistance SET expires=?", (now-1,))
        assert not listing(registry)
        assert call(registry, action="pause", job_id=item["id"])["error"]
    with home.jobs.connect() as db:
        assert not db.execute("SELECT * FROM assistance_stops").fetchall()
        assert db.execute("SELECT state FROM assistance").fetchone()[0] == (
            race if race in ("writing", "sent") else "prepared")


@pytest.mark.parametrize("feedback", ["later", "promote"])
def test_already_offered_never_becomes_stoppable(home, provider, feedback):
    run = make_offer(home, provider)
    now = time.time()
    registry, _ = registry_for(home)
    with followup_turn("personal"):
        assert not listing(registry)
        if feedback == "later":
            suggestions.feedback(home.jobs, run, "later", now)
        else:
            msg = home.record_message("personal", "校招今天就要截止了", at=now+1)
            assert run_plan(home, Script({"help": dict(action="promote", goal="安排校招投递",
                            step="确定投递顺序并草拟问题", evidence=[1, msg])}), now=now+2)["assistance"] == "promoted"
        assert not listing(registry)
    if feedback == "promote":
        assert deliver(home, now+3)[0][0]["run_id"] == run


def start(home, now):
    old = home.record_message("personal", "调研 Harness 和 RSI", at=now-900)
    idea = dict(goal="了解研究现状", step="整理实验结论", evidence=[old])
    assert run_plan(home, Script({"help": idea}), now=now)["assistance"] == "ready"
    return idea


@pytest.mark.parametrize("delay", [-1, 0, 1])
def test_manual_pause_requires_message_sent_after_pause_even_if_inserted_late(home, monkeypatch, delay):
    now = time.time()
    monkeypatch.setattr("agent.runtime.tools.jobs._now", lambda: now)
    idea = start(home, now-30)
    pause_only(home)
    with home.jobs.connect() as db:
        goal_id = db.execute("SELECT id FROM assistance_goals").fetchone()[0]
    new = home.record_message("personal", "还是查一下吧", at=now+delay)
    script = Script({"help": dict(idea, goal_id=goal_id, evidence=[*idea["evidence"], new])})
    state = run_plan(home, script, now=now+600)["assistance"]
    assert state == ("ready" if delay > 0 else "stopped_in_chat")


def test_recheck_uses_planned_local_date_and_replaces_ready_work(home):
    now = ts("2026-12-16 12:00")
    idea = start(home, now)
    new = home.record_message("weixin", "下周一再看吧", at=now+1)
    with home.jobs.connect() as db:
        goal_id = db.execute("SELECT id FROM assistance_goals").fetchone()[0]
    original = idea["evidence"][0]
    idea.update(goal_id=goal_id, evidence=[new])
    assert run_plan(home, Script({"help": dict(idea, recheck="")}), now=now+2)["assistance"] == "invalid"
    with home.jobs.connect() as db:
        assert db.execute("SELECT state FROM assistance").fetchone()[0] == "ready"
    home.record_message("personal", "还是按下周一安排", at=now+3)
    script = Script({"help": dict(idea, recheck="2026-12-21 09:00")})
    assert run_plan(home, script, now=now+601)["assistance"] == "waiting"
    deadline = ts("2026-12-21 09:00")
    with home.jobs.connect() as db:
        assert db.execute("SELECT due FROM assistance WHERE state='waiting'").fetchone()[0] == deadline
    assistance.dispatch(home.jobs, deadline-1, paused=False)
    assert not home.jobs.jobs()
    assert run_plan(home, Script({"help": idea}), now=deadline)["assistance"] == "ready"
    with home.jobs.connect() as db:
        ref = json.loads(db.execute("SELECT evidence FROM assistance WHERE state='ready'").fetchone()[0])
        assert ref["ids"] == [original, new]
    assert claim(home, deadline)


@pytest.mark.parametrize("outcome", ["missed", "failed", "quota"])
def test_stop_message_can_close_goal_beyond_both_history_windows(home, monkeypatch, outcome):
    from agent.runtime.followups.planner import FollowupPlanner

    now = ts("2026-12-15 11:00")
    monkeypatch.setattr("agent.runtime.tools.jobs._now", lambda: now)
    start(home, now-30)
    stopped = home.record_message("weixin", "Harness 不用查了", at=now-1)
    pause_only(home, "weixin")
    if outcome != "quota":
        first = run_plan(home, Script({} if outcome == "missed" else "bad"), now=now+1)
        assert first["outcome"] == ("ok" if outcome == "missed" else "failed")
    else:
        with home.jobs.transaction() as db:
            for _ in range(23):
                home.record_pass(db, started_at=now, finished_at=now, outcome="ok", through=stopped-1)
        planner = FollowupPlanner(home, route=Mock(side_effect=AssertionError), clock=lambda: now+600)
        planner.request_now()
        asyncio.run(planner.tick(busy=False))
        assert planner.task is None and planner.next_after == ts("2026-12-16 00:00")
    for i in range(74):
        home.record_message("personal", f"闲聊 {i}", at=now+10+i)
    for _ in range(2):
        run_plan(home, Script({}), now=now+DAY+900)
    assert home.cursor() == stopped + 74
    def close_goal():
        packet = script.requests[-1][0]["assistance"]
        [goal] = packet["goals"]
        assert goal["attempt_stopped"] and goal["state"] == "open"
        originals = {row["id"]: row["text"] for row in packet["original_messages"]}
        assert originals[stopped] == "Harness 不用查了" and "闲聊 1" not in originals.values()
        return {"stop_help": [{"id": goal["id"], "reason": "declined", "evidence": [stopped]}]}
    script = Script(close_goal)
    home.record_message("personal", "接着聊聊其他话题", at=now+3*DAY-600)
    assert run_plan(home, script, now=now+3*DAY)["outcome"] == "ok"
    with home.jobs.connect() as db:
        assert db.execute("SELECT state FROM assistance_goals").fetchone()[0] == "declined"


def test_durable_stop_legacy_upgrade_restart_pruning_and_epoch(home):
    now = time.time()
    idea = start(home, now-30)
    with home.jobs.transaction() as db:
        db.execute("DROP TABLE assistance_stops")
        db.execute("PRAGMA user_version=12")
    fresh = FollowupStore(home.jobs.home)
    pause_only(fresh)
    fresh = FollowupStore(home.jobs.home)
    assistance.dispatch(fresh.jobs, now+8*DAY, paused=False)
    with fresh.jobs.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert not db.execute("SELECT id FROM assistance").fetchall()
        idea.update(goal_id=db.execute("SELECT goal_id FROM assistance_stops").fetchone()[0], step="旧提议改名")
        assert db.execute("SELECT count(*) FROM assistance_stops").fetchone()[0] == 1
    for i, action in enumerate(("prepare", "track")):
        fresh.record_message("personal", "普通闲聊", at=now+8*DAY+i)
        result = run_plan(fresh, Script({"help": dict(idea, action=action)}), now=now+8*DAY+60+i)
        assert result["assistance"] == "stopped_in_chat"
    prefs.set_preference("assistance", "off")
    assistance.dispatch(fresh.jobs, now+8*DAY+500, paused=False)
    with fresh.jobs.connect() as db:
        assert not db.execute("SELECT * FROM assistance_stops").fetchall()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_late_planner_cannot_reopen_after_pause(home):
    now = time.time()
    idea = start(home, now-30)
    home.record_message("personal", "多聊一句", at=now-1)
    def reply():
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor() as pool:
            pool.submit(pause_only, home).result()
        return {"help": dict(idea, action="track")}
    assert run_plan(home, Script(reply), now=now+60)["assistance"] == "stopped_in_chat"


def test_project_stops_preserve_scope_and_epoch(home, archive):
    prefs.set_preference("assistance-projects", "on")
    now = time.time()
    archive("private", "我的 Windows 跨平台验证卡住了", now)
    assert run_plan(home, project_planner(), now=now)["assistance"] == "ready"
    pause_only(home)
    assert run_plan(home, project_planner(), now=now+DAY)["skipped"] == "no_new_messages"
    # A change to another source triggers the review without providing evidence to resume.
    archive("another", "整理项目文档", now-1, project="private")
    assert run_plan(home, project_planner(), now=now+2*DAY)["assistance"] == "stopped_in_chat"
    archive("newer", "继续研究 Windows 跨平台验证，改看安装流程", now+2*DAY+30, project="private")
    assert run_plan(home, project_planner(), now=now+3*DAY)["assistance"] == "ready"
    prefs.set_preference("assistance-projects", "off")
    assistance.dispatch(home.jobs, now+3*DAY, paused=False)
    with home.jobs.connect() as db:
        assert not db.execute("SELECT * FROM assistance_stops").fetchall()


@pytest.mark.parametrize(("sender", "group", "local_tools", "allowed"), [
    ("owner", False, True, True),
    ("someone", False, False, False),
    ("someone", False, True, False),
    ("owner", True, True, False),
])
def test_weixin_uses_the_backend_owner_boundary(home, sender, group, local_tools, allowed):
    from agent.channels.base import ChannelMessage
    from agent.channels.router import AgentChannelRouter
    from agent.cli import backend
    from agent.cli.followup_ingress import PersonalMessages
    from agent.runtime.auto_authorization import AutoDenials
    from agent.runtime.context import AgentContext
    from test_backend_peer_branches import backend_functions
    from test_followup_storage import window_modes

    now = time.time()
    start(home, now)
    registry, asked = registry_for(home)
    recorder = PersonalMessages(home.jobs.home)
    ns = dict(vars(backend), latest_human_messages={}, auto_denials=AutoDenials(), tools=Mock(),
              channel_host=True, personal_thread=True, personal_messages=recorder, **window_modes(),
              channel_manager_holder={"manager": SimpleNamespace(weixin=lambda: SimpleNamespace(owner=lambda: "owner"))})
    backend_functions(ns, ["_window_turn_place", "remember_human_message", "remember_weixin_message"])
    results = []

    class Agent:
        def __init__(self):
            self.context = AgentContext(system_prompt="system", max_messages=20, max_prompt_tokens=1000)
            self.llm = object()

        async def reply_stream(self, msg):
            reply = await registry.execute("jobs", {"action": "list"}, call_id="list")
            if local_tools:
                assert not reply["error"]
                items = json.loads(reply["output"])["assistance"]
            else:
                assert reply["code"] == "caller_scope_denied" and reply["not_executed"] is True
                items = []
            results.append(bool(items))
            if items:
                await registry.execute("jobs", {"action": "pause", "job_id": items[0]["id"]}, call_id="pause")
            yield {"type": "done", "content": "收到"}

    async def scenario():
        router = AgentChannelRouter(Agent(), asyncio.Lock(), home.jobs.home / "sessions",
                                    on_weixin_message=ns["remember_weixin_message"])
        try:
            await router.handle(ChannelMessage("weixin", "chat", sender, "请暂停这次后台任务",
                                               is_group=group, local_tools=local_tools))
            await recorder.drain()
        finally:
            router.release_contexts()

    asyncio.run(scenario())
    assert results == [allowed] and bool(home.messages(1)) == allowed
    assert not asked
    with home.jobs.connect() as db:
        assert db.execute("SELECT state FROM assistance").fetchone()[0] == ("silent" if allowed else "ready")


@pytest.mark.parametrize(("session", "host", "personal", "allowed"), [
    ("personal", "1", "1", True), ("personal", "0", "1", False),
    ("personal", "1", "0", False), ("project", "1", "1", False),
])
@pytest.mark.parametrize("worker_budget", [False, True], ids=["interactive", "worker"])
def test_backend_jobs_in_same_turn_as_recording(
    home, tmp_path, provider, monkeypatch, session, host, personal, allowed, worker_budget,
):
    import os
    from pathlib import Path

    import yaml

    from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
    from test_persistent_jobs_worker import Handler

    now = time.time()
    original = home.record_message("personal", "请帮我研究 RSI，明天再看", at=now-30)
    idea = dict(goal="研究 RSI", step="检索论文", evidence=[original], recheck=tomorrow(now))
    assert run_plan(home, Script({"help": idea}), now=now)["assistance"] == "waiting"
    with home.jobs.connect() as db:
        identity = "a:" + db.execute("SELECT id FROM assistance").fetchone()[0]
    post = Handler.do_POST

    def chat(handler):
        provider.tool_rounds = 2
        provider.tool_call = ("jobs", json.dumps({"action": "pause", "job_id": identity} if provider.requests else
                                                 {"action": "list"}))
        post(handler)

    monkeypatch.setattr(Handler, "do_POST", chat)
    env = {k: os.environ[k] for k in ("AGENT_SETTINGS_PATH", "AGENT_MODELS_FILE", "ASTRA_ENV_FILE",
                                     "AGENT_USER_MODELS_FILE", "ASTRA_HOME")}
    if not worker_budget:
        # The interactive backend offers a larger tool list than the isolated job worker.
        # Keep the selected model and the grants that are bound to it.
        models = Path(env["AGENT_MODELS_FILE"])
        catalog = yaml.safe_load(models.read_text(encoding="utf-8"))
        catalog["models"]["fixture"]["context_limit"] = 131_072
        models.write_text(yaml.safe_dump(catalog), encoding="utf-8")
    env.update(ASTRA_CHANNEL_HOST=host, ASTRA_PERSONAL_THREAD=personal, ASTRA_CHANNEL_CONFIG=str(tmp_path / "no.json"))
    provider.reply = "收到"
    proc, _, seen, wait = _start_question_protocol_backend(tmp_path, provider.server_port, session, env_overrides=env)
    try:
        proc.stdin.write(json.dumps({"type": "message", "text": "请暂停这次后台任务"}) + "\n")
        proc.stdin.flush()
        wait(lambda event: event.get("type") == "done")
    finally:
        _stop_protocol_backend(proc)
    if worker_budget:
        assert len(provider.requests) == 1
        assert any(e["type"] == "error" and "prompt token budget" in e["message"] for e in seen)
    else:
        assert len(provider.requests) >= 2
        assert (identity in json.dumps(provider.requests[1]["body"]["messages"])) == allowed
    assert bool(home.messages(1)) == allowed
    with home.jobs.connect() as db:
        expected = "silent" if allowed and not worker_budget else "waiting"
        assert db.execute("SELECT state FROM assistance").fetchone()[0] == expected


@pytest.mark.parametrize("wrapped", [False, True])
def test_chat_has_no_side_effects_until_a_valid_goal_decision_commits(home, wrapped):
    now = time.time()
    idea = start(home, now)
    new = home.record_message("weixin", "Harness 不用查了", at=now+1)
    registry, _ = registry_for(home)
    with followup_turn("weixin"):
        [before] = listing(registry)
    assert run_plan(home, Script("bad"), now=now+2)["outcome"] == "failed"
    with followup_turn("personal"):
        assert listing(registry) == [before]

    def reply():
        [goal] = script.requests[-1][0]["assistance"]["goals"]
        decision = {"stop_help": [dict(id=goal["id"], evidence=[new], reason="declined")]}
        return {"help": decision} if wrapped else decision
    script = Script(reply)
    run_plan(home, script, now=now+3)
    with followup_turn("personal"):
        assert listing(registry) == []
    with home.jobs.connect() as db:
        assert tuple(db.execute("SELECT state,reason FROM assistance").fetchone()) == ("silent", "declined")
        assert not db.execute("SELECT 1 FROM assistance_stops").fetchone()
    home.record_message("personal", "其他话题", at=now+4)
    assert run_plan(home, Script({"help": idea}), now=now+800)["assistance"] == "declined"


def test_stop_only_the_requested_goal_even_with_shared_original_evidence(home):
    now = time.time()
    a = start(home, now)
    home.record_message("weixin", "RSI 也想了解一下", at=now+1)
    b = dict(a, goal="了解 RSI", step="整理最新综述")
    assert run_plan(home, Script({"help": b}), now=now+2)["assistance"] == "ready"
    feedback = home.record_message("personal", "Harness 不用查了，RSI 继续", at=now+3)
    quote = home.record_message("personal", "> RSI 不用了", at=now+4)
    with home.jobs.connect() as db:
        ids = {r["goal"]: r["id"] for r in db.execute("SELECT * FROM assistance_goals")}
    stops = [dict(id="unknown", reason="declined", evidence=[feedback]),
             dict(id=ids[b["goal"]], reason="declined", evidence=[quote+1]),
             dict(id=ids[b["goal"]], reason="declined", evidence=[quote]),
             dict(id=ids[b["goal"]], reason="done", evidence=b["evidence"]),
             dict(id=ids[a["goal"]], reason="declined", evidence=[feedback])]
    assert run_plan(home, Script({"help": {"stop_help": stops}}), now=now+4)["outcome"] == "ok"
    with home.jobs.connect() as db:
        assert {r["goal"]: r["state"] for r in db.execute("SELECT * FROM assistance_goals")} == {
            a["goal"]: "declined", b["goal"]: "open"}
        assert [r[0] for r in db.execute("SELECT step FROM assistance WHERE state='ready'")] == [b["step"]]


def test_stop_record_rolls_back_with_state_change(home):
    start(home, time.time())
    registry, _ = registry_for(home)
    with followup_turn("personal"):
        [item] = listing(registry)
        with home.jobs.transaction() as db:
            db.execute("""CREATE TRIGGER interrupt BEFORE UPDATE OF state ON assistance
                WHEN NEW.state='silent' BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        assert call(registry, action="pause", job_id=item["id"])["error"]
        with home.jobs.transaction() as db:
            assert not db.execute("SELECT * FROM assistance_stops").fetchall()
            assert db.execute("SELECT state FROM assistance").fetchone()[0] == "ready"
            db.execute("DROP TRIGGER interrupt")
        assert not call(registry, action="pause", job_id=item["id"])["error"]


@pytest.mark.parametrize("kind", ["withdrawn", "expired", "deleted_origin"])
def test_planner_cannot_pin_erased_or_expired_messages(home, kind):
    now = time.time()
    [source] = start(home, now)["evidence"]
    stop_id = home.record_message("personal", "Harness 不用查了", at=now-1)
    pause_only(home)
    assert run_plan(home, Script({}), now=now+5)["outcome"] == "ok"
    # Move the stop out of the ordinary ten-message lookback before testing the extra projection.
    for n in range(12):
        home.record_message("personal", f"普通消息{n}", at=now+10+n)
    assert run_plan(home, Script({}), now=now+800)["outcome"] == "ok"
    if kind != "expired":
        with home.jobs.transaction() as db:
            db.execute("DELETE FROM personal_messages WHERE id=?", (stop_id if kind == "withdrawn" else source,))
    later = now + (15 if kind == "expired" else 2)*DAY
    home.record_message("personal", "新消息", at=later)
    script = Script({})
    assert run_plan(home, script, now=later+30)["outcome"] == "ok"
    assert "Harness 不用查了" not in json.dumps(script.requests, ensure_ascii=False)
    assistance.dispatch(home.jobs, later+50, paused=True)
    if kind != "withdrawn":
        with home.jobs.connect() as db:
            assert not db.execute("SELECT * FROM assistance_stops").fetchall()


def test_copied_context_loses_access_on_turn_exit(home):
    from contextvars import copy_context
    from agent.runtime.tools.delegate import _build_subagent_registry

    start(home, time.time())
    registry, _ = registry_for(home)
    with followup_turn("personal"):
        [item] = listing(registry)
        turn = copy_context()
        for mode in ("explorer", "worker"):
            assert not _build_subagent_registry(registry, mode).get("jobs")
    assert not turn.run(listing, registry)
    assert turn.run(call, registry, action="pause", job_id=item["id"])["error"]


def test_viewing_a_v12_suggestion_does_not_upgrade_or_consume_it(home, provider):
    identity = make_offer(home, provider)
    with home.jobs.transaction() as db:
        db.execute("DROP TABLE assistance_stops")
        db.execute("PRAGMA user_version=12")
    [before] = suggestions.listing(home.jobs.home)
    assert before["id"] == identity and before["unread"]
    with home.jobs.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 12
    upgraded = FollowupStore(home.jobs.home)
    assert suggestions.listing(upgraded.jobs.home) == [before]
    with upgraded.jobs.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


@pytest.mark.parametrize("text", ["暂停调研", "解决了", "下周再说", "这个不用查了", "换成别的方向", "今天好热"])
def test_raw_text_alone_does_not_cancel_or_reschedule_an_offer(home, provider, text):
    identity = make_offer(home, provider)
    now = time.time()
    home.record_message("personal", text, at=now)
    assistance.dispatch(home.jobs, now+1, paused=True)
    assert suggestions.listing(home.jobs.home)[0]["id"] == identity
    run_plan(home, Script({"help": None}), now=now+601)
    assert suggestions.listing(home.jobs.home)[0]["id"] == identity


@pytest.mark.parametrize("text", [
    "harness 的会议延期到下周了", "我把 RSI 的复现推迟到明天", "Harness 线下活动延后至周末",
    "RSI 培训暂缓到下周", "Harness 的项目暂停到明天", "签证延后到明天，RSI 的资料看到了",
    "Harness 今天继续，签证明天再看", "Harness 今天继续，明天再看签证",
    "Harness 今天继续，签证已经解决了", "签证我搞定了，RSI 论文照常看",
    "Harness 的文档说「明天再看」，继续查", "Harness 别停下来，继续查",
])
@pytest.mark.parametrize("offered", [False, True], ids=["new-plan", "existing-suggestion"])
def test_another_event_cannot_delay_a_matching_topic(home, provider, text, offered):
    now = time.time()
    source = home.record_message("personal", "想调研 Harness 和 RSI", at=now-1200)
    script = Script({"help": dict(goal="Harness 和 RSI", step="整理文献", evidence=[source])})
    if offered:
        assert run_plan(home, script, now=now)["assistance"] == "ready"
        provider.reply = json.dumps(dict(action="suggest", missing=[], summary="文献已整理", material="先从综述开始阅读，再核对实验条件。"))
        run = claim(home, now)
        assert worker(home, run)["detail"] == "suggest"
        [before] = suggestions.listing(home.jobs.home)
    home.record_message("weixin", text, at=now+1)
    if offered:
        assert suggestions.listing(home.jobs.home, now=now+2) == [before]
        assistance.dispatch(home.jobs, now+3, paused=True)
        assert suggestions.listing(home.jobs.home, now=now+4) == [before]
        with home.jobs.connect() as db:
            assert tuple(db.execute("SELECT state, due FROM assistance").fetchone()) == ("suggested", now)
    else:
        assert run_plan(home, script, now=now+600)["assistance"] == "ready"
        with home.jobs.connect() as db:
            assert db.execute("SELECT due FROM assistance").fetchone()[0] == now+600


@pytest.mark.parametrize("place", ["personal", "weixin"])
def test_frozen_jobs_schema_gets_only_a_transient_explanation(home, tmp_path, place):
    import copy
    from functools import partial

    from agent.runtime.followups.stops import legacy_jobs_note
    from test_tool_disclosure import ScriptedLLM, agent_with, calls, reply

    registry, asked = registry_for(home)
    registry.add_core_tools({"jobs"})
    old = agent_with(registry, ScriptedLLM([]))
    path = str(tmp_path / (place + ".json"))
    old.context.set_session(path)
    reply(old, "一条历史消息")
    frozen = old.context.guidance_snapshot["tools"]["schemas"]
    jobs = next(t["function"] for t in frozen if t["function"]["name"] == "jobs")
    jobs["description"] = "Use only for a scheduled check."
    jobs["parameters"]["properties"]["job_id"]["description"] = (
        "Scheduled job identifier." if place == "personal" else "Unpublished assistance (a:...) works only with pause.")
    old.context.save()
    with followup_turn(place):
        assert not legacy_jobs_note(home.jobs.home, frozen)
    start(home, time.time())
    with home.jobs.connect() as db:
        ident = "a:" + db.execute("SELECT id FROM assistance").fetchone()[0]
    assert not legacy_jobs_note(home.jobs.home, frozen)
    with followup_turn(place):
        assert not legacy_jobs_note(home.jobs.home, registry.to_openai_tools())
        assert not legacy_jobs_note(home.jobs.home, [])
    llm = ScriptedLLM([calls(("ls", "jobs", {"action": "list"})),
                       calls(("stop", "jobs", {"action": "pause", "job_id": ident}))])
    restored = agent_with(registry, llm)
    restored.context.set_session(path)
    assert restored.context.load()
    history = copy.deepcopy(restored.context.messages)
    restored.transient_tool_guidance = partial(legacy_jobs_note, home.jobs.home)
    with followup_turn(place):
        note = legacy_jobs_note(home.jobs.home, frozen)
        assert "a:" in note and "pause" in note and "list" in note
        events = reply(restored, "请暂停这次后台任务")
        assert not legacy_jobs_note(home.jobs.home, frozen)
    assert len(llm.calls) == 3 and all(sent == frozen for _, sent in llm.calls)
    assert any(note in m.get("content", "") for m in llm.calls[0][0])
    assert ident not in json.dumps(llm.calls[0][0])
    assert ident in json.dumps(llm.calls[1][0])
    assert any(e.get("type") == "tool_result" and e.get("id") == "stop" and not e.get("error") for e in events)
    assert not asked and restored.context.messages[:len(history)] == history
    assert note not in json.dumps(restored.context.messages)
    assert note not in json.dumps(restored.context.runtime_projection.state)
    assert restored.context.guidance_snapshot["tools"]["schemas"] == frozen
    llm.calls.clear()
    with followup_turn(place):
        reply(restored, "之后的一条普通消息")
    assert note not in json.dumps(llm.calls)
    restored.refresh_session_guidance()
    reply(restored, "显式刷新")
    current = next(s["function"] for s in llm.calls[-1][1] if s["function"]["name"] == "jobs")
    assert "a:" in current["description"] and "a:" in current["parameters"]["properties"]["job_id"]["description"]
