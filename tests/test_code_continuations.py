"""Host-enabled offline fixtures. No model server or persistent workspace required."""
import asyncio
import json
import os
from types import SimpleNamespace

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.code_mode import register_run_code_tool
from agent.runtime.code_state import CodeState, Observations
from agent.runtime.react import ReActAgent
from agent.runtime.task_store import TaskStore
from agent.runtime.tools import web
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.sandbox.local import LocalSandbox


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    monkeypatch.setenv("RUN_CODE_PREWARM", "0")
    registry = ToolRegistry(artifact_dir=tmp_path / "results")
    runner = ReActAgent("test", SimpleNamespace(), registry, code_mode="both", tool_concurrency=2)
    runner._sandbox = LocalSandbox(workdir=str(tmp_path))
    register_run_code_tool(registry, lambda: runner)
    return runner


async def call(agent, name, **args):
    event = await agent.tools.execute(name, args)
    assert not event.get("error"), event
    return json.loads(event["output"])


async def program(agent, code, **args):
    return await call(agent, "run_code", code=code, description="test a bounded program", **args)


def register(agent, name, fn, **kw):
    kw.setdefault("ptc_observation", kw.get("risk", "read") == "read")
    agent.tools.register(ToolDef(name, "offline tool", {"type": "object", "properties": {}}, fn, group="core", **kw))


def test_yield_progress_poll_and_resume_exactly_once(agent):
    observed = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def read():
        observed.append(1)
        entered.set()
        await release.wait()
        return "ready"

    register(agent, "slow", read)

    async def scenario():
        response = await program(agent, "print('started')\nreturn await tools.slow()", yield_time_ms=0)
        assert response["status"] == "running"
        key = response["execution_id"]
        await asyncio.wait_for(entered.wait(), 5)
        poll = await call(agent, "code_wait", execution_id=key, wait_ms=0)
        assert poll["partial_output"] == "started\n"
        waiter = asyncio.create_task(agent.code_runtime.collect(key, 5000))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        done = await call(agent, "code_wait", execution_id=key)
        assert done == {"execution_id": key, "status": "completed", "output": 'started\n"ready"'}
        assert await call(agent, "code_wait", execution_id=key) == done
        assert await call(agent, "code_cancel", execution_id=key) == done
        assert observed == [1] and not agent.code_runtime.notices()

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["cancel", "turn", "scope", "close"])
def test_stop_drains_started_nested_calls(agent, action):
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def read():
        entered.set()
        try:
            await asyncio.sleep(30)
        finally:
            stopped.set()

    register(agent, "slow", read)

    async def scenario():
        key = (await program(agent, "await tools.slow()", yield_time_ms=1))["execution_id"]
        await asyncio.wait_for(entered.wait(), 5)
        if action == "cancel":
            result = await call(agent, "code_cancel", execution_id=key)
            assert result["status"] == "cancelled"
        elif action == "turn":
            await agent.code_runtime.finish_turn()
        elif action == "scope":
            agent.context._session_branch_id = "other"
            result = await agent.tools.execute("code_wait", {"execution_id": key})
            assert result["code"] == "code_execution"
            await agent.code_runtime.join()
        else:
            await agent.code_runtime.close()
        assert stopped.is_set()
        assert not agent.code_runtime.notices()

    asyncio.run(scenario())


