"""Stop a real local Git write without removing a lock on Git's behalf."""
import asyncio
import os
import shlex
import signal
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.runtime.tools import git as git_tools
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.local import LocalSandbox


def repository(root):
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "sample.txt").write_bytes(b"fixture\n")
    registry = ToolRegistry()
    git_tools.register_git_tools(registry, workdir=str(root))
    registry.yolo = True
    return registry


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal handling and Git shell filter")
@pytest.mark.parametrize("stop", ["cancel", "timeout"])
def test_stopped_git_add_releases_its_own_index_lock(tmp_path, monkeypatch, stop):
    registry = repository(tmp_path)
    (tmp_path / ".gitattributes").write_text("sample.txt filter=fixture\n")
    # A per-process filter pauses only this synthetic repository's add while
    # Git actually has its lock. It never changes Git configuration on disk.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "filter.fixture.clean")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "echo ready > ready && sleep 4 && cat")
    monkeypatch.setattr(git_tools, "_git_timeout", lambda args: 1 if stop == "timeout" else 10)
    lock = tmp_path / ".git" / "index.lock"

    async def run():
        task = asyncio.create_task(registry.execute("git_add", {"files": "sample.txt"}))
        try:
            async with asyncio.timeout(3):
                while not (tmp_path / "ready").exists() and not task.done():
                    await asyncio.sleep(0.01)
            assert lock.exists() and not task.done()
            if stop == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                result = await task
                assert result["code"] == "git_timeout" and not result["retryable"]
            assert not lock.exists()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert not subprocess.check_output(["git", "ls-files"], cwd=tmp_path)


def test_git_add_leaves_another_writers_lock_untouched(tmp_path):
    registry = repository(tmp_path)
    lock = tmp_path / ".git" / "index.lock"
    lock.write_bytes(b"existing writer")
    result = asyncio.run(registry.execute("git_add", {"files": "sample.txt"}))
    assert result["error"] and lock.read_bytes() == b"existing writer"


