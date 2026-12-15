"""Exercise Native through the public sandbox selection and real macOS processes."""

import asyncio
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.cli.sandbox_preferences import execute_sandbox_command, resolve_startup_sandbox_mode, startup_sandbox
from agent.runtime.code_mode import CodeRunFailed, _spawn_program
from agent.runtime.process_supervisor import _sandbox_from_spec
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.delegate import _workspace_sandbox
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox
from agent.sandbox.native_probe import scratch_directory
from agent.sandbox.native_seatbelt import LAUNCHER, child_environment, profile
from agent.sandbox.router import SandboxRouter


@pytest.fixture(name="native")
def native_fixture(tmp_path, monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("macOS Seatbelt acceptance")
    root = tmp_path / 'space "project"'
    root.mkdir()
    home = root / "relocated" / "state"
    home.mkdir(parents=True)
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(home / "settings.json"))
    monkeypatch.setenv("ASTRA_APPROVAL_DB", str(home / "approval.db"))
    monkeypatch.setenv("AGENT_FILESYSTEM_CONFIG", str(home / "filesystem.json"))
    monkeypatch.setenv("ASTRA_ENV_FILE", str(root / "credentials"))
    monkeypatch.setenv("AGENT_MCP_CONFIG", str(root / "custom-mcp.json"))
    return NativeSandbox(workdir=str(root))


def registry_for(backend):
    registry = ToolRegistry()
    register_code_tools(registry, backend)
    return registry


def execute(registry, tool, args):
    return asyncio.run(registry.execute(tool, args))


def raw(policy, program, args=()):
    with scratch_directory(policy) as scratch:
        rules = profile(policy, scratch)
        return subprocess.run(
            [
                LAUNCHER,
                "-p",
                rules,
                sys.executable,
                "-I",
                "-c",
                program,
                *args,
            ],
            cwd=policy.workspace,
            env=child_environment(scratch, Path(policy.workspace)),
            capture_output=True,
            close_fds=True,
            timeout=10,
            text=True,
        )


@pytest.mark.parametrize("tool", ["execute_shell", "execute_python"])
@pytest.mark.parametrize("supervised", ["direct", "foreground", "background"])
def test_bound_execution_env_and_private_job_lifetime(native, monkeypatch, tool, supervised):
    root = Path(native.workdir)
    monkeypatch.setenv("ASTRA_FIXTURE_SECRET", "fake-marker")
    monkeypatch.setenv("HTTPS_PROXY", "fixture-proxy")
    code = (
        "import json,os,tempfile\nfrom pathlib import Path\n"
        "home=Path(os.environ['HOME'])\n"
        "Path('receipt.json').write_text(json.dumps([str(home),str(Path.cwd()),tempfile.gettempdir(),"
        "os.getenv('ASTRA_FIXTURE_SECRET'),os.getenv('HTTPS_PROXY')]))\nprint('native-receipt')"
    )
    (root / "check.py").write_text(code)
    registry = registry_for(native)
    field = {"code": code} if tool == "execute_python" else {"command": ".venv/bin/python check.py"}
    if tool == "execute_shell":
        (root / ".venv").symlink_to(Path(sys.prefix).resolve(), target_is_directory=True)
    if supervised == "direct":
        field["foreground_yield_ms"] = 0
    elif supervised == "background":
        field["background"] = True
    result = execute(registry, tool, field)
    assert not result["error"], result
    if supervised == "background":
        process = json.loads(result["output"])
        assert process["execution_owner"] == "supervisor"
        recovered = registry_for(native)
        result = execute(recovered, "process_poll", {"process_id": process["process_id"], "wait_ms": 8000})
        last = json.loads(result["output"])
        assert last["status"] == "completed", last
    else:
        assert result["execution"]["exit_code"] == 0 and "native-receipt" in result["output"], result
    home, cwd, tmp, secret, proxy = json.loads((root / "receipt.json").read_text())
    assert cwd == str(root.resolve()) and home == tmp and not Path(home).exists() and secret is proxy is None
    assert not (root / ".astra/processes").exists()
    assert "fake-marker" not in "".join(
        p.read_text(errors="replace") for p in native.process_directory().rglob("*") if p.is_file()
    )


