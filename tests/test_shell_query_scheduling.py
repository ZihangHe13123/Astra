"""The lightweight path is a scheduling choice, never a new permission."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent.runtime import shell_queries
from agent.runtime.code_mode import execute_run_code
from agent.runtime.react import ReActAgent
from agent.runtime.tool_scheduler import can_overlap, overlapping
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox
from agent.sandbox.native_git import git_executable


@pytest.fixture(autouse=True)
def system_git(monkeypatch):
    # On macOS the first Git on PATH can be a launcher or a Homebrew
    # installation, distinct from the trusted Command Line Tools binary.
    monkeypatch.setenv("PATH", str(Path(git_executable()).parent), prepend=os.pathsep)
    # Disable injected config by count only. On Windows, restoring an empty
    # GIT_CONFIG_VALUE_n with putenv removes it from later child processes.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
        "GIT_EXEC_PATH", "GIT_CONFIG_PARAMETERS", "GIT_EXTERNAL_DIFF",
    ):
        if os.environ.get(key):
            monkeypatch.delenv(key)


def setup_agent(tmp_path):
    registry = ToolRegistry(artifact_dir=tmp_path / "results")
    sandbox = LocalSandbox(workdir=str(tmp_path))
    manager = register_code_tools(registry, sandbox)
    agent = ReActAgent("test", SimpleNamespace(), registry, tool_concurrency=2)
    agent._sandbox = sandbox
    return agent, manager


def test_query_never_bypasses_tool_policy_or_spawns_supervisor(tmp_path, monkeypatch):
    agent, manager = setup_agent(tmp_path)

    async def unexpected(*args, **kwargs):
        raise AssertionError("unexpected supervisor")

    monkeypatch.setattr(manager, "start_supervised", unexpected)

    async def scenario():
        result = await agent.tools.execute("execute_shell", {"command": "git --version"})
        assert result.get("output", "").startswith("git version "), result
        agent.tools.policy.deny("execute_shell")
        result = await agent.tools.execute("execute_shell", {"command": "git --version"})
        assert result["error"] and "git version " not in result.get("output", "")

    asyncio.run(scenario())


@pytest.mark.parametrize("override", [
    {"command": "git --version && echo x"}, {"command": "git --version\npwd"},
    {"command": "git status"}, {"command": "git --version > out"}, {"command": "git log -p"},
    {"command": "git -c alias.x=anything x"}, {"environment": "wsl"}, {"workdir": "other"},
    {"background": True}, {"unsandboxed": True}, {"foreground_yield_ms": 2}, {"network_access": {}},
    {"foreground_yield_ms": 10_000},
])
def test_only_exact_bounded_invocations_may_overlap(tmp_path, override):
    agent, _ = setup_agent(tmp_path)
    tool = agent.tools.get("execute_shell")
    assert can_overlap(tool, {"command": "git --version"})
    assert not can_overlap(tool, {"command": "git --version", **override})
    assert not can_overlap(tool, "not json")
    assert not can_overlap(agent.tools.get("execute_python"), {"code": "pass"})


def test_no_parallel_fallback_after_environment_or_argument_change(tmp_path, monkeypatch):
    agent, _ = setup_agent(tmp_path)
    tool = agent.tools.get("execute_shell")
    assert can_overlap(tool, {"command": "git --version"})

    async def scenario():
        overlapping.set(True)
        monkeypatch.setenv("GIT_DIR", "elsewhere")
        assert not can_overlap(tool, {"command": "git --version"})
        result = await agent.tools.execute("execute_shell", {"command": "git --version"})
        assert result["code"] == "approval_expired"
        assert (await tool.fn(command="echo changed")).code == "approval_expired"

    asyncio.run(scenario())


def test_alternate_git_stays_on_regular_shell_path(tmp_path, monkeypatch):
    agent, _ = setup_agent(tmp_path)
    other = tmp_path / "different-git"
    other.touch()
    monkeypatch.setattr(shell_queries.shutil, "which", lambda _: str(other))
    for command in ("git --version", "git ls-files", "git grep -n KEY -- src", "git status --short"):
        args = {"command": command}
        assert not can_overlap(agent.tools.get("execute_shell"), args)
        assert not shell_queries.local_exclusive(agent._sandbox, args)


@pytest.mark.parametrize("ptc", [False, True])
def test_shell_concurrency_limit_order_and_barriers(tmp_path, monkeypatch, ptc):
    agent, _ = setup_agent(tmp_path)
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    steps, active = [], set()
    barrier = asyncio.Barrier(2)

    async def read(backend, command):
        active.add(command)
        assert len(active) <= 2
        await asyncio.wait_for(barrier.wait(), 6)
        steps.append(command)
        active.remove(command)
        return dict(output=command, error="", exit_code=0)

    async def write():
        assert not active and len(steps) == 2
        steps.append("write")
        return "written"

    monkeypatch.setattr(shell_queries, "run", read)
    agent.tools.register(ToolDef("change", "test barrier", {"type": "object"}, write, risk="write", group="core"))
    names = ["git --version", "git branch --show-current", None, "git rev-parse HEAD", "cd" if os.name == "nt" else "pwd"]
    calls = [("execute_shell", {"command": c}) if c else ("change", {}) for c in names]

    async def scenario():
        if ptc:
            code = f"return await tools.gather(*(getattr(tools, name)(**kw) for name, kw in {calls!r}))"
            output = await execute_run_code(agent, code, "exercise query barriers")
            assert not output.startswith("[run_code]"), output
            return json.loads(output)
        return [event["output"] for event in await agent._execute_tool_calls([
            {"name": name, "arguments": json.dumps(args), "id": str(i)} for i, (name, args) in enumerate(calls)
        ])]

    assert asyncio.run(scenario()) == [x or "written" for x in names]
    assert steps[2] == "write"


@pytest.mark.parametrize("command", [
    "git status --short", "git diff --stat", "git ls-files -- src", "git grep -n KEY -- src",
])
def test_new_paths_still_ask_before_execution(tmp_path, monkeypatch, command):
    agent, manager = setup_agent(tmp_path)
    seen = []

    async def denied(card):
        seen.append(card)
        return "deny"

    async def unexpected(*args, **kwargs):
        pytest.fail("denied call executed")

    agent.tools.set_approval_handler(denied)
    monkeypatch.setattr(manager, "start_supervised", unexpected)
    monkeypatch.setattr(agent._sandbox, "execute_shell_stream", unexpected)
    monkeypatch.setattr(agent._sandbox, "_execute_query", unexpected)
    result = asyncio.run(agent.tools.execute("execute_shell", {"command": command}))
    assert result.get("error_type") == "approval_denied", result
    assert len(seen) == 1 and command in seen[0]["target"]


@pytest.mark.parametrize("command", [
    "git grep -n KEY -- ..", "git grep -n KEY -- src/../secret", "git grep -n KEY -- /etc",
    "git grep -n KEY -- src && echo more", "git grep -n KEY -- src\n", "git grep -n -e -- src",
    "git grep -n KEY -- :/src", "git grep -n KEY -- .git", "git ls-files -- *.txt",
    "git status --short && echo ok", "git diff --stat --ext-diff", "git --work-tree=other status --short",
    "git grep -n KEY -- src\\file", "git grep -n KEY -- src/$HOME", "node bench.cjs",
])
def test_unrecognized_arguments_are_not_shortcuts(tmp_path, command):
    active = LocalSandbox(workdir=str(tmp_path))
    args = {"command": command}
    assert not shell_queries.eligible(active, args)
    assert not shell_queries.local_exclusive(active, args)


def test_transport_settings_only_and_local_backend_only(tmp_path, monkeypatch):
    active = LocalSandbox(workdir=str(tmp_path))
    args = {"command": "git status --short"}
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    assert shell_queries.local_exclusive(active, args)
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "filter.example.clean")
    assert not shell_queries.local_exclusive(active, args)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "invalid")
    assert not shell_queries.local_exclusive(active, args)
    monkeypatch.delenv("GIT_CONFIG_COUNT")
    native = NativeSandbox(workdir=str(tmp_path), control=tmp_path.parent)
    for other in (None, native, SimpleNamespace(workdir=active.workdir)):
        assert not shell_queries.eligible(other, {"command": "git ls-files"})
        assert not shell_queries.local_exclusive(other, args)


def test_worktree_filters_remain_exclusive_and_reads_keep_output(tmp_path, monkeypatch):
    agent, manager = setup_agent(tmp_path)
    (tmp_path / "src").mkdir()
    file = tmp_path / "src" / "test.txt"
    file.write_bytes(b"KEY\n")
    for args in (("init", "-q"), ("config", "core.autocrlf", "false"), ("add", "src")):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    # The manager creates transient .astra/processes files during a foreground call.
    with (tmp_path / ".git" / "info" / "exclude").open("a", encoding="utf-8") as excludes:
        excludes.write("\n/.astra/\n")
    file.write_bytes(b"KEY\nanother\n")
    calls = []
    original = agent._sandbox._check_dangerous

    def recheck(command, environment="auto"):
        calls.append(command)
        return original(command, environment)

    async def unexpected(*args, **kwargs):
        pytest.fail("unnecessary supervisor")

    monkeypatch.setattr(agent._sandbox, "_check_dangerous", recheck)
    monkeypatch.setattr(manager, "start_supervised", unexpected)
    commands = ["git rev-parse --is-inside-work-tree", "git ls-files -- src", "git grep -n KEY -- src",
                "git status --short", "git diff --stat"]
    tool = agent.tools.get("execute_shell")
    assert [can_overlap(tool, {"command": c}) for c in commands] == [True, False, False, False, False]

    async def scenario():
        results = await agent._execute_tool_calls([
            {"name": "execute_shell", "id": str(i), "arguments": json.dumps({"command": c})}
            for i, c in enumerate(commands)
        ])
        for cmd, event in zip(commands, results, strict=True):
            expected = subprocess.check_output(cmd.split(), cwd=tmp_path, text=True)
            assert not event.get("error"), event
            assert event["output"].strip() == expected.strip()
        assert calls == commands[1:]

    asyncio.run(scenario())


def test_git_queries_preserve_submodule_matches_and_path_formatting(tmp_path, monkeypatch):
    agent, _ = setup_agent(tmp_path)
    config = tmp_path / "gitconfig"
    config.write_text("[core]\n\tquotePath = false\n[grep]\n\tcolumn = true\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        return subprocess.check_output([git_executable(), *args], cwd=tmp_path, encoding="utf-8").splitlines()

    git("init", "-q")
    git("init", "-q", "src/lib")
    (tmp_path / "src/lib/nested.txt").write_bytes(b"KEY\n")
    git("-C", "src/lib", "add", "nested.txt")
    git("-C", "src/lib", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "-qm", "fixture")
    git("submodule", "add", "-q", "./src/lib", "src/lib")
    git("config", "submodule.recurse", "true")
    (tmp_path / "src/中文.txt").write_bytes(b"KEY\n")
    git("add", "src/中文.txt")

    async def scenario():
        for command in ("git grep -n KEY -- src", "git ls-files -- src", "git ls-files", "git ls-files --cached"):
            expected = git(*command.split()[1:])
            assert any("中文.txt" in line for line in expected)
            if command.startswith("git grep"):
                assert "src/lib/nested.txt:1:1:KEY" in expected
            result = await agent.tools.execute("execute_shell", {"command": command})
            assert not result.get("error"), result
            assert result["output"].splitlines() == expected

    asyncio.run(scenario())


def test_git_queries_ignore_repository_text_conversion(tmp_path):
    agent, _ = setup_agent(tmp_path)
    marker = tmp_path / "converted"
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "test.txt").write_bytes(b"FIXTURE_HIT\n")
    (tmp_path / ".gitattributes").write_bytes(b"*.txt diff=fixture\n")

    def git(*args):
        return subprocess.check_output([git_executable(), *args], cwd=tmp_path, text=True)

    git("init", "-q")
    git("config", "core.autocrlf", "false")
    git("add", "src", ".gitattributes")
    git("config", "diff.fixture.textconv", "echo used >converted && cat")
    assert "FIXTURE_HIT" in git("grep", "--textconv", "FIXTURE_HIT", "--", "src")
    assert marker.is_file()
    marker.unlink()

    async def scenario():
        out = await agent.tools.execute("execute_shell", {"command": "git grep -n FIXTURE_HIT -- src"})
        assert not out.get("error"), out
        assert out["output"].strip() == "src/test.txt:1:FIXTURE_HIT"

    asyncio.run(scenario())
    assert not marker.exists()


def test_slow_status_yields_the_same_backend_task(tmp_path, monkeypatch):
    agent, manager = setup_agent(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "pending.txt").write_bytes(b"pending\n")
    running, finish = asyncio.Event(), asyncio.Event()
    communicate = agent._sandbox._communicate_streaming
    wait = manager.wait
    starts = []

    async def paused(proc, **kwargs):
        starts.append(proc.pid)
        running.set()
        await finish.wait()
        return await communicate(proc, **kwargs)

    async def elapse(process, delay):
        assert delay == 10_000
        await asyncio.wait_for(running.wait(), 5)
        return await wait(process, 1)

    monkeypatch.setattr(agent._sandbox, "_communicate_streaming", paused)
    monkeypatch.setattr(manager, "wait", elapse)

    async def scenario():
        try:
            result = await agent.tools.execute("execute_shell", {"command": "git status --short"})
            data = json.loads(result["output"])
            assert data["status"] == "running" and data["execution_owner"] == "backend"
            process = manager.get(data["process_id"])
        finally:
            finish.set()
        assert await wait(process, 5000)
        assert len(starts) == 1 and "pending.txt" in process.result["output"]

    asyncio.run(scenario())


@pytest.mark.parametrize("command", ["git status --short", "git ls-files"])
@pytest.mark.parametrize("args", [{"foreground_yield_ms": 10_000}, {"background": True}])
def test_worktree_explicit_wait_keeps_supervisor(tmp_path, args, command):
    agent, manager = setup_agent(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    started = []
    original = manager.start_supervised

    async def record(*a, **kw):
        proc = await original(*a, **kw)
        started.append(proc)
        return proc

    manager.start_supervised = record

    async def scenario():
        result = await agent.tools.execute("execute_shell", {"command": command, **args})
        assert not result.get("error"), result
        assert len(started) == 1
        assert await manager.wait(started[0], 10000)
        await asyncio.to_thread(started[0].supervisor_handle.wait, 5)

    asyncio.run(scenario())


def test_supervisor_imports_local_rules_before_provider_clients(tmp_path):
    # In-process collection has already imported the providers. Exercise the
    # same isolated interpreter startup as the detached owner.
    code = """
import sys
sys.path.insert(0, sys.argv[1])
from agent.runtime import process_supervisor, host_execution, auto_review
assert 'agent.runtime.review_routes' not in sys.modules
assert 'agent.runtime.llm' not in sys.modules
assert callable(auto_review.shell_review_facts)
from agent.runtime.auto_review import ReviewRoute, resolve_review_route
from agent.runtime import review_routes
assert ReviewRoute is review_routes.ReviewRoute
assert resolve_review_route is review_routes.resolve_review_route
"""
    subprocess.run([sys.executable, "-I", "-c", code, str(Path(__file__).resolve().parents[1])],
                   cwd=tmp_path, timeout=30, check=True)


def test_explicit_background_remains_recoverable(tmp_path):
    agent, manager = setup_agent(tmp_path)

    async def scenario():
        result = await agent.tools.execute("execute_shell", {"command": "git --version", "background": True})
        data = json.loads(result["output"])
        assert data["execution_owner"] == "supervisor"
        process = manager.get(data["process_id"])
        assert await manager.wait(process, 10000)
        assert manager.status(process) == "completed"
        await asyncio.to_thread(process.supervisor_handle.wait, 5)

    asyncio.run(scenario())
