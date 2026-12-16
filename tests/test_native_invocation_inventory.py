"""Invocation-local inventory and dispatch checks through the real Native entries."""

import asyncio
from dataclasses import asdict
import os
from pathlib import Path
import sys
from threading import Lock

import pytest

from agent.cli.sandbox_preferences import execute_sandbox_command
from agent.runtime.process_supervisor import _sandbox_from_spec
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox import native_policy
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox, native_invocation
from agent.sandbox.router import SandboxRouter
from test_native_workspace_inventory import configure, project as native_project

project = native_project
pytestmark = pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="POSIX Native acceptance")


@pytest.fixture
def runtime(project, monkeypatch):
    if sys.platform == "linux":
        from agent.sandbox.native_bwrap import BWRAP

        if not Path(BWRAP).exists() or os.geteuid() == 0:
            if os.getenv("ASTRA_REQUIRE_BWRAP_TESTS") == "1":
                pytest.fail("The integration tests require unprivileged bubblewrap")
            pytest.skip("Unprivileged bubblewrap required")
    root, settings, control = project
    native = NativeSandbox(workdir=root, control=control)
    router = SandboxRouter(native, local_factory=LocalSandbox, docker_factory=LocalSandbox)
    registry = ToolRegistry()
    register_code_tools(registry, router)
    scans = []
    lock = Lock()
    scan = native_policy._project_boundaries

    def observe(*args):
        with lock:
            scans.append(1)
        return scan(*args)

    monkeypatch.setattr(native_policy, "_project_boundaries", observe)
    return root, settings, native, router, registry, scans


def test_status_displays_only_the_previous_verification(runtime):
    _, _, _, router, _, scans = runtime
    status, error = execute_sandbox_command(router, ["status"])
    assert "last verification: not yet run" in status and not error and not scans
    assert not execute_sandbox_command(router, ["native"])[1] and len(scans) == 1
    for command in ("status", "show", "status"):
        status, error = execute_sandbox_command(router, [command])
        assert "Last verification (passed)" in status and not error and len(scans) == 1


@pytest.mark.parametrize("entry", ["foreground", "supervisor", "pty", "notebook"])
def test_one_inventory_for_each_stable_native_call(runtime, entry):
    root, _, _, router, registry, scans = runtime
    assert not execute_sandbox_command(router, ["native"])[1]
    scans.clear()

    if entry == "notebook":
        import nbformat

        book = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print('fixture')")])
        nbformat.write(book, root / "book.ipynb")
        tool = "notebook_execute"
        args = {"path": "book.ipynb", "output_path": "result.ipynb", "foreground_yield_ms": 0}
    elif entry == "pty":
        tool, args = "bash", {"command": "printf 'fixture'"}
    elif entry == "supervisor":
        tool, args = "execute_python", {"code": "print('fixture')", "foreground_yield_ms": 9000}
    else:
        tool, args = "execute_shell", {"command": "printf 'fixture'", "foreground_yield_ms": 0}

    async def run():
        try:
            result = await registry.execute(tool, args)
            assert not result["error"], result
            assert result["execution"]["exit_code"] == 0, result
            assert len(scans) == 1
            result = await registry.execute("execute_python", {"code": "print('next')", "foreground_yield_ms": 0})
            assert not result["error"] and "next" in result["output"]
            assert len(scans) == 2
        finally:
            await router.close()

    asyncio.run(run())


def test_concurrent_native_calls_have_independent_inventories(runtime):
    _, _, _, router, registry, scans = runtime
    assert not execute_sandbox_command(router, ["native"])[1]
    scans.clear()

    async def run():
        try:
            results = await asyncio.gather(*(
                registry.execute("execute_python", {"code": f"print({value})", "foreground_yield_ms": 0})
                for value in ("'first'", "'second'")
            ))
            assert all(not result["error"] for result in results), results
            assert [result["output"].strip() for result in results] == ["first", "second"]
            assert len(scans) == 2
        finally:
            await router.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["none", "new_report", "nested_git", "replaced_archive"])
def test_approval_wait_rechecks_inventory_and_directory_identity(runtime, change):
    root, settings, _, router, registry, scans = runtime
    archive = root / "archive"
    archive.mkdir()
    deep = root / "sub" / "reports"
    deep.mkdir(parents=True)
    configure(settings, root, "archive")
    assert not execute_sandbox_command(router, ["native"])[1]
    scans.clear()

    async def answer(_card):
        assert len(scans) == 1
        if change == "replaced_archive":
            archive.rename(root / "old archive")
            archive.mkdir()
        elif change == "nested_git":
            stamp = root.stat().st_mtime_ns
            (deep / ".git").mkdir()
            assert root.stat().st_mtime_ns == stamp
        elif change == "new_report":
            (deep / "summary.txt").write_text("benign concurrent output")
        return "once"

    registry.set_approval_handler(answer)
    source = "from pathlib import Path\nPath('receipt.txt').write_text('fixture')\n# review\u200b"
    result = asyncio.run(registry.execute("execute_python", {"code": source, "foreground_yield_ms": 0}))
    if change in {"nested_git", "replaced_archive"}:
        assert result["error"] and not (root / "receipt.txt").exists()
        status, _ = execute_sandbox_command(router, ["status"])
        assert "Last verification (failed)" in status
    else:
        assert not result["error"] and (root / "receipt.txt").read_text() == "fixture"
    assert len(scans) == (2 if change in {"new_report", "nested_git"} else 1)


def test_supervisor_reuses_the_authenticated_record_and_rechecks_roots(runtime):
    root, settings, native, _, _, scans = runtime
    shelf = root / "archive"
    shelf.mkdir()
    configure(settings, root, "archive")
    spec = {"sandbox": native.supervisor_spec()}
    assert len(scans) == 1
    with native_invocation():
        child = _sandbox_from_spec(spec, inherited=True)
        assert asdict(child.verify_execution_policy()) == spec["sandbox"]["policy"]
    assert len(scans) == 1
    shelf.rename(root / "previous directory")
    shelf.mkdir()
    with native_invocation(), pytest.raises(ValueError, match="hidden directory .* changed"):
        _sandbox_from_spec(spec, inherited=True)
    assert len(scans) == 1
