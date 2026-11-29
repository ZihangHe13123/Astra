"""Memory approval boundaries through the real backend and temporary stores."""

import asyncio

import pytest

from agent.runtime.memory import MemoryStore
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.policy import PolicyRule, ToolPolicy
from agent.runtime.tools.registry import ToolRegistry
from test_auto_review import _call, _poll, _send
from test_auto_trial import _trial


_TIERS = ("manual", "auto", "yolo")


def _memory_call(action, call_id="candidate", **args):
    return _call("memory", id=call_id, action=action, **args)


def _start(run, tier):
    if tier == "yolo":
        assert run.command("/yolo on")["tier"] == "yolo"
    else:
        assert run.startup["tier"] == tier
    run.start()


def _human_card(run, kind, call_id="candidate"):
    card = run.card_or_result(call_id)
    assert card["type"] == "tool_approval_request"
    assert card["human_only"] is True
    assert card["choices"] == ["once", "deny"]
    assert card["kind"] == kind
    assert card["yolo_bypass_allowed"] is False
    return card


def _add_saved_memory(store, *, summary="用户喜欢绿茶", content="用户下午喜欢喝绿茶。", **scope):
    record, created = store.remember(kind="preference", summary=summary, content=content, **scope)
    assert created
    return record


@pytest.mark.parametrize("tier", _TIERS)
def test_forget_needs_a_person_in_every_tier(tmp_path, tier):
    store = MemoryStore(tmp_path / "memory.db")
    first = _add_saved_memory(store)
    second = _add_saved_memory(store, summary="用户的阅读习惯", content="用户每周会读一本书。")
    calls = [
        _memory_call("forget", "first", memory_id=first.record_id),
        _memory_call("forget", "second", memory_id=second.record_id),
    ]
    with _trial(tmp_path, tier=tier, policy="permissive", calls=calls) as run:
        _start(run, tier)
        card = _human_card(run, "memory_forget", "first")
        assert card["target"] == first.content
        assert card["scope"] == "全局记忆"
        assert card["arguments"] == {"action": "forget", "memory_id": first.record_id}
        assert store.record_store.get(first.record_id).status == "active"
        run.vote(card, "once")
        assert not run.result("first")["code"]
        assert store.record_store.get(first.record_id).status == "forgotten"

        card = _human_card(run, "memory_forget", "second")
        run.vote(card, "deny")
        assert run.result("second")["code"] == "approval_denied"
        assert store.record_store.get(second.record_id).status == "active"
        assert run.decisions() == [("approved", "once", "gui"), ("denied", "deny", "gui")]
        assert run.server.posts == []


@pytest.mark.parametrize("tier", _TIERS)
def test_lasting_writes_after_outside_content_need_a_person(tmp_path, tier):
    store = MemoryStore(tmp_path / "memory.db")
    previous = _add_saved_memory(store, scope="project", workspace_key=str(tmp_path / "project"))
    suffix = "保留与本次改动直接相关的细节。" * 55
    content = "先说明验证条件，再给结论。 " + suffix
    revised = "用户上午喜欢喝绿茶。"
    calls = [
        _memory_call("remember", "remember", kind="preference", summary="新的偏好",
                     content=f"  先说明验证条件，再给结论。\n\t{suffix}  "),
        _memory_call("revise", "revise", memory_id=previous.record_id, summary="修改饮茶习惯", content=f"  {revised}  "),
        _memory_call("core_add", "core-add", content="  用   普通文本记录核心偏好。  "),
    ]
    with _trial(tmp_path, tier=tier, policy="permissive", calls=calls, delivered=True) as run:
        _start(run, tier)
        card = _human_card(run, "memory_outside_write", "remember")
        assert card["target"] == content
        assert card["scope"] == "全局记忆"
        assert card["arguments"] == {
            "action": "remember", "kind": "preference", "scope": "global",
            "summary": "新的偏好", "content": content,
        }
        run.vote(card, "once")
        assert not run.result("remember")["code"]

        card = _human_card(run, "memory_outside_write", "revise")
        assert card["target"] == revised
        assert card["scope"] == "项目记忆（project）"
        assert f"修订对象：#{previous.record_id[:8]} 用户喜欢绿茶\n旧内容：{previous.content}" == card["detail"]
        run.vote(card, "deny")
        assert run.result("revise")["code"] == "approval_denied"

        card = _human_card(run, "memory_outside_write", "core-add")
        assert card["target"] == "用 普通文本记录核心偏好。"
        assert card["scope"] == "核心记忆 MEMORY.md"
        run.vote(card, "deny")
        assert run.result("core-add")["code"] == "approval_denied"
        assert store.record_store.get(previous.record_id) == previous
        assert {record.content for record in store.record_store.list_records(status="active")} == {previous.content, content}
        assert store.list_core("memory") == []
        assert run.server.posts == []


