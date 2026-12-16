"""Personal-only proactive help through the real planner, job process, outbox and conversation."""

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.cli import followup_preferences as prefs
from agent.cli.jobs_commands import execute_jobs_command, job_model_key
from agent.cli.model_preferences import save_selected_model
from agent.runtime.context import AgentContext
from agent.runtime.followups import opportunities
from agent.runtime.followups.delivery import fire_due
from agent.runtime.followups.public_research import query
from agent.runtime.followups.store import FollowupStore
from agent.runtime.jobs.calendar import set_quiet_hours
from agent.runtime.jobs.delivery import JobDelivery
from agent.runtime.jobs.personal import restored
from agent.runtime.jobs.thread import thread_recorder
from agent.runtime.memory import MemoryStore
from test_followup_planner import Script, addition, run_plan, ts
from test_followup_storage import DAY, item_values
from test_persistent_jobs_worker import environment, provider  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
MATERIAL = "第一组 · 满足要求的先投。\n\n第二组 · 日期待确认。给 HR 的草稿「您好，十月毕业能否参加本次校招？」"
SUMMARY = "已把校招名单按毕业要求分成两组。先看哪组？"


@pytest.fixture
def home(tmp_path, monkeypatch, provider):  # noqa: F811
    path = tmp_path / "state"
    env = environment(path, provider)
    for key, value in env.items():
        if os.getenv(key) != value:
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(path / "memory.db"))
    models = path / "models.yaml"
    config = models.read_text()
    models.write_text(config + config[config.index("  fixture:"):].replace("fixture:", "second:").replace(
        "jobs-fixture", "jobs-second"))
    save_selected_model("fixture")
    prefs.set_preference("model", job_model_key("fixture"))
    assert prefs.preferences()["assistance"]["level"] == "off"
    prefs.set_preference("assistance", "active")
    set_quiet_hours(path, None)
    provider.reply = json.dumps(dict(action="publish", summary=SUMMARY, material=MATERIAL))
    return FollowupStore(path)


def propose(home, now, **overrides):
    msg = home.record_message("weixin", "我想决定校招先投哪几家", at=now - 900)
    idea = {"goal": "安排校招投递", "step": "确定投递顺序并草拟问题", "evidence": [msg], **overrides}
    return run_plan(home, Script({"help": idea}), now=now)


def claim(home, now):
    fire_due(home.jobs, now)
    fire_due(home.jobs, now)
    run = home.jobs.claim_due(now=now)
    assert run and run["spec"].get("assistance")
    assert not home.jobs.claim_due(now=now)
    return run


def worker(home, run):
    proc = subprocess.run([sys.executable, "-m", "agent.cli.jobs_worker", "--home", str(home.jobs.home),
                           "--run", run["id"]], cwd=ROOT, capture_output=True, text=True, timeout=35)
    assert proc.returncode == 0, proc.stderr
    home.jobs.deliver_pending()
    return home.jobs.run(run["id"])


def deliver(home, now=None):
    messages, desktop, weixin = [], [], AsyncMock()
    thread = SimpleNamespace(context=AgentContext())
    thread.context.set_session(str(home.jobs.home / "personal.json"))
    thread.context.load()
    recorder = thread_recorder(thread, asyncio.Lock(), messages.append)
    delivery = JobDelivery(home.jobs, desktop=desktop.append, weixin=weixin, thread=recorder)
    asyncio.run(delivery.deliver_due(now=now))
    weixin.assert_not_called()
    return messages, desktop


def close_goal(home, now, msg, *, reason="done", goal_id=None):
    def decision():
        goals = script.requests[-1][0]["assistance"]["goals"]
        if goal_id is None:
            assert len(goals) == 1
        return {"stop_help": [{"id": goal_id or goals[0]["id"], "reason": reason, "evidence": [msg]}]}
    script = Script(decision)
    assert run_plan(home, script, now=now)["outcome"] == "ok"