def test_mutation_waits_for_yielded_reads_and_uncollected_notice_is_once(agent):
    events = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def read():
        entered.set()
        await release.wait()
        events.append("read")
        return "ok"

    async def write():
        events.append("write")
        return "ok"

    register(agent, "slow", read)
    register(agent, "change", write, risk="write")

    async def scenario():
        item = await program(agent, "await tools.slow()", yield_time_ms=0)
        await asyncio.wait_for(entered.wait(), 5)
        writer = asyncio.create_task(agent._execute_tool_calls([{"id": "w", "name": "change", "arguments": "{}"}]))
        await asyncio.sleep(0.05)
        assert not events
        release.set()
        await writer
        assert events == ["read", "write"]
        agent._admit_background_notices()
        agent._admit_background_notices()
        assert str(agent.context.messages).count("run_code " + item["execution_id"]) == 1
        for code in ["await tools.change()", "await tools.code_cancel(execution_id='x')", "await tools.run_code()"]:
            denied = await program(agent, code, yield_time_ms=5000)
            assert denied["status"] == "failed" and "ToolDisabled" in denied["error"]
        assert events == ["read", "write"]

    asyncio.run(scenario())


def test_async_reads_exclude_control_tools_and_direct_io(agent, tmp_path):
    calls = []
    register(agent, "delegate_task", lambda: calls.append(True) or "ok", ptc_observation=False)

    async def scenario():
        for code in (
            "await tools.delegate_task()",
            "await asyncio.sleep(.01)\nopen('late.txt', 'w').write('data')",
            "from pathlib import Path\nPath('late.txt').write_text('data')",
            "await store('attempt', 1)",
            "await asyncio.create_subprocess_exec('unused')",
        ):
            result = await program(agent, code, yield_time_ms=5000)
            assert result["status"] == "failed", result
        assert not calls and not (tmp_path / "late.txt").exists()
        assert not agent.code_runtime.state.entries
        assert await program(agent, "import pathlib\nreturn await tools.delegate_task()") == "ok"
        assert calls == [True]
        result = await program(agent, "import json\nreturn [json.loads('7') for _ in range(2)]", yield_time_ms=5000)
        assert json.loads(result["output"]) == [7, 7]

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["store('note', 2)", "delete('note')"])
def test_async_state_write_explains_how_to_retry_and_preserves_value(agent, operation):
    async def scenario():
        assert await program(agent, "return await store('note', 1)")
        code = (
            f"try:\n    await {operation}\n"
            "except ToolCallError as exc:\n    return [str(exc), await load('note'), await keys()]"
        )
        item = await program(agent, code, yield_time_ms=0)
        final = await call(agent, "code_wait", execution_id=item["execution_id"])
        assert final["status"] == "completed", final
        message, value, names = json.loads(final["output"])
        assert "synchronous run_code" in message and "yield_time_ms" in message
        assert value == 1 and names == ["note"]
        assert await program(agent, "return await delete('note')")

    asyncio.run(scenario())


def test_repeated_stop_does_not_interrupt_teardown(agent):
    runtime = agent.code_runtime
    entered, release, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def run(item):
        item.started.set()
        try:
            await asyncio.sleep(60)
        finally:
            entered.set()
            await release.wait()
            cleaned.set()

    async def scenario():
        key = json.loads(await runtime.start(run, 0))["execution_id"]
        stopper = asyncio.create_task(runtime.collect(key, 0, cancel=True))
        await asyncio.wait_for(entered.wait(), 3)
        stopper.cancel()
        await asyncio.sleep(0)
        runtime.invalidate()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await stopper
        await runtime.finish_turn()
        assert cleaned.is_set()

    asyncio.run(scenario())


def test_deadline_keeps_running_after_return(agent, monkeypatch):
    monkeypatch.setenv("RUN_CODE_TIMEOUT_SECONDS", "1")
    async def scenario():
        result = await program(agent, "await asyncio.sleep(30)", yield_time_ms=0)
        final = await call(agent, "code_wait", execution_id=result["execution_id"], wait_ms=9000)
        assert final["status"] == "failed" and final["code"] == "timeout"
    asyncio.run(scenario())


