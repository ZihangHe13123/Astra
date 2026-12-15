"""Exercise the actual provider request, with scripted tool calls and summaries."""

import asyncio
import copy
import json

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.memory import MemoryStore
from agent.runtime.react import ReActAgent
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.plans import register_plan_tools
from agent.runtime.tools.registry import ToolRegistry
from test_compaction_prefix_replay import RecordingLLM
from test_conversation_branches import complete, prepare, select

OLD = "核对旧要求-v1"
GOAL = "改进数据处理"
STEPS = [
    {"text": "已检查输入", "status": "completed"},
    {"text": "修改逻辑-v2", "status": "in_progress"},
    {"text": "执行验收-v2", "status": "pending"},
]
PLAN = {"goal": GOAL, "steps": STEPS}
MARKER = "[SESSION PLAN"


def update(call_id, **plan):
    call = {"id": call_id, "name": "plan_update", "arguments": json.dumps(plan, ensure_ascii=False)}
    return {"type": "tool_calls", "content": "", "usage": None, "calls": [call]}


class PlanLLM(RecordingLLM):
    def __init__(self, summary, replies):
        super().__init__()
        self.summary = summary
        self.replies = iter(replies)

    async def chat_stream(self, messages, tools, **kwargs):
        self.streamed.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        yield next(self.replies, {"type": "done", "content": "稍后继续。", "usage": None})

    async def chat_limited(self, messages, tools=None, **kwargs):
        self.limited.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        return {"content": f"## Active Task\n{self.summary}\n\n## Completed Actions\n- Reviewed requirements."}


