"""P2, with real local archives/receipts and an offline model fixture."""

import json
import os
import time
from datetime import datetime, time as day_time, timedelta
from pathlib import Path

import pytest

from agent.cli import followup_preferences as prefs
from agent.cli.jobs_commands import execute_jobs_command
from agent.runtime.context_index.workspace import resolve_workspace
from agent.runtime.followups import opportunities, projects, suggestion_archive, suggestions
from agent.runtime.followups.delivery import fire_due
from agent.runtime.followups.stats import stats
from agent.runtime.followups.store import DAY, FollowupStore
from agent.runtime.followups.timing import local_zone
from agent.runtime.jobs.personal import restored
from agent.runtime.learning_scope import learning_scope, scope_key
from agent.runtime.memory import MemoryStore
from agent.runtime.session_recall import SessionRecall
from agent.runtime.session_store import SessionStore
from agent.runtime.skill_provenance import AUTO_ORIGIN, learning_home
from agent.runtime.task_store import TaskStore
from test_followup_planner import Script, run_plan, ts
from test_proactive_assistance import (
    MATERIAL, SUMMARY, claim, close_goal, deliver, home as home, propose, provider as provider, worker,
)


@pytest.fixture
def archive(home, monkeypatch):
    for key, name in (("ASTRA_SESSION_RECALL_DB", "sessions.db"), ("AGENT_TASK_DB", "tasks.db"),
                      ("AGENT_SKILLS_PATH", "skills")):
        monkeypatch.setenv(key, str(home.jobs.home / name))
    folder = Path(os.environ["AGENT_SESSION_DIR"])
    folder.mkdir(exist_ok=True)
    recall = SessionRecall(home.jobs.home / "sessions.db")
    recall.init_db()

    def write(key, text, now, *, project=None, **extra):
        root = home.jobs.home / (project or key) / "same-name"
        root.mkdir(parents=True, exist_ok=True)
        workspace = resolve_workspace(root)
        sid = recall.get_or_create_session(key, workspace_root=workspace.root, workspace_key=workspace.key)
        recall.log_message(sid, "user", text, timestamp=now-10)
        session = SessionStore(folder / (key + ".json"))
        messages = session.load(readonly=True)["messages"] if session.exists else []
        messages.append({"role": "user", "content": text, "timestamp": now - 10, **extra})
        session.save({"messages": messages}, snapshot=True)
        return workspace, session

    yield write
    recall.close()


def project_planner(*, action="prepare", name="整理跨平台兼容性检查", goal_id=None):
    def response():
        packet = script.requests[-1][0]["assistance"]["project"]
        return {"help": dict(action=action, goal_id=goal_id, goal=name, step="列出可重复使用的检查清单",
                             evidence=[], project_evidence=[r["id"] for r in packet["sources"]])}
    script = Script(response)
    return script


def label_project(home, now, label="跨平台兼容性检查"):
    def response():
        project = script.requests[-1][0]["assistance"]["project"]
        assert not project["shared_theme"]
        return {"project_themes": {r["id"]: label for r in project["sources"] if r["kind"] == "message"}}
    script = Script(response)
    assert run_plan(home, script, now=now)["assistance"] == "no_candidate"
    return script.requests[0][0]["assistance"]["project"]


def close_project(home, now):
    def response():
        packet = script.requests[0][0]["assistance"]
        [goal] = packet["goals"]
        return {"stop_help": [dict(id=goal["id"], reason="done",
                                   project_evidence=[packet["project"]["sources"][0]["id"]])]}
    script = Script(response)
    assert run_plan(home, script, now=now)["outcome"] == "ok"


def make_offer(home, provider, now=None):
    now = time.time() if now is None else now
    assert propose(home, now)["assistance"] == "ready"
    provider.reply = json.dumps(dict(action="suggest", missing=[], summary=SUMMARY, material=MATERIAL))
    run = claim(home, now)
    result = worker(home, run)
    assert result["state"] == "completed" and result["detail"] == "suggest", result["detail"]
    assert not home.jobs.pushes(run["id"]) and not home.jobs.inbox()
    assert deliver(home) == ([], [])
    return run["id"]