def test_background_and_foreground_share_capacity(agent):
    started, release = asyncio.Event(), asyncio.Event()
    active, peak = 0, 0

    async def read():
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 2:
            started.set()
        try:
            await release.wait()
            return "done"
        finally:
            active -= 1

    register(agent, "slow", read)

    async def scenario():
        item = await program(agent, "return await tools.gather(tools.slow(), tools.slow())", yield_time_ms=0)
        await asyncio.wait_for(started.wait(), 5)
        other = asyncio.create_task(agent._execute_tool_calls([{"id": "direct", "name": "slow", "arguments": "{}"}]))
        await asyncio.sleep(.05)
        assert peak == 2 and not other.done()
        release.set()
        assert (await other)[0]["output"] == "done"
        final = await call(agent, "code_wait", execution_id=item["execution_id"])
        assert json.loads(final["output"]) == ["done", "done"]
        assert peak == 2 and active == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["batch", "ptc", "yielded"])
def test_fetch_url_overlaps_distinct_reads_and_reuses_same_task_result(agent, tmp_path, monkeypatch, mode):
    barrier = asyncio.Barrier(2)
    fetched = []

    async def public(url):
        return ""

    async def page(client, url, **kwargs):
        fetched.append(url)
        await asyncio.wait_for(barrier.wait(), 3)
        return "body-" + url

    monkeypatch.setattr(web, "_public_url_problem", public)
    monkeypatch.setattr(web, "fetch_page_text", page)
    web.register_web_tools(agent.tools, None)
    agent.tool_concurrency = 3
    agent.task_store = TaskStore(tmp_path / "tasks.db")
    task_id = agent.task_store.start_run("id", "fetch pages", session_id="test", model="test")["id"]

    async def scenario():
        urls = ["https://example.test/one", "https://example.test/one", "https://example.test/two"]
        if mode == "batch":
            calls = [dict(id=str(i), name="fetch_url", arguments=json.dumps({"url": url})) for i, url in enumerate(urls)]
        else:
            args = dict(code=f"return await tools.gather(*[tools.fetch_url(url=u) for u in {urls!r}])",
                        description="Fetch pages")
            if mode == "yielded":
                args["yield_time_ms"] = 0
            calls = [dict(id="ptc", name="run_code", arguments=json.dumps(args))]
        events = await agent._execute_tool_calls(calls, task_id=task_id)
        assert not any(e.get("error") for e in events), events
        if mode == "batch":
            result = [e["output"] for e in events]
        else:
            result = json.loads(events[0]["output"])
            if mode == "yielded":
                result = await call(agent, "code_wait", execution_id=result["execution_id"])
                assert result["status"] == "completed", result
                result = json.loads(result["output"])
        assert all("body-" + url in value for url, value in zip(urls, result, strict=True))
        assert sorted(fetched) == sorted(set(urls))

    asyncio.run(scenario())


def test_async_denial_and_foreign_handles(agent):
    called = []

    async def reject(payload):
        called.append(payload["tool_name"])
        return "deny"

    register(agent, "gated", lambda: pytest.fail("denied read executed"), approval="always")
    agent.tools.set_approval_handler(reject)

    async def scenario():
        item = await program(agent, "return await tools.gated()", yield_time_ms=0)
        key = item["execution_id"]
        final = await call(agent, "code_wait", execution_id=key)
        assert called == ["gated"] and final["status"] == "failed" and "ToolApproval" in final["error"]
        stranger = ReActAgent("other", SimpleNamespace(), ToolRegistry(), code_mode="both")
        with pytest.raises(ValueError, match="Unknown"):
            await stranger.code_runtime.collect(key, 0, cancel=True)
    asyncio.run(scenario())


def test_live_limit_and_reset(agent):
    async def scenario():
        program_args = {"code": "await asyncio.sleep(20)", "description": "delayed read", "yield_time_ms": 0}
        for _ in range(4):
            assert (await call(agent, "run_code", **program_args))["status"] == "running"
        result = await agent.tools.execute("run_code", program_args)
        assert result["code"] == "code_execution" and "Four programs" in result["error"]
        agent.end_session("reset")
        await agent.code_runtime.join()
        assert not agent.code_runtime.running
    asyncio.run(scenario())


