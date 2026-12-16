import asyncio
import json

import pytest

from agent.cli.sandbox_preferences import (
    execute_sandbox_command,
    load_selected_sandbox_mode,
    resolve_startup_sandbox_mode,
    startup_sandbox,
)
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.local import LocalSandbox
from agent.sandbox.router import SandboxRouter


class FakeLocalSandbox(LocalSandbox):
    async def execute_python(self, code: str) -> dict:
        return {"output": f"local-python:{code}", "error": "", "exit_code": 0}

    async def execute_shell(self, command: str, environment: str = "auto") -> dict:
        return {"output": f"local-shell:{environment}:{command}", "error": "", "exit_code": 0}

    async def execute_wsl_persistent_shell_stream(self, command: str, on_output=None) -> dict:
        return await self.execute_shell(command, environment="wsl")


class FakeDockerSandbox(DockerSandbox):
    async def execute_python(self, code: str) -> dict:
        return {"output": f"docker-python:{code}", "error": "", "exit_code": 0}

    async def execute_shell(self, command: str, environment: str = "auto") -> dict:
        return {"output": f"docker-shell:{environment}:{command}", "error": "", "exit_code": 0}

    async def close(self):
        return None


def _router() -> SandboxRouter:
    return SandboxRouter(
        FakeDockerSandbox(workdir="."),
        local_factory=lambda: FakeLocalSandbox(workdir="."),
        docker_factory=lambda: FakeDockerSandbox(workdir="."),
    )


def test_sandbox_router_switches_existing_code_tools_immediately():
    router = _router()

    docker_result = asyncio.run(router.execute_shell("where-am-i"))
    router.switch("off")
    local_result = asyncio.run(router.execute_shell("where-am-i"))
    router.switch("on")
    docker_again = asyncio.run(router.execute_python("print(1)"))

    assert docker_result["output"] == "docker-shell:auto:where-am-i"
    assert local_result["output"] == "local-shell:auto:where-am-i"
    assert docker_again["output"] == "docker-python:print(1)"
    assert router.enabled is True


def test_sandbox_router_runs_wsl_sidecar_without_disabling_docker():
    router = _router()

    result = asyncio.run(router.execute_wsl_shell("pwd"))

    assert result["output"] == "local-shell:wsl:pwd"
    assert router.mode == "docker"
    assert router.enabled is True
    assert "local" in router._sandboxes


def test_sandbox_router_runs_generic_persistent_bash_without_disabling_docker():
    router = _router()

    result = asyncio.run(router.execute_persistent_bash_stream("pwd"))

    assert result["output"] == "local-shell:wsl:pwd"
    assert router.mode == "docker"
    assert router.enabled is True


def test_sandbox_command_persists_without_overwriting_other_settings(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"selected_model": "deepseek-v4-flash"}), encoding="utf-8")
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    router = _router()

    output, error = execute_sandbox_command(router, ["off"])

    assert error == ""
    assert "switched OFF immediately" in output
    assert router.mode == "local"
    assert load_selected_sandbox_mode() == "local"
    assert resolve_startup_sandbox_mode("true") == "false"
    saved = json.loads(settings.read_text(encoding="utf-8"))
    assert saved["selected_model"] == "deepseek-v4-flash"
    assert saved["sandbox_mode"] == "local"


@pytest.mark.parametrize("setting", [" docker ", "ON", "true", "1", "yes"])
def test_docker_aliases_keep_the_container_when_the_cli_is_missing(tmp_path, monkeypatch, setting):
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setenv("SANDBOX_DOCKER", setting)
    monkeypatch.setenv("DOCKER_REUSE_CONTAINER", "1")
    monkeypatch.setattr("agent.sandbox.router._docker_available", AsyncMock(return_value=False))

    async def exercise():
        warnings = []
        router = await startup_sandbox(timeout=30, workdir=str(tmp_path), warn=warnings.append)
        try:
            assert router.mode == "docker" and warnings
            assert router.current.reuse_container
            router.current.docker_cmd = str(tmp_path / "missing-docker")
        finally:
            await router.close()

    asyncio.run(exercise())


def test_sandbox_status_explains_host_safety_boundary():
    router = _router()
    router.switch("off")

    output, error = execute_sandbox_command(router, ["status"])

    assert error == ""
    assert "Sandbox: OFF" in output
    assert "guarded host execution" in output