def test_project_worker_cannot_accept_a_model_request_to_search(home, archive, provider):
    now = time.time()
    prefs.set_preference("assistance-web", "on")
    prefs.set_preference("assistance-projects", "on")
    archive("private", "团队的 Windows 跨平台验证卡住了", now)
    assert run_plan(home, project_planner(), now=now)["assistance"] == "ready"
    provider.reply = json.dumps({"action": "search_web", "query": "Windows compatibility"})
    run = claim(home, now)
    assert worker(home, run)["quiet"] and len(provider.requests) == 1
    with home.jobs.connect() as db:
        assert db.execute("SELECT web_at FROM assistance").fetchone()[0] is None


def test_shared_theme_without_personal_messages_or_private_details(home, archive, provider):
    now = time.time()
    archive("alpha", "甲方红宝石的 Windows 跨平台验证卡住了", now)
    archive("beta", "乙方蓝宝石的 macOS 跨平台验证怎么安排", now)
    assert not projects.collect(home.jobs.home, now)
    assert not opportunities.pending(home, now)
    _, err = execute_jobs_command(["followups", "assistance-projects", "on"], home=home.jobs.home)
    assert not err and prefs.projects_enabled()
    prefs.set_preference("assistance-web", "on")
    groups = projects.collect(home.jobs.home, now)
    assert len(groups) == 2
    assert opportunities.pending(home, now)
    first, second = label_project(home, now), label_project(home, now)
    assert first["scope"] != second["scope"]
    for packet in (first, second):
        assert ("蓝宝石" in str(packet)) != ("红宝石" in str(packet))
    script = project_planner()
    assert run_plan(home, script, now=now)["assistance"] == "ready"
    packet = script.requests[0][0]["assistance"]["project"]
    assert script.requests[0][0]["assistance"]["public_research"] is False
    assert packet["weekly"] and len({s["project"] for s in packet["sources"]}) == 2
    assert run_plan(home, script, now=now+1)["skipped"] == "no_new_messages"
    assert len(script.requests) == 1
    provider.reply = json.dumps(dict(action="suggest", missing=[], summary="跨平台检查清单", material="核对换行符、路径和编码，再分别验证安装与升级。"))
    run = claim(home, now)
    assert worker(home, run)["detail"] == "suggest"
    [request] = provider.requests
    content = json.loads(request["body"]["messages"][-1]["content"])
    assert content["public_research"] is False and content["shared_theme"] == "跨平台兼容性检查"
    assert not any(s in str((content, script.requests)) for s in ("红宝石", "蓝宝石", "same-name", "alpha", "beta"))
    [row] = suggestions.listing(home.jobs.home)
    assert row["source"] == "跨项目" and row["unread"]
    assert not home.jobs.inbox() and not home.jobs.pushes(run["id"])
    assert deliver(home) == ([], [])
    assert not (home.jobs.home / "personal.json").exists()
    for key in ("alpha", "beta"):
        path = Path(os.environ["AGENT_SESSION_DIR"]) / (key + ".json")
        assert [m["role"] for m in SessionStore(path).load(readonly=True)["messages"]] == ["user"]


def test_project_only_changes_and_metadata(home, archive):
    now = time.time()
    prefs.set_preference("assistance-projects", "on")
    text = "我在准备校招，需要梳理先投哪几家"
    workspace, session = archive("ordinary", text, now)
    archive("channel_weixin_person", "外部输入", now)
    archive("personal", "个人内容", now)
    archive("synthetic", "调度输入", now, metadata={"source": "scheduled_job"})
    archive("quoted", "> 引用", now)
    archive("import", "外部导入", now, provenance="imported")
    archive("private", "私有对话", now, metadata={"private": True})
    assert len(projects.collect(home.jobs.home, now)) == 1
    assert not projects.collect(home.jobs.home.parent, now)
    script = Script({})
    def check(kinds):
        assert opportunities.pending(home, now)
        assert run_plan(home, script, now=now)["assistance"] == "no_candidate"
        packet = script.requests[-1][0]["assistance"]["project"]
        assert {s["kind"] for s in packet["sources"]} == kinds
        assert not any(secret in str(packet) for secret in ("同名私有", "原始工具输出", "技能正文", "未审核", "外部输入", "个人内容"))
        assert run_plan(home, script, now=now+1)["skipped"] == "no_new_messages"

    check({"message"})
    memory = MemoryStore(home.jobs.home / "memory.db")
    for pid, scope, summary in (("p1", workspace.key, "第一批岗位本周开放"), ("p2", "/other/same-name", "同名私有")):
        memory.record_store.add(kind="page", content="未审核", metadata={
            "title": "校招", "summary": summary, "scope": "project", "workspace_key": scope, "page_type": "project",
            "page": {"id": pid, "version": 1, "current": [], "open": [], "history": []}, "citations": []})
    check({"message", "wiki"})
    tasks = TaskStore(home.jobs.home / "tasks.db")
    run = tasks.start_run("first", text, session_id=session.session_scope, source="desktop")
    tasks.finish_run(run["id"], "interrupted", "原始工具输出")
    check({"message", "wiki", "task"})
    tasks.set_goal(session.session_scope, "核对每一组岗位")
    check({"message", "wiki", "task", "goal"})
    root = learning_home(home.jobs.home / "skills")
    root.mkdir(exist_ok=True)
    record = {"origin": AUTO_ORIGIN, "digest": "rev1", "scope": scope_key(learning_scope(workspace.root)),
              "description": "技能正文"}
    (root / "index.json").write_text(json.dumps({"schema": 1, "skills": {"job-check": record}}))
    check({"message", "wiki", "task", "goal", "skill"})
    assert "job-check" in str(script.requests[-1])


