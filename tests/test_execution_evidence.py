"""Execution receipts survive real tools, process lifecycle, and durable shaping."""

import asyncio
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.coding_contracts import append_check, new_contract
from agent.runtime.goal_checks import evaluate_checks
from agent.runtime.react import ReActAgent
from agent.runtime.task_store import TaskStore, format_task_detail
from agent.runtime.tool_execution import ExecutionResult
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.local import LocalSandbox


@pytest.mark.parametrize("tool,args,code", [
    ("execute_python", {"code": "print('ok')"}, 0),
    ("execute_python", {"code": "raise SystemExit(7)"}, 7),
    ("execute_shell", {"command": "exit 9"}, 9),
])
def test_local_execution_receipt_survives_registry(tool, args, code, tmp_path):
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=3, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        try:
            result = await registry.execute(tool, {**args, "foreground_yield_ms": 0})
            assert result["execution"] == {"status": "completed", "exit_code": code}
            safe = registry.persistence_safe_result(registry.get(tool), result)
            assert json.loads(json.dumps(safe))["execution"] == result["execution"]
            context = ReActAgent._tool_result_context({**result, "name": tool, "tool_output": result.get("output")})
            assert "status: success" not in context if code else "status: success" in context
        finally:
            await sandbox.close()
    asyncio.run(run())


@pytest.mark.skipif(os.name == "nt", reason="Host Bash and POSIX directory rename")
@pytest.mark.parametrize("mode", ["direct", "supervised", "background"])
@pytest.mark.parametrize("code", [0, 7])
def test_a_missing_process_directory_does_not_rewrite_the_command_result(tmp_path, mode, code):
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=10, workdir=str(tmp_path))
        manager = register_code_tools(registry, sandbox)
        # Move the synthetic logs aside after launch. Neither the command nor
        # this test runs a destructive cleanup.
        marker = tmp_path / "executions"
        task = asyncio.create_task(registry.execute("execute_shell", {
            "command": f"echo run >> executions && sleep 1 && echo original-result && exit {code}",
            "foreground_yield_ms": 0 if mode == "direct" else 10000,
            "background": mode == "background",
        }))
        try:
            async with asyncio.timeout(8):
                while not marker.exists():
                    if task.done() and (await task).get("error"):
                        pytest.fail(str(await task))
                    await asyncio.sleep(0.01)
            (tmp_path / ".astra").rename(tmp_path / "saved-logs")
            result = await asyncio.wait_for(task, timeout=10)
            if mode == "background":
                pid = result["execution"]["process_id"]
                result = await registry.execute("process_poll", {"process_id": pid, "wait_ms": 10000})
                proc = manager.get(pid)
                assert manager.status(proc) == ("completed" if code == 0 else "failed")
                assert "original-result" in proc.result["output"]
            else:
                assert "original-result" in result["output"] + result["error"]
            assert result["execution"]["status"] == "completed"
            assert result["execution"]["exit_code"] == code
            assert marker.read_text().splitlines() == ["run"]
            follow = await registry.execute("execute_shell", {"command": "echo next", "foreground_yield_ms": 0})
            assert not follow["error"] and "next" in follow["output"]
        finally:
            await sandbox.close()
    asyncio.run(run())


@pytest.mark.skipif(os.name == "nt", reason="Host Bash")
@pytest.mark.parametrize("background", [False, True])
def test_disabled_pipefail_reports_unverified_producer_without_changing_the_shell(tmp_path, background):
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=5, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        try:
            command = "set +o pipefail && (echo collection-error; exit 4) 2>&1 | tail -1"
            result = await registry.execute("execute_shell", {
                "command": command, "background": background, "foreground_yield_ms": 0,
            })
            if background:
                result = await registry.execute("process_poll", {
                    "process_id": result["execution"]["process_id"], "wait_ms": 5000,
                })
            assert not result["error"] and result["execution"]["exit_code"] == 0
            assert result["execution"]["pipeline_upstream"] == "unverified"
            context = ReActAgent._tool_result_context({**result, "name": "execute_shell", "tool_output": result["output"]})
            assert "status: success" not in context and "pipefail" in context
            if not background:
                goal = {"workspace": str(tmp_path), "checks": [{"type": "command", "command": command}]}
                check, = await evaluate_checks(goal, lambda: tmp_path, registry.execute)
                assert check["state"] == "pending"
                for control in (
                    "echo 'set +o pipefail' | tail -1",
                    "set +o pipefail; set -o pipefail; echo ok | tail -1",
                    "set +o pipefail; echo 'a | b'",
                ):
                    good = await registry.execute("execute_shell", {"command": control, "foreground_yield_ms": 0})
                    assert good["execution"] == {"status": "completed", "exit_code": 0}
        finally:
            await sandbox.close()
    asyncio.run(run())


def _python_command(code: str) -> str:
    argv = [sys.executable, "-c", code]
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


@pytest.mark.parametrize("tool,args", [
    ("execute_python", {"code": "import time\ntime.sleep(5)"}),
    ("execute_shell", {"command": _python_command("import time; time.sleep(5)")}),
])
def test_foreground_run_stopped_at_the_sandbox_limit_is_timed_out_and_says_how_to_rerun(
    tool, args, tmp_path,
):
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=1, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        try:
            result = await registry.execute(tool, {**args, "foreground_yield_ms": 0})
            assert result["execution"] == {"status": "timed_out", "exit_code": -1}
            text = result["output"] + result["error"]
            assert "[Timeout] Execution exceeded 1s" in text
            for expected in ("foreground_yield_ms", "background=true", "process_poll", "process_read"):
                assert expected in text, expected
            context = ReActAgent._tool_result_context({**result, "name": tool, "tool_output": text})
            assert "status: success" not in context
        finally:
            await sandbox.close()
    asyncio.run(run())