def _auto_fixture(tmp_path, monkeypatch, *, reachable=True, probe_ok=True, platform="darwin"):
    from types import SimpleNamespace
    from agent.sandbox import router as module

    log = []

    async def available():
        log.append("docker ps")
        return reachable

    class Local(FakeLocalSandbox):
        async def execute_python_stream(self, code, on_output=None):
            log.append(("local", code))
            return await self.execute_python(code)

    class Docker(FakeDockerSandbox):
        async def execute_python(self, code):
            log.append(("docker", code))
            return {"output": "container", "error": "" if probe_ok else "Python unavailable",
                    "exit_code": 0 if probe_ok else 1}

        async def execute_python_stream(self, code, on_output=None):
            return await self.execute_python(code)

    monkeypatch.setattr(module, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(module, "_docker_available", available)

    def start(mode="auto"):
        return SandboxRouter.from_startup_mode(
            mode, timeout=30, workdir=str(tmp_path), local_factory=lambda: Local(workdir=str(tmp_path)),
            docker_factory=lambda: Docker(workdir=str(tmp_path)), warn=lambda message: None,
        )
    return start, log


def test_auto_idle_status_override_and_restore_do_not_launch_docker(tmp_path, monkeypatch):
    start, log = _auto_fixture(tmp_path, monkeypatch)
    async def exercise():
        router = await start()
        assert router.mode == "auto" and router.current.workdir == str(tmp_path)
        assert not router.isolates_host_os and router.allows_network
        assert not log
        assert execute_sandbox_command(router, ["status"])[0].startswith("Sandbox: AUTO\n")
        router.switch("on")
        assert router.isolates_host_os and router.mounts_host_workspace
        for action in ("auto", " Auto "):
            assert execute_sandbox_command(router, [action])[1]
            assert router.mode == "docker"
        router.switch("auto")  # Restore the parked work conversation.
        assert execute_sandbox_command(router, ["auto"])[1] and router.mode == "auto"
        router.switch("off")
        await router.execute_python("print(1)")
        assert router.mode == "local" and not log
        await router.close()
        assert not log
    asyncio.run(exercise())


def test_concurrent_waiters_share_probe_and_explicit_switch_wins(tmp_path, monkeypatch):
    from agent.sandbox import router as module

    start, log = _auto_fixture(tmp_path, monkeypatch)
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        async def available():
            log.append("docker ps")
            entered.set()
            await release.wait()
            return True

        monkeypatch.setattr(module, "_docker_available", available)
        router = await start()
        first = asyncio.create_task(router.resolve())
        second = asyncio.create_task(router.resolve())
        await entered.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        router.switch("off")
        release.set()
        assert isinstance(await second, FakeLocalSandbox)
        assert router.mode == "local"
        assert log == ["docker ps", ("docker", "print('ok')")]
        await router.close()
    asyncio.run(exercise())


def test_shutdown_drains_an_inflight_auto_probe(tmp_path, monkeypatch):
    from agent.sandbox import router as module

    start, _ = _auto_fixture(tmp_path, monkeypatch)
    async def exercise():
        entered, stopped = asyncio.Event(), asyncio.Event()
        async def available():
            entered.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        monkeypatch.setattr(module, "_docker_available", available)
        router = await start()
        pending = asyncio.create_task(router.execute_python("print(1)"))
        await entered.wait()
        await router.close()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert stopped.is_set()
    asyncio.run(exercise())


def test_resolved_router_can_close_after_its_event_loop(tmp_path, monkeypatch):
    start, log = _auto_fixture(tmp_path, monkeypatch, reachable=False)
    router = asyncio.run(start())
    assert isinstance(asyncio.run(router.resolve()), FakeLocalSandbox)
    asyncio.run(router.close())
    assert log == ["docker ps"]


def test_new_request_can_select_after_previous_loop_cancelled_the_probe(tmp_path, monkeypatch):
    start, log = _auto_fixture(tmp_path, monkeypatch, reachable=False)

    async def interrupted_request():
        router = await start()
        entered = asyncio.Event()

        async def pending_probe():
            entered.set()
            await asyncio.Future()

        with monkeypatch.context() as patch:
            patch.setattr("agent.sandbox.router._docker_available", pending_probe)
            call = asyncio.create_task(router.execute_python_stream("print(1)"))
            await entered.wait()
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        return router

    # Closing the runner cancels even the shared, shielded probe.
    router = asyncio.run(interrupted_request())
    assert router.mode == "auto" and not log
    try:
        result = asyncio.run(router.execute_python_stream("print(2)"))
        assert result["output"] == "local-python:print(2)"
        assert log == ["docker ps", ("local", "print(2)")]
    finally:
        asyncio.run(router.close())


@pytest.mark.parametrize("mode,platform,up,expected,checks", [
    ("false", "darwin", True, "local", []), ("auto", "win32", True, "local", []),
    ("true", "darwin", False, "docker", ["docker ps"]), ("true", "win32", True, "docker", ["docker ps"]),
    ("true", "win32", False, "docker", ["docker ps"]),
])
def test_explicit_choices_are_pinned_and_windows_auto_remains_local(tmp_path, monkeypatch, mode, platform, up, expected, checks):
    start, log = _auto_fixture(tmp_path, monkeypatch, reachable=up, platform=platform)
    async def exercise():
        router = await start(mode)
        assert router.mode == expected and log == checks
        await router.close()
    asyncio.run(exercise())


@pytest.mark.parametrize(("tool", "args"), [
    ("execute_python", {"code": "print(7)"}), ("execute_shell", {"command": "echo seven"}),
    ("notebook_execute", {"path": "example.ipynb"}),
])
@pytest.mark.parametrize(("up", "probe_ok"), [(False, True), (True, False)])
def test_both_auto_fallbacks_require_approval_before_user_code(tmp_path, monkeypatch, tool, args, up, probe_ok):
    from agent.runtime.tools.code import register_code_tools
    from agent.runtime.tools.registry import ToolRegistry

    if tool == "notebook_execute":
        import json
        (tmp_path / args["path"]).write_text(json.dumps({"nbformat": 4, "nbformat_minor": 4, "metadata": {},
            "cells": [{"cell_type": "code", "source": "print(7)", "metadata": {}, "outputs": [], "execution_count": None}]}))
    start, log = _auto_fixture(tmp_path, monkeypatch, reachable=up, probe_ok=probe_ok)
    async def exercise():
        router = await start()
        registry = ToolRegistry()
        register_code_tools(registry, router)
        cards = []
        async def deny(card):
            cards.append(card["kind"])
            return "deny"

        registry.set_approval_handler(deny)
        result = await registry.execute(tool, args)
        assert result["code"] == "approval_denied" and result["not_executed"]
        assert cards == ["host_execution"] and router.mode == "local"
        assert log == (["docker ps", ("docker", "print('ok')")] if up else ["docker ps"])
        await router.close()
    asyncio.run(exercise())


def test_authorized_route_is_pinned_until_the_call_finishes(tmp_path, monkeypatch):
    from agent.runtime.tools.code import register_code_tools
    from agent.runtime.tools.registry import ToolRegistry

    start, log = _auto_fixture(tmp_path, monkeypatch)
    async def exercise():
        router = await start()
        registry = ToolRegistry()
        register_code_tools(registry, router)
        cards = []
        async def approve(card):
            cards.append(card["kind"])
            router.switch("on")
            return "once"

        registry.set_approval_handler(approve)
        invalid = await registry.execute("execute_python", {})
        assert invalid["code"] == "invalid_arguments" and not log
        first = await registry.execute("execute_python", {"code": "print(1)"}, on_start=lambda: router.switch("off"))
        assert not first["error"] and not cards and router.mode == "local"
        second = await registry.execute("execute_python", {"code": "print(2)"})
        assert not second["error"] and cards == ["host_execution"] and router.mode == "docker"
        assert log == ["docker ps", ("docker", "print('ok')"), ("docker", "print(1)"), ("local", "print(2)")]
        await router.close()
    asyncio.run(exercise())


def test_user_program_error_keeps_docker_and_is_not_replayed_locally(tmp_path, monkeypatch):
    start, log = _auto_fixture(tmp_path, monkeypatch)

    async def exercise():
        router = await start()
        docker = await router.resolve()
        async def fail(code):
            log.append(("failed in docker", code))
            return {"exit_code": 9, "error": "program exited", "output": ""}

        monkeypatch.setattr(docker, "execute_python", fail)
        assert (await router.execute_python("print(1)"))["exit_code"] == 9
        assert router.enabled and log == ["docker ps", ("docker", "print('ok')"), ("failed in docker", "print(1)")]
        await router.close()

    asyncio.run(exercise())


def test_code_mode_first_use_resolves_auto_and_keeps_the_host_opt_in(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agent.runtime.code_mode import CodeRunFailed, _spawn_program

    start, log = _auto_fixture(tmp_path, monkeypatch, reachable=False)
    monkeypatch.delenv("RUN_CODE_ALLOW_HOST", raising=False)

    async def exercise():
        router = await start()
        with pytest.raises(CodeRunFailed, match="requires DockerSandbox"):
            await _spawn_program(SimpleNamespace(_sandbox=router))
        assert router.mode == "local" and log == ["docker ps"]
        await router.close()

    asyncio.run(exercise())
