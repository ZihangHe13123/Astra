"""Research through a real worker with a loopback model and search service, plus offline web transports."""

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from agent.cli import followup_preferences as prefs
from agent.cli.search_preferences import save_selected_search_provider
from agent.runtime.followups import suggestions
from agent.runtime.followups.preparation import result_text
from agent.runtime.followups.public_research import ACTIONS, PublicResearch, query
from agent.runtime.json_preferences import update_preferences
from agent.runtime.memory import MemoryStore
from agent.runtime.public_fetch import private_url_origins
from agent.runtime.tools import web
from test_followup_planner import NOW, Script, run_plan, ts
from test_followup_research_planner import research
from test_followup_storage import DAY, item_values
from test_persistent_jobs_worker import Handler
from test_proactive_assistance import claim, close_goal, deliver, home as home, propose, provider as provider, worker

SEARCH = {"action": "search_web", "query": "agent harness memory RSI", "category": "science"}
SUGGEST = {"action": "suggest", "summary": "比较两种记忆机制", "material": "可以先用同一组任务对照两种方法的召回率。", "missing": [],
           "sources": [1]}


def script_server(monkeypatch, provider, replies, on_search=None, *, final_reply=None):
    save_selected_search_provider("searxng")
    monkeypatch.setenv("SEARXNG_URL", f"http://127.0.0.1:{provider.server_port}")
    monkeypatch.setenv("NO_PROXY", "*")
    post, get = Handler.do_POST, Handler.do_GET
    provider.source_requests = []

    def model(handler):
        index = len(provider.requests)
        reply = replies[index] if index < len(replies) else {"action": "silent"}
        provider.reply = final_reply or json.dumps(reply)
        provider.tool_rounds = 0
        if isinstance(reply, dict) and reply["action"] in ACTIONS:
            provider.tool_rounds = index + 1
            provider.tool_call = (reply["action"], json.dumps({k: v for k, v in reply.items() if k != "action"}))
        post(handler)

    def search(handler):
        n = len(provider.source_requests) + 1
        provider.source_body = {"results": [{"title": f"Study {n}", "url": f"https://papers.test/{n}",
                                             "content": f"Public finding {n}"}]}
        if on_search:
            on_search()
        get(handler)

    monkeypatch.setattr(Handler, "do_POST", model)
    monkeypatch.setattr(Handler, "do_GET", search)


@pytest.mark.parametrize(("raw", "sent"), [
    ("Harness 2025-2026", "Harness 2025-2026"),
    ("RSI 2025 2026", "RSI 2025 2026"),
    ("记忆机制 2025–2026", "记忆机制 2025-2026"),
    ("2025—2026", "2025-2026"),
    ("MemGPT/Letta", "MemGPT Letta"),
    ("MemGPT / Letta?", "MemGPT Letta"),
    ("Mem0 & Letta", "Mem0 Letta"),
    ("what is an agent harness?", "what is an agent harness"),
    ("arXiv 2412.19437", "arXiv 2412.19437"),
    ("arXiv:2412.19437v2", "arXiv:2412.19437v2"),
])
def test_public_queries_survive_normalization(raw, sent):
    assert query(raw, []) == sent


@pytest.mark.parametrize("raw", [
    "https://private.test/path?a=b", "a@private.test & Letta", "./draft", "text ../private",
    "/Users/person", "C:/Users/person", ".ssh/config", "abc/private/doc", "private/.env",
    "RSI ＆ name＠example.com", "+65 2025 2026", "138 2025 2026", "2025-2026-1234", "api_key=abc",
    "agent 138/1234/5678", "agent 138&1234?5678", "下周三悄悄/去医院体检", "RSI\nharness",
])
def test_cleaning_cannot_turn_private_data_into_a_public_query(raw):
    assert not query(raw, ["下周三悄悄去医院体检"])


@pytest.mark.parametrize("native", [True, False])
def test_rejected_queries_are_never_sent_and_do_not_end_the_research(home, provider, monkeypatch, native):
    if not native:
        models = home.jobs.home / "models.yaml"
        models.write_text(models.read_text().replace("capabilities: [tools]", "capabilities: []"))
    prefs.set_preference("assistance-web", "on")
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    rejected = [dict(SEARCH, query=q) for q in ("name@example.com", "C:/Users/private", "我想决定校招先投哪几家 建议")]
    script_server(monkeypatch, provider, [*rejected, dict(SEARCH, query="MemGPT/Letta 2025–2026"), SUGGEST])
    result = worker(home, run)
    assert len(provider.requests) == 5 and not result["quiet"], result["detail"]
    assert "query_rejected" in str(provider.requests[3]["body"]["messages"][-1])
    assert bool(provider.requests[0]["body"].get("tools")) == native
    sent = [parse_qs(urlsplit(path).query)["q"][0] for path in provider.source_requests]
    assert sent == ["MemGPT Letta 2025-2026"]
    with home.jobs.connect() as db:
        assert db.execute("SELECT count(web_at) FROM assistance").fetchone()[0] == 1
    assert suggestions.listing(home.jobs.home)


