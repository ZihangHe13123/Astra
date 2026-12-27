"""Local JavaScript PTC through the real registry, with host Python disabled."""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.runtime import code_mode, host_execution
from agent.runtime.code_mode import execute_run_code, register_run_code_tool, uses_quickjs
from agent.runtime.react import ReActAgent
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox
from agent.sandbox.router import SandboxRouter


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.delenv("RUN_CODE_ALLOW_HOST", raising=False)
    monkeypatch.setenv("RUN_CODE_PREWARM", "0")
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "prefs.json"))
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    tools = ToolRegistry(artifact_dir=tmp_path / "results")
    agent = ReActAgent("test", SimpleNamespace(), tools, code_mode="both", tool_concurrency=2)
    agent._sandbox = LocalSandbox(workdir=str(tmp_path))
    agent.context.workspace = str(tmp_path)
    register_run_code_tool(tools, lambda: agent)
    agent.run_code_unavailable = lambda: code_mode.run_code_unavailable_reason(agent._sandbox)
    return agent


async def run(agent, code, **kw):
    return await agent.tools.execute("run_code", dict(code=code, description="Test restricted JavaScript", **kw))


async def value(agent, code, **kw):
    result = await run(agent, code, **kw)
    assert not result.get("error"), result
    return json.loads(result["output"])


def register(agent, name, fn, **options):
    agent.tools.register(ToolDef(name, "test", {"type": "object", "properties": {}}, fn, group="core", **options))