# One line, so the same text is valid as execute_python code and as a `python -c` argument.
_PRINT_THEN_HANG = (
    "import sys, time; print('printed-before-0'); print('printed-before-1'); "
    "print('warned-before', file=sys.stderr); sys.stdout.flush(); sys.stderr.flush(); "
    "time.sleep(8); print('printed-after')"
)
# These runs must have printed before the limit, so it leaves room for a slow interpreter start.
_LIMIT = 2


@pytest.mark.parametrize("tool,args", [
    ("execute_python", {"code": _PRINT_THEN_HANG}),
    ("execute_shell", {"command": _python_command(_PRINT_THEN_HANG)}),
])
def test_foreground_run_stopped_at_the_sandbox_limit_keeps_what_it_had_written(tool, args, tmp_path):
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=_LIMIT, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        try:
            result = await registry.execute(tool, {**args, "foreground_yield_ms": 0})
            assert result["execution"] == {"status": "timed_out", "exit_code": -1}
            text = result["output"] + result["error"]
            for expected in ("printed-before-0", "printed-before-1", "warned-before"):
                assert expected in text, expected
            assert "printed-after" not in text
            # The output comes first, then the stop and how to rerun.
            assert (
                text.index("printed-before-1")
                < text.index(f"[Timeout] Execution exceeded {_LIMIT}s")
                < text.index("background=true")
            )
        finally:
            await sandbox.close()
    asyncio.run(run())


def test_python_run_stopped_at_the_sandbox_limit_is_marked_partial(tmp_path):
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=_LIMIT, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        try:
            stopped = await registry.execute(
                "execute_python", {"code": _PRINT_THEN_HANG, "foreground_yield_ms": 0}
            )
            assert stopped["partial"] is True
            context = ReActAgent._tool_result_context(
                {**stopped, "name": "execute_python", "tool_output": stopped["output"]}
            )
            assert "printed-before-1" in context
            assert "Result completeness: partial" in context
            assert "Result completeness: complete" not in context
            finished = await registry.execute(
                "execute_python", {"code": "print('done')", "foreground_yield_ms": 0}
            )
            assert "partial" not in finished

            # A shell run reports the stop as a failure; that failure is partial too.
            shell = await registry.execute(
                "execute_shell",
                {"command": _python_command(
                    "import time; print('shell-before', flush=True); time.sleep(8)"
                ), "foreground_yield_ms": 0},
            )
            assert shell["partial"] is True
            shell_context = ReActAgent._tool_result_context(
                {**shell, "name": "execute_shell", "tool_output": shell["error"]}
            )
            assert "shell-before" in shell_context
            assert "Result completeness: partial" in shell_context
            failed = await registry.execute(
                "execute_shell", {"command": "exit 3", "foreground_yield_ms": 0}
            )
            assert failed["error"] and not failed.get("partial")
        finally:
            await sandbox.close()
    asyncio.run(run())


def test_stopped_run_output_is_bounded_and_readable_like_a_finished_one(tmp_path):
    async def run():
        registry = ToolRegistry(artifact_dir=tmp_path / "artifacts")
        sandbox = LocalSandbox(timeout=_LIMIT, workdir=str(tmp_path), max_output_bytes=64)
        register_code_tools(registry, sandbox)
        code = "import time\nprint('begin-' + 'x' * 200 + '-end', flush=True)\ntime.sleep(8)"
        try:
            result = await registry.execute("execute_python", {"code": code, "foreground_yield_ms": 0})
            assert result["execution"]["status"] == "timed_out"
            assert "begin-" in result["output"] and "x" * 200 not in result["output"]
            assert "[Output truncated: stdout exceeded 64 bytes]" in result["output"]
            assert f"[Timeout] Execution exceeded {_LIMIT}s" in result["output"]
            handle = json.loads(result["output"].split("[Read full output: ")[1].split("]")[0])
            readback = await registry.execute(handle["tool"], handle["arguments"])
            assert not readback["error"], readback
            assert "begin-" + "x" * 200 + "-end" in json.loads(readback["output"])["content"]
        finally:
            await sandbox.close()
    asyncio.run(run())


def _late_writer(started, late, delay: float) -> str:
    """Python source of a child that records when it started and, unless it is stopped first, writes a file later."""
    return (
        "import time; "
        f"open({str(started)!r}, 'w').write(str(time.time())); "
        "print('child-before', flush=True); "
        f"time.sleep({delay}); open({str(late)!r}, 'w').write('late')"
    )