@pytest.mark.parametrize("tier", _TIERS)
def test_core_remove_needs_a_person_in_every_tier(tmp_path, tier):
    store = MemoryStore(tmp_path / "memory.db")
    first = store.add_core("memory", "核心工作约定。")
    second = store.add_core("user", "用户偏好用中文。")
    calls = [
        _memory_call("core_remove", "first", memory_id=first["id"]),
        _memory_call("core_remove", "second", memory_id=second["id"]),
    ]
    with _trial(tmp_path, tier=tier, policy="permissive", calls=calls) as run:
        _start(run, tier)
        card = _human_card(run, "memory_core_remove", "first")
        assert (card["target"], card["scope"]) == (first["content"], "核心记忆 MEMORY.md")
        assert store.list_core("memory") == [first]
        run.vote(card, "once")
        assert not run.result("first")["code"]
        assert store.list_core("memory") == []

        card = _human_card(run, "memory_core_remove", "second")
        assert (card["target"], card["scope"]) == (second["content"], "核心记忆 USER.md")
        run.vote(card, "deny")
        assert run.result("second")["code"] == "approval_denied"
        assert store.list_core("user") == [second]
        assert run.decisions() == [("approved", "once", "gui"), ("denied", "deny", "gui")]
        assert run.server.posts == []


