"""Automatic assistance through the worker, a loopback personal model and the durable thread writer."""

import asyncio
import copy
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.cli import followup_preferences as prefs
from agent.runtime.context import AgentContext
from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.followups import opening, suggestions
from agent.runtime.followups.store import FollowupStore
from agent.runtime.jobs.delivery import JobDelivery
from agent.runtime.jobs.personal import read, restored
from agent.runtime.jobs.thread import thread_recorder
from agent.runtime.llm import LLMClient, LLMConfig
from agent.runtime.persona import PersonaState
from agent.runtime.prompts import get_prompt_profile
from test_conversation_branches import complete, prepare
from test_followup_planner import Script, run_plan
from test_persistent_jobs_worker import Handler
from test_proactive_assistance import MATERIAL, SUMMARY, claim, close_goal, home as home, propose, provider as provider, worker
from test_proactive_research import SEARCH, SUGGEST, script_server
from test_proactive_suggestions import make_offer

INTRO = "你上次担心的是毕业月份，我把日期卡得最紧的那组挑出来了。"


def personal(home, provider, *, persona="lyra", recent="先看毕业时间", restore=False):
    context = AgentContext()
    context.set_session(str(home.jobs.home / "personal.json"))
    if restore:
        assert context.load()
    else:
        profile = get_prompt_profile(persona)
        state = PersonaState(persona_id=persona, definition_version=profile.version,
                             state_revision=3, active_mode=profile.active_mode)
        context.set_persona(state, profile.system_prompt(state))
        context.add_user(recent)
        context.get_prompt(standing_memory="优先考虑新加坡的岗位")
        context.add_assistant("好，我们按时间排。")
        context.save()
    llm = LLMClient(LLMConfig(model="personal-model", base_url=f"http://127.0.0.1:{provider.server_port}/v1",
                              api_key="local"))
    return SimpleNamespace(context=context, llm=llm, lock=asyncio.Lock(), busy=False)


def send(home, agent, now):
    messages, notifications = [], []
    delivery = JobDelivery(home.jobs, desktop=notifications.append, weixin=None,
                           thread=thread_recorder(agent, agent.lock, messages.append),
                           idle_personal=lambda: None if agent.busy or agent.lock.locked() else agent)
    asyncio.run(delivery.deliver_due(now=now))
    return messages, notifications


def model(monkeypatch, *, response=INTRO, during=None):
    calls = []

    def complete(handler):
        body = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
        calls.append(body)
        if during:
            during()
        handler.send_response(200 if response is not None else 503)
        handler.send_header("Content-Type", "application/json")
        handler.end_headers()
        payload = {"choices": [{"index": 0, "message": {"role": "assistant", "content": response},
                                "finish_reason": "stop"}]} if response is not None else {"error": "busy"}
        handler.wfile.write(json.dumps(payload).encode())

    monkeypatch.setattr(Handler, "do_POST", complete)
    return calls


@pytest.fixture
def prepared(home, provider):
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    assert worker(home, run)["detail"] == "prepared"
    assert len(provider.requests) == 1
    return run["id"]


@pytest.mark.parametrize(("persona", "recent"), [("lyra", "先看毕业月份"), ("lyra-weixin", "今天想看短版")])
def test_personal_prompt_and_one_persisted_answer(home, provider, prepared, monkeypatch, persona, recent):
    agent = personal(home, provider, persona=persona, recent=recent)
    context = agent.context
    before = copy.deepcopy(context.messages)
    prefix = context.get_prompt()
    projection = copy.deepcopy(context.memory_projection.state)
    calls = model(monkeypatch)
    now = time.time()
    messages, notices = send(home, agent, now)
    [call] = calls
    assert call["model"] == "personal-model" and not call.get("tools")
    assert call["messages"][:-1] == prefix
    assert persona in prefix[0]["content"] and recent in str(prefix) and "新加坡的岗位" in str(prefix)
    note = call["messages"][-1]
    assert note["role"] == "system" and opening.PROMPT in note["content"]
    assert json.loads(note["content"].splitlines()[-1])["调研成果"] == SUMMARY + "\n\n" + MATERIAL
    assert context.memory_projection.state == projection and context.messages[:-1] == before
    assert messages[0]["text"] == INTRO + "\n\n" + MATERIAL
    assert len(messages) == len(notices) == 1 and notices[0]["run_id"] == prepared
    assert context.messages[-1]["content"] == messages[0]["text"]
    assert context.messages[-1]["provenance"] == "followup:" + prepared
    assert context.messages[-1]["role"] == "assistant"
    read(home.jobs, prepared)
    reopened = FollowupStore(home.jobs.home)
    agent = personal(reopened, provider, restore=True)
    assert not restored(reopened.jobs, [prepared])
    assert send(reopened, agent, now+60) == ([], []) and len(calls) == 1
    assert len(agent.context.messages) == len(before)+1
    agent.context.add_user("第二组呢？")
    assert agent.context.get_prompt()[-2]["content"] == messages[0]["text"]
    assert opening.PROMPT not in str(agent.context.messages)


