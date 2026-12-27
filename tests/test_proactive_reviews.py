"""Measure planning requests and source reads through the ordinary follow-up entry points."""

import asyncio
import json
import time
from collections import Counter
from unittest.mock import Mock

import pytest

from agent.cli import followup_preferences as prefs
from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.followups import assistance, projects, suggestions
from agent.runtime.followups.planner import FollowupPlanner, planning_status
from agent.runtime.followups.store import DAY, FollowupStore
from agent.runtime.memory import MemoryStore
from agent.runtime.session_store import SessionStore
from test_followup_planner import NOW, Script, addition, run_plan, ts
from test_followup_research_planner import research
from test_proactive_assistance import (
    MATERIAL, SUMMARY, claim, deliver, home as home, propose, provider as provider, worker,
)
from test_proactive_suggestions import archive as archive


class PlannerModel(Script):
    def __init__(self, result):
        super().__init__(result)
        self.prompts = []

    async def chat_limited(self, messages, **kwargs):
        self.prompts.append(messages[0]["content"])
        return await super().chat_limited(messages, **kwargs)


@pytest.mark.parametrize("published", [False, True])
def test_seven_idle_days_do_not_plan_again_after_tracking_or_publication(home, provider, published):
    now = time.time()
    if published:
        assert propose(home, now)["assistance"] == "ready"
        assert worker(home, claim(home, now))["detail"] == "prepared"
        assert deliver(home)[0]
    else:
        assert propose(home, now, action="track")["assistance"] == "tracked"
    model = Script({})
    fresh = FollowupStore(home.jobs.home)
    memory = MemoryStore(home.jobs.home / "memory.db")
    for day in range(1, 8):
        memory.record_store.set_meta("consolidation_through", str(day))
        assert run_plan(fresh, model, now=now+day*DAY)["skipped"] == "no_new_messages"
    assert not model.requests
    with home.jobs.connect() as db:
        assert db.execute("SELECT state FROM assistance_goals").fetchone()[0] == "open"
    fresh.record_message("personal", "校招的报名条件有变", at=now+7*DAY)
    run_plan(fresh, model, now=now+7*DAY+1)
    assert len(model.requests) == 1 and model.requests[0][0]["assistance"]["goals"]


def test_due_review_is_consumed_once_and_only_receives_deduplication_details(home):
    msg = home.record_message("personal", "留意耳机价格。明早再整理投递方向。", at=NOW-900)
    home.jobs.add(kind="reminder", name="约面试", prompt="联系面试官", original_request="提醒",
                  next_at=NOW+2*DAY, workdir=home.jobs.home)
    plan = PlannerModel({"add": [research(msg)], "help": dict(goal="校招", step="整理方向", action="track",
                                                              evidence=[msg], recheck="2026-12-05 08:00")})
    assert run_plan(home, plan)["assistance"] == "tracked"
    assert run_plan(home, plan, now=NOW+DAY-1)["skipped"] == "no_new_messages"
    plan.result = {}
    assert run_plan(home, plan, now=NOW+DAY)["outcome"] == "ok"
    packet = plan.requests[-1][0]
    assert packet["assistance"]["goals"][0]["due"]
    assert packet["items"][0]["question"] == "新耳机多少钱？"
    assert packet["existing_jobs"][0]["name"] == "约面试"
    assert len(plan.prompts[1]) < len(plan.prompts[0]) and "event_at" not in plan.prompts[1]
    assert "plan" not in packet["items"][0]
    for day in range(2, 9):
        assert run_plan(home, plan, now=NOW+day*DAY)["skipped"] == "no_new_messages"
    assert len(plan.requests) == 2
    [item] = home.list_items(NOW+8*DAY)["open"]
    assert item["plan_how"] == "check" and item["window_to"] == ts("2026-12-11 23:59:59")


def test_unrelated_turn_cannot_start_a_tracked_step_before_its_deadline(home):
    msg = home.record_message("personal", "周一再看校招", at=NOW-900)
    idea = dict(goal="校招", step="核对岗位", evidence=[msg])
    assert run_plan(home, Script({"help": dict(idea, action="track", recheck="2026-12-07 09:00")}))["assistance"] == "tracked"
    home.record_message("personal", "昨晚有点冷", at=NOW+1)
    model = Script({"help": idea})
    run_plan(home, model, now=NOW+600)
    with home.jobs.connect() as db:
        assert not db.execute("SELECT 1 FROM assistance WHERE state='ready'").fetchone()
    [goal] = model.requests[0][0]["assistance"]["goals"]
    assert goal["recheck"].startswith("2026-12-07 09:00")
    model.result["help"]["goal_id"] = goal["id"]
    assert run_plan(home, model, now=ts("2026-12-07 09:00"))["assistance"] == "ready"