@pytest.mark.parametrize("decision", ["none", "declined", "replace", "defer"])
def test_inflight_research_finishes_but_only_current_work_can_be_offered(home, provider, monkeypatch, decision):
    prefs.set_preference("assistance-web", "on")
    now = time.time()
    msg = home.record_message("personal", "研究 Harness 和 RSI", at=now-900)
    idea = {"goal": "比较记忆机制", "step": "整理实验结论", "evidence": [msg]}
    assert run_plan(home, Script({"help": idea}), now=now)["assistance"] == "ready"
    run = claim(home, now)
    with home.jobs.connect() as db:
        goal_id = db.execute("SELECT id FROM assistance_goals").fetchone()[0]
    text = {"none": "先别查了", "declined": "Harness 放一放", "replace": "改成只看综述",
            "defer": "明天再看"}[decision]

    def during_search():
        feedback = home.record_message("weixin", text, at=now+1)
        if decision == "none":
            return
        if decision == "declined":
            close_goal(home, now+2, feedback, reason="declined")
        else:
            from test_proactive_stops import tomorrow
            replacement = dict(idea, goal_id=goal_id, evidence=[msg, feedback])
            if decision == "replace":
                replacement["step"] = "比较综述"
            else:
                replacement["recheck"] = tomorrow(now)
            run_plan(home, Script({"help": replacement}), now=now+2)

    script_server(monkeypatch, provider, [SEARCH, SUGGEST], during_search)
    result = worker(home, run)
    assert result["state"] == "completed" and not result["quiet"]
    assert len(provider.requests) == 2 and len(provider.source_requests) == 1
    assert text not in json.dumps(provider.requests, ensure_ascii=False)
    assert bool(suggestions.listing(home.jobs.home)) == (decision == "none")
    with home.jobs.connect() as db:
        assert db.execute("SELECT count(web_at) FROM assistance").fetchone()[0] == 1
        assert db.execute("SELECT requests FROM assistance_events WHERE stage='preparation'").fetchone()[0] == 2
        state = db.execute("SELECT state FROM assistance WHERE job_id=?", (run["job_id"],)).fetchone()[0]
        assert state == ("suggested" if decision == "none" else "silent")
        if decision in ("replace", "defer"):
            assert db.execute("""SELECT a.state FROM assistance_goals g JOIN assistance a ON g.last_item=a.id
                                 WHERE g.id=?""", (goal_id,)).fetchone()[0] == (
                                     "ready" if decision == "replace" else "waiting")
    assert not home.jobs.pushes(run["id"])
    if decision == "defer":
        with home.jobs.connect() as db:
            deadline = db.execute("SELECT due FROM assistance WHERE state='waiting'").fetchone()[0]
        resume = Script({"help": dict(idea, goal_id=goal_id)})
        assert run_plan(home, resume, now=deadline)["assistance"] == "ready"
        assert claim(home, deadline)["id"] != run["id"]


@pytest.mark.parametrize("order", ["before", "writing", "after", "replace_while_writing"])
def test_change_and_delivery_use_commit_order(home, provider, monkeypatch, order):
    from agent.runtime.jobs import personal

    prefs.set_preference("assistance-web", "on")
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    script_server(monkeypatch, provider, [SEARCH, dict(SUGGEST, action="publish")])
    assert worker(home, run)["detail"] == "prepared"
    # The subprocess can take longer than the entire simulated delivery sequence.
    # Start that sequence after settlement has queued both notifications.
    now = time.time()
    assert {p["target"] for p in home.jobs.due_pushes(now=now) if p["run_id"] == run["id"]} == {"thread", "desktop"}
    replace = order == "replace_while_writing"
    msg = home.record_message("weixin", "改成只看本地岗位" if replace else "校招先别查了", at=now+1)
    if order == "before":
        close_goal(home, now+2, msg, reason="declined")
    elif order != "after":
        reserve = personal._reserve

        def during_write(store, push, at):
            action, body = reserve(store, push, at)
            if action == "write":
                with store.connect() as db:
                    assert db.execute("SELECT written FROM personal_receipts WHERE run_id=?", (run["id"],)).fetchone()[0] is None
                    goal = db.execute("SELECT id FROM assistance_goals").fetchone()[0]
                if replace:
                    help_ = dict(goal_id=goal, goal="校招", step="筛选本地岗位", evidence=[msg])
                    assert run_plan(home, Script({"help": help_}), now=at+1)["assistance"] == "ready"
                else:
                    close_goal(home, at+1, msg, reason="declined")
            return action, body

        monkeypatch.setattr(personal, "_reserve", during_write)
    messages, desktop = deliver(home, now+3)
    assert len(messages) == len(desktop) == int(order != "before")
    if order == "after":
        close_goal(home, now+4, msg, reason="declined")
    assert deliver(home, now+5) == ([], [])
    with home.jobs.connect() as db:
        assert db.execute("SELECT count(web_at) FROM assistance").fetchone()[0] == 1
        state = db.execute("SELECT state FROM assistance WHERE run_id=?", (run["id"],)).fetchone()[0]
        assert state == ("silent" if order == "before" else "sent")
        [goal] = db.execute("SELECT * FROM assistance_goals").fetchall()
        assert goal["state"] == ("open" if replace else "declined")
        if replace:
            current = db.execute("SELECT state,step FROM assistance WHERE id=?", (goal["last_item"],)).fetchone()
            assert tuple(current) == ("ready", "筛选本地岗位")