@pytest.fixture
def create(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENT_MEMORY_PATH", str(tmp_path / "memory.db"))

    def make(name="A", summary="Continue.", *replies):
        db = MemoryStore(tmp_path / "memory.db")
        registry = ToolRegistry()
        register_plan_tools(registry, db, session_id=lambda: agent.context.session_scope)
        llm = PlanLLM(summary, replies)
        agent = ReActAgent("agent", llm, registry, memory_store=db, system_prompt="Test agent.", max_iterations=6)
        agent.context.set_session(str(tmp_path / f"{name}.json"))
        return agent, db, llm

    return make


async def turn(agent, text="继续"):
    async for event in agent.reply_stream(Msg(content=[ContentBlock.text(text)])):
        assert event.get("type") != "error", event
        assert "_private_result" not in event
    return agent.llm.streamed[-1][0]


def plans(messages):
    return [json.loads(m["content"].splitlines()[1]) for m in messages
            if m["role"] == "user" and str(m["content"]).startswith(MARKER + " —")]


@pytest.mark.parametrize("routed", [True, False])
def test_working_notes_and_plan_share_one_read_per_turn(create, monkeypatch, routed):
    agent, db, _ = create()
    if not routed:
        agent.memory_router = None
    scope = agent.context.session_scope
    db.update_working(scope, "turn_notes", "preserve this note")
    db.replace_working_plan(scope, **PLAN)
    reads = []
    get_working = db.get_working

    def read(session):
        reads.append(session)
        return get_working(session)

    monkeypatch.setattr(db, "get_working", read)
    first = asyncio.run(turn(agent))
    assert reads == [scope]
    assert "preserve this note" in str(first) and plans(first) == [PLAN]
    db.clear_working(scope)
    second = asyncio.run(turn(agent))
    assert reads == [scope, scope]
    assert second[:len(first)] == first
    assert "expired" in second[-1]["content"]


def test_plan_receipt_survives_format_changes_and_reopen(create, monkeypatch):
    agent, _, _ = create("A", "Continue.", update("one", **PLAN))
    monkeypatch.setattr(agent, "_tool_result_context", lambda event: "已保存步骤\n\n" + event["tool_output"])
    messages = asyncio.run(turn(agent))
    assert any(m["role"] == "tool" and STEPS[1]["text"] in m["content"] for m in messages)
    assert not plans(messages)
    assert "_plan_receipt" not in str(messages) and "_private_result" not in str(messages)
    agent.context.save()
    fresh, _, _ = create()
    assert fresh.context.load()
    reopened = asyncio.run(turn(fresh))
    assert reopened[:len(messages)] == messages and not plans(reopened)
    # A compacted preview is no longer a complete receipt.
    tool = next(m for m in fresh.context.messages if m["role"] == "tool")
    tool["content"] = "Earlier result compacted"
    assert plans(asyncio.run(turn(fresh))) == [PLAN]


def test_pre_upgrade_receipt_does_not_require_a_new_snapshot(create, monkeypatch):
    agent, _, _ = create("A", "Continue.", update("old", **PLAN))
    monkeypatch.setattr(agent.context.plan_projection, "record", lambda message, plan: None)
    asyncio.run(turn(agent))
    agent.context.save()
    fresh, _, _ = create()
    assert fresh.context.load()
    assert not any("_plan_receipt" in m for m in fresh.context.messages)
    messages = asyncio.run(turn(fresh))
    assert not plans(messages)
    assert any(m["role"] == "tool" and STEPS[1]["text"] in m["content"] for m in messages)


def test_plan_write_and_unrelated_memory_read_need_no_extra_plan_lookup(create, monkeypatch):
    def memory(call_id, action):
        call = {"id": call_id, "name": "memory", "arguments": json.dumps({"action": action})}
        return {"type": "tool_calls", "content": "", "usage": None, "calls": [call]}

    agent, db, llm = create("A", "Continue.", update("new", **PLAN), memory("list", "list"),
                            memory("clear", "working_clear"))
    scope = agent.context.session_scope
    register_memory_tools(agent.tools, db, session_id=lambda: scope)
    reads = []
    get_working = db.get_working

    def read(session):
        reads.append(len(llm.streamed))
        return get_working(session)

    monkeypatch.setattr(db, "get_working", read)
    messages = asyncio.run(turn(agent))
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["new", "list", "clear"]
    assert not plans(llm.streamed[2][0]) and "No active plan" in messages[-1]["content"]
    # Initial context and the write preserving existing notes. The clear result is definitive.
    assert reads == [0, 1]


@pytest.mark.parametrize("summary", ["Continue the same task.", f"Next step: {OLD}"])
@pytest.mark.parametrize("trigger", ["normal", "manual", "auto"])
def test_latest_plan_survives_compaction_and_cold_reopen(create, summary, trigger):
    async def run():
        first = [{"text": OLD, "status": "in_progress"}, {"text": "调整上版代码", "status": "pending"}]
        agent, db, llm = create("A", summary, update("one", goal=GOAL, steps=first), update("two", **PLAN))
        before = await turn(agent, "请分阶段处理。")
        assert not plans(before)
        assert db.get_working(agent.context.session_scope) == PLAN
        assert any(m["role"] == "tool" and STEPS[1]["text"] in m["content"] for m in before)
        if trigger == "auto":
            llm.replies = iter([{"type": "done", "content": "intermediate result, " * 1950, "usage": None}])
        await turn(agent)
        if trigger == "manual":
            await agent.context.compress_if_needed(force=True)
        elif trigger == "auto":
            agent.context.max_prompt_tokens = 8000
        after = await turn(agent)
        assert bool(llm.limited) == (trigger != "normal")
        if llm.limited:
            assert STEPS[1]["text"] in str(llm.limited[0][0])
            assert "_plan_receipt" not in str(llm.limited)
            assert not any(m["role"] == "tool" and STEPS[1]["text"] in m["content"] for m in after)
        assert plans(after) == ([PLAN] if llm.limited else [])
        assert MARKER not in str(agent.context.messages)
        agent.context.save()
        other, _, _ = create("B")
        assert STEPS[1]["text"] not in str(await turn(other, "新对话"))
        reopened, _, _ = create()
        assert reopened.context.load()
        restored = await turn(reopened)
        assert plans(restored) == plans(after)
        assert STEPS[1]["text"] in str(restored)
        assert restored[:len(after)] == after

    asyncio.run(run())


@pytest.mark.parametrize("action", ["complete", "replace", "clear", "working_clear"])
def test_pause_update_and_recompact_never_restore_retired_plan(create, action):
    async def run():
        agent, db, llm = create()
        scope = agent.context.session_scope
        db.update_working(scope, "notes", "preserve")
        db.replace_working_plan(scope, **PLAN)
        paused = await turn(agent)
        assert plans(paused) == [PLAN]
        assert plans(await turn(agent)) == [PLAN]
        replacement = {"goal": "新项目", "steps": [
            {"text": "调查需求", "status": "in_progress"}, {"text": "写结论", "status": "pending"},
        ]}
        if action == "working_clear":
            db.clear_working(scope)
        else:
            change = {"complete": {"goal": GOAL, "steps": [dict(s, status="completed") for s in STEPS]},
                      "replace": replacement, "clear": {"goal": "", "steps": []}}[action]
            llm.replies = iter([update("change", **change)])
        changed = await turn(agent, "切换工作")
        assert changed[:len(paused)] == paused
        if action != "working_clear":
            assert db.get_working(scope)["notes"] == "preserve"
        assert bool(db.active_working_plan(scope)) == (action == "replace")
        await turn(agent)
        await agent.context.compress_if_needed(force=True)
        fresh = await turn(agent)
        assert STEPS[1]["text"] not in str(fresh)
        assert plans(fresh) == ([replacement] if action == "replace" else [])

    asyncio.run(run())


def test_external_clear_supersedes_visible_tool_result_without_editing_history(create):
    async def run():
        agent, db, _ = create("A", "Continue.", update("one", **PLAN))
        before = await turn(agent)
        db.clear_working_plan(agent.context.session_scope)
        after = await turn(agent)
        assert after[:len(before)] == before
        assert "No active plan" in after[-1]["content"]
        assert "No active plan" not in str(agent.context.messages)
        assert str(await turn(agent)).count("No active plan") == 1

    asyncio.run(run())


def test_branch_round_trip_does_not_inherit_another_heads_plan(create):
    async def run():
        agent, db, _ = create()
        db.replace_working_plan(agent.context.session_scope, **PLAN)
        await turn(agent, "改进数据处理")
        agent.context.save()
        branches = ConversationBranches(agent.context.session_path)
        prepared = prepare(branches, 1)
        main = branches.state()["groups"][0]["selected_version"]
        complete(branches, prepared)
        sibling, _, _ = create()
        assert sibling.context.load()
        assert sibling.context.session_scope != agent.context.session_scope
        assert STEPS[1]["text"] not in str(await turn(sibling))
        db.set_working_plan(sibling.context.session_scope, ["分支一", "分支二"], goal="独立工作")
        assert plans(await turn(sibling))[0]["goal"] == "独立工作"
        sibling.context.save()
        select(branches, prepared["group_id"], main)
        back, _, _ = create()
        assert back.context.load()
        restored = await turn(back)
        assert plans(restored) == [PLAN] and "分支一" not in str(restored)

    asyncio.run(run())