async def _child_started(started, within: float = 15.0) -> float:
    """Wait for the child of ``_late_writer`` and return the time it started at."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            return float(started.read_text())
        except (OSError, ValueError):
            await asyncio.sleep(0.02)
    raise AssertionError("the child process did not start")


async def _until(moment: float) -> None:
    await asyncio.sleep(max(0.0, moment - time.time()))


_POSIX_GROUPS = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX process groups; the Windows tree kill is not exercised by this test",
)


@_POSIX_GROUPS
@pytest.mark.parametrize("tool", ["execute_shell", "execute_python"])
def test_run_stopped_at_the_sandbox_limit_stops_the_processes_it_started(tool, tmp_path):
    """The limit used to kill only the run's own process: a child lived on and kept writing."""
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=_LIMIT, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        started, late = tmp_path / "started", tmp_path / "late"
        # Later than the limit, so only a child that outlived the stop writes it.
        delay = _LIMIT + 0.6
        child = _late_writer(started, late, delay)
        if tool == "execute_shell":
            args = {"command": f"echo shell-before; {_python_command(child)}; echo shell-after"}
        else:
            args = {"code": (
                "import subprocess, sys, time\n"
                f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
                "time.sleep(30)"
            )}
        try:
            result = await registry.execute(tool, {**args, "foreground_yield_ms": 0})
            assert result["execution"] == {"status": "timed_out", "exit_code": -1}
            text = result["output"] + result["error"]
            assert "child-before" in text and "shell-after" not in text
            assert "still holds its output" not in text
            began = float(started.read_text())
            await _until(began + delay + 0.6)
            assert not late.exists()
        finally:
            await sandbox.close()
    asyncio.run(run())


def test_only_a_process_the_sandbox_really_spawned_has_its_tree_signalled(monkeypatch):
    """The pid of a stand-in (as tests pass in) names nothing the sandbox created: only the object is killed."""
    killed, signalled = [], []

    class StandIn:
        pid = 4242
        returncode = None
        stdin = None

        def __init__(self):
            self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
            self._ended = asyncio.Event()

        def kill(self):
            killed.append(self.pid)
            self.returncode = -9
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self._ended.set()

        async def wait(self):
            await self._ended.wait()
            return self.returncode

    async def spawn(*_args, **_kwargs):
        return StandIn()

    monkeypatch.setattr("agent.sandbox.local.asyncio.create_subprocess_exec", spawn)
    monkeypatch.setattr("agent.sandbox.local.asyncio.create_subprocess_shell", spawn)
    if hasattr(os, "killpg"):
        # Would the group be signalled, it would look like one the pid leads.
        monkeypatch.setattr("agent.sandbox.local.os.getpgid", lambda pid: pid)
        monkeypatch.setattr("agent.sandbox.local.os.killpg", lambda pid, _signal: signalled.append(pid))

    result = asyncio.run(LocalSandbox(timeout=0.05).execute_shell_stream("sleep 5"))

    assert result["timed_out"] is True
    assert killed == [4242]
    assert signalled == []


@_POSIX_GROUPS
def test_stopped_run_returns_without_waiting_for_a_process_that_left_its_group(tmp_path):
    """A process in a session of its own is out of the stop's reach and may hold stdout; the result says so."""
    async def run():
        sandbox = LocalSandbox(timeout=_LIMIT, workdir=str(tmp_path))
        child = (
            "import os, time; print('child-before', flush=True); "
            "open('child.pid', 'w').write(str(os.getpid())); time.sleep(12)"
        )
        launcher = (
            "import subprocess, sys; "
            f"subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session=True)"
        )
        streamed: list[str] = []
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            result = await sandbox.execute_shell_stream(
                f"echo shell-before; {_python_command(launcher)}; sleep 12; echo shell-after",
                on_output=lambda _stream, text: streamed.append(text),
            )
            elapsed = loop.time() - started
            assert result["exit_code"] == -1 and result["timed_out"] is True
            assert result["error"] == (
                f"[Timeout] Execution exceeded {_LIMIT}s; a process the run started still holds "
                "its output and may still be running"
            )
            assert "shell-before" in result["output"] and "child-before" in result["output"]
            assert "shell-after" not in result["output"]
            assert "".join(streamed) == result["output"]
            # The child sleeps for 12s; waiting for its pipes to close would take that long.
            assert elapsed < _LIMIT + 5, elapsed
        finally:
            pid_file = tmp_path / "child.pid"
            if pid_file.exists():
                try:
                    os.kill(int(pid_file.read_text()), signal.SIGKILL)
                except (OSError, ValueError):
                    pass
            # Let the closed pipes be seen before the loop goes away.
            await asyncio.sleep(0.2)
            await sandbox.close()
    asyncio.run(run())


@_POSIX_GROUPS
@pytest.mark.parametrize("foreground_yield_ms", [0, 20_000])
def test_cancelling_a_foreground_call_stops_its_run_and_what_it_started(
    foreground_yield_ms, tmp_path, monkeypatch,
):
    """0 runs in this process, a positive yield under a detached supervisor: neither outlives the call."""
    # Only an upper bound: the wait ends as soon as the run has stopped.
    monkeypatch.setattr(
        "agent.runtime.tools.processes._ABANDONED_STOP_WAIT_SECONDS", 15.0, raising=False,
    )

    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=30, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        started, late = tmp_path / "started", tmp_path / "late"
        child = _late_writer(started, late, delay=1.0)
        call = asyncio.create_task(registry.execute("execute_shell", {
            "command": f"echo shell-before; {_python_command(child)}; echo shell-after",
            "foreground_yield_ms": foreground_yield_ms,
        }))
        try:
            began = await _child_started(started)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            await _until(began + 1.0 + 0.6)
            assert not late.exists()
            # Nothing is left behind, listed or not.
            assert json.loads((await registry.execute("process_list", {}))["output"]) == []
            assert not list((tmp_path / ".astra" / "processes").glob("*.json"))
        finally:
            call.cancel()
            await sandbox.close()
    asyncio.run(run())