def test_old_tool_snapshot_cannot_launch_uncollectable_program(agent, monkeypatch):
    old = [{"function": {"name": "run_code"}}]
    monkeypatch.setattr(agent, "_applied_tool_schemas", lambda: old)
    agent.tools.conversation_core = frozenset({"run_code"})
    assert not agent.tools.is_deferred("code_wait")
    result = asyncio.run(agent.tools.execute("run_code", {"code": "return 1", "description": "probe", "yield_time_ms": 0}))
    assert result["code"] == "unavailable" and not agent.code_runtime.running


def test_json_state_tracks_changes_and_transitive_reads(agent, tmp_path):
    register_file_tools(agent.tools, str(tmp_path))
    source = tmp_path / "report.txt"
    source.write_text("before", encoding="utf-8")
    async def scenario():
        assert await program(agent, "x=await tools.read_file(path='report.txt')\nreturn await store('doc', [x, 3])")
        assert await program(agent, "return await store('copy', await load('doc'))")
        assert await program(agent, "return await keys()") == ["copy", "doc"]
        assert await program(agent, "return (await load('copy'))[1]") == 3
        original = source.stat()
        source.write_text("change", encoding="utf-8")
        os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
        assert await program(agent, "return [await load('copy'), await keys()]") == [None, []]
    asyncio.run(scenario())


@pytest.mark.parametrize(("name", "arguments"), [
    ("stat_file", {"path": "report.txt"}),
    ("search_text", {"pattern": "needle"}),
    ("search_files", {"pattern": "*.txt"}),
])
def test_store_identifies_the_read_that_prevents_reuse(agent, tmp_path, name, arguments):
    register_file_tools(agent.tools, str(tmp_path))
    (tmp_path / "report.txt").write_text("needle", encoding="utf-8")

    async def scenario():
        code = f"await tools.{name}(**{arguments!r})\nreturn await store('x', 123)"
        result = await agent.tools.execute("run_code", {"code": code, "description": "Check reuse guidance"})
        error = result["error"]
        assert "[CodeState]" in error and name in error and "read_file" in error
        assert "report.txt" not in error
        assert await program(agent, "return await keys()") == []
        assert await program(agent, "return await store('x', await tools.read_file(path='report.txt'))")

    asyncio.run(scenario())


def test_shell_state_is_a_snapshot_until_the_command_is_rerun(agent, tmp_path):
    register_code_tools(agent.tools, agent._sandbox)
    source = tmp_path / "report.txt"
    source.write_text("before", encoding="utf-8")
    command = "type report.txt" if os.name == "nt" else "cat report.txt"
    read = f"await tools.execute_shell(command={command!r})"

    async def scenario():
        assert await program(agent, f"return await store('report', {read})")
        source.write_text("after", encoding="utf-8")
        assert await program(agent, f"return [await load('report'), {read}]") == ["before", "after"]

    asyncio.run(scenario())
    schemas = agent._available_tool_schemas(set(), {}, set())
    help_text = next(s["function"]["description"] for s in schemas if s["function"]["name"] == "run_code")
    assert "snapshot" in help_text.lower() and "rerun" in help_text.lower()
    assert "stat_file" in help_text and "search_text" in help_text


@pytest.mark.parametrize("change", ["branch", "approval", "workspace", "reset", "policy"])
def test_store_lifetime_and_scope(agent, tmp_path, change):
    async def scenario():
        assert await program(agent, "return await store('note', {'i': 12})")
        assert await program(agent, "return await load('note')") == {"i": 12}
        if change == "branch":
            agent.context._session_branch_id = "b"
        elif change == "approval":
            agent.tools.approval_tier = "manual" if agent.tools.yolo else "yolo"
        elif change == "policy":
            agent.tools.policy.deny("read_file")
        elif change == "reset":
            agent.reset_conversation()
        else:
            other = tmp_path / "other"
            other.mkdir()
            agent._sandbox = LocalSandbox(workdir=str(other))
        assert await program(agent, "return await keys()") == []
    asyncio.run(scenario())