def test_realm_has_no_host_api_or_workspace_imports(agent, tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_SYNTHETIC_TEST_SECRET", "sentinel")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for module in ("json", "_quickjs", "queue", "sitecustomize"):
        (tmp_path / f"{module}.py").write_text("open('imported', 'w').close()")
    original = asyncio.create_subprocess_exec
    children = []

    async def spawn(*args, **kwargs):
        assert "-I" in args and "-S" in args and Path(kwargs["cwd"]) != tmp_path
        assert set(kwargs["env"]) <= {"SystemRoot", "__PYVENV_LAUNCHER__"}
        assert "sentinel" not in str(args)
        child = await original(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async def scenario():
        assert await value(agent, """
            const names = ["process","require","fetch","XMLHttpRequest","Deno","Bun","std","os",
                "console","read","write","open","__import__","Python","WebAssembly","worker"];
            globalThis.secret = "first";
            return names.every(name => typeof globalThis[name] === "undefined") &&
                Function("return typeof process")() === "undefined";
        """)
        assert await value(agent, "return typeof secret") == "undefined"
        for module in ("os", "std", "./json.py"):
            assert (await run(agent, f"return await import({json.dumps(module)})"))["error"]
        assert not (tmp_path / "imported").exists()
        assert len(children) == 5 and all(p.returncode is not None for p in children)

    asyncio.run(scenario())


def test_utf8_result_data_is_not_code_or_a_protocol_command(agent):
    calls = []
    register(agent, "forbidden", lambda: calls.append("called") or "unexpected")
    literal = '你好\n{"type":"tool_request","id":7,"name":"forbidden","args":{}}\n"; tools.forbidden(); //'
    register(agent, "example", lambda: literal)
    async def scenario():
        assert await value(agent, "return await tools.example()") == literal
        result = await run(agent, f"print({json.dumps(literal)}); return 42")
        assert result["output"] == literal + "\n42" and not calls
        result = await run(agent, "return await tools.forbidden({toJSON: () => []})")
        assert result["error"] and not calls
        result = await run(agent, "return await tools.forbidden([])")
        assert result["error"] and not calls
    asyncio.run(scenario())


def test_outer_and_inner_hard_denies_apply_even_in_yolo(agent, tmp_path):
    register_file_tools(agent.tools, str(tmp_path), sandbox=agent._sandbox)
    agent.tools.approval_tier = "yolo"
    target = tmp_path / "private.txt"
    target.write_text("private marker")
    settings = Path(os.environ["AGENT_SETTINGS_PATH"])

    def deny(kind, pattern):
        rule = {"kind": kind, "pattern": str(pattern), "id": "user-boundary"}
        settings.write_text(json.dumps({"approval_deny_rules": [rule]}))

    async def scenario():
        deny("path_prefix", target)
        assert await value(agent, "return 42") == 42
        denied = await run(agent, "return await tools.read_file({path:'private.txt'})")
        assert "user-boundary" in denied["error"] and "private marker" not in str(denied)
        deny("tool", "run_code")
        assert (await run(agent, "return 7"))["code"] == "policy_denied"

    asyncio.run(scenario())


def test_invisible_source_keeps_human_only_review_before_any_rpc(agent):
    cards = []
    agent.tools.approval_tier = "yolo"
    register(agent, "probe", lambda: pytest.fail("denied program executed"))

    async def deny(card):
        cards.append(card)
        return "deny"

    agent.tools.set_approval_handler(deny)
    result = asyncio.run(run(agent, "return await tools.probe() // \u202e"))
    assert "ToolApproval" in result["error"] and len(cards) == 1
    assert cards[0]["tool_name"] == "run_code" and "invisible_unicode_obfuscation" in str(cards)


def test_interactive_decisions_are_independent_and_not_replayed(agent):
    decisions, calls = [], []
    register(agent, "change", lambda: calls.append(1) or "done", risk="write", approval="always",
             manual_approval_check=lambda _: {"operation": "change", "kind": "script_ui_control"},
             permission_check=lambda _: None, permission_grant=lambda *_: None)

    async def answer(card):
        decisions.append(card["tool_name"])
        return "once" if len(decisions) == 1 else "deny"

    agent.tools.set_approval_handler(answer)

    async def scenario():
        result = await value(agent, """
            const first = await tools.change();
            try { await tools.change(); } catch(e) {
                return [first, e instanceof ToolCallError, e.message];
            }
        """)
        assert result[:2] == ["done", True] and "ToolApproval" in result[2]
        assert decisions == ["change", "change"] and calls == [1]

    asyncio.run(scenario())


def test_allowlist_recursion_hidden_controls_and_budget(agent, monkeypatch):
    calls = []
    register(agent, "probe", lambda: calls.append(1) or "ok")
    register(agent, "hidden", lambda: pytest.fail("hidden tool executed"), expose_by_default=False)
    async def scenario():
        for name in ("run_code", "code_cancel", "call_tool", "hidden"):
            assert "ToolDisabled" in (await run(agent, f"return await tools.{name}()"))["error"]
        agent.tool_allowlist = {"run_code"}
        assert "ToolDisabled" in (await run(agent, "return await tools.probe()"))["error"]
        agent.tool_allowlist = None
        assert "ToolCircuitOpen" in (await run(agent, "for(let i=0; i<3; i++) await tools.probe()"))["error"]
        assert calls == [1, 1]
        monkeypatch.setenv("RUN_CODE_MAX_TOOL_CALLS", "1")
        assert "budget" in (await run(agent, "await tools.probe(); await tools.probe()"))["error"]
        assert calls == [1, 1, 1]
    asyncio.run(scenario())


def test_concurrent_reads_and_write_barrier(agent):
    events, both = [], asyncio.Event()

    async def read():
        events.append("enter")
        if events.count("enter") == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 3)
        events.append("exit")
        return "read"

    register(agent, "observe", read, risk="read", ptc_observation=True)
    register(agent, "record", lambda: events.append("write") or "ok", risk="write")
    code = "return await Promise.all([tools.observe(), tools.observe(), tools.record()])"
    assert asyncio.run(value(agent, code)) == ["read", "read", "ok"]
    assert events == ["enter", "enter", "exit", "exit", "write"]


@pytest.mark.parametrize("code", [
    "return await tools.change()",
    "return await tools.execute_shell({command:'echo test'})",
    "return await store('value', 123)",
    "return await remove('value')",
])
def test_background_has_no_write_or_arbitrary_shell(agent, code):
    register(agent, "change", lambda: pytest.fail("background write"), risk="write")
    register_code_tools(agent.tools, agent._sandbox)
    async def scenario():
        result = await value(agent, code, yield_time_ms=5000)
        assert result["status"] == "failed" and "synchronous run_code" in result["error"]
        assert await value(agent, "return await keys()") == []
    asyncio.run(scenario())


def test_progress_cancellation_and_next_worker(agent, monkeypatch):
    monkeypatch.setenv("RUN_CODE_PREWARM", "1")
    async def scenario():
        try:
            assert await value(agent, "globalThis.prev = 1; return 2") == 2
            pool = agent.code_runtime.pool
            await asyncio.wait_for(pool.ready.wait(), 8)
            worker = pool.worker
            item = await value(agent, "print(typeof prev); await sleep(30000)", yield_time_ms=0)
            assert item["status"] == "running" and worker._astra_claimed
            key = item["execution_id"]
            for _ in range(50):
                status = json.loads(await agent.code_runtime.collect(key, 50))
                if status.get("partial_output"):
                    break
            assert status["partial_output"] == "undefined\n"
            event = await agent.tools.execute("code_cancel", {"execution_id": key})
            assert json.loads(event["output"])["status"] == "cancelled"
            assert worker.returncode is not None
            item = await value(agent, "await sleep(20); return 42", yield_time_ms=0)
            done = await agent.tools.execute("code_wait", {"execution_id": item["execution_id"]})
            assert json.loads(done["output"])["output"] == "42"
        finally:
            await agent.code_runtime.close()
    asyncio.run(scenario())


def test_temporary_state_is_scoped_and_tracks_sources(agent, tmp_path):
    register_file_tools(agent.tools, str(tmp_path))
    source = tmp_path / "a.txt"
    source.write_text("v1")
    async def scenario():
        assert await value(agent, "return await store('a',await tools.read_file({path:'a.txt'}))")
        assert "v1" in await value(agent, "return await load('a')")
        source.write_text("v2")
        assert await value(agent, "return [await load('a'),await keys()]") == [None, []]
        assert await value(agent, "await store('b', 1); return await remove('b')")
        assert await value(agent, "return await store('a', 2)")
        agent.context.workspace = str(tmp_path / "other")
        assert await value(agent, "return await keys()") == []
    asyncio.run(scenario())


@pytest.mark.parametrize(("code", "error"), [
    ("while(true) {}", "exception: QuickJS CPU limit exceeded (2s)"),
    ("await Promise.resolve(); while(true) {}", "exception: QuickJS CPU limit exceeded (2s)"),
    ("for (;;) await Promise.resolve()", "exception: QuickJS CPU limit exceeded (2s)"),
    ("return new ArrayBuffer(128*1024*1024)", "memory"),
    ("function f(){return f()+1} return f()", "stack"),
    ("return new Promise(() => {})", "Unresolved"),
    ("return 'x'.repeat(1100000)", "message limit"),
    ("let a=1; for(let i=0;i<60;i++) a=[a]; return a", "nesting limit"),
    ("return 'x'.repeat(33000)", "output exceeded"),
    ("print('x'.repeat(33000))", "print limit"),
])
def test_limits_and_cleanup(agent, code, error):
    async def scenario():
        result = await execute_run_code(agent, code, "Resource check", timeout=7)
        assert getattr(result, "kind", None) and error in result, result[:250]
        assert await value(agent, "return 1") == 1
    asyncio.run(scenario())


def test_wall_time_is_separate_from_cpu(agent):
    result = asyncio.run(execute_run_code(agent, "await sleep(30000)", "test timer", timeout=0.1))
    assert result.kind == "timeout"


def test_missing_engine_or_worker_failure_has_no_fallback(agent, monkeypatch):
    attempts = []

    async def broken(*args, **kwargs):
        attempts.append(args)
        raise OSError("worker failed")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", broken)
    assert "worker failed" in asyncio.run(run(agent, "return 42"))["error"]
    assert len(attempts) == 1 and "-S" in attempts[0]
    monkeypatch.setattr(code_mode, "_quickjs_available", lambda: False)
    assert agent.new_conversation_code_mode() == "native"
    assert asyncio.run(run(agent, "return 42"))["code"] == "sandbox_denied"
    assert len(attempts) == 1


def test_inspection_is_bound_to_source_owner_backend_and_once(agent, monkeypatch):
    active = agent._sandbox
    plan = code_mode._inspect_host_program(active, "return 1")
    plan.owner = active
    assert plan.kind == "quickjs"
    receipt = host_execution.Receipt(plan, False)

    async def scenario():
        result = await execute_run_code(agent, "return 2", "changed", _host_receipt=receipt)
        assert result.kind == "shell_hardline_denied" and not receipt.used
        monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
        result = await execute_run_code(agent, "return 1", "changed", _host_receipt=receipt)
        assert result.kind == "sandbox" and not receipt.used
        monkeypatch.delenv("RUN_CODE_ALLOW_HOST")
        agent._sandbox = LocalSandbox(workdir=active.workdir)
        result = await execute_run_code(agent, "return 1", "changed", _host_receipt=receipt)
        assert result.kind == "sandbox" and not receipt.used
        agent._sandbox = active
        assert await execute_run_code(agent, "return 1", "valid", _host_receipt=receipt) == "1"
        assert receipt.used
        assert (await execute_run_code(agent, "return 1", "reuse", _host_receipt=receipt)).kind == "shell_hardline_denied"
    asyncio.run(scenario())


def test_unused_saved_tool_list_does_not_warn_about_a_language_change(agent, tmp_path):
    def descriptions():
        return {s["function"]["name"]: s["function"]["description"]
                for s in agent._available_tool_schemas(set(), {}, set())}

    agent._ensure_session_guidance()
    assert "QuickJS" in descriptions()["run_code"]
    agent._sandbox = DockerSandbox(workdir=str(tmp_path))
    agent.prompt_cache_stable_tools = False
    agent.progressive_tools = False
    register(agent, "added_since_restore", lambda: "ok", risk="read")
    current = descriptions()
    assert "added_since_restore" in current and "Python" in current["run_code"]
    status = agent.guidance_status()
    assert not status["pending"]["tools"] and "QuickJS" not in status["message"]


def test_frozen_schemas_never_cross_interpreters(agent, tmp_path):
    local = agent._sandbox
    docker = DockerSandbox(workdir=str(tmp_path))
    native = NativeSandbox(workdir=str(tmp_path))
    router = SandboxRouter(local, local_factory=lambda: local, docker_factory=lambda: docker,
                           native_factory=lambda: native)
    agent._sandbox = router
    assert uses_quickjs(router) and not uses_quickjs(native) and not uses_quickjs(docker)
    agent.context.guidance_snapshot = {"version": 1}
    def schemas():
        return agent._available_tool_schemas(set(), {}, set())
    async def scenario():
        js = schemas()
        assert "QuickJS" in str(js) and await value(agent, "return 7") == 7
        router.switch("docker")
        assert schemas() == js
        denied = await run(agent, "return 7")
        assert denied["code"] == "sandbox_denied" and "/guidance refresh --now" in denied["error"]
        agent.context.guidance_snapshot.pop("tools")
        python = schemas()
        assert "QuickJS" not in str(python) and "Python" in str(python)
        router.switch("local")
        assert schemas() == python
        denied = await run(agent, "return 7")
        assert denied["code"] == "sandbox_denied" and "/guidance refresh --now" in denied["error"]
        agent.context.guidance_snapshot.pop("tools")
        assert schemas() == js
        assert await value(agent, "return 9") == 9
    asyncio.run(scenario())


@pytest.mark.parametrize("where", ["outer", "inner"])
@pytest.mark.parametrize("switch_back", [False, True])
def test_sandbox_changed_during_approval_revokes_pending_dispatch(agent, tmp_path, where, switch_back):
    local = agent._sandbox
    router = SandboxRouter(local, local_factory=lambda: local, docker_factory=lambda: DockerSandbox(workdir=str(tmp_path)))
    agent._sandbox = router
    calls, cards = [], []
    register(agent, "change", lambda: calls.append("entered") or "done", risk="write", approval="always")

    async def approve(card):
        cards.append(card["tool_name"])
        router.switch("docker")
        if switch_back:
            router.switch("local")
        return "once"

    agent.tools.set_approval_handler(approve)
    code = "return await tools.change()"
    if where == "outer":
        code += " // \u202e"
    result = asyncio.run(run(agent, code))
    assert cards == ["run_code" if where == "outer" else "change"]
    assert result["error"] and not calls, result
    if where == "outer":
        assert result["code"] == "approval_expired", result


@pytest.mark.parametrize("change", ["language", "frozen_language", "hidden", "switch_back", "unchanged"])
def test_model_request_binds_runtime_even_without_frozen_schemas(agent, monkeypatch, change):
    from agent.core.msg import ContentBlock, Msg

    calls = []
    register(agent, "observe", lambda: calls.append("ran") or "observed", risk="read")
    agent.prompt_cache_stable_tools = change == "frozen_language"
    agent.progressive_tools = False
    local = agent._sandbox
    router = SandboxRouter(local, local_factory=lambda: local, docker_factory=lambda: DockerSandbox(workdir=local.workdir))
    agent._sandbox = router
    expose = change != "hidden"
    if not expose:
        agent.code_mode = "native"

    class Model:
        sent = False

        async def chat_stream(self, messages, tools):
            if self.sent:
                yield dict(type="done", content="Done", usage=None)
                return
            self.sent = True
            assert ("QuickJS" in str(tools)) == expose
            if change == "switch_back":
                router.switch("docker")
                router.switch("local")
            elif change in {"language", "frozen_language"}:
                monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
            args = dict(code="return await tools.observe()", description="Check the selected execution language")
            yield dict(type="tool_calls", calls=[dict(id="js", name="run_code", arguments=json.dumps(args))],
                       content="", reasoning_content="", usage=None)

    async def scenario():
        agent.llm = Model()
        message = Msg(content=[ContentBlock.text("Check runtime")], id="test")
        events = [e async for e in agent.reply_stream(message)]
        result = next(e for e in events if e["type"] == "tool_result" and e["name"] == "run_code")
        if change == "unchanged":
            assert not result.get("error") and calls == ["ran"], result
        else:
            assert result["error"] and not calls, result
            assert ("/guidance refresh --now" in result["error"]) == (change == "frozen_language")

    asyncio.run(scenario())


@pytest.mark.parametrize("expr", ["tools.change()", "store('item', 1)"])
def test_missing_await_does_not_dispatch_or_report_success(agent, expr):
    calls = []
    register(agent, "change", lambda: calls.append(1) or "done", risk="write")

    async def scenario():
        result = await run(agent, expr + "; return 'success'")
        assert "await" in result["error"].lower() and not calls, result
        assert await value(agent, "return await keys()") == []

    asyncio.run(scenario())


def test_early_return_with_inflight_rpc_cannot_mask_approval_denial(agent):
    cards = []
    register(agent, "gated", lambda: pytest.fail("denied tool executed"), risk="read", approval="always")

    async def deny(card):
        cards.append(card["tool_name"])
        await asyncio.sleep(0.1)
        return "deny"

    agent.tools.set_approval_handler(deny)
    async def scenario():
        result = await run(agent, "return await Promise.race([tools.gated(), sleep(5)])")
        assert result["error"] and "repeat" in result["error"] and cards == ["gated"], result
        assert await value(agent, "return await Promise.race([Promise.resolve(42), sleep(30000)])") == 42
    asyncio.run(scenario())


def test_multiple_awaits_share_a_single_authorized_call(agent):
    calls = []
    register(agent, "once", lambda: calls.append(1) or "ok", risk="write")
    code = "const job = tools.once(); return await Promise.all([job, job])"
    assert asyncio.run(value(agent, code)) == ["ok", "ok"]
    assert calls == [1]


def test_unverified_reads_keep_the_store_refusal_from_main(agent, tmp_path):
    register_file_tools(agent.tools, str(tmp_path))
    (tmp_path / "a.txt").write_text("fixture")
    result = asyncio.run(run(agent, "await tools.stat_file({path:'a.txt'}); return await store('key', 1)"))
    assert "Cannot verify stat_file" in result["error"] and "read_file" in result["error"]


def test_javascript_template_lines_reach_the_tool_unchanged(agent):
    observed = []
    register(agent, "record", lambda text: observed.append(text) or "recorded")
    result = asyncio.run(value(agent, "return await tools.record({text: `first\n    next\n\nlast`})"))
    assert result == "recorded"
    assert observed == ["first\n    next\n\nlast"]