def test_wechat_report_to_personal_conversation_only_and_restore(home, provider):  # noqa: F811
    now = time.time()
    msg = home.record_message("weixin", "2027 年 10 月毕业，校招该投哪届？", at=now-3600)
    home.record_message("personal", "无关话题不要转交执行模型", at=now-2800)
    assert run_plan(home, Script({"help": None}), now=now-1800)["assistance"] == "no_candidate"
    assert not home.jobs.jobs()
    with home.jobs.transaction() as db:
        report = home.add_item(db, {**item_values(now, msg), "kind": "followup", "what": "校招届别",
                              "question": "校招要求", "known": "", "window_from": now, "window_to": now + DAY,
                              "plan_how": "check", "waiting": True, "urgent": False}, now-3600)
        db.execute("UPDATE followups SET last_report=?,last_report_at=? WHERE id=?",
                   ("甲公司要求 10 月前，乙公司截至 10 月底", now-900, report))
        home.close_item(db, report, "done", now-900)
    assert opportunities.pending(home, now) == now-900
    script = Script({"help": {"goal": "安排投递", "step": "分组并拟询问", "evidence": [msg], "report": report}})
    assert run_plan(home, script, now=now)["assistance"] == "ready"
    assert len(script.requests) == 1 and not script.requests[0][0]["new_messages"]
    assert not opportunities.pending(home, now+1)
    assert run_plan(home, script, now=now+1)["skipped"] == "no_new_messages"
    assert len(script.requests) == 1
    run = claim(home, now)
    save_selected_model("second")
    result = worker(home, run)
    assert result["state"] == "completed" and not result["quiet"], result["detail"]
    [request] = provider.requests
    assert request["body"]["model"] == "jobs-second" and not request["body"].get("tools")
    content = request["body"]["messages"][-1]["content"]
    assert "甲公司" in content and "无关话题" not in content
    assert {r["target"] for r in home.jobs.pushes(run["id"])} == {"thread", "desktop"}
    messages, desktop = deliver(home)
    assert [m["text"] for m in messages] == [SUMMARY + "\n\n" + MATERIAL]
    assert [m["run_id"] for m in desktop] == [run["id"]] and MATERIAL not in str(desktop)
    assert not home.jobs.inbox()
    assert deliver(home) == ([], [])
    context = AgentContext()
    context.set_session(str(home.jobs.home / "personal.json"))
    assert context.load()
    context.add_user("先看第二组")
    projected = [context._provider_message(m) for m in context.messages]
    assert "第二组" in projected[-2]["content"] and "provenance" not in projected[-2]
    restarted = FollowupStore(home.jobs.home)
    assert restored(restarted.jobs, [run["id"]]) == {run["id"]}
    _, error = execute_jobs_command(["followups", "read-result", run["id"]], home=home.jobs.home)
    assert not error and not restored(restarted.jobs, [run["id"]])


def test_explicit_stop_before_publication_and_explicit_model(home, provider):  # noqa: F811
    now = time.time()
    prefs.set_preference("executor", job_model_key("fixture"))
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    save_selected_model("second")
    assert worker(home, run)["state"] == "completed"
    assert provider.requests[0]["body"]["model"] == "jobs-fixture"
    message = home.record_message("personal", "先别查了", at=now+1)
    close_goal(home, now+2, message, reason="declined")
    assert deliver(home, now+3) == ([], [])
    prefs.set_preference("executor", "default")
    assert prefs.preferences()["assistance"]["model"]["model"] == job_model_key("second")


def test_no_request_after_revocation_or_missing_model(home, provider):  # noqa: F811
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    prefs.set_preference("assistance", "off")
    prefs.set_preference("assistance", "active")
    assert worker(home, run)["quiet"]
    assert not provider.requests and not home.jobs.pushes(run["id"])
    with pytest.raises(ValueError):
        prefs.set_preference("executor", "missing-model")


