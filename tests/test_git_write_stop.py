"""Stop a real local Git write without removing a lock on Git's behalf."""
import asyncio
import os
import signal
import subprocess
import sys

import pytest

from agent.runtime.tools import git as git_tools
from agent.runtime.tools.registry import ToolRegistry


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