def test_six_runs_start_in_a_day_and_the_rest_wait_for_the_next(home):
    from agent.runtime.followups.assistance import RESEARCH_DAILY_LIMIT, dispatch, research_started

    prefs.set_preference("assistance-web", "on")
    now = ts("2026-12-04 10:00")

    def started():
        with home.jobs.connect() as db:
            return db.execute("SELECT count(*) FROM assistance WHERE started IS NOT NULL").fetchone()[0]

    def finish_started():
        with home.jobs.transaction() as db:
            db.execute("UPDATE assistance SET state='silent' WHERE state='preparing'")

    for index in range(RESEARCH_DAILY_LIMIT + 2):
        msg = home.record_message("personal", f"我想了解主题 {index}", at=now-600)
        plan = Script({"help": {"goal": f"了解主题 {index}", "step": f"研究方法 {index}", "evidence": [msg]}})
        assert run_plan(home, plan, now=now+index)["assistance"] == "ready"
        # Every run may go online. None is spent on material-only work because earlier ones searched.
        assert plan.requests[0][0]["assistance"]["public_research"]
        dispatch(home.jobs, now+index, paused=False)
        finish_started()
    assert started() == RESEARCH_DAILY_LIMIT == 6
    with home.jobs.transaction() as db:
        assert db.execute("SELECT count(*) FROM assistance WHERE state='ready'").fetchone()[0] == 2
        # A run that expires on the day it started still counts for that day.
        db.execute("UPDATE assistance SET expires=? WHERE started IS NOT NULL", (now+20,))
    dispatch(home.jobs, now+21, paused=False)
    with home.jobs.connect() as db:
        assert not started() and research_started(db, now+21) == RESEARCH_DAILY_LIMIT
    dispatch(home.jobs, now+DAY, paused=False)
    finish_started()
    dispatch(home.jobs, now+DAY+1, paused=False)
    assert started() == 2


def test_going_online_is_recorded_once_and_only_while_preparing(home):
    from agent.runtime.followups.assistance import reserve_web

    prefs.set_preference("assistance-web", "on")
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    with home.jobs.connect() as db:
        identity = db.execute("SELECT id FROM assistance").fetchone()[0]
    assert not reserve_web(home.jobs, identity, now)
    with home.jobs.transaction() as db:
        db.execute("UPDATE assistance SET state='preparing'")
    gate = Barrier(4)

    def reserve(_):
        gate.wait(timeout=10)
        return reserve_web(home.jobs, identity, now+4)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(reserve, range(4))) == 1
    prefs.set_preference("assistance-web", "off")
    with home.jobs.transaction() as db:
        db.execute("UPDATE assistance SET web_at=NULL")
    assert not reserve_web(home.jobs, identity, now+5)


def test_request_for_a_future_public_answer_cannot_also_start_a_second_investigation(home):
    prefs.set_preference("assistance-web", "on")
    msg = home.record_message("personal", "帮我盯一下下周新耳机公布的价格", at=NOW-900)
    candidate = {"goal": "了解新品价格", "step": "新耳机多少钱？", "evidence": [msg]}
    result = run_plan(home, Script({"add": [research(msg)], "help": candidate}), now=NOW)
    assert result["added"] == 1 and result["assistance"] == "covered"
    [watch] = home.list_items(NOW)["open"]
    assert watch["plan_how"] == "check" and watch["window_from"] < watch["window_to"]
    with home.jobs.connect() as db:
        assert not db.execute("SELECT 1 FROM assistance").fetchone()


