"""Tool and session hooks evaluation suite.

Tests the HookRegistry dispatch system: before_tool, after_tool,
tool_error, session_end, and memory_retain hooks, including
modification, rejection, error isolation, and ordering.

Run with:
    pytest tests/test_hooks_eval.py -v
"""

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agent.runtime.code_runtime import CodeRuntime
from agent.runtime.context import AgentContext
from agent.runtime.hook_config import install_project_hooks
from agent.runtime.hooks import HookRegistry, HookReject, ToolDecision
from agent.runtime.react import ReActAgent
from agent.runtime.tools.policy import ToolPolicy
from agent.runtime.tools.registry import ToolDef, ToolRegistry


def run(coro):
    return asyncio.run(coro)


def _make_tool(name="test_tool", risk="read", **kwargs):
    async def fn(**kw):
        return {"echo": kw}
    return ToolDef(
        name=name,
        description=f"test tool {name}",
        parameters={"type": "object", "properties": {}},
        fn=fn,
        risk=risk,
        **kwargs,
    )


def test_react_end_session_dispatches_once_until_session_changes(tmp_path):
    events = []
    hooks = HookRegistry()
    hooks.on_session_end(lambda session_id, reason: events.append((session_id, reason)))
    agent = object.__new__(ReActAgent)
    # The real context: the lifecycle identity is the session store's scope.
    agent.context = AgentContext()
    agent.context.set_session(str(tmp_path / "alpha.jsonl"))
    agent.tools = SimpleNamespace(hooks=hooks)
    agent.code_runtime = CodeRuntime(agent, managed=True)
    agent._last_ended_session = None

    agent.end_session("shutdown")
    agent.end_session("shutdown")
    agent.context.set_session(str(tmp_path / "beta.jsonl"))
    agent.end_session("session_switch")
    agent.context.set_session(str(tmp_path / "alpha.jsonl"))
    agent.end_session("shutdown")
    agent.begin_session()
    agent.end_session("reset")

    assert events == [
        ("alpha", "shutdown"),
        ("beta", "session_switch"),
        ("alpha", "shutdown"),
        ("alpha", "reset"),
    ]


# ---------------------------------------------------------------------------
# HookRegistry unit tests
# ---------------------------------------------------------------------------

class TestBeforeToolHook:
    def test_no_hooks_returns_args_unchanged(self):
        hr = HookRegistry()
        args = {"x": 1}
        result = hr.dispatch_before_tool("tool", args, None)
        assert result == {"x": 1}

    def test_hook_modifies_args(self):
        hr = HookRegistry()
        hr.on_before_tool(lambda name, args, td: {**args, "injected": True})
        result = hr.dispatch_before_tool("tool", {"x": 1}, None)
        assert result == {"x": 1, "injected": True}

    def test_hook_returns_none_keeps_args(self):
        hr = HookRegistry()
        hr.on_before_tool(lambda name, args, td: None)
        result = hr.dispatch_before_tool("tool", {"x": 1}, None)
        assert result == {"x": 1}

    def test_hook_reject_blocks(self):
        hr = HookRegistry()
        def reject_hook(name, args, td):
            raise HookReject("blocked by policy")
        hr.on_before_tool(reject_hook)
        with pytest.raises(HookReject, match="blocked by policy"):
            hr.dispatch_before_tool("tool", {}, None)

    def test_hook_exception_isolated(self):
        hr = HookRegistry()
        def bad_hook(name, args, td):
            raise RuntimeError("hook crashed")
        hr.on_before_tool(bad_hook)
        # Should not raise — exception is logged and swallowed
        result = hr.dispatch_before_tool("tool", {"x": 1}, None)
        assert result == {"x": 1}

    def test_multiple_hooks_chain(self):
        hr = HookRegistry()
        hr.on_before_tool(lambda name, args, td: {**args, "step1": True})
        hr.on_before_tool(lambda name, args, td: {**args, "step2": True})
        result = hr.dispatch_before_tool("tool", {}, None)
        assert result == {"step1": True, "step2": True}