def test_due_and_latest_steps_both_remain_actionable_among_many_undated_goals(home):
    # Fill the bounded goal view within the daily planning allowance.
    assert propose(home, NOW-1, action="track", goal="查看截止时间",
                   recheck="2026-12-08 08:00")["assistance"] == "tracked"
    for n in range(60):
        at = NOW + (n // 20) * DAY + n
        assert propose(home, at, action="track", goal=f"备选方向 {n}")["assistance"] == "tracked"
    now = NOW + 3 * DAY
    assert propose(home, now, goal="面试准备", step="准备练习题")["assistance"] == "ready"
    msg = home.record_message("personal", "练习题不用准备了", at=now+1)

    def decline():
        goals = script.requests[-1][0]["assistance"]["goals"]
        target = next(g for g in goals if g["goal"] == "面试准备")
        return {"stop_help": [{"id": target["id"], "reason": "declined", "evidence": [msg]}]}

    script = Script(decline)
    assert run_plan(home, script, now=now+2)["outcome"] == "ok"
    with home.jobs.connect() as db:
        assert db.execute("SELECT state FROM assistance").fetchone()[0] == "silent"

    def review():
        goals = script.requests[-1][0]["assistance"]["goals"]
        [due] = [g for g in goals if g["due"]]
        return {"help": dict(goal_id=due["id"], goal=due["goal"], step=due["step"], evidence=due["evidence"])}

    script = Script(review)
    assert run_plan(home, script, now=NOW+4*DAY)["assistance"] == "ready"


def test_planner_can_explicitly_set_a_later_review_when_due(home):
    msg = home.record_message("personal", "暂缓筛选岗位", at=NOW-900)
    idea = dict(goal="校招", step="核对岗位", evidence=[msg])
    assert run_plan(home, Script({"help": dict(idea, recheck="2026-12-05 08:00")}))["assistance"] == "waiting"
    with home.jobs.connect() as db:
        goal = db.execute("SELECT id FROM assistance_goals").fetchone()[0]
    plan = Script({"help": dict(idea, goal_id=goal, recheck="2026-12-07 09:00")})
    assert run_plan(home, plan, now=NOW+DAY)["assistance"] == "waiting"
    plan.result = {"help": dict(idea, goal_id=goal)}
    assert run_plan(home, plan, now=ts("2026-12-07 09:00"))["assistance"] == "ready"
    assert run_plan(home, plan, now=NOW+4*DAY)["skipped"] == "no_new_messages"


def test_explicit_new_request_can_resume_the_same_waiting_step_now(home):
    msg = home.record_message("personal", "周一再整理", at=NOW-900)
    idea = dict(goal="校招", step="整理岗位", evidence=[msg])
    assert run_plan(home, Script({"help": dict(idea, recheck="2026-12-07 09:00")}))["assistance"] == "waiting"
    with home.jobs.connect() as db:
        goal_id = db.execute("SELECT id FROM assistance_goals").fetchone()[0]
    new = home.record_message("personal", "改成现在就整理吧", at=NOW+1)
    resume = Script({"help": dict(idea, goal_id=goal_id, evidence=[new])})
    assert run_plan(home, resume, now=NOW+2)["assistance"] == "ready"
    assert run_plan(home, resume, now=ts("2026-12-07 09:00"))["skipped"] == "no_new_messages"


def test_project_scan_does_not_swallow_a_personal_memory_change(home, archive):
    prefs.set_preference("assistance-projects", "on")
    assert propose(home, NOW, action="track")["assistance"] == "tracked"
    memory = MemoryStore(home.jobs.home / "memory.db")
    record, _ = memory.remember(kind="preference", summary="校招优先新加坡岗位")
    memory.record_store.set_meta("consolidation_through", "10")
    archive("project", "验证跨平台安装", NOW+10)
    model = Script({})
    run_plan(home, model, now=NOW+10)
    packet = model.requests[0][0]["assistance"]
    assert packet["project"] and record.record_id in packet["memories"]
    assert run_plan(home, model, now=NOW+11)["skipped"] == "no_new_messages"


def test_eight_projects_are_read_once_and_kept_separate(home, archive, monkeypatch):
    prefs.set_preference("assistance-projects", "on")
    for n in range(8):
        archive(f"repo-{n}", f"请核对第 {n} 份文档", NOW)
    loads = Counter()
    load = SessionStore.load

    def counted(session, *args, **kwargs):
        loads[session.session_scope] += 1
        return load(session, *args, **kwargs)

    monkeypatch.setattr(SessionStore, "load", counted)
    collect = Mock(wraps=projects.collect)
    monkeypatch.setattr(projects, "collect", collect)
    model = Script({})
    for n in range(8):
        assert run_plan(home, model, now=NOW+n)["outcome"] == "ok"
    assert run_plan(home, model, now=NOW+8)["skipped"] == "no_new_messages"
    assert collect.call_count == 1 and len(loads) == 8 and sum(loads.values()) == 8
    packets = [p["assistance"]["project"] for p, _ in model.requests]
    assert len(packets) == len({p["scope"] for p in packets}) == 8
    assert all(len(p["sources"]) == 1 for p in packets)
    assert {p["sources"][0]["text"] for p in packets} == {f"请核对第 {n} 份文档" for n in range(8)}


def test_switching_branch_drops_unreviewed_project_sources(home, archive):
    prefs.set_preference("assistance-projects", "on")
    branches = {}
    for n in range(2):
        text = f"第 {n} 份原始需求"
        _, session = archive(f"repo-{n}", text, NOW)
        tree = ConversationBranches(session.logical_path)
        page = tree.rewind_page("main")
        fork, rev = tree.create_prompt_fork(page["prompts"][0]["source_ref"], branch_id="main",
                                           expected_revision=page["revision"])
        branches[text] = (tree, fork, rev)
    model = Script({})
    run_plan(home, model, now=NOW)
    [seen] = model.requests[0][0]["assistance"]["project"]["sources"]
    del branches[seen["text"]]
    [(tree, fork, rev)] = branches.values()
    tree.select_head(fork, branch_id="main", expected_revision=rev)
    for delay in (1, 2):
        assert run_plan(home, model, now=NOW+delay)["skipped"] == "no_new_messages"
    assert len(model.requests) == 1


def test_removed_project_anchor_does_not_keep_waking_an_unrelated_conversation(home, archive):
    prefs.set_preference("assistance-projects", "on")
    _, session = archive("project", "复查安装包", NOW)
    archive("other", "撰写文档", NOW, project="project")

    def wait():
        sources = model.requests[0][0]["assistance"]["project"]["sources"]
        original = next(row for row in sources if row["text"] == "复查安装包")
        return {"help": dict(goal="复查安装包", step="核对版本", project_evidence=[original["id"]],
                             evidence=[], recheck="2026-12-05 08:00")}

    model = Script(wait)
    assert run_plan(home, model)["assistance"] == "waiting"
    session.save({"messages": []}, snapshot=True)
    model.result = {}
    assert run_plan(home, model, now=NOW+DAY)["outcome"] == "ok"
    assert "复查安装包" not in str(model.requests[-1])
    assert run_plan(home, model, now=NOW+DAY+1)["skipped"] == "no_new_messages"


def test_project_quota_leaves_room_for_an_interview(home, archive):
    prefs.set_preference("assistance-projects", "on")
    for n in range(24):
        archive(f"repo-{n}", f"第 {n} 个项目的需求", NOW)
    model = Script({})

    async def run():
        planner = FollowupPlanner(home, route=lambda: (model, "fixture", lambda: ""), clock=lambda: NOW)
        for _ in range(24):
            planner.request_now()
            await planner.tick(False)
            if planner.task:
                await planner.task
        assert len(model.requests) == planning_status(home, NOW)["attempts_today"] == 23
        msg = home.record_message("personal", "今天十点面试", at=NOW-900)
        model.result = {"add": [addition(msg, what="面试")]}
        planner.request_now()
        await planner.tick(False)
        await planner.task
        assert len(model.requests) == planning_status(home, NOW)["attempts_today"] == 24

    asyncio.run(run())
    [interview] = home.list_items(NOW)["open"]
    assert interview["what"] == "面试" and interview["event_at"] == ts("2026-12-04 10:00")
    home.record_message("personal", "再加一条", at=NOW)
    assert run_plan(home, model)["skipped"] == "daily_limit" and len(model.requests) == 24


def test_suggestions_share_evidence_checks_only_within_a_listing(home, provider, monkeypatch):
    now = time.time()
    store = MemoryStore(home.jobs.home / "memory.db")
    record, _ = store.remember(kind="preference", summary="校招优先本地岗位")
    msg = home.record_message("personal", "帮我整理校招投递顺序和练习题", at=now-900)
    provider.reply = json.dumps(dict(action="suggest", missing=[], summary=SUMMARY, material=MATERIAL))
    for n, step in enumerate(("整理校招投递顺序", "整理校招练习题")):
        if n:
            home.record_message("weixin", "还想练面试", at=now)
        idea = dict(goal=step, step=step, evidence=[msg], memories=[record.record_id])
        assert run_plan(home, Script({"help": idea}), now=now+n)["assistance"] == "ready"
        assert worker(home, claim(home, now+n))["detail"] == "suggest"

    lookup = Mock(wraps=assistance.memory)
    executor = Mock(wraps=prefs.executor)
    monkeypatch.setattr(assistance, "memory", lookup)
    monkeypatch.setattr(prefs, "executor", executor)
    rows = suggestions.listing(home.jobs.home)
    assert len(rows) == 2 and lookup.call_count == 1
    suggestions.feedback(home.jobs, rows[0]["id"], "open", now+2)
    assert lookup.call_count == 2
    # Material that is ready needs no model, so a list never asks about the executor.
    assert not executor.call_count
    prefs.set_preference("assistance", "off")
    with pytest.raises(ValueError):
        suggestions.feedback(home.jobs, rows[1]["id"], "open", now+3)