def test_worker_keeps_authorized_evidence_on_every_round_but_only_searches_keywords(home, provider, monkeypatch):
    now = time.time()
    prefs.set_preference("assistance-web", "on")
    message = "我在研究 harness 的记忆机制和 RSI，希望能低成本复现"
    preference = "记忆机制比较时我优先考虑本地运行"
    report = "上次报告只比较过我手头的两份材料"
    memory, _ = MemoryStore(home.jobs.home / "memory.db").remember(kind="preference", summary=preference)
    msg = home.record_message("personal", message, at=now-1800)
    home.record_message("personal", "与研究无关的私事", at=now-1600)
    with home.jobs.transaction() as db:
        previous = home.add_item(db, {**item_values(now, msg), "kind": "followup", "what": "比较方法",
                                  "question": "召回率", "known": "", "window_from": now, "window_to": now+DAY,
                                  "plan_how": "check", "waiting": True, "urgent": False}, now-1800)
        db.execute("UPDATE followups SET last_report=?,last_report_at=? WHERE id=?", (report, now-900, previous))
        home.close_item(db, previous, "done", now-900)
    script = Script({"help": {"goal": "研究记忆机制", "step": "核对论文的复现成本", "evidence": [msg],
                              "memories": [memory.record_id], "report": previous}})
    assert run_plan(home, script, now=now)["assistance"] == "ready"
    assert script.requests[0][0]["assistance"]["public_research"]
    run = claim(home, now)
    assert (run["spec"]["max_iterations"], run["spec"]["timeout_seconds"]) == (15, 900)
    refine = dict(SEARCH, query="site:arxiv.org agent long term memory", page=2)
    script_server(monkeypatch, provider, [SEARCH, refine, dict(SUGGEST, sources=[2])])
    result = worker(home, run)
    assert result["detail"] == "suggest", result
    first, second, final = [r["body"] for r in provider.requests]
    assert {t["function"]["name"] for t in first["tools"]} == {"search_web", "web_extract"}
    assert first["tools"] == second["tools"] == final["tools"]
    for body in (first, second, final):
        original = json.dumps(body["messages"], ensure_ascii=False)
        assert all(v in original for v in (message, preference, report))
        assert "与研究无关的私事" not in original
    assert second["messages"][:-2] == first["messages"]
    assert final["messages"][:-2] == second["messages"]
    for n, body in enumerate((second, final), 1):
        call, result_msg = body["messages"][-2:]
        assert result_msg["role"] == "tool" and result_msg["tool_call_id"] == call["tool_calls"][0]["id"]
        assert f"Public finding {n}" in result_msg["content"]
    assert not (home.jobs.run_dir(run["id"]) / "session.json").exists()
    assert not (home.jobs.home / "personal.json").exists()
    sent = [parse_qs(urlsplit(path).query) for path in provider.source_requests]
    assert [x["q"][0] for x in sent] == [SEARCH["query"], refine["query"]]
    assert sent[0]["categories"] == ["science"] and sent[1]["pageno"] == ["2"]
    assert all(text not in str(sent) for text in (message, preference, report))
    [offer] = suggestions.listing(home.jobs.home)
    assert offer["unread"] and not home.jobs.pushes(run["id"])
    with home.jobs.connect() as db:
        material, = db.execute("SELECT material FROM assistance WHERE web_at IS NOT NULL").fetchone()
        assert "搜索摘要" in material and "https://papers.test/2" in material and "https://papers.test/1" not in material
        assert db.execute("SELECT requests FROM assistance_events WHERE stage='preparation'").fetchone()[0] == 3


def test_research_uses_one_daily_slot_and_reserves_the_fifteenth_round_for_an_answer(home, provider, monkeypatch):
    prefs.set_preference("assistance-web", "on")
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    def answer(body):
        last = str(body["messages"][-1]["content"])
        if "the blocker" in last or "JSON" not in last:
            return "I reached the tool limit. Here is a practical next step."
        return json.dumps(SUGGEST)

    script_server(monkeypatch, provider, [dict(SEARCH, query=f"agent memory paper {i}") for i in range(14)],
                  final_reply=answer)
    assert worker(home, run)["detail"] == "suggest"
    assert len(provider.requests) == 15 and len(provider.source_requests) == 14
    assert not provider.requests[-1]["body"].get("tools")
    assert "safety guard" not in str(provider.requests[-1]["body"]["messages"][-1])
    assert "remaining_model_turns" in str(provider.requests[1]["body"]["messages"][-1])
    with home.jobs.connect() as db:
        assert db.execute("SELECT count(web_at) FROM assistance").fetchone()[0] == 1


@pytest.mark.parametrize("prose", [False, True])
def test_repeated_call_stop_requests_json_and_drops_prose(home, provider, monkeypatch, prose):
    prefs.set_preference("assistance-web", "on")
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)

    def answer(body):
        last = str(body["messages"][-1]["content"])
        if (prose and "safety guard" in str(body["messages"])) or "JSON" not in last or "the blocker" in last:
            return "No further research is possible. Try again later."
        return json.dumps(SUGGEST)

    script_server(monkeypatch, provider, [SEARCH] * 15, final_reply=answer)
    result = worker(home, run)
    assert result["state"] == "completed" and bool(result["quiet"]) == prose, result["detail"]
    assert len(provider.requests) < 15 and not provider.requests[-1]["body"].get("tools")
    final = provider.requests[-1]["body"]["messages"]
    assert "safety guard" in str(final) and "the blocker" not in str(final)
    assert "JSON" in final[-1]["content"]
    assert len(provider.source_requests) == 1
    assert bool(suggestions.listing(home.jobs.home)) != prose