def test_personal_memory_dreaming_and_due_review(home):
    now = ts("2026-12-14 10:00")
    memory = MemoryStore(home.jobs.home / "memory.db")
    memory.remember(kind="user_fact", summary="校招属于项目机密", scope="project", workspace_key="/private")
    record, _ = memory.remember(kind="preference", summary="校招优先本地岗位")
    message = home.record_message("personal", "校招筛选岗位还没想清楚", at=now-900)
    script = Script({"help": {"goal": "校招", "step": "筛选岗位", "evidence": [message],
                              "memories": [record.record_id], "recheck": "2026-12-14 15:00"}})
    assert run_plan(home, script, now=now)["assistance"] == "waiting"
    assert script.requests[0][0]["assistance"]["memories"] == {record.record_id: "校招优先本地岗位"}
    memory.record_store.set_meta("consolidation_through", "100")
    assert opportunities.pending(home, now+1)
    assert run_plan(home, script, now=now+1)["skipped"] == "no_new_messages"
    assert len(script.requests) == 1
    assert not opportunities.pending(home, now+2)
    later = now + 5 * 3600
    assert opportunities.pending(home, later)
    script.result["help"].pop("recheck")
    assert run_plan(home, script, now=later)["assistance"] == "ready"
    assert not opportunities.pending(home, later+1)
    # New memories can outrank the selected one without invalidating it.
    for n in range(6):
        memory.remember(kind="user_fact", summary=f"校招筛选岗位还没想清楚，候选行业 {n}")
    assert record.record_id not in opportunities.memory(home.jobs.home, later, "校招筛选岗位还没想清楚")[1]
    assert claim(home, later)


def test_open_topics_do_not_require_a_keyword_catalog():
    private = ["我在研究 harness 的记忆机制和 RSI，帮我查一下"]
    for term in ["agent harness memory RSI", "智能体 长期记忆", "arXiv:2401.12345v2",
                 'site:arxiv.org "self improvement" after:2025-01-01']:
        assert query(term, private) == term
    for bad in (["腾讯"], "name@example.com", "13800000000", "我的材料 /Users/who/thesis",
                "C:\\Users\\name", "https://intranet/page", "localhost:8888", "192.168.1.1",
                "API_KEY abc123", "RSI\nprivate", "甲" * 200, *private):
        assert not query(bad, private)


def test_single_message_two_windows_and_no_self_trigger(home):
    from agent.runtime.followups.planner import FollowupPlanner

    async def scenario():
        now = time.time()
        msg = home.record_message("personal", "我在犹豫怎么筛选实习", at=now-1)
        entered, release = asyncio.Event(), asyncio.Event()

        class Holding(Script):
            async def chat_limited(self, messages, **kwargs):
                entered.set()
                await release.wait()
                return await super().chat_limited(messages, **kwargs)

        model = Holding({"help": {"goal": "实习选择", "step": "写对比清单", "evidence": [msg]}})

        def planner():
            return FollowupPlanner(FollowupStore(home.jobs.home), route=lambda: (model, "test", lambda: ""),
                                   clock=lambda: now)

        first, second = planner(), planner()
        await first.tick(False)
        assert first.task is None
        now += 601
        await first.tick(False)
        await asyncio.wait_for(entered.wait(), 2)
        await second.tick(False)
        if second.task:
            await asyncio.wait_for(second.task, 2)
        release.set()
        await first.task
        now += 3600
        await second.tick(False)
        assert len(model.requests) == 1
        assert claim(home, now)
        assert len(home.jobs.jobs()) == 1

    asyncio.run(scenario())


def test_rejects_non_authoritative_quotes(home):
    now = time.time()
    msg = home.record_message("personal", "> 引用的校招消息", at=now-800)
    script = Script({"help": {"goal": "校招", "step": "列清单", "evidence": [msg]}})
    assert run_plan(home, script, now=now)["assistance"] == "withdrawn"
    fire_due(home.jobs, now)
    assert not home.jobs.jobs()


def test_duplicate_or_already_scheduled_work(home):
    now = time.time()
    home.jobs.add(kind="reminder", name="安排校招投递", prompt="确定投递顺序并草拟问题", original_request="提醒",
                  next_at=now+DAY, workdir=home.jobs.home)
    assert propose(home, now)["assistance"] == "covered"
    assert propose(home, now+1, goal="核对日期", step="整理日期分组")["assistance"] == "ready"
    assert propose(home, now+2, goal="核对日期", step="整理日期分组")["assistance"] == "duplicate"


def test_web_budget_is_atomic(home):
    from agent.runtime.followups.assistance import reserve_web

    prefs.set_preference("assistance-web", "on")
    now = time.time()
    for i in range(3):
        assert propose(home, now+i, goal=f"筛选岗位 {i}", step=f"候选分组 {i}")["assistance"] == "ready"
        run = claim(home, now+i)
        identity = run["spec"]["followup_id"]
        with home.jobs.connect() as db:
            assert opportunities.web_available(db, now+i) == (i < 2)
        assert reserve_web(home.jobs, identity, now+i) == (i < 2)
        assert not reserve_web(home.jobs, identity, now+i)
        home.jobs.finish(run["id"], "completed", quiet=True)
        home.jobs.deliver_pending(now=now+i)
    with home.jobs.connect() as db:
        assert not opportunities.web_available(db, now+2)
        assert opportunities.web_available(db, now+DAY)