def test_state_limits_expiry_and_sensitive_rejection():
    async def scenario():
        state = CodeState()
        sources = Observations()
        async def put(value, key="item"):
            return await state.apply(dict(action="store", key=key, value=value), sources)
        for data in (float("nan"), {"api_key": "not-real"}, "x " * 150000):
            with pytest.raises(ValueError):
                await put(data)
        state.max_keys = 1
        state.max_total = 12
        await put(3)
        with pytest.raises(ValueError):
            await put(4, "another")
        with pytest.raises(ValueError):
            await put("a long message")
        assert await state.apply(dict(action="load", key="item"), sources) == 3
        assert await state.apply(dict(action="delete", key="item"), sources)
        state.ttl = 0
        await put(5)
        assert await state.apply(dict(action="keys"), sources) == []
        state.ttl = 60
        state.bind(("original-policy",))
        await put(10)
        state.bind(("changed-policy",))
        assert await state.apply(dict(action="keys"), sources) == []
    asyncio.run(scenario())


@pytest.mark.parametrize("options", ["", ",include_metadata=True", ",offset=1,limit=1", ",byte_offset=6,limit=1"])
def test_replaced_same_size_file_rejected_before_first_store(agent, tmp_path, options):
    register_file_tools(agent.tools, str(tmp_path))
    source = tmp_path / "source.txt"
    source.write_bytes(b"first\nold\nlast\n")
    original = source.stat()

    def replace():
        source.write_bytes(b"first\nnew\nlast\n")
        os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
        return "ok"

    register(agent, "replace_read", replace, risk="write")

    async def scenario():
        result = await agent.tools.execute("run_code", {
            "description": "Refuse obsolete snapshot",
            "code": (f"x=await tools.read_file(path='source.txt'{options})\n"
                     "await tools.replace_read()\nawait store('value','old' in x)"),
        })
        assert "Source changed before store" in result["error"]
        assert await program(agent, "return await keys()") == []
    asyncio.run(scenario())


def test_escaped_async_output_remains_valid_json(agent):
    agent.tools.max_inline_chars = 1024

    async def scenario():
        result = await program(agent, "print('\"' * 3000)", yield_time_ms=5000)
        assert result["status"] == "failed" and result["code"] == "output_limit"
        again = await call(agent, "code_wait", execution_id=result["execution_id"])
        assert again == result

    asyncio.run(scenario())


def test_worker_single_use_expiration_and_no_global_leak(agent, monkeypatch):
    monkeypatch.setenv("RUN_CODE_PREWARM", "1")
    runtime = agent.code_runtime
    async def scenario():
        try:
            first = await program(agent, "import os\nos.environ['MY_TEMP']='hello'\nreturn os.getpid()")
            pool = runtime.pool
            await asyncio.wait_for(pool.ready.wait(), 5)
            fresh = pool.worker
            assert fresh.pid != first
            second = await program(agent, "import os\nreturn [os.getpid(), os.getenv('MY_TEMP')]")
            # Windows venv launchers can have a different PID than their interpreter.
            assert second[0] != first and second[1] is None
            assert fresh._astra_claimed and fresh.returncode == 0
            await asyncio.wait_for(pool.ready.wait(), 5)
            stale = pool.worker
            monkeypatch.setenv("PTC_TEST_VARIABLE", "changed")
            pool.ttl = .2
            assert await program(agent, "import os\nreturn os.getpid()") != stale.pid
            await asyncio.wait_for(pool.ready.wait(), 5)
            expired = pool.worker
            await asyncio.wait_for(pool.idle, 5)
            assert expired.returncode is not None and pool.worker is None
        finally:
            await runtime.close()
        assert stale.returncode is not None and not runtime.pool.retiring
    asyncio.run(scenario())