@pytest.mark.parametrize("failure", ["empty", "network", "denied", "budget", "disconnected"])
def test_unavailable_opening_falls_back_once(home, provider, prepared, monkeypatch, failure):
    agent = personal(home, provider)
    calls = model(monkeypatch, response=None if failure == "network" else "")
    if failure == "budget":
        monkeypatch.setattr(opening, "budget_exceeded", lambda: True)
    elif failure == "disconnected":
        agent.llm.config.connection_required = True
    elif failure == "denied":
        agent.llm.config.send_guard = lambda: "revoked"
    messages, notices = send(home, agent, time.time())
    assert messages[0]["text"] == SUMMARY + "\n\n" + MATERIAL and len(notices) == 1
    assert len(calls) == int(failure in ("network", "empty"))


@pytest.mark.parametrize("change", ["none", "new_turn", "persona", "model", "permission"])
def test_busy_retry_after_restart_reuses_only_matching_intro(home, provider, prepared, monkeypatch, change):
    agent = personal(home, provider)
    agent.busy = True
    now = time.time()
    observed = []

    def interrupt():
        with home.jobs.transaction() as db:
            observed.append((agent.lock.locked(), db.execute("SELECT opening FROM assistance").fetchone()[0],
                             db.execute("SELECT count(*) FROM personal_receipts").fetchone()[0]))
        agent.busy = True

    calls = model(monkeypatch, during=interrupt)
    assert send(home, agent, now) == ([], []) and not calls
    agent.busy = False
    assert send(home, agent, now+31) == ([], [])
    assert observed == [(False, "", 0)]
    reopened = FollowupStore(home.jobs.home)
    other = personal(reopened, provider, restore=True)
    if change == "new_turn":
        other.context.add_user("我已经调整了安排")
    elif change == "persona":
        other.context.set_system_prompt("这次简短回答")
    elif change == "model":
        other.llm.switch_model("new-model")
    elif change == "permission":
        other.llm.config.send_guard = lambda: "revoked"
    messages, notices = send(reopened, other, now+65)
    assert len(calls) == len(messages) == len(notices) == 1
    assert messages[0]["text"] == (INTRO if change == "none" else SUMMARY) + "\n\n" + MATERIAL


@pytest.mark.parametrize("change", ["closed", "revoked"])
def test_revalidate_after_generation(home, provider, prepared, monkeypatch, change):
    agent = personal(home, provider)
    now = time.time()

    def withdraw():
        if change == "closed":
            msg = home.record_message("personal", "已经投完了", at=now+1)
            close_goal(home, now+2, msg)
        else:
            prefs.set_preference("assistance", "off")

    calls = model(monkeypatch, during=withdraw)
    assert send(home, agent, now) == ([], []) and len(calls) == 1
    with home.jobs.connect() as db:
        assert db.execute("SELECT state FROM assistance").fetchone()[0] == "silent"
        assert not db.execute("SELECT * FROM personal_receipts").fetchall()