@pytest.mark.parametrize("output", ["no structured answer", '{"action":', '[]', 'null'])
def test_malformed_final_is_quiet_in_the_worker(home, provider, output):
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    provider.reply = output
    result = worker(home, run)
    assert (result["state"], result["detail"], result["quiet"]) == ("completed", "silent", True)
    assert not suggestions.listing(home.jobs.home) and not home.jobs.pushes(run["id"])


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize(("lost", "status"), [(1, 503), (2, 503), (1, None), (2, None)])
def test_a_request_without_an_answer_is_asked_again_once_and_never_passes_for_silence(
        home, provider, monkeypatch, native, lost, status):
    """Live: the third request of a comparison failed at once and the run ended as if it had nothing to say."""
    if not native and lost == 1:
        pytest.skip("only the tools lane asks again")
    if not native:
        models = home.jobs.home / "models.yaml"
        models.write_text(models.read_text().replace("capabilities: [tools]", "capabilities: []"))
    prefs.set_preference("assistance-web", "on")
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    script_server(monkeypatch, provider, [SEARCH] + [SUGGEST] * 4)
    post, seen = Handler.do_POST, []

    def flaky(handler):
        if not handler.path.endswith("/chat/completions"):
            post(handler)
            return
        seen.append(len(provider.requests))
        failing = len(provider.requests) == 1 and seen.count(1) <= lost
        if failing and status:
            handler.rfile.read(int(handler.headers["Content-Length"]))
            handler.send_response(status)
            handler.end_headers()
            return
        if failing:
            handler.rfile.read(int(handler.headers["Content-Length"]))
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            handler.wfile.write(b"data: [DONE]\n\n")
            return
        post(handler)

    monkeypatch.setattr(Handler, "do_POST", flaky)
    result = worker(home, run)
    if lost == 1:
        assert result["state"] == "completed" and result["detail"] == "suggest" and seen.count(1) == 2
        return
    assert result["state"] == "failed" and result["detail"] not in ("", "silent")
    assert not suggestions.listing(home.jobs.home) and not home.jobs.pushes(run["id"])
    if native:
        assert seen.count(1) == 2
        assert result["detail"] == "InternalServerError" if status else result["detail"].startswith("RequestFailed: ")
    with home.jobs.connect() as db:
        assert db.execute("SELECT state,reason FROM assistance").fetchone()[:] == ("silent", "failed")


def test_only_one_standalone_json_fence_is_accepted():
    from agent.runtime.followups.preparation import _reply

    raw = json.dumps(SUGGEST, ensure_ascii=False, indent=2)
    block = f"```json\n{raw}\n```"
    assert _reply(raw) == _reply(block) == _reply("  " + block.replace("\n", "\r\n") + "\n") == SUGGEST
    for unsafe in ("结果如下：" + raw, "结果如下：\n" + block, block + "\n再见", block + "\n" + block,
                   raw + raw, block.replace("json", "python"), "```json\n[]\n```", "```json\n{\n```"):
        assert not _reply(unsafe)


def test_offline_suggestion_is_not_told_that_research_just_finished(home, provider):
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    provider.reply = json.dumps({**SUGGEST, "sources": []})
    assert worker(home, run)["detail"] == "suggest"
    [sent] = provider.requests
    assert "Research is over" not in str(sent["body"]["messages"])
    assert not sent["body"].get("tools")