@pytest.mark.parametrize("change", ["off", "withdraw", "solved", "running"])
def test_recheck_before_worker(home, archive, provider, change):
    now = time.time()
    prefs.set_preference("assistance-projects", "on")
    _, session = archive("project", "跨平台验证又遇到了问题", now)
    assert run_plan(home, project_planner(), now=now)["assistance"] == "ready"
    run = claim(home, now)
    if change == "off":
        prefs.set_preference("assistance-projects", "off")
        prefs.set_preference("assistance-projects", "on")
    elif change == "withdraw":
        session.save({"messages": []}, snapshot=True)
    elif change == "running":
        tasks = TaskStore(home.jobs.home / "tasks.db")
        tasks.start_run("ongoing", "跨平台验证又遇到了问题", session_id=session.session_scope, source="terminal")
    else:
        archive("project", "已经解决了", now+1)
        close_project(home, now+2)
    assert worker(home, run)["quiet"]
    assert not provider.requests and not home.jobs.pushes(run["id"])


def test_open_only_reads_that_material_and_ignore_is_not_adoption(home, provider):
    identity = make_offer(home, provider)
    path = home.jobs.home
    [row] = suggestions.listing(path)
    assert row["summary"] == SUMMARY and row["unread"] and "material" not in row
    home.record_message("personal", "顺便看看天气", at=time.time())
    assert suggestions.listing(path) == [row]
    for _ in range(2):
        result, error = execute_jobs_command(["followups", "suggestion-open", identity], home=path)
        assert not error and json.loads(result) == {"material": MATERIAL, "id": identity}
    assert not suggestions.listing(path)[0]["unread"]
    assert not (path / "personal.json").exists()
    suggestions.feedback(home.jobs, identity, "ignore", time.time())
    assert not suggestions.listing(path)
    report = stats(path, 1)["assistance"]
    assert report["published"] == 0
    events = {s["outcome"]: s["count"] for s in report["stages"] if s["stage"] == "suggestion"}
    assert events == {"offered": 1, "viewed": 1, "ignored": 1}
    with pytest.raises(ValueError):
        suggestions.reserve_selection(home.jobs, identity, time.time())


@pytest.mark.parametrize("opened", [True, False])
def test_promotion_preserves_id_read_count_and_notification(home, provider, opened):
    identity = make_offer(home, provider)
    now = time.time()
    if opened:
        suggestions.feedback(home.jobs, identity, "open", now)
    msg = home.record_message("personal", "校招今天就要截止了", at=now+1)
    script = Script({"help": dict(action="promote", goal="安排校招投递", step="确定投递顺序并草拟问题",
                                  evidence=[1, msg])})
    assert run_plan(home, script, now=now+2)["assistance"] == "promoted"
    assert not suggestions.listing(home.jobs.home)
    assert not suggestion_archive.listing(home.jobs.home)["items"]
    with pytest.raises(ValueError):
        suggestion_archive.delete(home.jobs, identity, now+2)
    messages, desktop = deliver(home, now+3)
    assert len(messages) == 1 and messages[0]["run_id"] == identity
    assert bool(messages[0].get("already_read")) == opened
    assert len(desktop) == int(not opened)
    assert restored(home.jobs, [identity]) == (set() if opened else {identity})
    assert deliver(home, now+4) == ([], [])
    [saved] = suggestion_archive.listing(home.jobs.home)["items"]
    assert saved["status"] == "已发送" and saved["id"] == identity
    assert suggestion_archive.detail(home.jobs.home, identity)["material"] == MATERIAL
    assert len(provider.requests) == 1


