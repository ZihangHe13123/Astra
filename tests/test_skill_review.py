"""Scoped, read-only skill review with real turn receipts and an isolated HTTP peer."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from agent.cli import memory_consolidation_preferences as prefs
from agent.cli.learning_commands import execute_learning_command
from agent.core.msg import ContentBlock, Msg
from agent.runtime.learning import LearningStore
from agent.runtime.react import ReActAgent
from agent.runtime.skill_learning import LearnedSkills
from agent.runtime.skill_review import Review
from agent.runtime.skill_review_idle import SkillReviewScheduler, choose
from agent.runtime.skills import SkillStore
from agent.runtime.task_store import TaskStore
from agent.runtime.tool_execution import ExecutionResult
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.runtime.tools.skills import register_skill_tools
from test_skill_curation import skill
from test_tool_disclosure import ScriptedLLM, calls
from wiki_p2_support import wiki_home as wiki_home

NAME = "check-report"
FEEDBACK = "摘要里怎么没有风险那部分？"
NOTE = "--brief 可能只输出部分小节。"
DS = "deepseek::deepseek-flash"


def command(h, *args, fail=False):
    answer, error = asyncio.run(execute_learning_command(h.learning, h.skills, ["background", *args], agent=h.agent))
    assert bool(error) == fail, error
    return answer or error


def agent_for(h, session):
    tools = ToolRegistry()
    register_skill_tools(tools, h.skills, learning_getter=lambda: h.learning)
    tools.register(ToolDef("execute_shell", "fixture", {"type": "object", "properties": {"command": {"type": "string"}}},
                           lambda command: ExecutionResult("PRIVATE_OUTPUT" if h.exit_code == 0 else "checker invalid argument",
                                                           {"exit_code": h.exit_code}), risk="read"))
    class Replay(ScriptedLLM):
        async def chat_stream(self, messages, tools, **kwargs):
            async for part in super().chat_stream(messages, tools):
                yield part

    llm = Replay([])
    llm.config = SimpleNamespace(model="test", capabilities=frozenset())
    agent = ReActAgent("fixture", llm, tools, task_store=h.tasks, skill_store=h.skills, memory_store=h.memory)
    agent._learning_store = h.learning
    agent.context.set_session(str(h.directory / (session + ".json")))
    agent.context.load()
    return agent


def turn(agent, user, *replies, request_id=None):
    key = request_id or uuid4().hex
    task = agent.task_store.start_run(key, user, session_id=agent.context.session_scope)["id"]
    agent.llm.replies = list(replies)
    msg = Msg(content=[ContentBlock.text(user)], id=key, metadata={"request_id": key, "task_id": task})
    asyncio.run(agent.reply(msg))
    agent.task_store.finish_run(task, "completed")
    return agent.task_store.get_task(task)


def source(h):
    return turn(h.agent, "summarize q3", calls(("read", "skill_view", {"name": NAME})),
                calls(("brief", "execute_shell", {"command": "checker --brief reports/q3.md"})))


def reply(h, notes=(NOTE,)):
    def handler(_, body):
        packet = json.loads(body["messages"][-1]["content"])
        return {"issues": [{"step": packet["calls"][0]["id"], "hypothesis": note} for note in notes]}
    h.handler = handler


@pytest.fixture
def case(wiki_home, monkeypatch):
    h = wiki_home
    monkeypatch.chdir(h.root)
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", "full")
    h.tasks = TaskStore(h.state / "tasks.db")
    h.learning = LearningStore(h.state / "learning.db")
    h.skills = SkillStore(h.state / "skills")
    h.learned = LearnedSkills(h.skills)
    h.learned.manage("create", NAME, content=skill(NAME, "Run checker --brief. Do not upload."))
    h.learned.manage("write_file", NAME, file_path="references/a.md", content="ATTACHMENT")
    h.exit_code = 0
    h.agent = agent_for(h, "alpha")
    h.book = Review(h.agent)
    h.new = lambda: SkillReviewScheduler(h.agent, clock=lambda: h.now, transport=httpx.MockTransport(h.transport))
    h.job = h.new()
    h.tick = lambda: asyncio.run(h.job.run_idle())
    h.flags = lambda: h.book.flags(h.book.rows().get(NAME, {}))
    reply(h)
    return h


def enable(h):
    prefs.save_consolidation_model(DS)
    command(h, "suggest")
    command(h, "allow", choose(h.book.state()).status.destination_id)


def view(h, agent=None):
    task = turn(agent or h.agent, "summarize q4", calls(("r", "skill_view", {"name": NAME})))
    step, = [s for s in task["steps"] if s["name"] == "skill_view"]
    assert step["status"] == "completed"
    return step["output"]


def test_late_feedback_and_two_sessions(case):
    h = case
    enable(h)
    before = h.learned._snapshot(NAME)
    original = source(h)
    h.tick()
    assert not h.sent and h.book.state()["watches"], (h.job.pause, h.book.state())
    turn(h.agent, FEEDBACK)
    h.tick()
    assert len(h.sent) == 1, (h.job.pause, h.book.state())
    assert "PRIVATE_OUTPUT" not in str(h.sent) and FEEDBACK in str(h.sent)
    flag, = h.flags()
    assert flag["source"]["read"] == next(s["id"] for s in original["steps"] if s["name"] == "skill_view")
    assert FEEDBACK not in json.dumps(flag, ensure_ascii=False)
    b = view(h, agent_for(h, "beta"))
    assert flag["id"] in b["_skill_read"]["issues"]
    assert "另一会话" in b["output"] and FEEDBACK not in b["output"] and "--brief" in b["output"]
    a = view(h)
    assert FEEDBACK in a["output"] and NOTE in a["output"]
    assert a["output"].index("模型维护") < a["output"].index("待核实") < a["output"].index("---")
    assert h.learned._snapshot(NAME) == before
    h.tick()
    assert len(h.sent) == 1


def invoke(h, run, op="view", **extra):
    tool = "skill_view" if op == "view" else "skill_manage"
    args = {"name": NAME, **extra}
    if tool == "skill_manage":
        args["action"] = op
    return asyncio.run(h.agent._execute_tool_call(calls((uuid4().hex, tool, args))["calls"][0], run))


def current_task(h):
    return h.tasks.start_run(uuid4().hex, "followup", session_id="alpha")["id"]


def create_flags(h, notes=(NOTE,)):
    enable(h)
    original = source(h)
    turn(h.agent, FEEDBACK)
    reply(h, notes)
    h.tick()
    assert len(h.flags()) == len(notes), (h.job.pause, h.book.state())
    return original


@pytest.mark.parametrize("fix_first", [True, False])
def test_two_flags_only_resolve_shown_id_in_either_order(case, fix_first):
    h = case
    create_flags(h, ("--brief 已移除。", NOTE))
    fake, real = [f["id"] for f in h.flags()]
    run = current_task(h)
    assert invoke(h, run, "resolve", note="还未展示", issue_id=fake)["error"]
    display = invoke(h, run)
    assert display["output"].count("待核实 · 后台复盘") == 2
    assert display["output"].count("本次任务用到") == 1
    assert invoke(h, run, "resolve", note="缺少编号")["error"]
    assert invoke(h, run, "resolve", issue_id="wrong", note="错误编号")["error"]

    def fix():
        assert not invoke(h, run, "patch", origin="auto", old_string="--brief", new_string="--summary")["error"]

    if fix_first:
        fix()
    before = h.learned._snapshot(NAME)
    response = invoke(h, run, "resolve", issue_id=fake, note="帮助仍有这个参数。")
    assert not response["error"], response["error"]
    assert h.learned._snapshot(NAME) == before
    assert [f["id"] for f in h.flags()] == [real]
    assert invoke(h, run, "resolve", note="仍然需要编号")["error"]
    if not fix_first:
        fix()
    assert "待核实" not in invoke(h, run)["output"]
    assert "Do not upload" in h.skills.view(NAME)
    assert h.book.rows()[NAME]["flags"][0]["conclusion"] == "帮助仍有这个参数。"
    h.tasks.finish_run(run, "completed")
    assert invoke(h, current_task(h), "resolve", issue_id=real, note="过期")["error"]


def test_resolved_flag_never_changes_files_or_replays_old_evidence(case):
    h = case
    create_flags(h)
    run = current_task(h)
    before = h.learned._snapshot(NAME)
    assert "待核实" not in invoke(h, run, file_path="references/a.md")["output"]
    assert invoke(h, run, "resolve", note="没有展示")["error"]
    assert "待核实" in invoke(h, run)["output"]
    assert not invoke(h, run, "resolve", note="只读检查确认包含所有小节。")["error"]
    assert "待核实" not in invoke(h, run)["output"]
    assert h.learned._snapshot(NAME) == before
    h.tick()
    assert len(h.sent) == 1 and not h.flags()


def test_idle_default_off_first_enable_and_foreground_fix(case):
    h = case
    h.exit_code = 2
    source(h)
    h.tick()
    assert not h.sent and not h.book.path.exists()
    enable(h)
    h.tick()
    assert not h.sent
    source(h)
    h.learned.manage("patch", NAME, old_string="--brief", new_string="--summary")
    h.tick()
    assert not h.sent
    source(h)
    h.tick()
    assert len(h.sent) == 1
    assert "checker invalid argument" in str(h.sent)
    assert h.flags()
    assert "无" in command(h)
    h.learned.manage("patch", NAME, old_string="--summary", new_string="--standard")
    h.tick()
    h.tick()
    assert "未展示即换版失效 1" in command(h)
    assert "待核实" not in view(h)["output"]


def test_model_selection_and_external_grant_are_independent_of_memory_and_wiki(case):
    from agent.runtime.skill_review_idle import model_key

    h = case
    assert "no_model" in command(h, "suggest")
    assert command(h, "on", fail=True)
    prefs.save_consolidation_model(DS)
    prefs.allow_consolidation_egress(choose(h.book.state()).status.destination_id)
    h.on()
    wiki = h.settings.read_bytes()
    h.exit_code = 2
    source(h)
    h.tick()
    assert h.job.pause == "consent_needed" and not h.sent
    command(h, "model", "local::other")
    assert model_key(h.book.state()) == "local::other"
    assert "跟随记忆整理" in command(h, "model", "default")
    assert model_key(h.book.state()) == DS
    command(h, "allow", choose(h.book.state()).status.destination_id)
    h.tick()
    assert len(h.sent) == 1 and h.flags()
    assert h.settings.read_bytes() == wiki
    prefs.save_consolidation_model("open::gpt-6.2-sol")
    assert choose(h.book.state()).status.reason == "consent_needed"
    assert command(h, "model", "missing", fail=True)
    prefs.save_consolidation_model("none")
    assert "no_model" in command(h)


@pytest.mark.parametrize("change", ["model", "revoke", "off", "learning", "edit"])
def test_outstanding_result_is_void_when_authority_or_version_changes(case, change):
    h = case
    enable(h)
    h.exit_code = 2
    source(h)
    original = h.handler

    def replace(req, body):
        if change == "model":
            prefs.save_consolidation_model("open::gpt-6.2-sol")
        elif change == "learning":
            h.learning.set_mode("off")
            h.learning.set_mode("review")
        elif change == "edit":
            h.learned.manage("patch", NAME, old_string="--brief", new_string="--summary")
        else:
            h.book.command([change])
            if change == "off":
                h.book.command(["suggest"])
        return original(req, body)
    h.handler = replace
    h.tick()
    assert len(h.sent) == 1 and not h.flags()
    assert h.book.state()["usage"]["requests"] == 1


def test_two_windows_claim_once_and_manual_resolution_is_independent(case):
    h = case
    enable(h)
    h.exit_code = 2
    source(h)
    original = h.handler

    async def overlap(req, body):
        from agent.runtime.skill_health import mark_problem, resolve_problem
        second = h.new()
        await second.run_idle()
        assert second.pause == "owned"
        manual = mark_problem(h.skills, NAME, "question")
        resolve_problem(h.skills, NAME, manual)
        return original(req, body)
    h.handler = overlap
    h.tick()
    assert h.flags() and len(h.sent) == 1
    h.tick()
    assert len(h.sent) == 1


@pytest.mark.parametrize("status", [429, 503, 502, 408, "timeout"])
def test_only_known_unsent_requests_are_retried(case, status):
    h = case
    enable(h)
    h.exit_code = 2
    source(h)

    def fail(*_):
        if status == "timeout":
            raise httpx.ReadTimeout("unknown")
        return httpx.Response(status)
    h.handler = fail
    h.tick()
    h.tick()
    assert len(h.sent) == 1
    usage = h.book.state()["usage"]
    assert usage["requests"] == 1
    if status in (429, 503):
        assert not usage.get("unknown") and usage["spent"] == 0
    reply(h)
    h.now += 1000
    h.tick()
    if status in (429, 503):
        assert len(h.sent) == 2 and h.flags()
        assert h.sent[0][1] == h.sent[1][1]
    else:
        assert len(h.sent) == 1 and not h.flags()
        assert h.book.state()["usage"]["unknown"]
        source(h)
        h.tick()
        assert len(h.sent) == 2 and h.flags()


def test_background_off_learning_pause_and_new_period(case):
    h = case
    enable(h)
    h.exit_code = 2
    h.learning.set_mode("off")
    source(h)
    h.tick()
    assert not h.sent
    h.learning.set_mode("review")
    h.tick()
    assert not h.sent and h.book.state()["mode"] == "suggest"
    source(h)
    h.tick()
    assert len(h.sent) == 1 and h.flags()
    h.learning.set_mode("off")
    assert "待核实" not in view(h)["output"]
    h.learning.set_mode("review")
    command(h, "off")
    assert "待核实" not in view(h)["output"]
    source(h)
    command(h, "suggest")
    h.tick()
    assert len(h.sent) == 1


@pytest.mark.parametrize("verify_first", [False, True])
def test_verification_never_reopens_a_closed_review_window(case, verify_first):
    h = case
    enable(h)
    h.exit_code = 2
    run = source(h)["id"]
    if verify_first:
        h.tasks.verify_completion(run, verifier="fixture")
    h.tick()
    h.exit_code = 0
    view(h)
    h.tick()
    assert all(w["anchor"]["run"] != run for w in h.book.state()["watches"])
    if not verify_first:
        h.tasks.verify_completion(run, verifier="fixture")
    asyncio.run(h.new().run_idle())
    assert len(h.sent) == h.book.state()["usage"]["requests"] == 1
    assert h.flags()[0]["source"]["run"] == run


def test_feedback_expires_from_task_completion_even_after_restart(case):
    h = case
    enable(h)
    source(h)
    h.now += 5 * 86400
    h.tick()
    assert len(h.book.state()["watches"]) == 1
    h.now += 3 * 86400
    turn(h.agent, FEEDBACK)
    asyncio.run(h.new().run_idle())
    assert not h.book.state()["watches"] and not h.sent


@pytest.mark.parametrize("failure", [True, False])
def test_steering_count_needs_a_failure_or_real_feedback(case, failure):
    h = case
    enable(h)
    key = uuid4().hex

    def steer(command):
        h.agent.queue_steering("PRIVATE_STEER", request_id=key)
        return ExecutionResult("failed" if failure else "ok", {"exit_code": 2 if failure else 0})

    h.agent.tools.get("execute_shell").fn = steer
    task = turn(h.agent, "summarize", calls(("read", "skill_view", {"name": NAME})),
                calls(("check", "execute_shell", {"command": "checker --brief"})), request_id=key)
    assert any(s["input"].get("user_steering") == 1 for s in task["steps"])
    h.tick()
    if not failure:
        assert not h.sent
        turn(h.agent, FEEDBACK)
        h.tick()
    packet, = h.sent
    assert json.loads(packet[1])["steering"] == 1 and "PRIVATE_STEER" not in packet[1]


def test_silent_late_feedback_without_another_task_and_no_idle_replay(case, monkeypatch):
    from agent.runtime.session_store import SessionStore
    h = case
    enable(h)
    source(h)
    h.tick()
    with monkeypatch.context() as patch:
        patch.setattr(SessionStore, "load", lambda *_a, **_kw: pytest.fail("unchanged session read"))
        h.tick()
    h.now += 6 * 86400
    h.agent.context.add_user("not real", provenance="session_wakeup")
    asyncio.run(h.agent.context.save_async())
    h.tick()
    assert not h.sent
    h.agent.context.add_user(FEEDBACK)
    asyncio.run(h.agent.context.save_async())
    h.tick()
    assert len(h.sent) == 1 and FEEDBACK in str(h.sent) and "not real" not in str(h.sent)
    h.tick()
    assert len(h.sent) == 1


def test_unrelated_reply_stops_at_second_and_reread_is_a_new_window(case):
    h = case
    enable(h)
    source(h)
    reply(h, ())
    turn(h.agent, "What's the weather?")
    turn(h.agent, "Tell me about lunch")
    turn(h.agent, "PRIVATE_THIRD")
    h.tick()
    assert not h.flags() and len(h.sent) == 1 and "PRIVATE_THIRD" not in str(h.sent)
    first = source(h)
    h.tick()
    second = source(h)
    turn(h.agent, FEEDBACK)
    reply(h)
    h.tick()
    h.tick()
    assert len(h.sent) == 2
    flag, = h.flags()
    assert flag["source"]["run"] == second["id"] != first["id"]


def test_memory_withdrawal_blocks_display_and_resolution(case):
    h = case
    create_flags(h)
    flag, = h.flags()
    run = current_task(h)
    assert "待核实" in invoke(h, run)["output"]
    rec, _ = h.memory.remember(kind="observation", summary="Test human feedback", source_session_id="alpha",
                               source_message_id=flag["proof"]["feedback"][0]["digest"])
    assert h.memory.record_store.forget(rec.record_id)
    assert "待核实" not in invoke(h, run)["output"]
    assert invoke(h, run, "resolve", issue_id=flag["id"], note="无权")["error"]
    h.learned.manage("patch", NAME, old_string="--brief", new_string="--summary")
    h.tick()
    assert "未展示即换版失效 0" in command(h)


def test_removed_source_or_nonowner_and_legacy_tool_snapshot(case, monkeypatch):
    h = case
    create_flags(h)
    original = h.agent._applied_tool_schemas
    monkeypatch.setattr(h.agent, "_applied_tool_schemas", lambda: [{"function": {
        "name": "skill_manage", "parameters": {"properties": {"action": {}}}}}])
    assert "/guidance refresh --now" in view(h)["output"]
    monkeypatch.setattr(h.agent, "_applied_tool_schemas", original)
    assert "待核实" not in view(h, agent_for(h, "channel_other"))["output"]
    with monkeypatch.context() as patch:
        patch.setenv("ASTRA_HOME", str(h.root / "other-home"))
        assert "待核实" not in view(h, agent_for(h, "other"))["output"]
    # Remove the actual source rather than changing the stored flag.
    from agent.runtime.session_store import SessionStore
    for path in SessionStore(h.directory / "alpha.json").related_paths():
        if path.is_file():
            path.unlink()
    assert "待核实" not in view(h, agent_for(h, "beta"))["output"]


def test_no_quotes_to_a_different_branch(case):
    from agent.runtime.conversation_branches import ConversationBranches

    h = case
    create_flags(h)
    branch = ConversationBranches(h.directory / "alpha.json")
    ref = branch.rewind_page("main")["prompts"][0]["source_ref"]
    alternate, revision = branch.create_prompt_fork(ref, branch_id="main", expected_revision=0)
    branch.select_head(alternate, branch_id="main", expected_revision=revision)
    assert "待核实" not in view(h, agent_for(h, "alpha"))["output"]
    assert "待核实" not in view(h, agent_for(h, "beta"))["output"]


def test_budgets_and_crash_do_not_charge_twice_or_require_manual_resolution(case, monkeypatch):
    from agent.runtime import skill_review_idle
    h = case
    enable(h)
    h.exit_code = 2
    source(h)
    command(h, "budget", "1")
    with monkeypatch.context() as patch:
        patch.setattr(skill_review_idle, "budget_exceeded", lambda: True)
        h.tick()
        assert h.job.pause == "usage_budget" and not h.sent
    h.tick()
    assert len(h.sent) == 1
    source(h)
    h.tick()
    assert len(h.sent) == 1 and h.job.pause == "daily_limit"
    h.now += 86400
    h.tick()
    assert len(h.sent) == 2
    h.book.update(lambda state: state.update(sending={"anchor": {}, "seen": []}))
    h.job = h.new()
    h.tick()
    assert h.job.pause == "outcome_unknown" and len(h.sent) == 2
    assert "sending" not in h.book.state() and h.book.state()["usage"]["unknown"]
    command(h, "budget", "4", "1.5")
    source(h)
    h.now += 1800
    h.tick()
    assert h.job.pause == "cost_unknown" and len(h.sent) == 2


def test_only_safe_operands_and_errors_leave_the_task(case):
    from agent.runtime.skill_review_evidence import excerpt, operation

    assert not excerpt("cat .astra/approvals.db")
    assert not excerpt("cat .env")
    assert len(excerpt("x" * 400)) == 300
    assert operation({"risk": "write", "name": "write_file", "input": {
        "path": "report.md", "content": "PRIVATE_WRITE"}}) == "report.md"
    for command_text in ("echo PRIVATE_WRITE > file", "cat .astra/settings.json", "python -c PRIVATE_WRITE",
                         "curl --data PRIVATE_WRITE"):
        assert not operation({"name": "execute_shell", "risk": "execute", "input": {"command": command_text}})
    h = case
    enable(h)
    h.exit_code = 2
    source(h)
    h.tick()
    packet = json.loads(h.sent[0][1])
    assert packet["calls"][0]["argument"] == "checker --brief reports/q3.md"
    assert "PRIVATE_OUTPUT" not in str(h.sent) and "Do not upload" not in str(h.sent)


def test_frontend_can_close_only_its_own_id_after_an_edit(case):
    h = case
    create_flags(h)
    old, = h.flags()
    run = current_task(h)
    assert old["id"] in invoke(h, run)["output"]
    assert not invoke(h, run, "patch", origin="auto", old_string="--brief", new_string="--new")["error"]
    source(h)
    turn(h.agent, FEEDBACK)
    h.tick()
    new = next(f for f in h.flags() if f["id"] != old["id"])
    assert invoke(h, run, "resolve", issue_id=new["id"], note="未展示")["error"]
    assert not invoke(h, run, "resolve", issue_id=old["id"], note="旧推测不成立")["error"]
    assert new["id"] in invoke(h, run)["output"]


def test_only_new_feedback_is_resent_and_real_user_provenance_is_accepted(case):
    h = case
    enable(h)
    source(h)
    reply(h, ())
    h.agent.context.add_user("FIRST_FEEDBACK", provenance="user")
    h.agent.context.add_assistant("Acknowledged")
    asyncio.run(h.agent.context.save_async())
    h.tick()
    assert len(h.sent) == 1 and "FIRST_FEEDBACK" in h.sent[0][1]
    h.agent.context.add_user("SECOND_FEEDBACK")
    asyncio.run(h.agent.context.save_async())
    h.tick()
    assert len(h.sent) == 2 and "FIRST_FEEDBACK" not in h.sent[1][1] and "SECOND_FEEDBACK" in h.sent[1][1]
    assert not h.book.state()["watches"]


def test_newer_model_unavailable_does_not_fall_back_to_other_providers(case):
    h = case
    enable(h)
    h.exit_code = 2
    source(h)
    h.entries.pop(0)
    h.tick()
    assert h.job.pause == "model_unavailable" and not h.sent
    assert "model_unavailable" in command(h)


def test_busy_before_request_and_cancellation_during_transport(case):
    h = case
    enable(h)
    h.exit_code = 2
    source(h)
    h.job.busy = True
    h.tick()
    assert not h.sent
    h.job.busy = False

    async def cancel():
        entered = asyncio.Event()
        async def blocked(*_):
            entered.set()
            await asyncio.Future()
        h.handler = blocked
        h.job.task = asyncio.create_task(h.job.run_idle())
        await asyncio.wait_for(entered.wait(), 3)
        await h.job.close()
    asyncio.run(cancel())
    assert h.book.state()["usage"]["requests"] == 1 and h.book.state()["usage"]["unknown"]
    h.now += 3600
    h.tick()
    assert len(h.sent) == 1


def test_real_backend_manages_modes_without_editing_the_catalog_or_using_a_model(tmp_path):
    from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend

    proc, _, seen, wait = _start_question_protocol_backend(tmp_path, 9, "review-controls", workdir=tmp_path,
        env_overrides={"ASTRA_TRUSTED_PROJECTS": str(tmp_path)})
    def send(cmd):
        proc.stdin.write(json.dumps({"type": "command", "cmd": cmd}) + "\n")
        proc.stdin.flush()
        return wait(lambda event: event["type"] == "tool_result" and event["name"] == "learn")
    try:
        wait(lambda e: e["type"] == "model_info")
        status = send("/learn background")
        assert "复盘 off" in status["output"], status
        assert "no_model" in send("/learn background suggest")["output"]
        assert "0/2" in send("/learn background budget 2 1.5")["output"]
        assert "suggest (paused)" in send("/learn mode off")["output"]
        assert "suggest" in send("/learn mode review")["output"]
        assert "复盘 auto" in send("/learn background auto")["output"]
        assert "复盘 off" in send("/learn background off")["output"]
        assert not any(e["type"] == "task_started" for e in seen)
    finally:
        _stop_protocol_backend(proc)


def test_unavailable_feedback_store_never_blocks_normal_reads(case):
    h = case
    create_flags(h)
    h.archive.write_bytes(b"unavailable archive")
    read = invoke(h, current_task(h))
    assert not read["error"]
    assert "--brief" in read["output"] and "待核实" not in read["output"]


def test_paused_before_send_keeps_the_evidence_and_budget(case, monkeypatch):
    from agent.runtime import skill_review_idle
    h = case
    enable(h)
    h.exit_code = 2
    source(h)
    real = skill_review_idle.review_http_client

    def foreground(*args, **kwargs):
        h.job.busy = True
        return real(*args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(skill_review_idle, "review_http_client", foreground)
        h.tick()
    assert not h.sent and not h.book.state()["usage"]["requests"]
    h.job.busy = False
    h.tick()
    assert len(h.sent) == 1 and len(h.flags()) == 1


def test_unsafe_feedback_cannot_block_the_next_independent_task(case):
    h = case
    enable(h)
    source(h)
    turn(h.agent, "WIKI_P2_SYNTHETIC fixture-key-value")
    h.agent = agent_for(h, "another")
    h.job = h.new()
    h.exit_code = 2
    source(h)
    h.tick()
    h.tick()
    assert len(h.sent) == 1 and "fixture-key-value" not in str(h.sent)
    assert h.flags()