@_POSIX_GROUPS
def test_stopping_the_turn_stops_the_foreground_run_of_its_tool_call(tmp_path, monkeypatch):
    """The same through the agent loop: the model's call is waiting on its run when the turn is stopped."""
    monkeypatch.setattr(
        "agent.runtime.tools.processes._ABANDONED_STOP_WAIT_SECONDS", 15.0, raising=False,
    )
    started, late = tmp_path / "started", tmp_path / "late"
    command = f"echo shell-before; {_python_command(_late_writer(started, late, delay=1.0))}; echo shell-after"

    class OneShellCall:
        class config:
            model = "test-model"
            capabilities = frozenset()

        async def chat_stream(self, messages, tools):
            yield {
                "type": "tool_calls",
                "calls": [{
                    "id": "call-1",
                    "name": "execute_shell",
                    "arguments": json.dumps({"command": command, "foreground_yield_ms": 20_000}),
                }],
                "content": "", "reasoning_content": "", "finish_reason": "tool_calls", "usage": None,
            }

    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=30, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        agent = ReActAgent("agent", OneShellCall(), registry, max_iterations=1)
        events = []

        async def consume():
            async for event in agent.reply_stream(Msg(content=[ContentBlock.text("start")])):
                events.append(event)

        turn = asyncio.create_task(consume())
        try:
            began = await _child_started(started)
            turn.cancel()
            await asyncio.wait_for(turn, timeout=30)
            assert sum(event.get("code") == "cancelled" for event in events) == 1
            await _until(began + 1.0 + 0.6)
            assert not late.exists()
            assert json.loads((await registry.execute("process_list", {}))["output"]) == []
        finally:
            turn.cancel()
            await sandbox.close()
    asyncio.run(run())


@_POSIX_GROUPS
def test_process_cancel_stops_what_a_background_run_started(tmp_path):
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=30, workdir=str(tmp_path))
        manager = register_code_tools(registry, sandbox)
        started, late = tmp_path / "started", tmp_path / "late"
        child = _late_writer(started, late, delay=1.0)
        launched = await registry.execute("execute_shell", {
            "command": f"echo shell-before; {_python_command(child)}; echo shell-after",
            "background": True,
        })
        pid = launched["execution"]["process_id"]
        try:
            began = await _child_started(started)
            cancelled = await registry.execute("process_cancel", {"process_id": pid})
            assert cancelled["execution"]["status"] == "cancelled"
            await _until(began + 1.0 + 0.6)
            assert not late.exists()
        finally:
            await manager.cancel(manager.get(pid))
            await sandbox.close()
    asyncio.run(run())


@_POSIX_GROUPS
@pytest.mark.parametrize("detached,supervised", [(False, True), (True, True), (True, False)])
def test_background_cancel_after_parent_exit_stops_group_or_reports_open_pipes(tmp_path, detached, supervised):
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=10, workdir=str(tmp_path))
        manager = register_code_tools(registry, sandbox)
        started, late = tmp_path / "started", tmp_path / "late"
        child = _late_writer(started, late, delay=2.0)
        launcher = (
            "import subprocess, sys; "
            f"subprocess.Popen([sys.executable, '-c', {child!r}], start_new_session={detached})"
        )
        if supervised:
            launched = await registry.execute("execute_python", {"code": launcher, "background": True})
            pid = launched["execution"]["process_id"]
        else:
            process = manager.start(lambda output: sandbox.execute_python_stream(launcher, on_output=output),
                                    kind="python", label="test")
            manager.expose(process)
            pid = process.process_id
        try:
            began = await _child_started(started)
            await asyncio.sleep(0.25)  # The launcher exits without waiting for its child.
            cancelled = await registry.execute("process_cancel", {"process_id": pid})
            status = "unknown" if detached else "cancelled"
            assert cancelled["execution"]["status"] == status
            await _until(began + 2.3)
            assert late.exists() == detached
            info = json.loads(cancelled["output"])
            assert ("may still be running" in info.get("stop_warning", "")) == detached
            persisted = json.loads(manager.get(pid).manifest_path.read_text())
            assert persisted["status"] == "cancelled"  # The launch itself was cancelled in both cases.
            assert (info.get("stop_outcome") == "unknown") == detached
            assert bool(persisted["result"].get("output_still_held")) == detached
            assert manager.describe(manager.get(pid)).get("stop_warning") == info.get("stop_warning")
        finally:
            await manager.cancel(manager.get(pid))
            await sandbox.close()
    asyncio.run(run())


@_POSIX_GROUPS
def test_output_collection_has_a_deadline_even_after_the_launcher_is_reaped(tmp_path):
    async def run():
        sandbox = LocalSandbox(timeout=0.2, workdir=str(tmp_path))
        launcher = (
            "import subprocess, sys; print('ready', flush=True); "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(1.5)'])"
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", launcher, cwd=tmp_path, start_new_session=True,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        while proc.returncode is None:
            await asyncio.sleep(0.01)
        with pytest.raises(asyncio.TimeoutError) as stopped:
            await sandbox._communicate_streaming(proc)
        assert stopped.value.stdout == b"ready\n"
        assert not stopped.value.output_still_held
        await sandbox.close()
    asyncio.run(run())


@_POSIX_GROUPS
def test_reaped_launcher_with_reused_pid_never_signals_another_group(monkeypatch, tmp_path):
    from agent.sandbox.local import _stop_process_tree

    async def run():
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "print('buffered')", cwd=tmp_path, start_new_session=True,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        await proc.wait()
        assert not proc.stdout.at_eof()
        monkeypatch.setattr(os, "getpgid", lambda pid: pid)
        monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("recycled PID must not be signalled"))
        await _stop_process_tree(proc, draining=True)
        assert await proc.stdout.read() == b"buffered\n"

    asyncio.run(run())