def test_explicit_review_survives_restart_without_an_extra_dreaming_request(home):
    now = ts("2026-12-14 10:00")
    msg = home.record_message("personal", "想整理校招投递顺序", at=now-900)
    script = Script({"help": dict(goal="校招", step="整理投递顺序", action="track", evidence=[msg],
                                  recheck="2026-12-15 10:00")})
    assert run_plan(home, script, now=now)["assistance"] == "tracked"
    assert not opportunities.pending(home, now+1)
    memory = MemoryStore(home.jobs.home / "memory.db")
    memory.record_store.set_meta("consolidation_through", "200")
    later = now + DAY
    script.result["help"]["action"] = "prepare"
    script.result["help"].pop("recheck")
    fresh = FollowupStore(home.jobs.home)
    assert opportunities.pending(fresh, later)
    assert run_plan(fresh, script, now=later)["assistance"] == "ready"
    assert script.requests[-1][0]["assistance"]["goals"][0]["due"]
    assert run_plan(fresh, script, now=later+1)["skipped"] == "no_new_messages"
    assert len(script.requests) == 2
    with fresh.jobs.connect() as db:
        assert db.execute("SELECT count(*) FROM assistance_goals").fetchone()[0] == 1


def test_promotion_keeps_original_material_sources_until_delivery(home, provider):
    now = time.time()
    memory = MemoryStore(home.jobs.home / "memory.db")
    record, _ = memory.remember(kind="preference", summary="校招优先本地岗位")
    assert propose(home, now, memories=[record.record_id])["assistance"] == "ready"
    provider.reply = json.dumps(dict(action="suggest", missing=[], summary=SUMMARY, material=MATERIAL))
    run = claim(home, now)
    assert worker(home, run)["detail"] == "suggest"
    msg = home.record_message("personal", "校招今天就要截止了", at=now+1)
    idea = dict(action="promote", goal="安排校招投递", step="确定投递顺序并草拟问题", evidence=[1, msg])
    assert run_plan(home, Script({"help": idea}), now=now+2)["assistance"] == "promoted"
    assert memory.forget_record(record.record_id)
    assert deliver(home, now+3) == ([], [])


def nearest(weekday, hour):
    """The local weekday and hour at most four days from the clock.
    The worker checks the offer against the real clock, which must stay inside the offer's lifetime."""
    zone = local_zone()
    today = datetime.fromtimestamp(time.time(), zone).date()
    day = today + timedelta(days=(weekday - today.weekday() + 3) % 7 - 3)
    return datetime.combine(day, day_time(hour), zone).timestamp()


@pytest.mark.parametrize("weekday,hour", [(5, 8), (5, 10), (6, 8), (4, 20)],
                         ids=["saturday-08", "saturday-10", "sunday-08", "friday-20"])
def test_weekend_is_the_first_saturday_nine_within_the_offer_lifetime(home, provider, weekday, hour):
    now = nearest(weekday, hour)
    ident = make_offer(home, provider, now)
    due = suggestions.feedback(home.jobs, ident, "weekend", now)["due"]
    zone = local_zone()
    local = datetime.fromtimestamp(due, zone)
    assert (local.weekday(), local.time()) == (5, day_time(9))
    assert datetime.combine(local.date() - timedelta(days=7), day_time(9), zone).timestamp() <= now < due
    with home.jobs.connect() as db:
        assert due < db.execute("SELECT expires FROM assistance WHERE run_id=?", (ident,)).fetchone()[0]
    fire_due(home.jobs, due)
    assert [r["id"] for r in suggestions.listing(home.jobs.home, now=due)] == [ident]