@pytest.mark.parametrize("reason", ["rounds", "full", "repeat", "hard"])
def test_inflight_final_survives_research_cutoff_once(home, provider, monkeypatch, reason):
    from agent.runtime.followups import preparation, research_chat
    from agent.runtime.llm import LLMClient, LLMConfig

    now = NOW
    monkeypatch.setattr(time, "time", lambda: now)
    prefs.set_preference("assistance-web", "on")
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    assert home.jobs.start(run["id"])
    if reason in ("rounds", "hard"):
        run["spec"]["max_iterations"] = 2
    if reason == "full":
        original = PublicResearch._search

        async def fill(self, action):
            result = await original(self, action)
            self.max_chars = len(json.dumps(self.sources, ensure_ascii=False))
            return result

        monkeypatch.setattr(PublicResearch, "_search", fill)

    requests = [SEARCH] * 15
    if reason == "full":
        requests[1] = dict(SEARCH, query="a different query")
    script_server(monkeypatch, provider, requests, final_reply=lambda _: json.dumps(SUGGEST))
    calls = []
    stream = LLMClient.chat_stream
    deadline = window = cutoff = None
    crossed = asyncio.Event()

    # Observe the supervisor's real timeout separately from the chat's work window.
    def capture_deadline(delay):
        nonlocal deadline
        deadline = asyncio.timeout(delay)
        return deadline

    monkeypatch.setattr(preparation, "asyncio", Mock(wraps=asyncio, timeout=capture_deadline))

    async def slow_final(self, messages, tools=None, *args, **kwargs):
        nonlocal now, window, cutoff
        loop = asyncio.get_running_loop()
        if tools and window is None:
            window = self.work_window
            cutoff = window.when()
            loop.call_at(cutoff, crossed.set)
        if not tools:
            calls.append(messages)
            # Synthesis disarms the work window. Advance past its original deadline
            # without rearming it or waiting for a wall-clock race.
            assert window is not None and self.work_window is window and window.when() is None
            assert loop.time() < cutoff < deadline.when()
            real_time = loop.time
            offset = cutoff - real_time() + 1
            monkeypatch.setattr(loop, "time", lambda: real_time() + offset)
            now += research_chat.work_seconds(run["spec"]["timeout_seconds"]) + 1
            await asyncio.wait_for(crossed.wait(), 5)
            if reason == "hard":
                deadline.reschedule(loop.time())
                await asyncio.wait_for(asyncio.Event().wait(), 5)
        async for event in stream(self, messages, tools, *args, **kwargs):
            yield event

    monkeypatch.setattr(LLMClient, "chat_stream", slow_final)
    route = prefs.executor().destination.entry
    config = LLMConfig(model=route.model_id, provider=route.profile.provider, base_url=route.base_url,
                       api_key="fixture", capabilities=frozenset({"tools"}), context_limit=8192, max_tokens=512)
    asyncio.run(preparation.prepare(home.jobs, run, config, route.key, home.jobs.home / "test-progress"))
    home.jobs.deliver_pending()
    result = home.jobs.run(run["id"])
    assert crossed.is_set() and not window.expired()
    assert deadline.expired() == (reason == "hard")
    assert len(calls) == 1 and "JSON" in calls[0][-1]["content"]
    assert ("safety guard" in str(calls[0])) == (reason == "repeat")
    assert ("context_full" in str(calls[0])) == (reason == "full")
    if reason == "hard":
        assert result["state"] == "completed" and result["detail"] == "silent" and result["quiet"]
        assert result["usage"]["requests"] == 2
        assert not suggestions.listing(home.jobs.home) and not home.jobs.pushes(run["id"])
        return
    assert result["detail"] == "suggest" and not result["quiet"], result["detail"]
    assert len(provider.source_requests) == 1
    assert len(provider.requests) == result["usage"]["requests"] <= run["spec"]["max_iterations"]
    assert len(suggestions.listing(home.jobs.home)) == 1


def test_worker_keeps_a_fenced_research_result(home, provider, monkeypatch):
    prefs.set_preference("assistance-web", "on")
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    script_server(monkeypatch, provider, [SEARCH], final_reply=lambda _: "```json\n" + json.dumps(SUGGEST) + "\n```")
    assert worker(home, run)["detail"] == "suggest"
    [offer] = suggestions.listing(home.jobs.home)
    assert offer["summary"] == SUGGEST["summary"] and len(provider.source_requests) == 1


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("revoke", [False, True])
def test_deadline_synthesizes_only_completed_sources_if_authorized(home, provider, monkeypatch, native, revoke):
    from agent.runtime.followups import preparation, research_chat
    from agent.runtime.followups.timing import local_zone
    from agent.runtime.llm import LLMConfig

    assert research_chat.work_seconds(900) == 810
    # Keep the planner, authorization checks and delivery on the same calendar clock.
    now = datetime(2026, 12, 4, 23, 59, 59, tzinfo=local_zone()).timestamp()
    monkeypatch.setattr(time, "time", lambda: now)
    prefs.set_preference("assistance-web", "on")
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    assert home.jobs.start(run["id"])
    script_server(monkeypatch, provider, [SEARCH, dict(SEARCH, query="second lookup"), SUGGEST])
    initial_search = PublicResearch._search
    cancelled = []

    # Expire only the research window when the second lookup stalls. The first
    # loopback request must not race a short timer on a slow machine.
    work_seconds = research_chat.work_seconds(run["spec"]["timeout_seconds"])
    window = None
    timeout = asyncio.timeout

    def capture_timeout(delay):
        nonlocal window
        timer = timeout(delay)
        if delay == work_seconds:
            window = timer
        return timer

    async def stall_second(research, action):
        nonlocal now
        if not research.sources:
            return await initial_search(research, action)
        assert window is not None
        now += work_seconds  # Cross midnight before synthesis and delivery.
        window.reschedule(asyncio.get_running_loop().time())
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
            if revoke:
                prefs.set_preference("assistance-web", "off")

    monkeypatch.setattr(asyncio, "timeout", capture_timeout)
    monkeypatch.setattr(PublicResearch, "_search", stall_second)
    route = prefs.executor().destination.entry
    config = LLMConfig(model=route.model_id, provider=route.profile.provider, base_url=route.base_url,
                       api_key="fixture", capabilities=frozenset({"tools"}) if native else frozenset(),
                       context_limit=8192, max_tokens=512)

    async def execute():
        await asyncio.wait_for(preparation.prepare(home.jobs, run, config, route.key,
                                                  home.jobs.home / "test-progress"), 6)

    asyncio.run(execute())
    home.jobs.deliver_pending()
    result = home.jobs.run(run["id"])
    assert window is not None and window.expired()
    assert cancelled == [True] and len(provider.source_requests) == 1
    assert result["state"] == "completed" and bool(result["quiet"]) == revoke, result["detail"]
    assert len(provider.requests) == (2 if revoke else 3)
    if not revoke:
        final = provider.requests[-1]["body"]
        assert not final.get("tools") and "Public finding 1" in str(final["messages"])
        assert "JSON" in str(final["messages"]) and result["detail"] == "suggest"
    assert bool(suggestions.listing(home.jobs.home)) != revoke