@pytest.mark.parametrize("stop_wait,cancel_again", [(0.05, False), (60.0, True)])
def test_cancelled_foreground_run_that_does_not_stop_in_time_stays_listed(
    stop_wait, cancel_again, tmp_path, monkeypatch,
):
    """The wait for the stop ends at its bound, or at once when the call is cancelled a second time."""
    monkeypatch.setattr(
        "agent.runtime.tools.processes._ABANDONED_STOP_WAIT_SECONDS", stop_wait, raising=False,
    )

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        class StubbornSandbox:
            workdir = str(tmp_path)

            async def execute_python_stream(self, code, on_output):
                entered.set()
                while not release.is_set():
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        pass  # does not stop when asked
                return {"output": "", "error": "", "exit_code": 0}

        registry = ToolRegistry()
        register_code_tools(registry, StubbornSandbox())
        call = asyncio.create_task(
            registry.execute("execute_python", {"code": "stubborn", "foreground_yield_ms": 0})
        )
        try:
            await entered.wait()
            call.cancel()
            if cancel_again:
                await asyncio.sleep(0.05)
                assert not call.done()
                call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(call, timeout=10)
            listed = json.loads((await registry.execute("process_list", {}))["output"])
            assert [item["status"] for item in listed] == ["running"]
            release.set()
            polled = await registry.execute(
                "process_poll", {"process_id": listed[0]["process_id"], "wait_ms": 2000}
            )
            assert json.loads(polled["output"])["status"] == "completed"
        finally:
            release.set()
    asyncio.run(run())


@pytest.mark.parametrize("foreground_yield_ms", [0, 5_000])
def test_sandbox_failure_after_output_keeps_what_the_run_had_written(foreground_yield_ms, tmp_path):
    # The source is inspected before any sandbox runs it, so each stand-in program parses as Python.
    class FailingSandbox:
        workdir = str(tmp_path)

        async def execute_python_stream(self, code, on_output):
            if code == "fails_at_once":
                raise RuntimeError("did not start")
            on_output("stdout", "partial-out\n")
            on_output("stderr", "partial-err\n")
            raise RuntimeError("sandbox broke")

    async def run():
        registry = ToolRegistry()
        register_code_tools(registry, FailingSandbox())
        result = await registry.execute(
            "execute_python", {"code": "fails_late", "foreground_yield_ms": foreground_yield_ms}
        )
        text = result["output"] + result["error"]
        for expected in ("partial-out", "partial-err", "[ExecutionFailed] RuntimeError: sandbox broke"):
            assert expected in text, expected
        assert text.index("partial-err") < text.index("[ExecutionFailed]")
        assert result["execution"] == {"status": "completed", "exit_code": -1}
        context = ReActAgent._tool_result_context(
            {**result, "name": "execute_python", "tool_output": result["output"]}
        )
        assert "status: success" not in context
        # A failure before anything was written is reported as it was.
        at_once = await registry.execute(
            "execute_python", {"code": "fails_at_once", "foreground_yield_ms": foreground_yield_ms}
        )
        assert at_once["error"] == "[ToolError] RuntimeError: did not start"
        assert json.loads((await registry.execute("process_list", {}))["output"]) == []
    asyncio.run(run())


def test_long_output_before_a_sandbox_failure_is_bounded_and_stays_readable(tmp_path, monkeypatch):
    monkeypatch.setattr("agent.runtime.tools.processes._UNFINISHED_OUTPUT_CHARS", 64, raising=False)

    class FailingSandbox:
        workdir = str(tmp_path)

        async def execute_python_stream(self, code, on_output):
            on_output("stdout", "begin-" + "x" * 200 + "-end")
            raise RuntimeError("sandbox broke")

    async def run():
        registry = ToolRegistry(artifact_dir=tmp_path / "artifacts")
        register_code_tools(registry, FailingSandbox())
        result = await registry.execute("execute_python", {"code": "long", "foreground_yield_ms": 0})
        text = result["output"]
        assert "begin-" in text and "x" * 200 not in text
        assert "[Output truncated: stdout exceeded 64 characters]" in text
        assert "[ExecutionFailed] RuntimeError: sandbox broke" in text
        handle = json.loads(text.split("[Read full output: ")[1].split("]")[0])
        readback = await registry.execute(handle["tool"], handle["arguments"])
        assert not readback["error"], readback
        assert json.loads(readback["output"])["content"] == "begin-" + "x" * 200 + "-end"
    asyncio.run(run())