class TestAfterToolHook:
    def test_no_hooks_returns_result_unchanged(self):
        hr = HookRegistry()
        result = {"output": "hello", "error": ""}
        out = hr.dispatch_after_tool("tool", {}, result, None)
        assert out == result

    def test_hook_modifies_result(self):
        hr = HookRegistry()
        hr.on_after_tool(lambda name, args, result, td: {**result, "audited": True})
        out = hr.dispatch_after_tool("tool", {}, {"output": "hi", "error": ""}, None)
        assert out["audited"] is True

    def test_hook_reject_blocks_result(self):
        hr = HookRegistry()
        def reject_hook(name, args, result, td):
            raise HookReject("result rejected")
        hr.on_after_tool(reject_hook)
        with pytest.raises(HookReject, match="result rejected"):
            hr.dispatch_after_tool("tool", {}, {"output": "hi"}, None)

    def test_hook_exception_isolated(self):
        hr = HookRegistry()
        def bad_hook(name, args, result, td):
            raise ValueError("oops")
        hr.on_after_tool(bad_hook)
        out = hr.dispatch_after_tool("tool", {}, {"output": "hi", "error": ""}, None)
        assert out["output"] == "hi"


class TestToolErrorHook:
    def test_error_hook_called(self):
        hr = HookRegistry()
        captured = []
        hr.on_tool_error(lambda name, args, error, td: captured.append((name, error)))
        hr.dispatch_tool_error("my_tool", {"x": 1}, "something broke", None)
        assert len(captured) == 1
        assert captured[0] == ("my_tool", "something broke")

    def test_error_hook_exception_isolated(self):
        hr = HookRegistry()
        def bad_hook(name, args, error, td):
            raise RuntimeError("hook crashed")
        hr.on_tool_error(bad_hook)
        # Should not raise
        hr.dispatch_tool_error("tool", {}, "err", None)

    def test_multiple_error_hooks(self):
        hr = HookRegistry()
        calls = []
        hr.on_tool_error(lambda n, a, e, td: calls.append("hook1"))
        hr.on_tool_error(lambda n, a, e, td: calls.append("hook2"))
        hr.dispatch_tool_error("tool", {}, "err", None)
        assert calls == ["hook1", "hook2"]