def test_source_limits_apply_to_schemas_and_actual_requests(tmp_path, monkeypatch):
    session = PublicResearch({"messages": ["论文对照"]}, str(tmp_path), lambda: "", lambda: True, 1_000_000)
    tools = session.conversation_tools()
    search_args = tools.get("search_web").parameters["properties"]
    assert search_args["max_results"]["maximum"] == 8
    assert set(search_args["category"]["enum"]) == {"general", "news", "science"}
    assert tools.get("web_extract").parameters["properties"]["max_chars"]["maximum"] == 15000
    urls = [f"https://test{i}.example/paper" for i in range(10)]
    search = AsyncMock(return_value="\n".join(f"[{i}] Paper\n    URL: {url}" for i, url in enumerate(urls, 1)))
    extract = AsyncMock(return_value=json.dumps({"results": [{"content": "字" * 50000} for _ in range(5)]}))
    monkeypatch.setattr(session.registry.get("search_web"), "fn", search)
    monkeypatch.setattr(session.registry.get("web_extract"), "fn", extract)

    async def scenario():
        for category in ("it", "images", "social media"):
            assert await session.step(dict(SEARCH, category=category)) == "invalid"
        search.assert_not_awaited()
        assert await session.step(dict(SEARCH, max_results=50)) == "results"
        assert search.await_args.kwargs["max_results"] == 8 and len(session.sources) == 8
        assert await session.step(dict(action="web_extract", sources=[1], max_chars=50000)) == "read"
        assert extract.await_args.kwargs["max_chars"] == 15000
        assert len(session.sources[0]["text"]) == 15000
        extract.return_value = json.dumps({"results": [{"content": '"\n' * 25000} for _ in range(5)]})
        assert await session.step(dict(action="web_extract", sources=[2, 3, 4, 5, 6], max_chars=50000)) == "read"
        assert session.max_chars == 64000 and len(json.dumps(session.sources, ensure_ascii=False)) <= 64000

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["off", "revoked", "paused", "tool_call", "budget"])
def test_revocation_or_untrusted_request_cannot_continue(home, provider, monkeypatch, change):
    if change != "off":
        prefs.set_preference("assistance-web", "on")
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    if change == "budget":
        # The loopback model accounts for 48 tokens. Stop before even the first web request.
        update_preferences(home.jobs.home / "settings.json", lambda settings: settings.update(
            usage_budget={"daily_tokens": 48}))

    def invalidate():
        if change == "revoked":
            prefs.set_preference("assistance-web", "off")
            prefs.set_preference("assistance-web", "on")
        elif change == "paused":
            from test_proactive_stops import pause_only
            pause_only(home)

    provider.try_write = change == "tool_call"
    script_server(monkeypatch, provider, [SEARCH, dict(SEARCH, query="other research"), SUGGEST], invalidate)
    result = worker(home, run)
    assert result["quiet"], result["detail"]
    assert len(provider.source_requests) == int(change in ("revoked", "paused"))
    with home.jobs.connect() as db:
        assert db.execute("SELECT count(web_at) FROM assistance").fetchone()[0] == len(provider.source_requests)
        if change == "paused":
            assert tuple(db.execute("SELECT state,reason,material FROM assistance").fetchone()) == (
                "silent", "stopped_in_chat", "")
            assert db.execute("SELECT requests FROM assistance_events WHERE stage='preparation'").fetchone()[0] == 1
    assert len(provider.requests) == 1
    assert not suggestions.listing(home.jobs.home) and not home.jobs.pushes(run["id"])
    assert provider.target.read_text(encoding="utf-8") == "ORIGINAL"


def mock_web(monkeypatch, answer):
    import socket

    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs.pop("proxy", None)
        return real_client(*args, transport=httpx.MockTransport(answer), **kwargs)

    def resolve(host, port, **kwargs):
        ip = "127.0.0.1" if host == "intranet.test" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(web.httpx, "AsyncClient", client)
    monkeypatch.setattr(web, "active_proxy_for_url", lambda url: None)
    monkeypatch.setattr(web, "resolve_exa_api_key", lambda: ("fake", "test"))
    monkeypatch.setenv("WEB_EXTRACT_PROVIDER", "http")
    monkeypatch.setenv("SEARXNG_URL", "https://search.test")
    monkeypatch.setenv("EXA_API_URL", "https://exa.test")
    monkeypatch.setattr("agent.cli.search_preferences.resolve_startup_search_provider", lambda: "auto")


