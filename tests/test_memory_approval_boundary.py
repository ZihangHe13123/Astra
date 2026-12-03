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


@pytest.mark.parametrize("tier", _TIERS)
def test_deferred_forget_saved_record_needs_a_person_in_every_tier(tmp_path, tier):
    store = MemoryStore(tmp_path / "memory.db")
    record = _add_saved_memory(store)
    call = _call("memory_forget", memory_id="#" + record.record_id[:12], expected_content=record.content)
    with _trial(tmp_path, tier=tier, policy="permissive", calls=[call]) as run:
        _start(run, tier)
        card = _human_card(run, "memory_forget")
        assert card["arguments"] == call["args"]
        assert (card["target"], card["scope"]) == (record.content, "全局记忆")
        run.vote(card, "deny")
        assert run.result()["code"] == "approval_denied"
        assert store.record_store.get(record.record_id) == record
        assert run.server.posts == []


@pytest.mark.parametrize("tool,kind,scope,filename", [
    ("memory_forget", "memory_core_remove", "memory", "MEMORY.md"),
    ("memory_correct", "memory_core_replace", "user", "USER.md"),
])
def test_deferred_core_change_requires_a_new_card_after_denial(tmp_path, tool, kind, scope, filename):
    store = MemoryStore(tmp_path / "memory.db")
    entry = store.add_core(scope, "原工作约定。")
    other = store.add_core(scope, "保留另一条约定。")
    path = store.core_dir / filename
    before = path.read_bytes()
    args = {"memory_id": "#" + entry["id"][:8], "expected_content": entry["content"]}
    if tool == "memory_correct":
        args["content"] = "新工作约定。"
    calls = [_call(tool, id=decision, **args) for decision in ("deny", "once")]
    with _trial(tmp_path, tier="manual", policy="permissive", calls=calls) as run:
        run.start()
        for decision in ("deny", "once"):
            card = _human_card(run, kind, decision)
            assert path.read_bytes() == before
            assert card["scope"] == f"核心记忆 {filename}"
            assert card["arguments"] == args
            if tool == "memory_correct":
                assert card["approval_title"] == "修改一条核心记忆"
                assert card["approval_summary"] == f"修改 {filename} 里的 #{entry['id']}"
                assert card["approval_effect"] == "每次对话都会加载这条核心记忆；修改会直接覆盖旧内容，不保留历史。"
                assert card["approval_question"] == "允许修改这条核心记忆吗？"
                assert card["target"] == args["content"]
                assert card["detail"] == f"旧内容：{entry['content']}"
            else:
                assert card["target"] == entry["content"]
            run.vote(card, decision)
            result = run.result(decision)
            if decision == "deny":
                assert result["code"] == "approval_denied"
                assert path.read_bytes() == before
            else:
                assert not result["code"]
        contents = [item["content"] for item in store.list_core(scope)]
        assert contents == ([args["content"], other["content"]] if tool == "memory_correct" else [other["content"]])


@pytest.mark.parametrize("delivered", [False, True])
def test_deferred_saved_correction_uses_the_current_turn(tmp_path, delivered):
    store = MemoryStore(tmp_path / "memory.db")
    record = _add_saved_memory(store, scope="project", workspace_key=str(tmp_path / "project"))
    content = "用户上午喜欢喝绿茶。"
    call = _call("memory_correct", memory_id="#" + record.record_id[:12], expected_content=record.content,
                 content=f"  {content}  ")
    with _trial(tmp_path, tier="manual", policy="permissive", calls=[call], delivered=delivered) as run:
        run.start()
        if delivered:
            card = _human_card(run, "memory_outside_write")
            assert card["arguments"] == call["args"]
            assert (card["scope"], card["target"]) == ("项目记忆（project）", content)
            assert card["detail"] == f"修订对象：#{record.record_id[:8]} 用户喜欢绿茶\n旧内容：{record.content}"
            assert store.record_store.get(record.record_id) == record
            run.vote(card, "once")
            assert not run.result()["code"]
        else:
            result = run.card_or_result()
            assert result["type"] == "trial_result" and not result["code"]
            assert run.card_ids() == []
        [new] = store.record_store.list_records(status="active")
        assert (new.supersedes_id, new.content) == (record.record_id, content)


def _deferred_saved_call(tool, record):
    args = {"memory_id": record.record_id, "expected_content": record.content}
    if tool == "memory_correct":
        args["content"] = "改正后的记录。"
    return _call(tool, **args)