@pytest.mark.skipif(os.name != "posix", reason="POSIX Git filter and process groups")
@pytest.mark.parametrize(("stop", "command"), [
    ("timeout", "git add sample.txt"), ("cancel", "git add sample.txt"),
    ("background", "git add sample.txt"), ("foreign", "git add sample.txt"),
    ("cancel", "git rev-parse --is-inside-work-tree && git add sample.txt"),
    ("timeout", "git add sample.txt && echo staged"),
])
def test_shell_git_add_only_releases_its_own_lock(tmp_path, monkeypatch, stop, command):
    repository(tmp_path)
    subprocess.run(["git", "add", "sample.txt"], cwd=tmp_path, check=True)
    index = tmp_path / ".git" / "index"
    before = index.read_bytes()
    lock = index.with_name("index.lock")
    (tmp_path / "sample.txt").write_text("revised\n", encoding="utf-8")
    (tmp_path / ".gitattributes").write_text("sample.txt filter=fixture\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "filter.fixture.clean")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "echo ready > ready && sleep 8 && cat")
    if stop == "foreign":
        lock.write_bytes(b"another writer")
        identity = lock.stat()

    async def approve(_card):
        return "once"

    async def run():
        sandbox = LocalSandbox(workdir=str(tmp_path), timeout=1 if stop == "timeout" else 15)
        registry = ToolRegistry()
        registry.set_approval_handler(approve)
        manager = register_code_tools(registry, sandbox)
        task = asyncio.create_task(registry.execute("execute_shell", {
            "command": command, "foreground_yield_ms": 0, "background": stop == "background",
        }))
        proc = None
        try:
            if stop == "foreign":
                assert (await task)["error"]
                assert lock.read_bytes() == b"another writer" and os.path.samestat(identity, lock.stat())
                return
            if stop == "background":
                proc = manager.get((await task)["execution"]["process_id"])
            async with asyncio.timeout(6):
                while not (tmp_path / "ready").exists():
                    await asyncio.sleep(0.01)
            assert lock.exists()
            if proc is not None:
                cancelled = await registry.execute("process_cancel", {"process_id": proc.process_id})
                assert cancelled["execution"]["status"] == "cancelled"
            elif stop == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert (await task)["execution"]["status"] == "timed_out"
            assert not lock.exists()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if proc is not None and manager.status(proc) == "running":
                await manager.cancel(proc)
            await sandbox.close()

    asyncio.run(run())
    assert index.read_bytes() == before


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell syntax")
@pytest.mark.parametrize(("command", "invokes_git"), [
    ("git -C . add sample.txt", True), ("env git add sample.txt", True), ("bash stage.sh", True),
    ("echo 'git add sample.txt'", False), ("printf git", False),
])
def test_stop_policy_follows_the_inspected_program(tmp_path, command, invokes_git):
    from agent.runtime import host_execution

    (tmp_path / "stage.sh").write_text("git add sample.txt\n", encoding="utf-8")
    sandbox = LocalSandbox(workdir=str(tmp_path))
    plan = host_execution.inspect_host("shell", command, host_execution.context_for(sandbox), sandbox.process_guard)
    assert plan.findings.invokes_git == invokes_git


@pytest.mark.skipif(os.name != "posix", reason="POSIX group cancellation")
@pytest.mark.parametrize(("command", "stop"), [
    ("{job}", "cancel"),
    ("git status --porcelain && {job}", "cancel"),
    ("{job} && git status --porcelain", "cancel"),
    ("git status --porcelain && {job}", "timeout"),
])
def test_normal_shell_stop_retains_immediate_cleanup_of_quiet_helpers(tmp_path, command, stop):
    # This ordinary helper has separate output. If a soft stop reaps the
    # parent first, its pipes no longer establish ownership of the helper.
    repository(tmp_path)
    helper = (
        "import signal, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); Path('ready').touch(); "
        "time.sleep(1.5); Path('late-write').touch()"
    )
    (tmp_path / "job.py").write_text(
        "import subprocess, sys\n"
        f"subprocess.run([sys.executable, '-c', {helper!r}], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n",
        encoding="utf-8",
    )

    async def run():
        sandbox = LocalSandbox(workdir=str(tmp_path), timeout=1 if stop == "timeout" else 10)
        job = f"{shlex.quote(sys.executable)} job.py"
        task = asyncio.create_task(sandbox.execute_shell_stream(command.format(job=job)))
        try:
            async with asyncio.timeout(5):
                while not (tmp_path / "ready").exists():
                    await asyncio.sleep(0.01)
            if stop == "timeout":
                assert (await task)["timed_out"] is True
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            await asyncio.sleep(1.7)
            assert not (tmp_path / "late-write").exists()
        finally:
            await sandbox.close()

    asyncio.run(run())


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_group_stop_rechecks_a_reused_leader_id_after_grace(monkeypatch):
    from agent.sandbox import local

    child = Mock(spec=asyncio.subprocess.Process, pid=212, returncode=None)
    signals = []

    async def exit_leader():
        child.returncode = -signal.SIGTERM
        return child.returncode

    child.wait.side_effect = exit_leader
    monkeypatch.setattr(os, "getpgrp", lambda: 100)
    # After wait there is once again a live group leader with this number.
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    asyncio.run(local._stop_process_tree(child, draining=True, git=True))
    assert signals == [(child.pid, signal.SIGTERM)]
    child.kill.assert_not_called()


@pytest.mark.parametrize("handles_break", [True, False])
def test_windows_shell_requests_a_group_break_before_forcing_a_stop(monkeypatch, handles_break):
    from agent.sandbox import local

    sandbox = LocalSandbox()
    monkeypatch.setattr(local, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(local, "signal", SimpleNamespace(CTRL_BREAK_EVENT=1))
    flags = Mock(return_value=512)
    monkeypatch.setattr(local, "hidden_process_creationflags", flags)
    assert sandbox._limit_kwargs(new_process_group=True)["creationflags"] == 512
    flags.assert_called_once_with(new_process_group=True)
    child = Mock(spec=asyncio.subprocess.Process, pid=100, returncode=None)

    def on_signal(_event):
        if not handles_break:
            raise OSError("no attached console")
        child.returncode = 1

    child.send_signal.side_effect = on_signal
    force = AsyncMock(return_value=SimpleNamespace(communicate=AsyncMock()))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", force)
    asyncio.run(local._stop_process_tree(child, draining=True, git=True))
    child.send_signal.assert_called_once_with(1)
    if handles_break:
        force.assert_not_called()
        child.kill.assert_not_called()
    else:
        assert force.call_args.args == ("taskkill.exe", "/PID", "100", "/T", "/F")


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_unresponsive_git_helper_gets_a_grace_period_then_a_hard_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(git_tools, "_GIT_STOP_GRACE", 0.2)
    code = (
        "import signal, time; "
        "signal.signal(signal.SIGTERM, lambda *_: print('TERM', flush=True)); "
        "print('ready', flush=True); time.sleep(3)"
    )
    with subprocess.Popen([sys.executable, "-c", code], cwd=tmp_path, start_new_session=True,
                          stdout=subprocess.PIPE) as child:
        assert child.stdout.readline() == b"ready\n"
        git_tools._terminate_process_tree(child)
        assert child.stdout.read() == b"TERM\n"
        assert child.returncode == -signal.SIGKILL