def test_publish_rechecks_quiet_hours_downgrade_and_cross_midnight_cooldown(home):
    from agent.runtime.followups.assistance import _limited

    now = ts("2026-12-14 22:30")
    assert propose(home, now)["assistance"] == "ready"
    set_quiet_hours(home.jobs.home, {"start": "22:00", "end": "08:00"})
    fire_due(home.jobs, now)
    assert not home.jobs.jobs()
    with home.jobs.transaction() as db:
        db.execute("UPDATE assistance SET state='sent',published=?", (now,))
        assert _limited(db, now+2*3600)
        assert not _limited(db, now+4*3600)
        prefs.set_preference("assistance", "low")
        assert _limited(db, now+4*3600)
        assert not _limited(db, now+12*3600)
        prefs.set_preference("assistance", "high")
        assert not _limited(db, now+2*3600)


def test_no_duplicate_after_unknown_thread_write(home):
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    worker(home, run)
    writes = []

    async def broken(push, title, body):
        writes.append(body)
        raise OSError("receipt interrupted")

    desktop = []
    delivery = JobDelivery(home.jobs, desktop=desktop.append, weixin=None, thread=broken)
    asyncio.run(delivery.deliver_due())
    assert len(writes) == 1 and not desktop
    assert deliver(home) == ([], [])
    assert not restored(home.jobs, [])
    assert restored(home.jobs, [run["id"]]) == {run["id"]}
    assert not deliver(home)[0]


def test_budget_or_low_priority_never_consumes_a_message(home, provider, monkeypatch):  # noqa: F811
    from agent.runtime.followups.stats import stats

    now = time.time()
    monkeypatch.setattr("agent.runtime.followups.planner.budget_exceeded", lambda: True)
    assert propose(home, now)["skipped"] == "budget"
    monkeypatch.setattr("agent.runtime.followups.planner.budget_exceeded", lambda: False)
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    provider.reply = json.dumps({"action": "silent"})
    assert worker(home, run)["quiet"]
    assert not home.jobs.pushes(run["id"])
    report = stats(home.jobs.home, 1)["assistance"]
    assert not report["published"] and not report["viewed"]
    assert any(r["stage"] == "preparation" and r["requests"] == 1 for r in report["stages"])
    assert "校招" not in json.dumps(report, ensure_ascii=False)



def test_separate_model_grants_do_not_authorize_the_other_stage(home, monkeypatch):
    from agent.cli import connections

    # Look up destinations without sending anything.
    monkeypatch.setattr(connections, "is_local_url", lambda _: False)
    status = prefs.preferences()
    assert not prefs.assistance_epoch()
    prefs.set_preference("allow", status["model"]["destination_id"])
    assert prefs.assistance_epoch() and not prefs.preferences()["assistance"]["model"]["ready"]
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    fire_due(home.jobs, now)
    assert not home.jobs.jobs()
    with pytest.raises(ValueError):
        prefs.set_preference("executor-allow", "deadbeef0000")
    prefs.set_preference("executor-allow", status["assistance"]["model"]["destination_id"])
    assert prefs.preferences()["assistance"]["model"]["ready"]
    prefs.set_preference("executor-revoke")
    assert prefs.preferences()["model"]["ready"] and not prefs.preferences()["assistance"]["model"]["ready"]
    prefs.set_preference("executor-allow", status["assistance"]["model"]["destination_id"])
    fire_due(home.jobs, now+1800)
    assert not home.jobs.jobs(), "old candidate stays withdrawn after a new grant"