_DEFERRED_SAVED_CARDS = [("memory_forget", "memory_forget"), ("memory_correct", "memory_outside_write")]


@pytest.mark.parametrize("tool,kind", _DEFERRED_SAVED_CARDS)
def test_deferred_waiting_card_stays_when_yolo_turns_on(tmp_path, tool, kind):
    store = MemoryStore(tmp_path / "memory.db")
    record = _add_saved_memory(store)
    with _trial(tmp_path, tier="manual", policy="permissive", delivered=True,
                calls=[_deferred_saved_call(tool, record)]) as run:
        run.start()
        card = _human_card(run, kind)
        assert run.command("/yolo on")["tier"] == "yolo"
        assert [state for state, _, _ in run.decisions()] == ["pending"]
        assert store.record_store.get(record.record_id) == record
        run.vote(card, "deny")
        assert run.result()["code"] == "approval_denied"
        assert store.record_store.get(record.record_id) == record


@pytest.mark.parametrize("tool,kind", [("memory_forget", "memory_forget"), ("memory_correct", "memory_core_replace")])
@pytest.mark.parametrize("allow_tool", [False, True])
def test_deferred_locked_policy_and_existing_grants_still_require_a_person(tmp_path, tool, kind, allow_tool):
    store = MemoryStore(tmp_path / "memory.db")
    record = _add_saved_memory(store)
    core = store.add_core("user", "核心约定。")
    call = (_call(tool, memory_id=core["id"], expected_content=core["content"], content="新约定。")
            if tool == "memory_correct" else _deferred_saved_call(tool, record))
    remember = _memory_call("remember", "remember", kind="user_fact", summary="书房宽敞")
    with _trial(tmp_path, tier="manual", policy="locked", calls=[remember, call]) as run:
        if allow_tool:
            _send(run.proc, type="command", cmd=f"/permissions allow {tool}")
            allowed = run.wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "permissions")
            assert allowed["output"] == f"Approved for this process: {tool}"
        run.start()
        policy_card = run.card_or_result("remember")
        assert policy_card["kind"] == "tool_policy" and "session" in policy_card["choices"]
        run.vote(policy_card, "session")
        assert not run.result("remember")["code"]
        card = _human_card(run, kind)
        run.vote(card, "deny")
        assert run.result()["code"] == "approval_denied"
        assert run.decisions() == [("approved", "session", "gui"), ("denied", "deny", "gui")]
        assert store.record_store.get(record.record_id) == record
        assert store.list_core("user") == [core]


@pytest.mark.parametrize("tool,kind", _DEFERRED_SAVED_CARDS)
@pytest.mark.parametrize("failure", ["storage", "cancel"])
def test_deferred_failed_approval_or_cancel_leaves_memory_untouched(tmp_path, tool, kind, failure):
    store = MemoryStore(tmp_path / "memory.db")
    record = _add_saved_memory(store)
    with _trial(tmp_path, tier="manual", policy="permissive", calls=[_deferred_saved_call(tool, record)],
                delivered=True, fail_approval_create=failure == "storage") as run:
        run.start()
        if failure == "storage":
            assert run.result()["code"] == "approval_storage_error"
            assert run.decisions() == []
        else:
            _human_card(run, kind)
            _send(run.proc, type="command", cmd="/cancel")
            _poll(lambda: [state for state, _, _ in run.decisions()] == ["cancelled"])
        assert store.record_store.list_records(status="") == [record]
        assert run.executions() == []


@pytest.mark.parametrize("tool,kind,memory_id", [
    ("memory_forget", "memory_forget", "missing"),
    ("memory_correct", "memory_core_replace", "missing"),
    ("memory_correct", "memory_core_replace", "core-file-"),
])
def test_deferred_unresolved_target_warns_before_failing(tmp_path, tool, kind, memory_id):
    store = MemoryStore(tmp_path / "memory.db")
    before = [store.add_core("user", text) for text in ("第一条。", "第二条。")]
    args = {"memory_id": memory_id, "expected_content": before[0]["content"]}
    if tool == "memory_correct":
        args["content"] = "改后的内容。"
    with _trial(tmp_path, tier="manual", policy="permissive", calls=[_call(tool, **args)]) as run:
        run.start()
        card = _human_card(run, kind)
        assert card["arguments"] == args
        assert "批准后这次调用会失败" in card["approval_effect"]
        run.vote(card, "once")
        assert run.result()["code"]
        assert store.list_core("user") == before
        assert run.executions() == []