@pytest.mark.parametrize("solved", [True, False])
def test_weekend_feedback_and_solved_before_due(home, provider, solved):
    # One instant for the offer and the choice: a choice seconds after it may cross Saturday 09:00.
    now = time.time()
    ident = make_offer(home, provider, now)
    result = suggestions.feedback(home.jobs, ident, "weekend", now)
    assert now < result["due"] <= now + 7*DAY
    assert not suggestions.listing(home.jobs.home)
    if solved:
        msg = home.record_message("personal", "校招已经投完了", at=now+1)
        close_goal(home, now+2, msg)
    # Check at the due time itself: the next Saturday can be within a second of the material's expiry.
    for t in (result["due"]-1, result["due"]):
        fire_due(home.jobs, t)
        assert bool(suggestions.listing(home.jobs.home, now=t)) == (t >= result["due"] and not solved)
    assert not home.jobs.pushes(ident)


def test_explicit_decline_blocks_renamed_step_after_restart(home, provider):
    run_id = make_offer(home, provider)
    now = time.time()
    suggestions.feedback(home.jobs, run_id, "decline", now)
    home.record_message("personal", "最近还有什么新消息", at=now+1)
    with home.jobs.connect() as db:
        goal = db.execute("SELECT id FROM assistance_goals").fetchone()[0]
    script = Script({"help": dict(goal="改写校招计划", goal_id=goal, step="梳理岗位要求", evidence=[1])})
    assert run_plan(FollowupStore(home.jobs.home), script, now=now+2)["assistance"] == "declined"
    fire_due(home.jobs, now+3)
    assert not home.jobs.claim_due(now=now+3)
    with home.jobs.connect() as db:
        assert db.execute("SELECT material FROM assistance").fetchone()[0] == ""


def test_explicit_deferral_in_chat_does_not_apply_to_unrelated_updates(home, provider):
    ident = make_offer(home, provider)
    now = time.time()
    home.record_message("personal", "签证的事情已经解决了", at=now)
    fire_due(home.jobs, now+1)
    assert suggestions.listing(home.jobs.home)[0]["id"] == ident
    from test_proactive_stops import tomorrow
    msg = home.record_message("personal", "明天再说", at=now+2)
    with home.jobs.connect() as db:
        goal = db.execute("SELECT * FROM assistance_goals").fetchone()
    plan = dict(goal=goal["goal"], step=goal["step"], goal_id=goal["id"], evidence=[msg], recheck=tomorrow(now))
    assert run_plan(home, Script({"help":plan}), now=now+3)["assistance"] == "snoozed"
    fire_due(home.jobs, now+3)
    assert not suggestions.listing(home.jobs.home)
    with home.jobs.connect() as db:
        state, due = db.execute("SELECT state,due FROM assistance").fetchone()
        assert state == "snoozed" and due > now+3
    msg = home.record_message("personal", "以后不用跟这件事", at=now+4)
    close_goal(home, now+5, msg, reason="declined")
    fire_due(home.jobs, due+1)
    assert not suggestions.listing(home.jobs.home, now=due+1)
    with home.jobs.connect() as db:
        assert db.execute("SELECT state FROM assistance_goals").fetchone()[0] == "declined"


def test_receipt_recovers_selected_item_only_once(home, provider):
    ident = make_offer(home, provider)
    now = time.time()
    item = suggestions.reserve_selection(home.jobs, ident, now)
    assert item["material"] == SUMMARY+"\n\n"+MATERIAL
    with pytest.raises(ValueError):
        suggestions.reserve_selection(home.jobs, ident, now)
    suggestions.finish_selection(home.jobs, ident, now, False)
    assert suggestions.listing(home.jobs.home)[0]["id"] == ident
    suggestions.reserve_selection(home.jobs, ident, now)
    for _ in range(2):
        assert restored(home.jobs, [ident]) == set()
    assert not suggestions.listing(home.jobs.home)
    report = stats(home.jobs.home, 1)["assistance"]
    assert report["published"] == 0
    assert [row["count"] for row in report["stages"] if row["outcome"] == "adopted"] == [1]


def test_cooldown_keeps_useful_material_quiet_without_backlog(home, provider):
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    first = claim(home, now)
    worker(home, first)
    assert len(deliver(home, time.time())[0]) == 1
    now = time.time()
    assert propose(home, now, goal="核实签证", step="按日期梳理流程")["assistance"] == "ready"
    second = claim(home, now)
    worker(home, second)
    assert [row["id"] for row in suggestions.listing(home.jobs.home)] == [second["id"]]
    fire_due(home.jobs, now + DAY)
    assert not home.jobs.pushes(second["id"])
    assert deliver(home, now + DAY) == ([], [])