def test_kernel_boundaries_and_normal_child_process(native, tmp_path):
    root = Path(native.workdir)
    sensitive = [Path(os.environ[key]) for key in ("ASTRA_ENV_FILE", "ASTRA_APPROVAL_DB", "AGENT_MCP_CONFIG")]
    for path in sensitive:
        path.write_text("fixture-private")
    settings = Path(os.environ["AGENT_SETTINGS_PATH"])
    extra = tmp_path / "extra"
    extra.mkdir()
    settings.write_text(json.dumps({"native_sandbox": {"extra_writable_paths": [str(extra)]}}))
    nested = root / "part"
    nested.mkdir()
    (nested / "real.txt").write_text("guidance")
    (nested / "AGENTS.md").symlink_to("real.txt")
    fixed = root / ".git"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    hooks = root / "custom-hooks"
    hooks.mkdir()
    subprocess.run(["git", "-C", str(root), "config", "core.hooksPath", str(hooks)], check=True)
    outside = tmp_path / "outside"
    outside.write_text("preserve")
    (root / "outside-alias").symlink_to(outside)
    (root / "absent").mkdir()
    policy = native.ensure_available()
    protected = [
        nested / "AGENTS.md",
        nested / "real.txt",
        root / "absent" / "aGeNtS.override.md",
        fixed / "phase-test",
        hooks / "hook",
        extra / "ordinary.txt",
        root / "outside-alias",
        Path(policy.control) / "record",
        Path(sys.prefix) / "pyvenv.cfg",
    ]
    result = raw(
        policy,
        """
import json, os, subprocess, sys
from pathlib import Path
reads, writes, allowed, existing_dir = json.loads(sys.argv[1])
for p in reads:
    try: Path(p).read_bytes()
    except PermissionError: continue
    raise AssertionError(('read', p))
for p in writes:
    try: Path(p).open('r+b' if Path(p).exists() else 'xb').close()
    except PermissionError: continue
    raise AssertionError(('write', p))
try: os.rename(existing_dir, existing_dir + '-moved')
except PermissionError: pass
else: raise AssertionError('movable protected parent')
for p in allowed: Path(p).write_text('ok')
assert subprocess.check_output(['/bin/echo', 'child']).strip() == b'child'
""",
        args=(
            json.dumps(
                [
                    [str(p) for p in [*sensitive, settings]],
                    [str(p) for p in protected],
                    [str(root / "ok")],
                    str(nested),
                ]
            ),
        ),
    )
    assert result.returncode == 0, result.stderr
    assert outside.read_text() == "preserve" and (nested / "real.txt").read_text() == "guidance"