def test_async_controls_only_with_visible_program(agent):
    for mode in ("code", "both", "native"):
        agent.code_mode = mode
        schemas = agent._apply_code_mode(agent.tools.to_openai_tools())
        names = {s["function"]["name"] for s in schemas}
        assert names == (set() if mode == "native" else {"run_code", "code_wait", "code_cancel"})
        if "run_code" in names:
            run = next(s["function"] for s in schemas if s["function"]["name"] == "run_code")
            hint = run["parameters"]["properties"]["yield_time_ms"]["description"]
            assert "Local sandbox" in hint and "Native" in hint and "Git" in hint
            assert "store" in hint and "delete" in hint and "synchronous" in hint
    agent.code_mode = "both"
    agent.tool_allowlist = {"run_code"}
    schemas = agent._apply_code_mode([s for s in agent.tools.to_openai_tools() if s["function"]["name"] == "run_code"])
    assert "yield_time_ms" not in schemas[0]["function"]["parameters"]["properties"]


def test_iteration_budget_reaps_program_before_done(agent):
    class Model:
        calls = 0

        async def chat_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                args = dict(code="await asyncio.sleep(30)", description="Wait", yield_time_ms=0)
                yield dict(type="tool_calls", calls=[dict(id="r", name="run_code", arguments=json.dumps(args))],
                           content="", reasoning_content="", usage=None)
            else:
                yield dict(type="done", content="stopped", usage=None)

    agent.max_iterations = 1
    agent.llm = Model()

    async def scenario():
        stream = agent.reply_stream(Msg(content=[ContentBlock.text("compute")], id="budget"))
        task = None
        try:
            async for event in stream:
                if agent.code_runtime.running:
                    task = next(iter(agent.code_runtime.running.values())).task
                if event["type"] == "done":
                    assert task is not None and task.done() and not agent.code_runtime.running
                    break
            else:
                pytest.fail("no final event")
        finally:
            await stream.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("finish_in_stream", [False, True])
@pytest.mark.parametrize("show_reasoning", [False, True])
def test_real_react_final_join_and_notification(agent, tmp_path, finish_in_stream, show_reasoning):
    agent.context.set_session(str(tmp_path / "session.json"))
    agent.context.show_reasoning = show_reasoning
    release = asyncio.Event()

    async def slow():
        await release.wait()
        return "result-ready"

    register(agent, "slow", slow)

    class Model:
        count = 0

        async def chat_stream(self, messages, tools):
            self.count += 1
            if self.count == 1:
                args = dict(code="return await tools.slow()", description="Wait then compute", yield_time_ms=0)
                yield dict(type="tool_calls", calls=[dict(id="r", name="run_code", arguments=json.dumps(args))],
                           content="", reasoning_content="", usage=None)
            elif self.count == 2:
                key = next(iter(agent.code_runtime.running))
                yield dict(type="chunk", content="check")
                yield dict(type="reasoning", content="poll-summary")
                yield dict(type="chunk", content="ing")
                yield dict(type="tool_calls", calls=[dict(id="poll", name="code_wait",
                           arguments=json.dumps({"execution_id": key, "wait_ms": 0}))], content="checking", usage=None)
            elif self.count == 3:
                yield dict(type="reasoning", content="discarded-summary")
                yield dict(type="chunk", content="draft")
                release.set()
                if finish_in_stream:
                    await asyncio.wait_for(agent.code_runtime.join(), 5)
                yield dict(type="chunk", content=" answer")
                yield dict(type="done", content="draft answer", usage=None)
            elif self.count == 4:
                assert "code_wait(execution_id=" in str(messages)
                assert "draft answer" not in str(messages)
                key = next(iter(agent.code_runtime.running))
                yield dict(type="tool_calls", calls=[dict(id="w", name="code_wait",
                           arguments=json.dumps({"execution_id": key}))], content="", reasoning_content="", usage=None)
            else:
                assert "result-ready" in messages[-1]["content"]
                yield dict(type="chunk", content="fin")
                yield dict(type="chunk", content="ished")
                yield dict(type="done", content="finished", usage=None)

    model = Model()
    agent.llm = model
    async def scenario():
        events = [e async for e in agent.reply_stream(Msg(content=[ContentBlock.text("compute")], id="test"))]
        assert events[-1]["type"] == "done" and "finished" in str(agent.context.messages[-1]), events[-3:]
        displayed = [(e["type"], e["content"]) for e in events if e["type"] in {"chunk", "reasoning"}]
        expected = [("chunk", "check"), ("chunk", "ing"), ("chunk", "fin"), ("chunk", "ished")]
        if show_reasoning:
            expected.insert(1, ("reasoning", "poll-summary"))
        assert displayed == expected
        assert "draft answer" not in str(agent.context.messages)
        assert model.count == 5
        assert not agent.code_runtime.running
    asyncio.run(scenario())