def test_weekly_review_only_for_accumulated_changes(home, archive):
    now = ts("2026-12-14 10:00")
    prefs.set_preference("assistance-projects", "on")
    archive("a", "整理 Windows 的路径和编码", now)
    archive("b", "梳理 macOS 的路径和编码", now)
    label_project(home, now)
    label_project(home, now)
    script = project_planner(action="track")
    assert run_plan(home, script, now=now)["assistance"] == "tracked"
    archive("a", "Windows 环境增加安装要求", now+300)
    label_project(home, now+300)
    assert run_plan(home, script, now=now+300)["assistance"] == "tracked"
    assert not script.requests[-1][0]["assistance"]["project"]["weekly"]
    later = now + 7*DAY
    memory = MemoryStore(home.jobs.home / "memory.db")
    memory.record_store.set_meta("consolidation_through", "201")
    assert run_plan(home, script, now=later)["assistance"] == "tracked"
    packet = script.requests[-1][0]["assistance"]
    assert packet["project"]["weekly"] and not packet["goals"][0]["due"]
    assert run_plan(home, script, now=later+1)["skipped"] == "no_new_messages"
    assert len(script.requests) == 3
    with home.jobs.connect() as db:
        assert db.execute("SELECT count(*) FROM assistance_goals").fetchone()[0] == 1
    assert run_plan(home, script, now=later+7*DAY)["skipped"] == "no_new_messages"
    assert len(script.requests) == 3


def test_project_suggestion_rechecks_selected_versions_on_open(home, archive, provider):
    now = time.time()
    prefs.set_preference("assistance-projects", "on")
    archive("archive", "安排下次跨平台验证", now)
    assert run_plan(home, project_planner(), now=now)["assistance"] == "ready"
    provider.reply = json.dumps(dict(action="suggest", missing=[], summary="验证顺序", material="分别检查路径、换行、权限，再做干净安装。"))
    run = claim(home, now)
    worker(home, run)
    assert suggestions.listing(home.jobs.home)
    prefs.set_preference("assistance-projects", "off")
    assert not suggestions.listing(home.jobs.home)
    prefs.set_preference("assistance-projects", "on")
    with pytest.raises(ValueError):
        suggestions.feedback(home.jobs, run["id"], "open", time.time())
    fire_due(home.jobs, time.time())
    with home.jobs.connect() as db:
        assert db.execute("SELECT material FROM assistance").fetchone()[0] == ""
        assert not db.execute("SELECT * FROM assistance_goals").fetchall()
    [saved] = suggestion_archive.listing(home.jobs.home)["items"]
    assert saved["source"] == "项目" and saved["summary"] == "验证顺序"
    assert suggestion_archive.detail(home.jobs.home, run["id"])["material"] == "分别检查路径、换行、权限，再做干净安装。"
    assert not home.jobs.pushes(run["id"])


def test_cannot_guess_a_project_anchor_or_mix_personal_input(home, archive):
    now = time.time()
    prefs.set_preference("assistance-projects", "on")
    archive("left", "跨平台验证", now)
    archive("right", "Windows 打包", now)
    msg = home.record_message("personal", "我同时也在准备毕业", at=now-700)
    def invalid():
        row = script.requests[-1][0]["assistance"]["project"]["sources"][0]
        return {"help": {"goal": "毕业", "step": "准备资料", "evidence": [msg], "project_evidence": [row["id"]]}}
    script = Script(invalid)
    assert run_plan(home, script, now=now)["assistance"] == "invalid_project"
    assert not home.jobs.jobs()
    archive("left", "跨平台回归测试", now+1)
    script.result = {"help": {"goal": "跨平台", "step": "扫描", "evidence": [], "project_evidence": ["unknown"]}}
    assert run_plan(home, script, now=now+1)["assistance"] == "invalid_project"
    packet = script.requests[-1][0]
    assert "我同时也在准备毕业" not in str(packet)
    assert not home.jobs.jobs()


def test_legacy_v11_upgrade_keeps_existing_preparation(home):
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    with home.jobs.transaction() as db:
        row = dict(db.execute("SELECT * FROM assistance").fetchone())
        for table in ("assistance_reviews", "assistance_suggestions", "assistance_goals"):
            db.execute("DROP TABLE " + table)
        db.execute("PRAGMA user_version=11")
    assert suggestions.listing(home.jobs.home) == []
    reopened = FollowupStore(home.jobs.home)
    with reopened.jobs.connect() as db:
        assert dict(db.execute("SELECT * FROM assistance").fetchone()) == row
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert claim(reopened, now)