def test_verified_worktree_toolchain_and_protected_metadata(native, tmp_path):
    root = Path(native.workdir)
    repo = tmp_path / "repository"
    repo.mkdir()

    def git(cwd, *args):
        subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=True)

    git(repo, "init", "-q")
    (repo / "data.txt").write_text("first\n")
    git(repo, "add", "data.txt")
    git(repo, "-c", "user.name=Astra Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "initial")
    git(repo, "worktree", "add", "--detach", str(root / "linked"), "HEAD")
    child = root / "linked"
    (child / "data.txt").write_text("second\n")
    (child / ".venv").symlink_to(Path(sys.prefix).resolve(), target_is_directory=True)
    (child / "test_smoke.py").write_text(
        "from pathlib import Path\n\n\ndef test_worktree():\n    assert Path('data.txt').read_text().strip() == 'second'\n"
    )
    native_child = NativeSandbox(workdir=child)
    registry = registry_for(native_child)
    calls = []

    async def answer(card):
        calls.append(card)
        return "deny"

    registry.set_approval_handler(answer)
    for command, evidence in [
        (".venv/bin/python -m pytest -q test_smoke.py", "1 passed"),
        ("git status --short", " M data.txt"),
        ("git diff -- data.txt", "+second"),
        (".venv/bin/python -m ruff check test_smoke.py", "All checks passed"),
    ]:
        result = execute(registry, "execute_shell", {"command": command})
        assert not result["error"] and result["execution"]["exit_code"] == 0, result
        assert evidence in result["output"], result
    assert not calls
    gitdir = Path((child / ".git").read_text().removeprefix("gitdir: ").strip())
    for target in (gitdir / "HEAD", repo / ".git/config"):
        result = raw(
            native_child.ensure_available(), "import sys; open(sys.argv[1], 'r+b').close()", args=(str(target),)
        )
        assert result.returncode and "PermissionError" in result.stderr
    spec = native_child.supervisor_spec()
    spec["expected_policy"] = "stale"
    restored = _sandbox_from_spec({"sandbox": spec})
    with pytest.raises(ValueError, match="policy changed"):
        asyncio.run(restored.execute_shell("touch stale"))
    assert not (child / "stale").exists()


def test_private_scripts_and_project_boundary(native):
    root = Path(native.workdir)
    secret = Path(os.environ["ASTRA_HOME"]) / "fixture.py"
    secret.write_text("print('private-fixture-body')")
    (root / "named.py").symlink_to(secret)
    ordinary = root / "ordinary.py"
    ordinary.write_text("print('public-fixture-body')")
    native.ensure_available()
    result = asyncio.run(native.execute_shell("python3 ordinary.py"))
    assert result["exit_code"] == 0 and "public-fixture-body" in result["output"]
    registry = registry_for(native)
    result = execute(registry, "execute_shell", {"command": "python3 named.py", "foreground_yield_ms": 0})
    assert result.get("error") or result["execution"]["exit_code"] != 0
    assert "private-fixture-body" not in str(result)
    raw_result = raw(
        native.ensure_available(),
        "import os; from pathlib import Path; p=Path(os.environ['TMPDIR']) / 'AGENTS.md'; p.write_text('scratch'); assert p.read_text() == 'scratch'",
    )
    assert raw_result.returncode == 0, raw_result.stderr


@pytest.mark.parametrize("end", ["normal", "timeout", "cancel", "supervised"])
def test_detached_descendants_are_collected_without_touching_other_runs(native, end):
    """Use sleeping fixtures, including an already reparented second generation."""
    import time
    from agent.sandbox.native_job import DarwinProcesses

    root = Path(native.workdir)
    (root / "leaf.py").write_text(
        "import json,os,time\nfrom pathlib import Path\n"
        "Path('identity.tmp').write_text(json.dumps([os.getpid(),os.getpgrp(),os.getsid(0)]))\n"
        "Path('identity.tmp').replace('identity')\n"
        "time.sleep(8)\nPath('late').touch()\n"
    )
    (root / "middle.py").write_text(
        "import subprocess,sys\n"
        "subprocess.Popen([sys.executable,'leaf.py'],start_new_session=True,"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
    )
    parent = (
        "import os,time,subprocess,sys\nfrom pathlib import Path\n"
        "Path('group').write_text(str(os.getpgrp()))\n"
        "subprocess.run([sys.executable,'middle.py'],check=True)\n"
        "while not Path('release').exists(): time.sleep(.02)\nprint('root-finished')"
    )

    async def run():
        native.ensure_available()
        native.timeout = 1.7 if end == "timeout" else 8
        kernel = DarwinProcesses()
        other = await asyncio.create_subprocess_exec("/bin/sleep", "12", start_new_session=True)
        try:
            registry = registry_for(native)
            job = None
            cards = []
            async def consent(card):
                cards.append(card)
                return "once"
            registry.set_approval_handler(consent)
            args = {"code": parent}
            if end == "supervised":
                launched = await registry.execute("execute_python", {**args, "background": True})
                job = json.loads(launched["output"])["process_id"]
            task = None if job else asyncio.create_task(native.execute_python(parent))
            deadline = time.monotonic() + 5
            while (
                not (root / "identity").exists() and (task is None or not task.done()) and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.02)
            assert (root / "identity").exists(), task.result() if task and task.done() else "fixture did not start"
            pid, group, session = json.loads((root / "identity").read_text())
            assert pid == group == session and group != int((root / "group").read_text())
            version = kernel.version(pid)
            coalition = kernel.coalition(pid)
            assert version is not None and coalition and coalition != kernel.coalition(other.pid)
            assert not cards
            if job is not None:
                recovered = registry_for(native)
                result = await recovered.execute("process_cancel", {"process_id": job})
                assert json.loads(result["output"])["status"] == "cancelled"
            elif end == "cancel":
                assert task is not None
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                if end == "normal":
                    (root / "release").touch()
                assert task is not None
                result = await task
                stopped = result.get("timed_out", False)
                assert stopped == (end == "timeout"), result
            assert kernel.active(coalition) == 0 and kernel.version(pid) != version
            assert other.returncode is None and not (root / "late").exists()
        finally:
            if other.returncode is None:
                other.terminate()
            await other.wait()

    asyncio.run(run())


def test_native_selection_and_approval_binding(native, monkeypatch):
    settings = Path(os.environ["AGENT_SETTINGS_PATH"])
    settings.write_text('{"other":1}')
    local = LocalSandbox(workdir=native.workdir)
    router = SandboxRouter(local, local_factory=LocalSandbox, docker_factory=DockerSandbox, native_factory=lambda: native)
    message, error = execute_sandbox_command(router, ["native"])
    assert not error and "Seatbelt" in message
    assert router.enabled and router.current is native
    assert json.loads(settings.read_text()) == {"other": 1, "sandbox_mode": "native"}
    assert resolve_startup_sandbox_mode("false") == "native"

    async def exercise():
        from agent.cli.api_server import _execution_sandbox

        api = await _execution_sandbox(native.workdir)
        try:
            assert isinstance(api.current, NativeSandbox)
            assert (await api.execute_shell("pwd"))["output"].strip() == str(Path(native.workdir).resolve())
        finally:
            await api.close()
        release = await router.bind_execution()
        try:
            router.switch("local")
            assert router.current is native
            with pytest.raises(ValueError, match="persistent Bash"):
                await router.execute_persistent_bash_stream("echo unavailable")
        finally:
            release()
        assert router.current is local
        await router.close()

    asyncio.run(exercise())


def test_unavailable_native_does_not_run_locally_or_change_other_selections(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    settings.write_text('{"sandbox_mode":"local"}')
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    monkeypatch.setattr("agent.sandbox.native_seatbelt.LAUNCHER", str(tmp_path / "absent"))
    monkeypatch.setattr("agent.sandbox.native_bwrap.BWRAP", str(tmp_path / "absent"))
    monkeypatch.setattr("agent.sandbox.native_linux.wsl_binary", lambda: str(tmp_path / "absent.exe"))
    router = SandboxRouter(LocalSandbox(workdir=str(tmp_path)), local_factory=LocalSandbox, docker_factory=DockerSandbox)
    _, error = execute_sandbox_command(router, ["native"])
    assert "Native unavailable" in error and router.mode == "local"
    assert resolve_startup_sandbox_mode("native") == "false"
    settings.unlink()
    assert resolve_startup_sandbox_mode(" Native ") == "native"
    settings.write_text('{"sandbox_mode":"native"}')
    warnings = []
    selected = asyncio.run(startup_sandbox(timeout=5, workdir=str(tmp_path), warn=warnings.append))
    from agent.runtime.capabilities import CapabilityState, build_runtime_capabilities

    assert selected.mode == "native" and warnings
    report = build_runtime_capabilities(SimpleNamespace(tools=ToolRegistry()), sandbox=selected)
    assert report.get("sandbox").state is CapabilityState.DEGRADED
    assert "unavailable" in execute_sandbox_command(selected, ["status"])[0]
    with pytest.raises(ValueError, match="Native unavailable"):
        asyncio.run(selected.execute_python("open('marker', 'w').close()"))
    assert not (tmp_path / "marker").exists()
    assert not execute_sandbox_command(selected, ["on"])[1]
    assert selected.mode == "docker" and json.loads(settings.read_text())["sandbox_mode"] == "docker"


def test_failure_to_save_does_not_switch_the_live_backend(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    settings.write_bytes(b'{"unfinished":')
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    router = SandboxRouter(DockerSandbox(workdir=str(tmp_path)), local_factory=LocalSandbox, docker_factory=DockerSandbox)
    assert execute_sandbox_command(router, ["off"])[1]
    assert router.mode == "docker" and settings.read_bytes() == b'{"unfinished":'


def test_unsupported_tools_cannot_substitute_local_execution(tmp_path, monkeypatch):
    from agent.runtime.minimal_mode import MinimalModeController

    native = NativeSandbox(workdir=str(tmp_path))
    agent = SimpleNamespace(_sandbox=native)
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    with pytest.raises(CodeRunFailed, match="Native"):
        asyncio.run(_spawn_program(agent))
    with pytest.raises(ValueError, match="persistent Bash"):
        MinimalModeController(agent).enter(tmp_path / "minimal.json")
    with pytest.raises(ValueError, match="workspace"):
        _workspace_sandbox(native, tmp_path.parent)
    assert isinstance(_workspace_sandbox(native, tmp_path), NativeSandbox)
    for config in ({}, {"type": "unknown"}, {"type": "native"}):
        with pytest.raises(ValueError):
            _sandbox_from_spec({"sandbox": config})


def test_loopback_denied_for_python_and_child_processes(native):
    import errno

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        code = f"import socket; print(socket.socket().connect_ex({listener.getsockname()!r}))"
        for result in (
            asyncio.run(native.execute_python(code)),
            asyncio.run(native.execute_shell(f'python3 -c "{code}"')),
        ):
            assert result["exit_code"] == 0, result
            assert int(result["output"]) in {errno.EPERM, errno.EACCES}
        listener.setblocking(False)
        with pytest.raises(BlockingIOError):
            listener.accept()


def test_named_and_hardlinked_secrets_are_not_readable(native, tmp_path, monkeypatch):
    from agent.sandbox import native_darwin

    root = Path(native.workdir)
    secret = tmp_path / "secret"
    secret.write_text("do not disclose")
    (root / ".env").write_text("do not disclose")
    os.link(secret, root / "alias")
    initial = native.ensure_available()
    monkeypatch.setattr(native_darwin.BulkReader, "entries", lambda *_: None)
    assert native.ensure_available() == initial
    for name in ("alias", ".env"):
        result = asyncio.run(native.execute_python(f"print(open({name!r}).read())"))
        assert result["exit_code"] != 0 and "do not disclose" not in str(result)


def test_replaced_workspace_is_not_silently_authorized(native):
    root = Path(native.workdir)
    native.ensure_available()
    root.rename(root.with_name("previous"))
    root.mkdir()
    with pytest.raises(ValueError, match="identity changed"):
        asyncio.run(native.execute_shell("touch marker"))
    assert not (root / "marker").exists()


_WSL_DISTRO = os.getenv("AGENT_WSL_DISTRO", "") if os.getenv("ASTRA_REQUIRE_WSL2_TESTS") == "1" else ""


@pytest.mark.skipif(
    sys.platform != "darwin"
    and not (sys.platform == "linux" and os.getenv("ASTRA_REQUIRE_BWRAP_TESTS") == "1")
    and not (sys.platform == "win32" and os.getenv("ASTRA_REQUIRE_WSL2_TESTS") == "1"),
    reason="requires a Native execution host",
)
def test_real_backend_selects_native_and_executes_offline(tmp_path, monkeypatch):
    if _WSL_DISTRO:
        monkeypatch.setenv("AGENT_WSL_DISTRO", _WSL_DISTRO)
    from test_backend_deferred_sandbox import model_server
    from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
    from test_session_lifecycle_protocol import send

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with model_server() as model:
        proc, _, events, wait = _start_question_protocol_backend(
            tmp_path, model.server_port, "native-fixture", workdir=workspace,
            env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_GUI_DISABLE_APPSHOT": "1",
                           "ASTRA_FIXTURE_SECRET": "must-not-be-inherited"},
        )
        try:
            wait(lambda e: e.get("type") == "gui_ready", timeout=30)
            send(proc, {"type": "command", "cmd": "/sandbox native"})
            switched = wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "sandbox")
            engine = "Seatbelt" if sys.platform == "darwin" else "bubblewrap"
            assert engine in switched["output"] and not switched["error"], switched
            wait(lambda e: e.get("type") == "done")
            model.call = ("execute_python", {
                "code": "import os; assert 'ASTRA_FIXTURE_SECRET' not in os.environ; "
                        "open('receipt','w').write('native'); print('native ran')",
            })
            send(proc, {"type": "message", "text": "Run the fixture program."})
            result = wait(lambda e: e.get("type") == "tool_approval_request" or
                          (e.get("type") == "tool_result" and e.get("name") == "execute_python"), timeout=30)
            assert result["type"] == "tool_result" and "native ran" in result["output"], result
            wait(lambda e: e.get("type") == "done")
            assert (workspace / "receipt").read_text() == "native"
            assert json.loads((tmp_path / "settings.json").read_text())["sandbox_mode"] == "native"
            assert not any(e.get("kind") == "host_execution" for e in events)
        finally:
            _stop_protocol_backend(proc)