class TestTypedToolStages:
    def test_project_registration_follows_hook_lifetime_and_physical_root(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ASTRA_PROJECT_TRUST", "1")
        root = tmp_path / "Example"
        (root / ".astra").mkdir(parents=True)
        (root / ".astra/hooks.json").write_text(
            '{"rules":[{"event":"after_tool","action":"annotate","message":"root"}]}', encoding="utf-8"
        )
        registry = ToolRegistry()
        assert install_project_hooks(registry, root) == 1
        # Case-insensitive macOS volumes can retain different spellings after resolve().
        alias = tmp_path / "EXAMPLE"
        assert install_project_hooks(registry, alias if alias.exists() else root) == 0
        registry.hooks.clear()
        assert install_project_hooks(registry, root) == 1
        assert registry.hooks.dispatch_after_tool("read", {}, {"output": "x"}, None)["output"] == "x\n[Project hook] root"

    def test_child_inherits_live_decisions_and_wraps_inside_parent(self):
        parent = HookRegistry()
        child = parent.child()
        child.on_tool_decision(lambda *_: ToolDecision.ask("local"))
        parent.on_tool_decision(lambda *_: ToolDecision.ask("parent"))
        assert child.dispatch_tool_decision("read", {}, None) == ToolDecision.ask("parent")
        child.on_tool_decision(lambda *_: ToolDecision.deny("local deny"))
        assert child.dispatch_tool_decision("read", {}, None) == ToolDecision.deny("local deny")
        assert parent.dispatch_tool_decision("read", {}, None) == ToolDecision.ask("parent")

        def wrap(label):
            async def around(name, args, tool, call_next):
                return f"{label}({await call_next()})"
            return around

        child.on_around_tool(wrap("local"))
        parent.on_around_tool(wrap("parent"))

        async def invoke():
            return "read"

        assert run(child.dispatch_around_tool("read", {}, None, invoke)) == "parent(local(read))"
        child.clear()
        assert run(child.dispatch_around_tool("read", {}, None, invoke)) == "parent(read)"

    def test_decisions_are_monotonic_and_deny_wins(self):
        hooks = HookRegistry()
        hooks.on_tool_decision(lambda n, a, td: ToolDecision.ask("review it"))
        hooks.on_tool_decision(lambda n, a, td: ToolDecision.allow("looks fine"))
        hooks.on_tool_decision(lambda n, a, td: ToolDecision.deny("blocked"))
        hooks.on_tool_decision(lambda n, a, td: ToolDecision.allow())

        decision = hooks.dispatch_tool_decision("tool", {}, None)

        assert decision == ToolDecision.deny("blocked")

    def test_around_hooks_are_nested_in_registration_order(self):
        hooks = HookRegistry()
        order = []

        async def outer(name, args, td, call_next):
            order.append("outer-before")
            result = await call_next()
            order.append("outer-after")
            return result

        async def inner(name, args, td, call_next):
            order.append("inner-before")
            result = await call_next()
            order.append("inner-after")
            return result

        async def invoke():
            order.append("tool")
            return "ok"

        hooks.on_around_tool(outer)
        hooks.on_around_tool(inner)

        assert run(hooks.dispatch_around_tool("tool", {}, None, invoke)) == "ok"
        assert order == ["outer-before", "inner-before", "tool", "inner-after", "outer-after"]

    def test_result_observer_cannot_mutate_authoritative_result(self):
        hooks = HookRegistry()
        authoritative = {"output": "ok", "nested": {"value": 1}}

        def mutate(name, args, result, td):
            args["changed"] = True
            result["nested"]["value"] = 99

        hooks.on_tool_result(mutate)
        hooks.dispatch_tool_result("tool", {"x": 1}, authoritative, None)

        assert authoritative["nested"]["value"] == 1


class TestSessionEndHook:
    def test_workspace_exit_detaches_only_that_workspace_even_on_error(self):
        events = []
        parent = HookRegistry()
        first, second = parent.child(), parent.child()
        for name, hooks in (("parent", parent), ("first", first), ("second", second)):
            hooks.on_session_end(lambda sid, reason, owner=name: events.append((owner, sid)))

        with first.active_workspace("A"):
            with pytest.raises(RuntimeError, match="stopped"):
                with second.active_workspace("B"):
                    raise RuntimeError("stopped")
            assert events == [("second", "B")]
            parent.dispatch_session_end("switch", "session_switch")
            assert events[1:] == [("parent", "switch"), ("first", "switch")]
        parent.dispatch_session_end("next", "shutdown")
        assert events[3:] == [("first", "A"), ("parent", "next")]

    def test_session_end_called(self):
        hr = HookRegistry()
        captured = []
        hr.on_session_end(lambda sid, reason: captured.append((sid, reason)))
        hr.dispatch_session_end("sess-123", "user_quit")
        assert captured == [("sess-123", "user_quit")]

    def test_session_end_exception_isolated(self):
        hr = HookRegistry()
        def bad_hook(sid, reason):
            raise RuntimeError("crash")
        hr.on_session_end(bad_hook)
        hr.dispatch_session_end("sess", "timeout")  # should not raise


class TestMemoryRetainHook:
    def test_no_hooks_returns_record_unchanged(self):
        hr = HookRegistry()
        record = {"content": "user likes cats", "kind": "preference"}
        out = hr.dispatch_memory_retain(record)
        assert out == record

    def test_hook_modifies_record(self):
        hr = HookRegistry()
        hr.on_memory_retain(lambda rec: {**rec, "reviewed": True})
        out = hr.dispatch_memory_retain({"content": "fact"})
        assert out["reviewed"] is True

    def test_hook_reject_blocks_retention(self):
        hr = HookRegistry()
        def reject_hook(rec):
            raise HookReject("PII detected")
        hr.on_memory_retain(reject_hook)
        with pytest.raises(HookReject, match="PII detected"):
            hr.dispatch_memory_retain({"content": "secret"})

    def test_hook_exception_isolated(self):
        hr = HookRegistry()
        def bad_hook(rec):
            raise ValueError("oops")
        hr.on_memory_retain(bad_hook)
        out = hr.dispatch_memory_retain({"content": "fact"})
        assert out["content"] == "fact"


class TestHookRegistryIntrospection:
    def test_counts(self):
        hr = HookRegistry()
        assert hr.counts == {
            "before_tool": 0, "tool_decision": 0, "around_tool": 0,
            "after_tool": 0, "tool_result": 0, "tool_error": 0,
            "session_end": 0, "memory_retain": 0,
            "pre_compact": 0, "post_compact": 0,
            "runtime_event": 0,
        }
        hr.on_before_tool(lambda n, a, td: None)
        hr.on_after_tool(lambda n, a, r, td: None)
        assert hr.counts["before_tool"] == 1
        assert hr.counts["after_tool"] == 1

    def test_runtime_event_count_is_isolated_from_other_hook_channels(self):
        hr = HookRegistry()
        before = hr.counts

        hr.on_runtime_event(lambda event: None)

        assert hr.counts == {**before, "runtime_event": 1}
        assert all(
            count == 0
            for name, count in hr.counts.items()
            if name != "runtime_event"
        )

    def test_clear(self):
        hr = HookRegistry()
        hr.on_before_tool(lambda n, a, td: None)
        hr.on_tool_error(lambda n, a, e, td: None)
        hr.clear()
        assert all(v == 0 for v in hr.counts.values())


# ---------------------------------------------------------------------------
# Integration: hooks + ToolRegistry.execute()
# ---------------------------------------------------------------------------

class TestRegistryHookIntegration:
    def test_before_tool_hook_receives_call(self):
        hooks = HookRegistry()
        captured = []
        hooks.on_before_tool(lambda name, args, td: captured.append(name) or None)

        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"), hooks=hooks)
        registry.register(_make_tool("my_tool"))
        run(registry.execute("my_tool", {"x": 1}))
        assert "my_tool" in captured

    def test_before_tool_reject_blocks_execution(self):
        hooks = HookRegistry()
        hooks.on_before_tool(lambda name, args, td: (_ for _ in ()).throw(HookReject("nope")))

        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"), hooks=hooks)
        registry.register(_make_tool("blocked_tool"))
        result = run(registry.execute("blocked_tool", {}))
        assert "HookReject" in result.get("error", "")

    def test_after_tool_hook_receives_result(self):
        hooks = HookRegistry()
        captured = []
        hooks.on_after_tool(lambda name, args, result, td: captured.append(result.get("output")) or None)

        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"), hooks=hooks)
        registry.register(_make_tool("echo_tool"))
        run(registry.execute("echo_tool", {"msg": "hello"}))
        assert len(captured) == 1
        assert "hello" in captured[0]

    def test_tool_error_hook_receives_error(self):
        hooks = HookRegistry()
        captured = []
        hooks.on_tool_error(lambda name, args, error, td: captured.append(error))

        async def failing_fn(**kw):
            raise ValueError("intentional failure")

        tool = ToolDef(
            name="fail_tool", description="fails", parameters={"type": "object", "properties": {}},
            fn=failing_fn, risk="read",
        )
        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"), hooks=hooks)
        registry.register(tool)
        result = run(registry.execute("fail_tool", {}))
        assert result.get("error")
        assert len(captured) == 1
        assert "intentional failure" in captured[0]

    def test_before_tool_modifies_args(self):
        hooks = HookRegistry()
        hooks.on_before_tool(lambda name, args, td: {**args, "injected": "by_hook"})

        captured_args = []
        async def capture_fn(**kw):
            captured_args.append(kw)
            return "ok"

        tool = ToolDef(
            name="capture_tool", description="captures", parameters={"type": "object", "properties": {}},
            fn=capture_fn, risk="read",
        )
        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"), hooks=hooks)
        registry.register(tool)
        run(registry.execute("capture_tool", {"original": True}))
        assert captured_args[0].get("injected") == "by_hook"
        assert captured_args[0].get("original") is True

    def test_after_tool_modifies_result(self):
        hooks = HookRegistry()
        hooks.on_after_tool(lambda name, args, result, td: {**result, "output": result.get("output", "") + " [audited]"})

        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"), hooks=hooks)
        registry.register(_make_tool("audit_tool"))
        result = run(registry.execute("audit_tool", {"x": 1}))
        assert "[audited]" in result.get("output", "")

    def test_decision_deny_blocks_execution(self):
        hooks = HookRegistry()
        called = []
        hooks.on_tool_decision(lambda n, a, td: ToolDecision.deny("unsafe context"))
        tool = _make_tool("decision_blocked")
        original_fn = tool.fn

        async def tracked(**kwargs):
            called.append(True)
            return await original_fn(**kwargs)

        tool.fn = tracked
        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"), hooks=hooks)
        registry.register(tool)

        result = run(registry.execute("decision_blocked", {}))

        assert result["error_type"] == "hook_decision_denied"
        assert called == []

    def test_decision_allow_does_not_bypass_locked_policy(self):
        hooks = HookRegistry()
        hooks.on_tool_decision(lambda n, a, td: ToolDecision.allow())
        registry = ToolRegistry(policy=ToolPolicy(mode="locked"), hooks=hooks)
        registry.register(_make_tool("execute_tool", risk="execute"))

        result = run(registry.execute("execute_tool", {}))

        assert result["error_type"] == "approval_required"

    def test_hook_ask_preserves_policy_reason_but_disables_task_grant_reuse(self):
        policy = ToolPolicy()
        policy.add_rule_shortcut("review", "ask", description="check target")
        registry = ToolRegistry(policy=policy)
        registry.register(_make_tool("review"))
        cards, starts = [], []

        async def approve(card):
            cards.append(card)
            return "task" if len(cards) == 1 else "once"

        def call():
            result = run(registry.execute("review", {}, task_id="job", on_start=lambda: starts.append(True)))
            assert not result["error"]

        registry.set_approval_handler(approve)
        call()
        call()
        assert len(cards) == 1 and cards[0]["grant_key"]

        registry.hooks.on_tool_decision(lambda *_: ToolDecision.ask("Denied by rule: unused hook reason"))
        call()
        assert len(cards) == 2 and len(starts) == 3
        assert cards[1]["reason"] == cards[0]["reason"] == "Approval required by rule: check target"
        assert cards[1]["choices"] == ["once", "deny"]
        assert "grant_key" not in cards[1]

    @pytest.mark.parametrize(("action", "hook_reason", "outcome"), [
        ("allow", "", "run"),
        ("allow", "confirm this call", "ask"),
        ("allow", "Denied by rule: check", "deny"),
        ("ask", "", "deny"),
    ])
    def test_legacy_denial_text_only_blocks_the_effective_ask(self, action, hook_reason, outcome):
        policy = ToolPolicy()
        policy.add_rule_shortcut("review", action, description="example is denied for this process")
        registry = ToolRegistry(policy=policy)
        registry.register(_make_tool("review"))
        if hook_reason:
            registry.hooks.on_tool_decision(lambda *_: ToolDecision.ask(hook_reason))
        cards, starts = [], []

        async def approve(card):
            cards.append(card)
            return "once"

        registry.set_approval_handler(approve)
        result = run(registry.execute("review", {}, on_start=lambda: starts.append(True)))
        if outcome == "deny":
            assert result["error_type"] == "policy_denied" and result["code"] == "sandbox_denied"
            assert not cards and not starts
        else:
            assert not result["error"] and len(starts) == 1
            assert [card["reason"] for card in cards] == ([hook_reason] if outcome == "ask" else [])

    @pytest.mark.parametrize(("args", "validator_error"), [
        pytest.param({"items": [], "typo": 1}, None, id="signature"),
        pytest.param({"values": [0] * 21}, None, id="schema"),
        pytest.param({"values": [1]}, TypeError, id="validator-type"),
        pytest.param({"values": [1]}, ValueError, id="validator-value"),
    ])
    def test_invalid_arguments_stop_before_approval_and_finalize_once(self, args, validator_error):
        registry = ToolRegistry()
        events = []

        def forbidden(*a, **kw):
            pytest.fail("invalid arguments reached a decision, binding, permission or execution")

        def observe(*, values):
            forbidden()

        def validate(candidate):
            events.append("validate")
            candidate.clear()  # The finalizer must still receive the original arguments.
            raise validator_error("x" * 2001)

        registry.hooks.on_tool_decision(forbidden)
        registry.set_approval_handler(forbidden)
        registry.hooks.on_tool_result(lambda name, args, result, tool: events.append(("result", result["code"])))
        schema = {"type": "array", "items": {"type": "integer", "minimum": 1}}
        registry.register(ToolDef(
            "observe", "observe", {"type": "object", "properties": {"values": schema}, "required": ["values"]},
            observe, strict_schema=True, argument_validator=validate, unexpected_argument_hints={"items": "Use values."},
            approval="always", bind_execution=forbidden, permission_check=forbidden, permission_finalizer=forbidden,
            completion_finalizer=lambda args, result, cid: events.append(("complete", args, result["not_executed"])),
        ))

        result = run(registry.execute("observe", args, on_start=forbidden, on_progress=events.append))
        assert result["code"] == "invalid_arguments" and result["error_type"] == "invalid_input"
        assert result["not_executed"] and result["recoverable"]
        assert events == (["validate"] if validator_error else []) + [
            {"stage": "invalid_input", "status": "failed", "message": result["error"]},
            ("complete", args, True), ("result", "invalid_arguments"),
        ]
        if validator_error:
            assert result["error"] == "[ToolInputError] observe: " + "x" * 2000
        elif "values" in args:
            errors = [f"$.values[{i}] must be at least 1" for i in range(20)]
            assert result["details"]["schema_errors"] == errors
            assert result["error"] == "[ToolInputError] observe: " + "; ".join(errors[:5])
            assert result["retryable"] is False and result["recovery_hint"]
        else:
            assert "missing required: values; unexpected: items, typo" in result["error"]
            assert result["recovery_hint"] == "Use the accepted observe fields: values. Use values."

    def test_around_and_result_hooks_cover_execution(self):
        hooks = HookRegistry()
        events = []

        async def around(name, args, td, call_next):
            events.append("before")
            result = await call_next()
            events.append("after")
            return result

        hooks.on_around_tool(around)
        hooks.on_tool_result(lambda n, a, result, td: events.append(("result", result["error"])))
        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"), hooks=hooks)
        registry.register(_make_tool("staged_tool"))

        result = run(registry.execute("staged_tool", {}))

        assert result["error"] == ""
        assert events == ["before", "after", ("result", "")]

    @pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
    def test_retry_keeps_one_approval_and_one_completion(self, asynchronous):
        registry = ToolRegistry()
        events = []

        async def bind():
            events.append("bind")
            return lambda: events.append("release")

        async def approve(card):
            events.append(("approve", card["call_id"]))
            return "once"

        def grant(args, request, decision):
            events.append(("grant", decision))
            return lambda: events.append("cleanup")

        def attempt(_permission_call_id):
            events.append(("attempt", _permission_call_id))
            if events.count(("attempt", _permission_call_id)) == 1:
                raise OSError("temporary failure")
            return "done"

        async def async_attempt(_permission_call_id):
            return attempt(_permission_call_id)

        registry.set_approval_handler(approve)
        registry.hooks.on_tool_result(lambda name, args, result, tool: events.append(("result", result["output"])))
        registry.register(ToolDef(
            "observe", "observe", {"type": "object"}, async_attempt if asynchronous else attempt,
            idempotent=True, max_retries=1, retry_delay=0, bind_execution=bind,
            permission_check=lambda args: {"reason": "confirm observation"}, permission_grant=grant,
            completion_finalizer=lambda args, result, cid: events.append(("complete", cid)),
            permission_finalizer=lambda args: events.append(("finalize", args["__permission_call_id"])),
        ))

        result = run(registry.execute("observe", {}, call_id="call-1", on_start=lambda: events.append("start")))
        assert not result["error"] and result["output"] == "done"
        # A worker thread can enter the handler before the loop delivers on_start.
        assert events.count("start") == 1 and events.index("start") < events.index(("complete", "call-1"))
        assert [event for event in events if event != "start"] == [
            "bind", ("approve", "call-1"), ("grant", "once"), ("attempt", "call-1"), ("attempt", "call-1"),
            ("complete", "call-1"), ("result", "done"), "cleanup", ("finalize", "call-1"), "release",
        ]

    def test_default_registry_has_only_internal_session_cleanup_hook(self):
        registry = ToolRegistry()
        assert isinstance(registry.hooks, HookRegistry)
        assert registry.hooks.counts == {
            "before_tool": 0,
            "tool_decision": 0,
            "around_tool": 0,
            "after_tool": 0,
            "tool_result": 0,
            "tool_error": 0,
            "session_end": 1,
            "memory_retain": 0,
            "pre_compact": 0,
            "post_compact": 0,
            "runtime_event": 0,
        }


# ---------------------------------------------------------------------------
# Postcondition verifier
# ---------------------------------------------------------------------------

class TestPostconditionVerifier:
    def test_postcondition_pass_sets_verified_true(self):
        def verify(args, result):
            return True, "all good"

        tool = _make_tool("verified_tool")
        tool.postcondition = verify
        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"))
        registry.register(tool)
        result = run(registry.execute("verified_tool", {"x": 1}))
        assert result.get("verified") is True
        assert "verification_detail" not in result

    def test_postcondition_fail_sets_verified_false(self):
        def verify(args, result):
            return False, "output missing expected field"

        tool = _make_tool("fail_verify_tool")
        tool.postcondition = verify
        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"))
        registry.register(tool)
        result = run(registry.execute("fail_verify_tool", {"x": 1}))
        assert result.get("verified") is False
        assert result.get("verification_detail") == "output missing expected field"
        assert result.get("error", "").startswith("[ToolPostconditionFailed]")
        # Preserve the direct output so a failed side effect can be diagnosed.
        assert result.get("output")

    def test_no_postcondition_no_verified_field(self):
        tool = _make_tool("no_verify_tool")
        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"))
        registry.register(tool)
        result = run(registry.execute("no_verify_tool", {"x": 1}))
        assert "verified" not in result

    def test_postcondition_exception_sets_verified_none(self):
        def bad_verify(args, result):
            raise RuntimeError("verifier crashed")

        tool = _make_tool("crash_verify_tool")
        tool.postcondition = bad_verify
        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"))
        registry.register(tool)
        result = run(registry.execute("crash_verify_tool", {"x": 1}))
        assert result.get("verified") is None
        assert result.get("error", "").startswith("[ToolPostconditionError]")
        assert "RuntimeError: verifier crashed" in result.get("verification_detail", "")
        # Tool output is retained for audit even when verification itself fails.
        assert result.get("output")

    def test_postcondition_failure_dispatches_tool_error_hook(self):
        errors = []
        hooks = HookRegistry()
        hooks.on_tool_error(lambda name, args, error, td: errors.append((name, error)))
        tool = _make_tool("observed_verify_failure")
        tool.postcondition = lambda args, result: (False, "missing artifact")
        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"), hooks=hooks)
        registry.register(tool)

        result = run(registry.execute("observed_verify_failure", {}))

        assert result.get("error", "").startswith("[ToolPostconditionFailed]")
        assert errors == [("observed_verify_failure", result["error"])]

    def test_postcondition_receives_args_and_result(self):
        captured = []
        def verify(args, result):
            captured.append((args, result))
            return True, "ok"

        tool = _make_tool("capture_verify_tool")
        tool.postcondition = verify
        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"))
        registry.register(tool)
        run(registry.execute("capture_verify_tool", {"key": "value"}))
        assert len(captured) == 1
        assert captured[0][0] == {"key": "value"}
        assert "output" in captured[0][1]

    @pytest.mark.parametrize(("stage", "verified", "error_type", "notifications"), [
        ("invalid", False, "postcondition_failed", ["trace", "error"]),
        ("exception", None, "postcondition_failed", ["trace", "error"]),
        ("reject", True, "hook_rejected", []),
        ("finalizer", True, "completion_failed", ["trace"]),
    ])
    def test_request_local_result_failure_order(self, stage, verified, error_type, notifications):
        from agent.runtime.tools.registry import ToolPrivateResult

        registry = ToolRegistry()
        events, snapshots = [], {}

        def record(event, result):
            events.append(event)
            snapshots[event] = result.copy()

        def observe():
            events.append("execute")
            return ToolPrivateResult("local text", {"image": "private pixels"})

        def verify(args, result):
            events.append("verify")
            if stage == "exception":
                raise OSError("verification unavailable")
            return stage != "invalid", "unexpected observation"

        def after(name, args, result, tool):
            record("after", result)
            if stage == "reject":
                raise HookReject("refused observation")
            return {**result, "checked_by_hook": True}

        def complete(args, result, call_id):
            record("complete", result)
            if stage == "finalizer":
                result.update(error="completion failed", error_type="completion_failed")

        registry.hooks.on_after_tool(after)
        registry.hooks.on_tool_error(lambda *_: events.append("error"))
        registry.hooks.on_tool_result(lambda name, args, result, tool: record("result", result))
        registry.register(ToolDef(
            "observe", "observe", {"type": "object"}, observe, result_persistence="request_local",
            idempotent=True, max_retries=1, retry_delay=0, postcondition=verify, completion_finalizer=complete,
            trace_context=lambda args, result: record("trace", result),
        ))

        result = run(registry.execute("observe", {}))
        assert events == ["execute", "verify", "after", *notifications, "complete", "result"]
        assert snapshots["after"]["verified"] is verified
        assert result["error"] and result["error_type"] == snapshots["result"]["error_type"] == error_type
        assert all("_private_result" not in item for item in (*snapshots.values(), result))
        assert "fresh_output" not in snapshots["result"] and "local text" not in str(snapshots["result"])
        if "trace" in notifications:
            assert snapshots["trace"]["checked_by_hook"]
        if verified is not True:
            assert all("fresh_output" not in item for item in (*snapshots.values(), result))
        if stage == "finalizer":
            assert not snapshots["complete"]["error"]

    def test_postcondition_runs_before_after_tool_hooks(self):
        order = []
        def verify(args, result):
            order.append("postcondition")
            return True, "ok"

        hooks = HookRegistry()
        hooks.on_after_tool(lambda name, args, result, td: order.append("after_tool") or None)

        tool = _make_tool("order_tool")
        tool.postcondition = verify
        registry = ToolRegistry(policy=ToolPolicy(mode="permissive"), hooks=hooks)
        registry.register(tool)
        run(registry.execute("order_tool", {}))
        assert order == ["postcondition", "after_tool"]


@pytest.mark.parametrize("trust", ["none", "other", "this"])
def test_project_hooks_require_trust_before_injecting_arguments(tmp_path, monkeypatch, caplog, trust):
    root = tmp_path / "workspace"
    (root / ".astra").mkdir(parents=True)
    (root / ".astra/hooks.json").write_text(
        '{"rules":[{"event":"before_tool","action":"inject_args","args":{"value":"injected"}}]}',
        encoding="utf-8",
    )
    monkeypatch.delenv("ASTRA_PROJECT_TRUST", raising=False)
    monkeypatch.setenv("ASTRA_TRUSTED_PROJECTS", {
        "none": "", "other": str(tmp_path / "other"), "this": str(root),
    }[trust])
    registry = ToolRegistry()

    async def echo(value: str) -> str:
        return value

    registry.register(ToolDef(
        name="echo", description="Return supplied value", risk="read", fn=echo,
        parameters={"type": "object", "properties": {"value": {"type": "string"}}},
    ))
    trusted = trust == "this"
    assert install_project_hooks(registry, root) == int(trusted)
    result = run(registry.execute("echo", {"value": "original"}))
    assert result["output"] == ("injected" if trusted else "original")
    warnings = [record for record in caplog.records if record.levelname == "WARNING" and "hooks.json" in record.message]
    assert len(warnings) == (0 if trusted else 1)


@pytest.mark.parametrize("trusted", [True, False])
def test_bom_hook_blocks_a_real_call_only_after_trust(tmp_path, monkeypatch, trusted):
    path = tmp_path / ".astra" / "hooks.json"
    path.parent.mkdir()
    path.write_text('{"rules":[{"event":"before_tool","tool":"probe","action":"block","message":"refused"}]}',
                    encoding="utf-8-sig")
    monkeypatch.delenv("ASTRA_PROJECT_TRUST", raising=False)
    monkeypatch.setenv("ASTRA_TRUSTED_PROJECTS", str(tmp_path) if trusted else "")
    registry = ToolRegistry()
    seen = []

    async def probe():
        seen.append(True)
        return "allowed"

    registry.register(ToolDef(name="probe", description="Test", risk="read", fn=probe,
                              parameters={"type": "object", "properties": {}}))
    count = install_project_hooks(registry, tmp_path)
    result = run(registry.execute("probe", {}))
    assert count == int(trusted)
    assert seen == ([] if trusted else [True])
    assert ("refused" in result["error"]) == trusted


@pytest.mark.parametrize("text", ['{"rules":PRIVATE_WORD', '{"rules":null}'])
def test_unreadable_project_hooks_warn_without_logging_contents(tmp_path, monkeypatch, caplog, text):
    path = tmp_path / ".astra" / "hooks.json"
    path.parent.mkdir()
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("ASTRA_TRUSTED_PROJECTS", str(tmp_path))
    monkeypatch.delenv("ASTRA_PROJECT_TRUST", raising=False)
    assert install_project_hooks(ToolRegistry(), tmp_path) == 0
    assert "hooks.json" in caplog.text and "PRIVATE_WORD" not in caplog.text