def verify_native_continuation(native, tools, monkeypatch):
    monkeypatch.delenv("RUN_CODE_ALLOW_HOST", raising=False)
    monkeypatch.setenv("ASTRA_P2_FAKE_CREDENTIAL", "synthetic")
    agent = ReActAgent("native", SimpleNamespace(), tools, code_mode="both")
    agent._sandbox = native
    register_run_code_tool(tools, lambda: agent)

    async def scenario():
        async def run(code, **kwargs):
            result = await tools.execute("run_code", dict(code=code, description="Native continuation", **kwargs))
            assert not result["error"], result
            return json.loads(result["output"])

        try:
            assert await run("import os\nawait store('value', [3,4])\nreturn [os.getenv('ASTRA_P2_FAKE_CREDENTIAL')]") == [None]
            pool = agent.code_runtime.pool
            await asyncio.wait_for(pool.ready.wait(), 10)
            worker = pool.worker
            assert worker is not None
            first = await run("import json\nawait asyncio.sleep(.1)\nreturn json.loads(json.dumps(await load('value')))",
                              yield_time_ms=0)
            assert first["status"] == "running"
            assert worker._astra_claimed
            result = await tools.execute("code_wait", {"execution_id": first["execution_id"]})
            final = json.loads(result["output"])
            assert final["status"] == "completed" and json.loads(final["output"]) == [3, 4]
        finally:
            await agent.code_runtime.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("name,contents", [
    ("task.py", "def value():\n    return 42\n\nprint(value())\n"),
    ("jobs.yaml", "jobs:\n  build:\n    steps:\n      - run: echo ok\n"),
    ("plan.md", "# 计划\n\n  - keep spaces\n  \n\tcode\u2028part two\n"),
])
def test_run_code_writes_the_literal_bytes_it_was_given(agent, tmp_path, name, contents):
    code = f'''from pathlib import Path
text = """{contents}"""
Path({name!r}).write_bytes(text.encode("utf-8"))
return "written"'''

    async def scenario():
        assert await program(agent, code) == "written"
        assert (tmp_path / name).read_bytes() == contents.encode("utf-8")

    asyncio.run(scenario())


@pytest.mark.parametrize("yielded", [False, True])
def test_ptc_keeps_literal_indentation_and_line_continuations_in_both_execution_modes(agent, yielded):
    code = (
        '    value = """first\n'
        '      second\n'
        '    \n'
        '       third"""\n'
        '    await asyncio.sleep(0)\n'
        '    return [value, "left\\\n'
        '    right"]'
    )

    async def scenario():
        expected = ["first\n      second\n    \n       third", "left    right"]
        if yielded:
            result = await program(agent, code, yield_time_ms=5000)
            assert result["status"] == "completed", result
            assert json.loads(result["output"]) == expected
        else:
            assert await program(agent, code) == expected

    asyncio.run(scenario())