def test_shared_review_leaves_other_scope_progress_pending(home, archive):
    now = time.time()
    prefs.set_preference("assistance-projects", "on")
    archive("left", "Windows 上的验证还有些问题", now)
    archive("right", "macOS 那边跨平台回归也没结束", now)
    archive("left", "红宝石的资助申请要准备哪些资料", now+1)
    def response():
        packet = scoped.requests[-1][0]["assistance"]["project"]
        [topic] = [r for r in packet["sources"] if "红宝石" not in r["text"]]
        return {"project_themes": {topic["id"]: "跨平台兼容性检查", "unknown": "红宝石"}}
    scoped = Script(response)
    for _ in range(2):
        assert run_plan(home, scoped, now=now+1)["assistance"] == "no_candidate"
    for packet, _ in scoped.requests:
        assert ("红宝石" in str(packet)) != ("macOS" in str(packet))
    shared = project_planner()
    assert opportunities.pending(home, now+2)
    assert run_plan(home, shared, now=now+2)["assistance"] == "ready"
    assert "红宝石" not in str(shared.requests)
    assert run_plan(home, shared, now=now+3)["skipped"] == "no_new_messages"


@pytest.mark.parametrize("label", [None, "未授权的项目名"])
def test_similar_words_are_not_shared_without_valid_planner_labels(home, archive, label):
    prefs.set_preference("assistance-projects", "on")
    now = time.time()
    archive("a", "Windows 环境配置", now)
    archive("b", "Windows 环境配置", now)
    label_project(home, now, label)
    label_project(home, now, label)
    assert run_plan(home, Script({}), now=now+1)["skipped"] == "no_new_messages"


def test_project_does_not_infer_completion_or_invalidate_on_unrelated_work(home, archive, provider):
    now = time.time()
    prefs.set_preference("assistance-projects", "on")
    original = "Windows 安装怎么才能不用再手动选路径？"
    archive("a", original, now)
    assert run_plan(home, project_planner(), now=now)["assistance"] == "ready"
    for i in range(13):
        archive("a", f"论文第 {i+1} 页已经完成了", now+i+1)
    archive("b", "论文已经完成了", now+14, project="a")
    followup = Script({})
    assert run_plan(home, followup, now=now+15)["outcome"] == "ok"
    [goal] = followup.requests[0][0]["assistance"]["goals"]
    assert goal["project_evidence"]
    run = claim(home, now+16)
    assert worker(home, run)["detail"] == "prepared"
    [request] = provider.requests
    assert original in str(request["body"]) and "论文" not in str(request["body"])
    assert len(deliver(home)[0]) == 1


def test_project_updates_merge_into_one_goal_and_isolated_worker_reads_original_session(home, archive, provider, monkeypatch):
    from agent.runtime.jobs.scheduler import worker_environment

    prefs.set_preference("assistance-projects", "on")
    now = time.time()
    archive("proj", "需要做 Windows 和 macOS 的兼容性检查", now)
    script = project_planner()
    assert run_plan(home, script, now=now)["assistance"] == "ready"
    archive("proj", "另外还有 Linux 换行符", now+1)
    assert run_plan(home, script, now=now+1)["assistance"] == "ready"
    with home.jobs.connect() as db:
        assert db.execute("SELECT count(*) FROM assistance_goals").fetchone()[0] == 1
        assert sorted(r[0] for r in db.execute("SELECT state FROM assistance")) == ["ready", "silent"]
    run = claim(home, now+1)
    original = os.environ["AGENT_SESSION_DIR"]
    provider.reply = json.dumps(dict(action="suggest", missing=[], summary="系统验证清单", material="先处理换行符，再逐一检查安装和启动。"))
    with monkeypatch.context() as child:
        for k, v in worker_environment(home.jobs, run).items():
            if os.getenv(k) != v:
                child.setenv(k, v)
        assert os.environ["AGENT_SESSION_DIR"] != original
        assert worker(home, run)["detail"] == "suggest"
    [request] = provider.requests
    assert "Linux" in request["body"]["messages"][-1]["content"]
    assert len(suggestions.listing(home.jobs.home)) == 1