def test_a_waiting_forget_card_stays_when_yolo_turns_on(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    record = _add_saved_memory(store)
    call = _memory_call("forget", memory_id=record.record_id)
    with _trial(tmp_path, tier="manual", policy="permissive", calls=[call]) as run:
        run.start()
        card = _human_card(run, "memory_forget")
        assert run.command("/yolo on")["tier"] == "yolo"
        assert [state for state, _, _ in run.decisions()] == ["pending"]
        assert store.record_store.get(record.record_id) == record
        run.vote(card, "deny")
        assert run.result()["code"] == "approval_denied"
        assert run.decisions() == [("denied", "deny", "gui")]
        assert store.record_store.get(record.record_id) == record


def test_standing_grants_and_locked_policy_do_not_cover_forget(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    record = _add_saved_memory(store)
    calls = [
        _memory_call("remember", "remember", kind="user_fact", summary="书房宽敞"),
        _memory_call("forget", "forget", memory_id=record.record_id),
    ]
    with _trial(tmp_path, tier="manual", policy="locked", calls=calls) as run:
        run.start()
        card = run.card_or_result("remember")
        assert card["type"] == "tool_approval_request" and card["kind"] == "tool_policy"
        assert card.get("human_only") is not True and "session" in card["choices"]
        run.vote(card, "session")
        assert not run.result("remember")["code"]

        card = _human_card(run, "memory_forget", "forget")
        run.vote(card, "deny")
        assert run.result("forget")["code"] == "approval_denied"
        assert store.record_store.get(record.record_id) == record
        assert run.card_ids() == ["remember", "forget"]
        assert run.decisions() == [("approved", "session", "gui"), ("denied", "deny", "gui")]


def test_memory_changes_only_after_the_human_answer_is_committed(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    record = _add_saved_memory(store)
    call = _memory_call("forget", memory_id=record.record_id)
    with _trial(tmp_path, tier="manual", policy="permissive", calls=[call], hold_human_commit=True) as run:
        run.start()
        card = _human_card(run, "memory_forget")
        run.vote(card, "once")
        _poll((run.root / "commit-entered").exists)
        assert [state for state, _, _ in run.decisions()] == ["pending"]
        assert store.record_store.get(record.record_id) == record
        (run.root / "commit-released").touch()
        assert not run.result()["code"]
        assert run.decisions() == [("approved", "once", "gui")]
        assert store.record_store.get(record.record_id).status == "forgotten"


def test_failed_approval_storage_and_cancel_leave_memory_untouched(tmp_path):
    failure = tmp_path / "failed-storage"
    store = MemoryStore(failure / "memory.db")
    record = _add_saved_memory(store)
    call = _memory_call("forget", memory_id=record.record_id)
    with _trial(failure, tier="manual", policy="permissive", calls=[call], fail_approval_create=True) as run:
        run.start()
        assert run.result()["code"] == "approval_storage_error"
        assert store.record_store.get(record.record_id) == record
        assert run.decisions() == []

    cancelled = tmp_path / "cancelled"
    store = MemoryStore(cancelled / "memory.db")
    record = _add_saved_memory(store)
    call = _memory_call("forget", memory_id=record.record_id)
    with _trial(cancelled, tier="manual", policy="permissive", calls=[call]) as run:
        run.start()
        _human_card(run, "memory_forget")
        _send(run.proc, type="command", cmd="/cancel")
        _poll(lambda: [state for state, _, _ in run.decisions()] == ["cancelled"])
        assert store.record_store.get(record.record_id) == record
        assert run.executions() == []


@pytest.mark.parametrize("tier", _TIERS)
def test_ordinary_memory_actions_keep_their_behavior(tmp_path, tier):
    store = MemoryStore(tmp_path / "memory.db")
    calls = [
        _memory_call("remember", "remember", kind="preference", summary="用户喜欢绿茶"),
        _memory_call("search", "search", query="绿茶"),
        _memory_call("working_update", "working-update", field="turn_notes", value="今天先查资料"),
    ]
    with _trial(tmp_path, tier=tier, policy="permissive", calls=calls) as run:
        _start(run, tier)
        for call in calls:
            event = run.card_or_result(call["id"])
            assert event["type"] == "trial_result" and not event["code"]
        assert run.card_ids() == []
        assert run.decisions() == []
        [record] = store.record_store.list_records(status="active")
        assert record.content == "用户喜欢绿茶"
        assert run.executions() == ["remember", "search", "working-update"]


def test_an_explicit_deny_rule_still_blocks_forget_without_a_card(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    record = _add_saved_memory(store)
    policy = ToolPolicy(mode="permissive")
    policy.add_rule(PolicyRule(tool_pattern="memory", action="deny"))
    registry = ToolRegistry(policy=policy)
    register_memory_tools(registry, store, session_id=lambda: "trial")
    approvals = []

    async def approve(request):
        approvals.append(request)
        return "once"

    registry.set_approval_handler(approve)
    result = asyncio.run(registry.execute("memory", {"action": "forget", "memory_id": record.record_id}))
    assert (result["code"], result["error_type"]) == ("sandbox_denied", "policy_denied")
    assert approvals == []
    assert store.record_store.get(record.record_id) == record


def test_outside_writes_the_tool_refuses_get_no_card_and_change_nothing(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    messages = [
        {"role": "user", "content": "Check the fixture."},
        {"role": "user", "content": "text a subagent delivered", "provenance": "delegate"},
    ]
    registry = ToolRegistry(policy=ToolPolicy(mode="permissive"))
    register_memory_tools(registry, store, session_id=lambda: "trial", messages=lambda: messages)
    approvals = []

    async def approve(request):
        approvals.append(request)
        return "once"

    registry.set_approval_handler(approve)
    result = asyncio.run(registry.execute("memory", {
        "action": "remember", "kind": "user_fact", "summary": "fixture",
        "content": "api_key=synthetic-placeholder",
    }))
    assert result["code"] == "memory_rejected"
    assert approvals == []
    assert store.record_store.list_records(status="active") == []