def test_planned_cancellation_beats_existing_deferral(home):
    now = ts("2026-12-14 15:00")
    msg = home.record_message("personal", "我想把校招名单分组，周末再说", at=now-800)
    script = Script({"help": {"goal": "校招", "step": "列清单", "evidence": [msg], "recheck": "2026-12-19 09:00"}})
    assert run_plan(home, script, now=now)["assistance"] == "waiting"
    fire_due(home.jobs, now+3600)
    assert not home.jobs.jobs()
    closed = home.record_message("weixin", "解决了，已经投完了", at=now+7200)
    with home.jobs.connect() as db:
        identity = db.execute("SELECT id FROM assistance WHERE state='waiting'").fetchone()[0]
    script.result = {"stop_help": [{"id": identity, "reason": "done", "evidence": [closed]}]}
    assert run_plan(home, script, now=now+8400)["assistance"] == "no_candidate"
    weekend = ts("2026-12-19 10:00")
    assert run_plan(home, script, now=weekend)["skipped"] == "no_new_messages"
    assert len(script.requests) == 2
    fire_due(home.jobs, weekend)
    assert not home.jobs.jobs()


def test_lost_model_never_redirects_to_primary(home, provider):  # noqa: F811
    now = time.time()
    prefs.set_preference("executor", job_model_key("second"))
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    models = home.jobs.home / "models.yaml"
    models.write_text(models.read_text().split("  second:")[0])
    assert not prefs.preferences()["assistance"]["model"]["ready"]
    proc = subprocess.run([sys.executable, "-m", "agent.cli.jobs_worker", "--home", str(home.jobs.home),
                           "--run", run["id"]], cwd=ROOT, capture_output=True, text=True, timeout=35)
    assert proc.returncode == 1
    assert not provider.requests and home.jobs.run(run["id"])["state"] == "failed"


def test_same_message_reminder_and_preparation_have_separate_lifetimes(home):
    now = ts("2026-12-04 08:00")
    msg = home.record_message("personal", "十点面试，想先练一下常见问题", at=now-700)
    script = Script({"add": [addition(msg, what="面试")],
                     "help": dict(goal="准备面试", step="整理练习题", evidence=[msg])})
    result = run_plan(home, script, now=now)
    assert result["added"] == 1 and result["assistance"] == "ready" and len(script.requests) == 1
    feedback = home.record_message("personal", "练习题不用了", at=now+1)
    close_goal(home, now+2, feedback, reason="declined")
    fire_due(home.jobs, now+3)
    assert not home.jobs.jobs()
    [item] = home.list_items(now+3)["open"]
    assert item["what"] == "面试" and item["state"] == "open"


@pytest.mark.parametrize("count", [59, 60, 100])
def test_due_goal_pins_only_its_own_original_beyond_discovery_window(home, count):
    now = ts("2026-12-04 10:00")
    source = home.record_message("personal", "下周一复查校招岗位", at=now-800)
    idea = {"action": "track", "goal": "决定校招方向", "step": "筛选岗位", "evidence": [source],
            "recheck": "2026-12-07 09:00"}
    assert run_plan(home, Script({"help": idea}), now=now)["assistance"] == "tracked"
    for n in range(count):
        home.record_message("personal", f"闲聊 {n}", at=now+n)
    while home.cursor() < count+1:
        assert run_plan(home, Script({}), now=now+900)["outcome"] == "ok"
    def prepare():
        data = script.requests[0][0]["assistance"]
        [goal] = data["goals"]
        assert goal["due"] and [m["id"] for m in data["original_messages"]] == [source]
        return {"help": dict(idea, action="prepare", goal_id=goal["id"], recheck=None)}
    script = Script(prepare)
    later = ts("2026-12-07 09:00")
    assert run_plan(FollowupStore(home.jobs.home), script, now=later)["assistance"] == "ready"
    assert claim(home, later)


def test_waiting_attempt_beyond_twenty_preserves_deadline_and_original(home):
    now = ts("2026-12-04 10:00")
    first = {"goal": "选方向", "step": "筛选岗位", "recheck": "2026-12-05 11:00"}
    assert propose(home, now, **first)["assistance"] == "waiting"
    for n in range(20):
        assert propose(home, now+n+1, goal=f"另一个目标 {n}", step=f"候选项 {n}")["assistance"] == "ready"
    later = ts("2026-12-05 11:00")
    script = Script({"help":dict(first, evidence=[1], recheck=None)})
    assert run_plan(home, script, now=later)["assistance"] == "ready"
    data = script.requests[0][0]["assistance"]
    assert any(r["state"] == "waiting" and r["evidence"] == [1] for r in data["earlier_goals"])
    with home.jobs.connect() as db:
        assert not db.execute("SELECT 1 FROM assistance WHERE state='waiting'").fetchone()