def test_project_progress_after_snooze_cancels_followup(home, archive, provider):
    now = time.time()
    prefs.set_preference("assistance-projects", "on")
    archive("a", "跨平台验证又遇到了问题", now)
    assert run_plan(home, project_planner(), now=now)["assistance"] == "ready"
    run = claim(home, now)
    provider.reply = json.dumps(dict(action="suggest", missing=[], summary="检查路径", material="在两个平台上分别运行安装程序并核对环境变量。"))
    worker(home, run)
    due = suggestions.feedback(home.jobs, run["id"], "weekend", now)["due"]
    archive("a", "问题已经解决了", now+300)
    close_project(home, now+301)
    fire_due(home.jobs, now+301)
    fire_due(home.jobs, due)
    assert not suggestions.listing(home.jobs.home, now=due)
    assert not home.jobs.pushes(run["id"])
    with home.jobs.connect() as db:
        assert db.execute("SELECT material FROM assistance").fetchone()[0] == ""


def test_project_revocation_during_planning_cannot_commit_or_advance(home, archive):
    prefs.set_preference("assistance-projects", "on")
    now = time.time()
    archive("first", "我准备核对环境配置", now)
    def revoke():
        prefs.set_preference("assistance-projects", "off")
        prefs.set_preference("assistance-projects", "on")
        return {}
    assert run_plan(home, Script(revoke), now=now)["skipped"] == "permission_changed"
    assert run_plan(home, project_planner(), now=now+1)["assistance"] == "ready"


@pytest.mark.parametrize("detail", ["请发到 alice@example.org", "项目地址 https://example.org/demo",
                                    "项目路径 C:\\users\\demo", "以下是原文，内部团队正在筹划的新产品暂时不允许向外部公开"])
def test_executor_cannot_publish_identifiers_or_verbatim_private_excerpts(detail):
    from agent.runtime.followups.preparation import result_text
    data = {"project": [{"text": "内部团队正在筹划的新产品暂时不允许向外部公开"}]}
    reply = {"action": "suggest", "missing": [], "summary": "跨平台验证", "material": "检查文件名的大小写，并核对换行符。" + detail}
    assert result_text(reply, data) == ""


def test_no_project_plan_without_real_owner_or_with_running_task(home, archive):
    prefs.set_preference("assistance-projects", "on")
    now = time.time()
    text = "项目的跨平台检查要怎么做"
    _, session = archive("first", text, now)
    tasks = TaskStore(home.jobs.home / "tasks.db")
    tasks.start_run("ongoing", text, session_id=session.session_scope, source="terminal")
    def try_omitting_the_task():
        sources = script.requests[-1][0]["assistance"]["project"]["sources"]
        [message] = [r for r in sources if r["kind"] == "message"]
        return {"help": {"goal": "兼容性", "step": "做清单", "project_evidence": [message["id"]], "evidence": []}}
    script = Script(try_omitting_the_task)
    assert run_plan(home, script, now=now)["assistance"] == "invalid_project"
    assert not home.jobs.jobs()


@pytest.mark.parametrize("overnight", [False, True])
def test_promoted_suggestion_ages_from_promotion_not_original_run(home, provider, overnight):
    from agent.runtime.jobs.calendar import set_quiet_hours

    identity = make_offer(home, provider)
    now = time.time()
    if overnight:
        local = datetime.fromtimestamp(now, local_zone())
        set_quiet_hours(home.jobs.home, {"start": local.strftime("%H:%M"),
                                       "end": (local + timedelta(hours=13)).strftime("%H:%M")})
    with home.jobs.transaction() as db:
        db.execute("UPDATE runs SET created_at=?,finished_at=? WHERE id=?", (now - DAY, now - DAY + 1, identity))
    msg = home.record_message("personal", "校招今天就要截止了", at=now + 1)
    script = Script({"help": dict(action="promote", goal="安排校招投递", step="确定投递顺序并草拟问题",
                                  evidence=[1, msg])})
    assert run_plan(home, script, now=now + 2)["assistance"] == "promoted"
    delivery = now + 3 + (13 * 3600 if overnight else 0)
    messages, desktop = deliver(home, delivery)
    assert [message["run_id"] for message in messages] == [identity]
    assert len(desktop) == 1 and deliver(home, delivery + 1) == ([], [])