def test_read_suggestion_only_gets_an_intro_on_automatic_promotion(home, provider, monkeypatch):
    run_id = make_offer(home, provider)
    agent = personal(home, provider)
    calls = model(monkeypatch)
    now = time.time()
    assert send(home, agent, now) == ([], []) and not calls
    suggestions.feedback(home.jobs, run_id, "open", now)
    msg = home.record_message("personal", "校招今天就要截止了", at=now+1)
    idea = dict(action="promote", goal="安排校招投递", step="确定投递顺序并草拟问题", evidence=[1, msg])
    assert run_plan(home, Script({"help": idea}), now=now+2)["assistance"] == "promoted"
    messages, notices = send(home, agent, now+3)
    assert len(calls) == 1 and messages[0]["already_read"] and not notices
    assert messages[0]["text"] == INTRO + "\n\n" + MATERIAL
    assert not restored(home.jobs, [run_id])


def test_selected_branch_and_citations_without_research_replay(home, provider, monkeypatch):
    prefs.set_preference("assistance-web", "on")
    now = time.time()
    assert propose(home, now)["assistance"] == "ready"
    run = claim(home, now)
    script_server(monkeypatch, provider, [SEARCH, dict(SUGGEST, action="publish")])
    assert worker(home, run)["detail"] == "prepared"
    with home.jobs.connect() as db:
        material = db.execute("SELECT material FROM assistance").fetchone()[0]
    assert "https://papers.test/1" in material
    agent = personal(home, provider)
    branches = ConversationBranches(Path(agent.context.session_path))
    complete(branches, prepare(branches, 1), "当前分支要按研究方法排列")
    agent = personal(home, provider, restore=True)
    assert agent.context.branch_id != "main"
    calls = model(monkeypatch)
    messages, _ = send(home, agent, time.time())
    [call] = calls
    assert "当前分支要按研究方法排列" in str(call) and "好，我们按时间排。" not in str(call)
    assert SEARCH["query"] not in str(call) and "Public finding" not in str(call)
    assert len(provider.requests) == 2 and len(provider.source_requests) == 1
    assert messages[0]["text"] == INTRO + "\n\n" + material.partition("\n\n")[2]


def test_restart_after_claim_without_a_reply_uses_summary(home, provider, prepared, monkeypatch):
    now = time.time()
    with home.jobs.transaction() as db:
        db.execute("ALTER TABLE assistance DROP COLUMN opening")
        db.execute("ALTER TABLE assistance DROP COLUMN opening_context")
        db.execute("PRAGMA user_version=14")
    jobs = FollowupStore(home.jobs.home).jobs
    assert opening._claim(jobs, prepared, now)
    with jobs.connect() as db:
        assert not db.execute("SELECT 1 FROM personal_receipts").fetchone()
    fresh = FollowupStore(home.jobs.home)
    calls = model(monkeypatch)
    messages, _ = send(fresh, personal(fresh, provider), now+5)
    assert not calls and messages[0]["text"] == SUMMARY + "\n\n" + MATERIAL


@pytest.mark.parametrize("change", ["none", "before", "after_claim"])
def test_stop_before_opening_leaves_no_new_request(home, provider, prepared, monkeypatch, change):
    agent = personal(home, provider)
    calls = model(monkeypatch)
    original = opening._claim

    def gate(*args):
        result = original(*args)
        if change == "after_claim":
            assert result
            prefs.set_preference("off")
        return result

    monkeypatch.setattr(opening, "_claim", gate)
    if change == "before":
        prefs.set_preference("off")
    messages, notices = send(home, agent, time.time())
    if calls:
        assert MATERIAL.splitlines()[0] in json.dumps(calls, ensure_ascii=False)
    assert (len(calls), len(messages), len(notices)) == ((1, 1, 1) if change == "none" else (0, 0, 0))


@pytest.mark.parametrize("switch", ["off", "assistance", "research"])
def test_notification_respects_switch_after_message_written(home, prepared, switch):
    notices, saved = [], []

    async def write(push, title, text):
        saved.append(text)
        prefs.set_preference(switch, "off" if switch != "off" else "")
        return True

    delivery = JobDelivery(home.jobs, desktop=notices.append, weixin=None, thread=write)
    asyncio.run(delivery.deliver_due())
    assert len(saved) == 1
    assert len(notices) == int(switch == "research")