def test_auto_search_selects_papers_reads_multiple_pages_and_follows_real_links(tmp_path, monkeypatch):
    requests = []
    reserve = Mock(return_value=True)
    landing = "https://papers.test/start"
    urls = [f"https://study{i}.test/paper" for i in range(1, 6)]
    direct = "https://papers.test/official"
    cache = tmp_path / "cache"
    monkeypatch.setenv("WEB_EXTRACT_CACHE_DIR", str(cache))

    def answer(request):
        if request.url.host == "exa.test":
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"results": [{"url": url, "title": "Paper", "text": "Abstract"}
                                                        for url in urls]})
        requests.append((request.headers["host"], request.url.path))
        body = '<html><p>Here is the original paper and its <a href="/official">official implementation</a>.</p>'
        return httpx.Response(200, stream=httpx.ByteStream((body + "public findings " * 1100 + "</html>").encode()))

    mock_web(monkeypatch, answer)
    session = PublicResearch({"messages": [f"我想查一下这套方法 {landing}。"]}, str(tmp_path),
                             lambda: "", reserve, 64000)

    async def scenario():
        # Start at a user-provided link, follow a relative link, then refine and read three later results.
        assert await session.step(dict(action="web_extract", urls=[landing])) == "read"
        assert direct in session.links
        assert await session.step(dict(action="web_extract", sources=[1])) == "duplicate"
        assert await session.step(dict(action="web_extract", urls=[direct])) == "read"
        assert await session.step(SEARCH) == "results"
        assert await session.step(SEARCH) == "duplicate"
        assert await session.step(dict(action="web_extract", sources=[7, 5, 6])) == "read"
        assert await session.step(dict(action="web_extract", sources=[3])) == "context_full"

    asyncio.run(scenario())
    reserve.assert_called_once()
    assert requests[:2] == [("papers.test", "/start"), ("papers.test", "/official")]
    assert requests[2]["category"] == "research paper" and requests[2]["query"] == SEARCH["query"]
    assert requests[3:] == [(f"study{i}.test", "/paper") for i in (5, 3, 4)]
    assert not cache.exists()
    assert len(session.sources[0]["text"]) > 2500 and not session.sources[2].get("text")
    data = {"public_sources": session.sources}
    result = result_text(dict(SUGGEST, sources=[7, 3]), data)
    assert "原文 7" in result and urls[-1] in result and "搜索摘要 3" in result and urls[0] in result
    answer = dict(SUGGEST)
    del answer["sources"]
    assert landing in result_text(answer, data) and urls[0] not in result_text(answer, data)
    for ids in ([True], ["1"], [0], [9], [], None):
        assert not result_text(dict(SUGGEST, sources=ids), data)
    assert not result_text(dict(SUGGEST, material="虚构一个来源 https://made-up.test"), data)


def test_public_only_blocks_unseen_links_and_private_redirect_even_with_foreground_grant(tmp_path, monkeypatch):
    seen = []

    def redirect(request):
        seen.append(request.headers["host"])
        return httpx.Response(302, headers={"location": "https://intranet.test/secret"})

    mock_web(monkeypatch, redirect)
    direct = "https://public.test/news"
    data = {"messages": [f"{direct} https://intranet.test/secret https://user:pass@example.org/a "
                         "https://files.test/doc?access_token=abc https://files.test/doc#access_token=def "
                         "https://127.0.0.1/private"]}
    reserve = Mock(return_value=True)
    session = PublicResearch(data, str(tmp_path), lambda: "", reserve, 64000)

    async def scenario():
        token = private_url_origins.set(frozenset({"https://intranet.test"}))
        try:
            for url in [*data["messages"][0].split()[2:], "https://invented.test", direct + "?q=private"]:
                assert await session.step(dict(action="web_extract", urls=[url])) == "invalid"
            reserve.assert_not_called()
            assert await session.step(dict(action="web_extract", urls=["https://intranet.test/secret"])) == "unavailable"
            assert not seen
            assert await session.step(dict(action="web_extract", urls=[direct])) == "unavailable"
            assert seen == ["public.test"] and not session.sources
        finally:
            private_url_origins.reset(token)

    asyncio.run(scenario())


@pytest.mark.parametrize("revoke", [False, True])
def test_auto_fallback_rechecks_authority_before_second_provider(tmp_path, monkeypatch, revoke):
    seen = []

    def answer(request):
        seen.append(request.url.host)
        if request.url.host == "exa.test":
            return httpx.Response(503)
        return httpx.Response(200, json={"results": [{"url": "https://public.test/a", "title": "A"}]})

    mock_web(monkeypatch, answer)
    reserve = Mock(return_value=True)
    session = PublicResearch({"messages": ["想找论文"]}, str(tmp_path),
                             lambda: "revoked" if revoke and seen else "", reserve, 64000)
    outcome = asyncio.run(session.step(SEARCH))
    assert seen == (["exa.test"] if revoke else ["exa.test", "search.test"])
    assert outcome == ("unavailable" if revoke else "results")
    reserve.assert_called_once()