def test_supervisor_keeps_what_the_run_had_written_before_the_sandbox_failed(tmp_path):
    """Launched the way the backend launches it: a child that inherits its input at stdin, and a proof naming it."""
    from agent.runtime import process_supervisor
    from agent.runtime.process_env import direct_python_executable
    from agent.runtime.supervisor_launch import launch_input

    paths = {
        name: str(tmp_path / f"run.{suffix}")
        for name, suffix in (
            ("manifest_path", "json"), ("output_path", "log"), ("stdout_path", "stdout.log"),
            ("stderr_path", "stderr.log"), ("cancel_path", "cancel"),
        )
    }
    spec = {"parent_pid": os.getpid(), "kind": "shell", "command": "x", **paths}
    proof_path = tmp_path / "run.spec.json"
    # Only the sandbox is a stand-in. The supervisor checks its launch handle and proof as it always does.
    supervisor = (
        "import asyncio, sys\n"
        "sys.path.insert(0, sys.argv.pop(1))\n"
        "from pathlib import Path\n"
        "from agent.runtime import process_supervisor\n"
        "class FailingSandbox:\n"
        "    async def execute_shell_stream(self, command, environment='auto', on_output=None):\n"
        "        on_output('stdout', 'partial-out\\n')\n"
        "        on_output('stderr', 'partial-err\\n')\n"
        "        raise RuntimeError('sandbox broke')\n"
        "process_supervisor._sandbox_from_spec = lambda spec, *, inherited=False: FailingSandbox()\n"
        "raise SystemExit(asyncio.run(process_supervisor._run(Path(sys.argv[1]))))\n"
    )
    code_root = str(Path(process_supervisor.__file__).resolve().parents[2])
    environment = os.environ.copy()
    python = direct_python_executable(environment)
    with launch_input(spec) as (private_input, sign):
        child = subprocess.Popen(
            [python, "-I", "-c", supervisor, code_root, str(proof_path)],
            env=environment, stdin=private_input, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            # The proof names the child, so it can only follow the launch. It appears whole or not at all.
            pending = tmp_path / "run.spec.pending"
            pending.write_text(json.dumps({"tag": sign(child.pid)}), encoding="utf-8")
            os.replace(pending, proof_path)
            _, errors = child.communicate(timeout=60)
        except BaseException:
            child.kill()
            child.communicate()
            raise

    assert child.returncode == 1 and os.path.exists(paths["manifest_path"]), errors.decode(errors="replace")
    with open(paths["manifest_path"], encoding="utf-8") as handle:
        manifest = json.load(handle)
    assert manifest["status"] == "failed"
    assert manifest["result"] == {
        "output": "partial-out\n",
        "exit_code": -1,
        "error": "partial-err\n[ExecutionFailed] RuntimeError: sandbox broke",
    }


@pytest.mark.skipif(sys.platform == "win32", reason="kills the supervisor with a POSIX signal")
def test_foreground_run_whose_supervisor_dies_returns_then_with_its_output(tmp_path):
    """A dead supervisor that had not been reaped counted as alive until the yield expired."""
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=30, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        code = (
            "import os, time\n"
            "open('run.pid', 'w').write(str(os.getpid()))\n"
            "print('printed-before', flush=True)\n"
            "time.sleep(20)\n"
        )
        call = asyncio.create_task(
            registry.execute("execute_python", {"code": code, "foreground_yield_ms": 60_000})
        )
        loop = asyncio.get_running_loop()
        try:
            supervisor_pid = 0
            deadline = loop.time() + 15
            while not supervisor_pid and loop.time() < deadline:
                await asyncio.sleep(0.05)
                for path in (tmp_path / ".astra" / "processes").glob("*.json"):
                    try:
                        manifest = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if manifest.get("stdout_chars"):
                        supervisor_pid = int(manifest["supervisor_pid"])
            assert supervisor_pid, "the supervised run did not publish its output"
            # The supervisor was started by this test's own tool call.
            os.kill(supervisor_pid, signal.SIGKILL)
            killed = loop.time()
            result = await asyncio.wait_for(call, timeout=10)
            assert loop.time() - killed < 10
            text = result["output"] + result["error"]
            assert "printed-before" in text
            assert "[Interrupted] Detached process owner exited" in text
            assert result["execution"] == {"status": "interrupted", "exit_code": -1}
        finally:
            call.cancel()
            pid_file = tmp_path / "run.pid"
            if pid_file.exists():
                # Its supervisor is gone, so nothing else stops this run.
                try:
                    os.kill(int(pid_file.read_text()), signal.SIGKILL)
                except (OSError, ValueError):
                    pass
            await sandbox.close()
    asyncio.run(run())


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in CLI is a POSIX script")
def test_docker_run_stopped_at_the_limit_keeps_what_it_had_written(tmp_path):
    """DockerSandbox's own execution path, with a script standing in for the docker CLI.

    The script runs the command locally, so this covers how the sandbox handles
    its child process and not Docker itself.
    """
    cli = tmp_path / "docker-stand-in"
    cli.write_text(
        "#!/bin/sh\n"
        'if [ "$1 $2" = "image inspect" ]; then exit 0; fi\n'
        "for command; do :; done\n"  # the last argument of `run ... sh -c <command>`
        'exec sh -c "$command"\n',
        encoding="utf-8",
    )
    cli.chmod(0o755)

    async def run():
        sandbox = DockerSandbox(timeout=_LIMIT, workdir=str(tmp_path), docker_cmd=str(cli))
        result = await sandbox.execute_shell_stream("exec " + _python_command(_PRINT_THEN_HANG))
        assert result["exit_code"] == -1 and result["timed_out"] is True
        assert result["output"].split() == ["printed-before-0", "printed-before-1"]
        assert result["error"].splitlines() == [
            "warned-before", f"[Timeout] Docker execution exceeded {_LIMIT}s",
        ]
    asyncio.run(run())


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in CLI is a POSIX script")
@pytest.mark.parametrize("stop", ["limit", "cancel"])
def test_docker_one_shot_container_is_removed_when_its_run_is_stopped(stop, tmp_path):
    """Killing the docker client leaves its container running. The stand-in records what it was asked to do."""
    cli = tmp_path / "docker-stand-in"
    log = tmp_path / "docker.log"
    cli.write_text(
        "#!/bin/sh\n"
        'if [ "$1 $2" = "image inspect" ]; then exit 0; fi\n'
        f'if [ "$1 $2" = "rm -f" ]; then echo "rm $3" >> {shlex.quote(str(log))}; exit 0; fi\n'
        'name=""; previous=""\n'
        'for argument; do\n'
        '  if [ "$previous" = "--name" ]; then name="$argument"; fi\n'
        '  previous="$argument"\n'
        "done\n"
        f'echo "run $name" >> {shlex.quote(str(log))}\n'
        'exec sh -c "$previous"\n',  # the last argument of `run ... sh -c <command>`
        encoding="utf-8",
    )
    cli.chmod(0o755)

    async def run():
        sandbox = DockerSandbox(
            timeout=1 if stop == "limit" else 30, workdir=str(tmp_path), docker_cmd=str(cli),
        )
        ready = asyncio.Event()
        call = asyncio.create_task(sandbox.execute_shell_stream(
            "echo ready; exec sleep 20", on_output=lambda _stream, _text: ready.set(),
        ))
        if stop == "limit":
            assert (await call)["timed_out"] is True
        else:
            await asyncio.wait_for(ready.wait(), timeout=15)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        started, removed = log.read_text(encoding="utf-8").split("\n")[:2]
        assert started.startswith("run agent-sandbox-run-")
        assert removed == "rm " + started.removeprefix("run ")
    asyncio.run(run())


def test_rerunning_as_the_timeout_message_says_outlives_the_sandbox_limit(tmp_path):
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=1, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        code = "import time\ntime.sleep(1.5)\nprint('finished')"
        try:
            stopped = await registry.execute("execute_python", {"code": code, "foreground_yield_ms": 0})
            assert stopped["execution"]["status"] == "timed_out"
            rerun = await registry.execute("execute_python", {"code": code, "foreground_yield_ms": 20_000})
            assert rerun["execution"] == {"status": "completed", "exit_code": 0}
            assert "finished" in rerun["output"]
        finally:
            await sandbox.close()
    asyncio.run(run())


def test_timeout_without_an_unlimited_background_path_does_not_suggest_one(tmp_path):
    """A sandbox whose limit also covers background runs must not be told to rerun that way."""
    class LimitedSandbox:
        workdir = str(tmp_path)

        async def execute_python_stream(self, code, on_output):
            return {"output": "", "error": "[Timeout] Docker execution exceeded 5s", "exit_code": -1}

    registry = ToolRegistry()
    register_code_tools(registry, LimitedSandbox())
    result = asyncio.run(registry.execute("execute_python", {"code": "slow", "foreground_yield_ms": 0}))
    assert result["execution"] == {"status": "timed_out", "exit_code": -1}
    assert "[Timeout] Docker execution exceeded 5s" in result["output"]
    assert "background=true" not in result["output"]


@pytest.mark.parametrize("foreground_yield_ms", [0, 10_000])
def test_failed_shell_command_error_keeps_stdout_stderr_and_exit_code(tmp_path, foreground_yield_ms):
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=10, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        command = _python_command(
            "import sys; print('out-line'); print('err-line', file=sys.stderr); sys.exit(7)"
        )
        try:
            result = await registry.execute(
                "execute_shell", {"command": command, "foreground_yield_ms": foreground_yield_ms}
            )
            assert result["output"] == ""
            assert result["code"] == "execution_failed"
            assert result["error_type"] == "shell_nonzero_exit"
            assert "stderr" in result["recovery_hint"]
            for expected in ("out-line", "err-line", "exit code 7"):
                assert expected in result["error"], expected
            assert result["execution"] == {"status": "completed", "exit_code": 7}
        finally:
            await sandbox.close()
    asyncio.run(run())


def test_foreground_yield_ceiling_allows_ninety_seconds(tmp_path):
    """The foreground wait ceiling for code tools is 90s (raised from 60s)."""
    async def run():
        registry = ToolRegistry()
        sandbox = LocalSandbox(timeout=3, workdir=str(tmp_path))
        register_code_tools(registry, sandbox)
        try:
            for name in ("execute_python", "execute_shell", "notebook_execute"):
                properties = registry.get(name).parameters["properties"]
                assert properties["foreground_yield_ms"]["maximum"] == 90_000
            accepted = await registry.execute(
                "execute_shell", {"command": "echo ok", "foreground_yield_ms": 90_000}
            )
            assert accepted["execution"] == {"status": "completed", "exit_code": 0}
            rejected = await registry.execute(
                "execute_shell", {"command": "echo ok", "foreground_yield_ms": 90_001}
            )
            assert "must be between 0 and 90000" in rejected["error"]
        finally:
            await sandbox.close()
    asyncio.run(run())


@pytest.mark.parametrize(
    ("name", "args", "field"),
    [
        ("execute_shell", {"command": "echo sample"}, "foreground_yield_ms"),
        ("execute_python", {"code": "print('sample')"}, "foreground_yield_ms"),
        ("process_poll", {"process_id": "unused"}, "wait_ms"),
    ],
)
@pytest.mark.parametrize("low", [True, False])
def test_out_of_range_wait_does_not_reach_preflight(tmp_path, monkeypatch, name, args, field, low):
    registry = ToolRegistry()
    register_code_tools(registry, LocalSandbox(workdir=str(tmp_path)))
    tool = registry.get(name)
    limit = tool.parameters["properties"][field]["maximum"]

    def forbidden(*args, **kwargs):
        pytest.fail("out-of-range wait reached approval or execution")

    monkeypatch.setattr(tool, "manual_approval_check", forbidden)
    registry.set_approval_handler(forbidden)
    value = -1 if low else limit + 1
    result = asyncio.run(registry.execute(name, {**args, field: value}, on_start=forbidden))

    assert result["code"] == "invalid_arguments"
    assert result["not_executed"] is True
    assert f"{field} must be between 0 and {limit} ms" in result["error"]


@pytest.mark.parametrize(
    ("name", "args", "hint_fragments"),
    [
        ("process_read", {"process_id": "unused", "wait_ms": 50}, ("process_poll", "wait_ms")),
        (
            "execute_python",
            {"code": "print('sample')", "description": "sample"},
            ("code", "foreground_yield_ms", "background", "unsandboxed", "reason"),
        ),
    ],
)
def test_misplaced_execution_argument_stays_invalid_with_recovery_hint(tmp_path, name, args, hint_fragments):
    registry = ToolRegistry()
    register_code_tools(registry, LocalSandbox(workdir=str(tmp_path)))
    result = asyncio.run(registry.execute(name, args))

    assert result["code"] == "invalid_arguments"
    assert result["not_executed"] is True
    assert "unexpected" in result["error"]
    hint = result["recovery_hint"]
    assert all(fragment in hint for fragment in hint_fragments)
    context = ReActAgent._tool_result_context({**result, "name": name, "tool_output": result["error"]})
    assert hint in context


def test_shell_wait_validation_preserves_policy_denials(tmp_path, monkeypatch):
    from agent.runtime.approval_policy import CallPolicy, PolicyDenied

    registry = ToolRegistry()
    register_code_tools(registry, LocalSandbox(workdir=str(tmp_path)))

    def deny(*args, **kwargs):
        raise PolicyDenied("fixture")

    monkeypatch.setattr(CallPolicy, "check", deny)
    result = asyncio.run(registry.execute(
        "execute_shell", {"command": "echo sample", "foreground_yield_ms": -1}
    ))

    assert result["code"] == result["error_type"] == "policy_denied"
    assert result["not_executed"] is True


def test_shell_start_failure_keeps_execution_failure_type(tmp_path):
    class StartFailure:
        workdir = str(tmp_path)

        async def execute_shell(self, command, environment="auto"):
            return {"output": "", "error": "launcher unavailable", "exit_code": -1}

    registry = ToolRegistry()
    register_code_tools(registry, StartFailure())
    result = asyncio.run(registry.execute("execute_shell", {"command": "echo sample"}))

    assert result["code"] == result["error_type"] == "execution_failed"
    assert "launcher unavailable" in result["error"]


@pytest.mark.parametrize("terminal", ["completed", "cancelled"])
def test_background_receipts_remain_pending_until_observed_terminal_result(tmp_path, terminal):
    async def run():
        release = asyncio.Event()

        class ControlledSandbox:
            workdir = str(tmp_path)

            async def execute_python_stream(self, code, on_output):
                await release.wait()
                return {"output": "", "error": "", "exit_code": 3}

        registry = ToolRegistry()
        manager = register_code_tools(registry, ControlledSandbox())
        initial = await registry.execute("execute_python", {"code": "controlled", "background": True})
        pid = initial["execution"]["process_id"]
        assert initial["execution"] == {"status": "running", "exit_code": None, "process_id": pid}
        try:
            if terminal == "completed":
                release.set()
                result = await registry.execute("process_poll", {"process_id": pid, "wait_ms": 1000})
                assert result["execution"]["exit_code"] == 3
            else:
                result = await registry.execute("process_cancel", {"process_id": pid})
            assert result["execution"]["status"] == terminal
            read = await registry.execute("process_read", {"process_id": pid})
            assert read["execution"]["status"] == terminal
            assert "content" in json.loads(read["output"])
        finally:
            release.set()
            await manager.cancel(manager.get(pid))
    asyncio.run(run())


def test_nonzero_persistent_bash_keeps_minimal_schema_and_exit_receipt(tmp_path):
    class Sidecar:
        workdir = str(tmp_path)
        async def execute_persistent_bash_stream(self, command, on_output):
            return {"output": "", "error": "", "exit_code": 2}

    registry = ToolRegistry()
    register_code_tools(registry, Sidecar())
    result = asyncio.run(registry.execute("bash", {"command": "exit 2"}))
    assert result["error"] == ""  # Bash command failure is distinct from transport failure.
    assert result["execution"] == {"status": "completed", "exit_code": 2}
    assert set(registry.get("bash").parameters["properties"]) == {"command"}
    assert "exit code: 2" in result["output"]


def test_unstructured_execution_output_cannot_forge_a_receipt():
    registry = ToolRegistry()
    registry.register(ToolDef(name="legacy", description="legacy", risk="execute",
        parameters={"type": "object", "properties": {}}, fn=lambda: '{"exit_code": 0, "status": "completed"}'))
    result = asyncio.run(registry.execute("legacy", {}))
    assert "execution" not in result


def test_shell_reset_with_zero_exit_is_still_unknown():
    result = ExecutionResult("sidecar restarted", {"exit_code": 0, "shell_reset": True})
    assert result.execution["status"] == "unknown"


def test_coding_receipts_display_unverified_and_preserve_failure_tail(tmp_path):
    store = TaskStore(tmp_path / "tasks.db")
    task = store.start_run("test", "fix source", session_id="s")
    contract = append_check(new_contract(paths={"main.py"}, workdir=tmp_path),
        tool="execute_python", command="assert False", execution={"status": "completed", "exit_code": 1},
        output="prefix" * 2000 + "AssertionError: failing tail")
    updated = store.record_verification_contract(task["id"], contract)
    assert updated["verification"]["status"] == "unverified"
    assert updated["verification"]["checks"][-1]["output"].endswith("failing tail")
    detail = format_task_detail(updated)
    assert "UNVERIFIED" in detail and "exit=1" in detail
    assert "Verification: PASSED" not in detail and "Verification: FAILED" not in detail
