"""WSL transport contracts. The explicitly marked Windows cases require a real WSL2 distro."""

from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent.runtime.supervisor_launch import launch_input, open_launch
from agent.runtime.code_mode import CodeRunFailed, _PTC_WRAPPER, _spawn_program, execute_run_code
from agent.sandbox import native_bwrap, native_linux
from agent.sandbox.capabilities import NativeWorkspaceMount
from agent.sandbox.native import NativeSandbox
from agent.sandbox.native_policy import NativeSandboxPolicy


_REQUIRE_REAL_WSL = os.environ.get("ASTRA_REQUIRE_WSL2_TESTS") == "1"
_REQUESTED_WSL = os.environ.get("AGENT_WSL_DISTRO", "") if _REQUIRE_REAL_WSL else ""


class _PtcController:
    def __init__(self, identity, response):
        self.identity = identity
        self.response = response
        self.stdin = self
        self.stdout = asyncio.StreamReader()
        self.closed = asyncio.Event()
        self.returncode = None
        self.frames = []

    def emit(self, frame):
        self.stdout.feed_data((json.dumps(frame) + "\n").encode())

    def write(self, data):
        self.frames.append(json.loads(data.removeprefix(b"fixture-loader\n")))
        frame = self.frames[-1]
        if frame.get("op") == "ptc":
            if self.response == "reject":
                self.emit({"error": "controller refused the launch"})
            elif self.response == "disconnect":
                self.close()
            else:
                self.emit({"ready": self.identity})
        elif "input" in frame:
            if self.response == "lose-owner":
                self.close()
            else:
                self.emit({"stderr": frame["input"]})
        elif frame == {"eof": True}:
            self.emit({"exit": 0})
            self.close()

    async def drain(self):
        return None

    def close(self):
        if not self.closed.is_set():
            self.returncode = 0
            self.stdout.feed_eof()
            self.closed.set()

    def is_closing(self):
        return self.closed.is_set()

    async def wait(self):
        await self.closed.wait()
        return self.returncode

    def kill(self):
        self.close()


@pytest.fixture
def ptc_wsl(tmp_path, monkeypatch):
    work = tmp_path / "project"
    work.mkdir()
    owner = NativeSandbox(workdir=work, control=tmp_path, max_cpu_seconds=3, max_memory_mb=384)
    policy = NativeSandboxPolicy(
        version=1, system="fixture", workspace=str(work.resolve()), root_identities=(),
        writable=(str(work.resolve()),), readable=(), private=(), readonly=(),
        fixed_entries=(), control=str(tmp_path), ports=(), backend="wsl2-bwrap", distro="Fixture",
        guest_workspace="/fixture/project", guest_roots=((str(work.resolve()), "/fixture/project"),),
        launch_identity="a" * 64,
    )
    verified = []
    monkeypatch.setattr(owner, "execution_policy", lambda: policy)
    monkeypatch.setattr(owner, "verify_execution_policy", lambda **kwargs: policy)
    monkeypatch.setattr(NativeSandboxPolicy, "verify_launch_inputs", lambda p: verified.append(p))
    monkeypatch.setattr(native_linux, "_transport", lambda distro: (["fixture-controller", distro], b"fixture-loader\n", {}))
    monkeypatch.setattr(native_linux, "request_for", lambda p: {"identity": p.launch_identity, "distro": p.distro})
    agent = SimpleNamespace(_sandbox=owner)
    return agent, policy, verified


@pytest.mark.parametrize("backend", ["seatbelt", "bwrap"])
def test_non_wsl_ptc_keeps_local_verification(monkeypatch, ptc_wsl, backend):
    from dataclasses import replace
    import threading

    agent, original, _ = ptc_wsl
    policy = replace(original, backend=backend, distro="")
    checked = []
    monkeypatch.setattr(native_linux, "selected_distro", lambda: pytest.fail("unexpected WSL probe"))
    monkeypatch.setattr(NativeSandboxPolicy, "verify_launch_inputs",
                        lambda p: checked.append((p, threading.get_ident())))
    agent._sandbox._verify_launch(policy, ptc=True)
    assert checked == [(policy, threading.get_ident())]


@pytest.mark.parametrize("failure", ["distro", "inputs", "none"])
def test_wsl_ptc_joins_independent_live_checks(monkeypatch, ptc_wsl, failure):
    import threading

    agent, policy, _ = ptc_wsl
    rendezvous = threading.Barrier(2, timeout=5)
    checked = []

    def check_inputs(self):
        rendezvous.wait()
        checked.append("inputs")
        if failure == "inputs":
            raise ValueError("inputs changed")

    def selected():
        rendezvous.wait()
        checked.append("distro")
        return "Other" if failure == "distro" else policy.distro

    monkeypatch.setattr(native_linux, "selected_distro", selected)
    monkeypatch.setattr(NativeSandboxPolicy, "verify_launch_inputs", check_inputs)
    if failure == "none":
        agent._sandbox._verify_launch(policy, ptc=True)
    else:
        with pytest.raises(ValueError, match="changed"):
            agent._sandbox._verify_launch(policy, ptc=True)
    assert sorted(checked) == ["distro", "inputs"]


def test_wsl_ptc_changed_inputs_during_handoff_stop_before_source(monkeypatch, ptc_wsl):
    from agent.runtime.code_runtime import CodeRuntime

    agent, _, _ = ptc_wsl
    agent.code_runtime = CodeRuntime(agent, managed=True)
    monkeypatch.setenv("RUN_CODE_PREWARM", "1")
    events = []

    async def stop():
        events.append("stopped")

    async def receive(key, spawn):
        events.append("claimed")
        return SimpleNamespace(stop=stop)

    def verify(policy):
        if events:
            events.append("rechecked")
            raise ValueError("policy inputs changed during handoff")

    monkeypatch.setattr(agent.code_runtime.pool, "acquire", receive)
    monkeypatch.setattr(NativeSandboxPolicy, "verify_launch_inputs", verify)
    with pytest.raises(CodeRunFailed, match="inputs changed during handoff"):
        asyncio.run(_spawn_program(agent, "return 42"))
    assert events == ["claimed", "rechecked", "stopped"]


def test_wsl_ptc_frames_and_native_mount_flag(tmp_path, monkeypatch, ptc_wsl):
    from agent.runtime import host_execution, mount_guest

    agent, policy, verified = ptc_wsl
    assert isinstance(host_execution.context_for(agent._sandbox).mount, NativeWorkspaceMount)

    worker = tmp_path / "fixture_mount_guest.py"
    worker.write_text(
        "def prepare_mount(checks, scratch, pins, *, native=False):\n"
        "    assert native is True and checks == {'fixture': True}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mount_guest, "__file__", str(worker))
    monkeypatch.setattr("agent.runtime.code_mode.guest_request", lambda plan: {"fixture": True})

    async def scenario():
        controller = _PtcController(policy.launch_identity, "ok")

        async def start(*argv, **options):
            assert argv == ("fixture-controller", "Fixture")
            assert verified == [policy]
            return controller

        monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
        process = await _spawn_program(agent, "return 42")
        try:
            (request,) = controller.frames
            assert request == {
                "op": "ptc", "wrapper": _PTC_WRAPPER, "identity": policy.launch_identity, "distro": "Fixture",
                "cpu": 3, "memory": 384 * 1024**2,
            }
            mount_input = process._astra_mount_input
            assert mount_input["native"] is True
            payload = b"arbitrary\x00bytes\n"
            process.stdin.write(payload)
            await process.stdin.drain()
            assert await process.stderr.readline() == payload
            process.stdin.close()
            assert await process.wait() == 0
            assert [base64.b64decode(controller.frames[1]["input"]), controller.frames[2]] == [payload, {"eof": True}]
            assert await process.stderr.readline() == b""
            return mount_input
        finally:
            await process.stop()

    mount_input = asyncio.run(scenario())
    # Exercise the actual wrapper with a synthetic prepare_mount implementation.
    local_scratch = """
import os, tempfile
make_directory = tempfile.TemporaryDirectory
def fixture_directory(*args, **kwargs):
    kwargs["dir"] = os.getcwd()
    return make_directory(*args, **kwargs)
tempfile.TemporaryDirectory = fixture_directory
"""
    result = subprocess.run(
        [sys.executable, "-c", local_scratch + _PTC_WRAPPER],
        input=json.dumps({"code": "return 42", "mount_input": mount_input}) + "\n",
        capture_output=True, text=True, check=True, cwd=tmp_path,
    )
    assert json.loads(result.stderr) == {"type": "done", "result": 42, "logs": ""}


@pytest.mark.parametrize("response, error", [
    ("wrong-identity", "policy changed before dispatch"),
    ("reject", "controller refused the launch"),
    ("disconnect", "controller disconnected"),
    ("lose-owner", "controller disconnected"),
])
def test_wsl_ptc_controller_failure_never_reaches_the_host(monkeypatch, ptc_wsl, response, error):
    agent, policy, _ = ptc_wsl
    marker = Path(policy.workspace) / "host-marker"
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")

    async def scenario():
        identity = "b" * 64 if response == "wrong-identity" else policy.launch_identity
        controller = _PtcController(identity, response)
        launches = []

        async def start(*argv, **options):
            launches.append(argv)
            return controller

        monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
        outcome = await execute_run_code(
            agent, "from pathlib import Path\nPath('host-marker').touch()", "Inspect PTC failure",
        )
        assert error in outcome
        assert controller.closed.is_set()
        assert launches == [("fixture-controller", "Fixture")]
        assert not marker.exists()
        if response != "lose-owner":
            assert outcome.kind == "sandbox" and len(controller.frames) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le"])
def test_distro_identity_uses_actual_wsl_version_and_default_marker(encoding):
    listing = "  NAME                     状态               版本\r\n* Debian Sandbox           正在运行            2\r\n  Ubuntu-Old               已停止              1\r\n  Another                  Stopped             2\r\n"
    raw = listing.encode(encoding)
    assert native_linux.select_wsl_distribution(raw, "") == "Debian Sandbox"
    assert native_linux.select_wsl_distribution(raw, "another") == "Another"
    for wrong in ("Ubuntu-Old", "missing"):
        with pytest.raises(ValueError):
            native_linux.select_wsl_distribution(raw, wrong)


def test_native_wsl_distro_setting_only_selects_the_native_backend(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    monkeypatch.setenv("AGENT_WSL_DISTRO", "Ubuntu")
    monkeypatch.setattr(native_linux.sys, "platform", "win32")
    monkeypatch.setattr(native_linux, "wsl_binary", lambda: "wsl.exe")
    listed = b"* Ubuntu         Running    2\n  astra-native   Running    2\n  Legacy         Stopped    1\n"
    monkeypatch.setattr(native_linux.subprocess, "check_output", lambda *args, **kwargs: listed)
    assert native_linux.selected_distro() == "Ubuntu"

    settings.write_text(json.dumps({"sandbox_mode": "local", "native_wsl_distro": "astra-native"}), encoding="utf-8")
    assert native_linux.selected_distro() == "astra-native"
    assert os.environ["AGENT_WSL_DISTRO"] == "Ubuntu"

    settings.write_text(json.dumps({"native_wsl_distro": "Legacy"}), encoding="utf-8")
    with pytest.raises(ValueError, match="selected WSL2 distribution"):
        native_linux.selected_distro()


def test_wsl_readonly_sources_remove_only_aliases_with_a_protected_target(tmp_path):
    target_dir = tmp_path / "ui-core"
    target_dir.mkdir()
    target = target_dir / "AGENTS.md"
    target.write_text("fixture instructions", encoding="utf-8")
    alias_dir = tmp_path / "linked-ui"
    try:
        alias_dir.symlink_to(target_dir, target_is_directory=True)
    except OSError:
        pytest.skip("the test account cannot create directory symlinks")
    alias = alias_dir / target.name

    assert native_linux._wsl_readonly_sources((str(alias), str(target))) == (str(target),)
    assert native_linux._wsl_readonly_sources((str(alias),)) == (str(alias),)


def test_round_trip_requires_the_same_physical_windows_root(monkeypatch):
    conversions = {
        ("-u", r"D:\Team Space\项目"): "/drives/d/Team Space/项目",
        ("-w", "/drives/d/Team Space/项目"): r"D:\Team Space\项目",
        ("-u", r"\\wsl.localhost\Debian\home\tester\my work"): "/home/tester/my work",
        ("-w", "/home/tester/my work"): r"\\wsl$\Debian\home\tester\my work",
    }
    seen = []

    def translate(args, **kwargs):
        seen.append(args)
        return conversions[(args[-2], args[-1])] + "\n"

    monkeypatch.setattr(subprocess, "check_output", translate)
    assert native_bwrap.wsl_path(r"D:\Team Space\项目", "Debian") == "/drives/d/Team Space/项目"
    assert native_bwrap.wsl_path(r"\\wsl.localhost\Debian\home\tester\my work", "Debian") == "/home/tester/my work"
    assert all(a[:2] == ["/usr/bin/wslpath", "-a"] for a in seen)
    conversions[("-w", "/drives/d/Team Space/项目")] = r"C:\Other"
    with pytest.raises(ValueError, match="round trip"):
        native_bwrap.wsl_path(r"D:\Team Space\项目", "Debian")
    for wrong in (r"\\wsl$\Other\home\tester", r"\\server\share\dir", "relative", r"D:relative"):
        with pytest.raises(ValueError):
            native_bwrap.wsl_path(wrong, "Debian")


def test_wsl_guest_workspace_and_extra_roots_map_only_their_own_files(tmp_path):
    from pathlib import PurePosixPath
    from agent.runtime.mounted_execution import WslPaths
    from agent.runtime.shell_hardline import Findings, HardlineDenied

    primary = tmp_path / "checkout"
    primary.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()
    mount = NativeWorkspaceMount(str(primary), "/drives/c/Team Space", others=((str(extra), "/home/example/extra"),))
    for cwd, expected in (("/drives/c/Team Space", primary), ("/home/example/extra", extra)):
        assert mount.resolve("file.txt", PurePosixPath(cwd))[2] == expected / "file.txt"
    assert mount.resolve("/etc/outside", None)[2] is None
    paths = WslPaths(mount, ())
    for root in ("/drives/c/Team Space", "/home/example/extra"):
        with pytest.raises(HardlineDenied):
            paths.target(Findings(), root, PurePosixPath(root), "bash", None, "delete", tree=True, destructive=True)
    assert set(paths.checks["mounts"]) == {"/drives/c/Team Space", "/home/example/extra"}


@pytest.mark.parametrize("count", [7, 521, 4097])
def test_native_inventory_rechecks_changes_in_every_group(tmp_path, count):
    from agent.sandbox.native import _inventory_changed
    from agent.sandbox.native_git import path_stamp

    paths = [tmp_path / f"entry-{i}" for i in range(count)]
    watched = {p: path_stamp(p) for p in paths}
    assert not _inventory_changed(watched)
    for path in paths[-8:]:
        path.touch()
        assert _inventory_changed(watched)
        watched[path] = path_stamp(path)
        assert not _inventory_changed(watched)


def test_windows_share_is_authenticated_for_one_supervisor():
    spec = {"parent_pid": 123, "windows_launch_channel": True}
    channel = b"kernel-duplicated-socket-fixture"
    with launch_input(spec) as (stream, sign):
        auth = sign(456, channel)
        for pid, blob in ((457, channel), (456, b"other"), (456, b"")):
            stream.seek(0)
            with pytest.raises(ValueError):
                open_launch(stream, auth, pid, blob)
        stream.seek(0)
        assert open_launch(stream, auth, 456, channel) == spec


def test_interop_requires_live_kernel_evidence(monkeypatch, tmp_path):
    root = tmp_path / "evidence"
    root.mkdir()
    release = root / "release"
    release.write_text("6.6.87.2-microsoft-standard-WSL2")
    config = root / "wsl.conf"
    config.write_text("[interop]\nenabled=false\n")
    handlers = root / "handlers"
    handlers.mkdir()
    (handlers / "status").write_text("enabled\n")
    python = root / "python3"
    python.touch()
    actual = Path
    paths = {
        "/proc/sys/kernel/osrelease": release,
        "/etc/wsl.conf": config,
        "/proc/sys/fs/binfmt_misc": handlers,
        "/usr/bin/python3": python,
    }
    monkeypatch.setattr(native_bwrap, "Path", lambda p: paths.get(str(p), actual(p)))
    monkeypatch.setenv("WSL_DISTRO_NAME", "fixture-WSL")
    assert native_bwrap._wsl_evidence("fixture-wsl")[0] == "fixture-WSL"
    with pytest.raises(ValueError, match="different distribution"):
        native_bwrap._wsl_evidence("different")
    (handlers / "WSLInterop").write_text("enabled\ninterpreter /init\nmagic 4d5a\n")
    with pytest.raises(ValueError, match="still active"):
        native_bwrap._wsl_evidence("fixture-WSL")
    (handlers / "status").unlink()
    with pytest.raises(OSError):
        native_bwrap._wsl_evidence("fixture-WSL")
    config.write_text("[interop]\nenabled=true\n")
    with pytest.raises(ValueError, match="disabled"):
        native_bwrap._wsl_evidence("fixture-WSL")


def test_wsl_start_selects_isolation_for_active_windows_formats(monkeypatch, tmp_path):
    from agent.sandbox import native_wsl_start

    monkeypatch.setattr(native_wsl_start, "_REGISTRY", tmp_path)
    status = tmp_path / "status"
    status.write_text("enabled\n", encoding="ascii")
    assert not native_wsl_start._shared_interop_is_active()

    (tmp_path / "WSLInterop").write_text("enabled\n", encoding="ascii")
    assert native_wsl_start._shared_interop_is_active()

    status.write_text("disabled\n", encoding="ascii")
    assert not native_wsl_start._shared_interop_is_active()


@pytest.fixture
def windows_native(tmp_path, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("requires a real Windows host and a selected WSL2 distro")
    from agent.sandbox.native import NativeSandbox
    from agent.runtime.tools.registry import ToolRegistry
    from agent.runtime.tools.code import register_code_tools

    root = tmp_path / "Windows project with spaces"
    root.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("ASTRA_HOME", str(state))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(state / "settings.json"))
    # Keep the explicitly requested WSL acceptance target after test isolation.
    if _REQUESTED_WSL:
        monkeypatch.setenv("AGENT_WSL_DISTRO", _REQUESTED_WSL)

    @contextmanager
    def bind(work):
        native = NativeSandbox(workdir=work, control=state)
        try:
            native.ensure_available()
        except (OSError, ValueError) as exc:
            if _REQUIRE_REAL_WSL or os.environ.get("ASTRA_REQUIRE_WSL2_TESTS") == "1":
                raise
            pytest.skip("WSL2 admission did not produce positive evidence: " + str(exc))
        reg = ToolRegistry()
        register_code_tools(reg, native)
        try:
            yield native, reg
        finally:
            asyncio.run(native.close())

    return root, bind


@pytest.fixture
def admitted_distro(windows_native):
    # Both tests need a distribution name before they create their own sandbox.
    # Use the same admission check as the drive tests, including mandatory WSL2 runs.
    root, bind = windows_native
    with bind(root) as (native, _):
        return native.ensure_available().distro


def test_wsl_list_failure_preserves_the_active_backend_and_saved_choice(tmp_path, monkeypatch):
    from agent.cli.sandbox_preferences import execute_sandbox_command, sandbox_settings_path
    from agent.sandbox.local import LocalSandbox
    from agent.sandbox.router import SandboxRouter

    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    settings = sandbox_settings_path()
    saved = b'{"sandbox_mode":"local","other_preference":"preserved"}'
    settings.write_bytes(saved)
    active = LocalSandbox(workdir=str(tmp_path))
    native = NativeSandbox(workdir=tmp_path, control=tmp_path)
    router = SandboxRouter(active, local_factory=lambda: active, native_factory=lambda: native,
                           docker_factory=lambda: pytest.fail("Unexpected Docker fallback"))

    def unavailable():
        raise subprocess.CalledProcessError(1, ["wsl.exe", "--list", "--verbose"])

    try:
        with monkeypatch.context() as patch:
            patch.setattr(sys, "platform", "win32")
            patch.setattr(native_linux, "selected_distro", unavailable)
            message, error = execute_sandbox_command(router, ["native"])
        assert not message and "Native unavailable" in error and "--list" in error
        assert router.current is active and settings.read_bytes() == saved
    finally:
        asyncio.run(router.close())


def test_real_wsl_warm_continuation_and_state(windows_native, monkeypatch):
    from test_code_continuations import verify_native_continuation

    root, bind = windows_native
    with bind(root) as (native, tools):
        verify_native_continuation(native, tools, monkeypatch)


def test_real_wsl_switches_from_local_and_keeps_shared_state(windows_native, admitted_distro, monkeypatch):
    from agent.cli.sandbox_preferences import execute_sandbox_command, sandbox_settings_path
    from agent.runtime.memory import default_memory_path
    from agent.runtime.paths import sessions_dir, state_dir
    from agent.runtime.tools.code import register_code_tools
    from agent.runtime.tools.registry import ToolRegistry
    from agent.sandbox.local import LocalSandbox
    from agent.sandbox.native import NativeSandbox
    from agent.sandbox.router import SandboxRouter

    root, _ = windows_native
    distro = admitted_distro
    monkeypatch.setenv("AGENT_WSL_DISTRO", "unused-local-wsl-fixture")
    settings = sandbox_settings_path()
    data = {"sandbox_mode": "local", "native_wsl_distro": distro, "other_preference": "preserved"}
    settings.write_text(json.dumps(data), encoding="utf-8")
    state_paths = (settings, state_dir(), sessions_dir(), default_memory_path())
    router = SandboxRouter(
        LocalSandbox(workdir=str(root)),
        local_factory=lambda: LocalSandbox(workdir=str(root)),
        docker_factory=lambda: pytest.fail("Local to Native must not start Docker"),
    )
    registry = ToolRegistry()
    register_code_tools(registry, router)

    async def verify():
        try:
            assert router.mode == "local"
            message, error = await asyncio.to_thread(execute_sandbox_command, router, ["native"])
            assert not error and router.mode == "native" and distro in message, (message, error)
            assert json.loads(settings.read_text(encoding="utf-8")) == {**data, "sandbox_mode": "native"}
            backend = router.current
            assert isinstance(backend, NativeSandbox)
            verifier = backend._wsl_verifier
            assert verifier is not None and verifier.guest_pid
            assert backend.ensure_available().distro == distro
            result = await registry.execute(
                "execute_shell", {"environment": "wsl", "command": "printf native-ok", "foreground_yield_ms": 0},
            )
            assert not result["error"] and "native-ok" in result["output"], result
            assert backend._wsl_verifier is verifier and verifier.process.poll() is None

            message, error = await asyncio.to_thread(execute_sandbox_command, router, ["off"])
            assert not error and router.mode == "local", (message, error)
            assert backend._wsl_verifier is None and verifier.process.poll() is not None
            assert json.loads(settings.read_text(encoding="utf-8")) == data
            assert (sandbox_settings_path(), state_dir(), sessions_dir(), default_memory_path()) == state_paths
            assert os.environ["AGENT_WSL_DISTRO"] == "unused-local-wsl-fixture"
        finally:
            await router.close()

    asyncio.run(verify())


def test_native_parent_pins_require_the_complete_bound_set(tmp_path, monkeypatch):
    from agent.runtime.mount_guest import _verify_mounts

    root = tmp_path.resolve()
    parent = root / "nested"
    parent.mkdir()
    info = parent.stat()
    digest = hashlib.sha256(json.dumps([(str(parent), info.st_dev, info.st_ino)]).encode()).hexdigest()
    key = "ASTRA_NATIVE_PARENT_MOUNTS"
    rows = [(root, ["rw"]), (parent, ["rw"]), (parent / "private", ["ro"])]
    monkeypatch.setenv(key, digest)
    _verify_mounts([root], True, rows, native=True)
    assert key not in os.environ
    with pytest.raises(RuntimeError, match="Unexpected nested mount"):
        _verify_mounts([root], True, rows, native=True)
    monkeypatch.setenv(key, digest)
    with pytest.raises(RuntimeError, match="Unexpected nested mount"):
        _verify_mounts([root], True, rows, native=False)
    for changed in (rows[:1], rows + [rows[1]], rows[:1] + [(parent, ["ro"])], rows + [(parent, ["ro"])]):
        monkeypatch.setenv(key, digest)
        with pytest.raises(RuntimeError, match="differ from the verified layout"):
            _verify_mounts([root], True, changed, native=True)
    parent.rename(root / "original")
    parent.mkdir()
    monkeypatch.setenv(key, digest)
    with pytest.raises(RuntimeError, match="differ from the verified layout"):
        _verify_mounts([root], True, rows, native=True)


def test_real_wsl_pinned_parents_keep_nested_directories_hidden(windows_native):
    root, bind = windows_native
    private = root / "ui folder/deps/archive"
    private.mkdir(parents=True)
    (private / "marker").write_text("private", encoding="utf-8")
    Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(json.dumps({
        "native_sandbox": {"hidden_paths_by_workspace": {str(root): ["ui folder/deps/archive"]}},
    }), encoding="utf-8")
    with bind(root) as (native, reg):
        result = asyncio.run(reg.execute("execute_shell", {
            "command": "test ! -e 'ui folder/deps/archive/marker' && pwd",
            "foreground_yield_ms": 0,
        }))
        assert not result["error"] and result["execution"]["exit_code"] == 0, result
        source = """import os
from pathlib import Path
assert 'ASTRA_NATIVE_PARENT_MOUNTS' not in os.environ
folder = Path('ui folder/deps')
assert not list((folder / 'archive').iterdir())
(folder / 'sibling').write_text('ok')
for parent in (folder, folder.parent):
    try: parent.rename('changed')
    except OSError: pass
    else: raise AssertionError('unprotected ancestor')
print('checked')
"""
        result = asyncio.run(reg.execute("execute_python", {"code": source, "foreground_yield_ms": 15000}))
        assert not result["error"] and "checked" in result["output"], result
        ptc = asyncio.run(execute_run_code(
            SimpleNamespace(_sandbox=native), "from pathlib import Path\nreturn Path('ui folder/deps/sibling').read_text()",
            "Read a visible sibling",
        ))
        assert "ok" in ptc, ptc
    assert (private / "marker").read_text(encoding="utf-8") == "private"


def test_real_windows_drive_workspace_python_and_supervisor(windows_native):
    root, bind = windows_native
    with bind(root) as (native, reg):
        policy = native.ensure_available()
        assert policy.distro and policy.backend == "wsl2-bwrap" and " " in policy.guest_workspace
        code = "import os,sys\nfrom pathlib import Path\nPath('result').write_text(sys.platform+'\\n'+os.getcwd())"
        foreground = asyncio.run(
            reg.execute("execute_python", {"code": "import sys\nprint(sys.platform)", "foreground_yield_ms": 0})
        )
        assert not foreground["error"] and "linux" in foreground["output"]
        answer = asyncio.run(reg.execute("execute_python", {"code": code, "background": True}))
        job = json.loads(answer["output"])["process_id"]
        polled = asyncio.run(reg.execute("process_poll", {"process_id": job, "wait_ms": 15000}))
        assert json.loads(polled["output"])["status"] == "completed", polled
        assert (root / "result").read_text(encoding="utf-8").splitlines() == ["linux", policy.guest_workspace]

        import nbformat

        book = nbformat.v4.new_notebook(
            cells=[
                nbformat.v4.new_code_cell("import os,sys\nprint(sys.platform, os.getcwd())"),
                nbformat.v4.new_code_cell("raise AssertionError('unselected')"),
            ]
        )
        source = root / "sample.ipynb"
        nbformat.write(book, source)
        original = source.read_bytes()
        executed = asyncio.run(
            reg.execute(
                "notebook_execute",
                {
                    "path": "sample.ipynb",
                    "output_path": "ran.ipynb",
                    "skip_cells": [2],
                    "foreground_yield_ms": 0,
                },
            )
        )
        assert not executed["error"] and executed["execution"]["exit_code"] == 0, executed
        output = nbformat.read(root / "ran.ipynb", as_version=4)
        assert output.cells[0].outputs[0].text.strip() == "linux " + policy.guest_workspace
        assert not output.cells[1].outputs
        assert output.metadata.astra_execution.status == "completed"
        assert output.metadata.astra_execution.selected_cells == [1]
        assert source.read_bytes() == original


def test_real_wsl_shell_uses_project_python_and_per_call_workdir(windows_native):
    def stdout(result):
        assert not result["error"] and result["execution"]["exit_code"] == 0, result
        # wsl.exe can emit a proxy notice on stderr even for a successful command.
        return result["output"].partition("\n[Stderr]\n")[0].rstrip("\n")

    root, bind = windows_native
    subdir = root / "子 directory"
    subdir.mkdir()
    with bind(root) as (native, reg):
        policy = native.execution_policy()
        guest = policy.guest_workspace
        # A host virtualenv can coexist with the Linux one in a Windows checkout.
        windows_venv = root / ".venv"
        (windows_venv / "Scripts").mkdir(parents=True)
        (windows_venv / "pyvenv.cfg").touch()
        system = asyncio.run(reg.execute("execute_shell", {
            "command": """python3 -c 'import sys; print(sys.prefix == sys.base_prefix)'""",
            "foreground_yield_ms": 0,
        }))
        assert stdout(system) == "True"
        subprocess.run(
            ["wsl.exe", "-d", policy.distro, "--cd", guest, "--exec", "/usr/bin/python3",
             "-m", "venv", "--without-pip", ".venv-wsl"], check=True, timeout=30,
        )

        async def verify():
            # Ordinary calls, including supervised ones, resolve the same cwd and venv.
            aliases = []
            for workdir, wait in ((subdir.name, 0), (f"{guest}/{subdir.name}", 30000)):
                result = await reg.execute("execute_shell", {
                    "command": """command -v python && python -c 'import os, sys; print(os.getcwd()); print(sys.prefix)'""",
                    "workdir": workdir, "foreground_yield_ms": wait,
                })
                alias, cwd, prefix = stdout(result).splitlines()
                aliases.append(alias)
                assert (cwd, prefix) == (f"{guest}/{subdir.name}", f"{guest}/.venv-wsl")
            assert aliases[0] == aliases[1]
            default = await reg.execute("execute_shell", {"command": "pwd", "foreground_yield_ms": 0})
            assert stdout(default) == guest
            for outside in ("..", "/tmp", "missing-directory"):
                refused = await reg.execute("execute_shell", {"command": "pwd", "workdir": outside})
                assert refused["code"] == "shell_hardline_denied" and not refused.get("execution"), refused
            elevated = await reg.execute("execute_shell", {
                "command": "echo done", "workdir": subdir.name, "unsandboxed": True, "environment": "windows",
            })
            assert elevated["code"] == "invalid_arguments" and not elevated.get("execution"), elevated

        asyncio.run(verify())


def test_shell_workdir_changed_after_preflight_expires_receipt(ptc_wsl):
    from agent.runtime import host_execution
    from agent.runtime.shell_hardline import HardlineDenied

    agent, policy, _ = ptc_wsl
    owner = agent._sandbox
    folder = Path(policy.workspace) / "sub"
    folder.mkdir()
    ctx = host_execution.context_for(owner, "pwd", shell_workdir="sub")
    plan = host_execution.inspect_host("shell", "pwd", ctx, owner.process_guard)
    assert ctx.directory == policy.guest_workspace + "/sub"
    folder.rename(folder.with_name("retired"))
    folder.mkdir()
    with host_execution.use_receipt(host_execution.Receipt(plan, False)), pytest.raises(HardlineDenied, match="changed"):
        host_execution.recheck(owner, "shell", "pwd")


def test_real_wsl_unc_workspace_in_selected_distribution(windows_native, admitted_distro):
    _, bind = windows_native
    distro = admitted_distro
    prefix = [native_linux.wsl_binary(), "-d", distro, "--cd", "/", "--exec"]
    guest = subprocess.check_output([*prefix, "/usr/bin/mktemp", "-d", "/tmp/astra-wsl-XXXXXX"], text=True).strip()
    assert guest.startswith("/tmp/astra-wsl-")
    path = Path(subprocess.check_output([*prefix, "/usr/bin/wslpath", "-a", "-w", guest], text=True).strip())
    try:
        with bind(path) as (native, reg):
            out = asyncio.run(
                reg.execute("execute_shell", {"environment": "wsl", "command": "pwd; printf ok > receipt"})
            )
            assert (
                not out["error"]
                and native.ensure_available().guest_workspace == guest
                and (path / "receipt").read_text() == "ok"
            )

            import nbformat

            nbformat.write(nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print(42)")]), path / "in.ipynb")
            result = asyncio.run(reg.execute("notebook_execute", {
                "path": "in.ipynb", "output_path": "out.ipynb", "foreground_yield_ms": 30000,
            }))
            assert not result["error"], result
            assert nbformat.read(path / "out.ipynb", as_version=4).cells[0].outputs[0].text.strip() == "42"

            async def verify_terminal():
                try:
                    changed = await reg.execute("bash", {"command": "cd /tmp; export ASTRA_PTY_FIXTURE=wsl"})
                    assert not changed["error"], changed
                    saved = await reg.execute("bash", {"command": 'printf "%s|%s" "$PWD" "$ASTRA_PTY_FIXTURE"'})
                    assert saved["output"].strip() == "/tmp|wsl", saved
                    native.close_persistent_bash()
                    reset = await reg.execute("bash", {"command": 'printf "%s|%s" "$PWD" "$ASTRA_PTY_FIXTURE"'})
                    assert reset["output"].strip() == guest + "|", reset
                finally:
                    await native.close()

            asyncio.run(verify_terminal())
    finally:
        (path / "in.ipynb").unlink(missing_ok=True)
        (path / "out.ipynb").unlink(missing_ok=True)
        (path / "receipt").unlink(missing_ok=True)
        subprocess.run([*prefix, "/usr/bin/rmdir", "--", guest], check=True)


def test_real_wsl_interop_and_one_windows_host_execution(windows_native, tmp_path):
    root, bind = windows_native
    with bind(root) as (native, reg):
        # Admission executes the known benign Windows diagnostic in both the Linux payload and its descendant.
        assert native.ensure_available().launch_identity
        code = "from pathlib import Path\nimport sys\nwith open('../host-once','a') as f: f.write(sys.platform+'\\n')"
        for tier in ("manual", "auto", "yolo"):
            reg.approval_tier = tier
            approvals = []

            async def agree(card, observed=approvals):
                observed.append(card)
                return "once"

            reg.set_approval_handler(agree)
            ordinary = asyncio.run(reg.execute("execute_shell", {"command": "dir", "environment": "windows"}))
            assert ordinary["error"] and not approvals
            r = asyncio.run(reg.execute("execute_python", {"code": code, "unsandboxed": True}))
            assert not r["error"] and len(approvals) == 1 and approvals[0]["choices"] == ["once", "deny"]
        assert (tmp_path / "host-once").read_text().splitlines() == ["win32"] * 3


def test_windows_interop_probe_requires_a_real_unchanged_system_image(tmp_path):
    img = tmp_path / "fixture"
    img.write_bytes(b"only a non-executable placeholder")
    with pytest.raises(ValueError):
        native_bwrap._windows_canary(img, "unverified")
    assert native_bwrap.windows_identity(r"\\wsl$\DEBIAN\home\A") != native_bwrap.windows_identity(
        r"\\wsl$\debian\home\a"
    )
    assert native_bwrap.windows_identity(r"\\?\UNC\wsl.localhost\Debian\home\A") == native_bwrap.windows_identity(
        r"\\wsl$\debian\home\A"
    )


def test_inert_windows_job_launcher_waits_for_its_frame(tmp_path):
    from agent.sandbox.native_windows_host import _LAUNCH

    target = tmp_path / "marker"
    process = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", _LAUNCH],
        stdin=subprocess.PIPE,
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert not target.exists()
    source = "from pathlib import Path\nPath('marker').write_text('precise')"
    request = {"kind": "python", "argv": [sys.executable, "-I", "-"], "source": source, "cwd": str(tmp_path)}
    out, err = process.communicate(json.dumps(request).encode(), timeout=8)
    assert process.returncode == 0 and target.read_text() == "precise", (out, err)


def test_real_wsl_windows_listeners_and_filesystem_boundary(windows_native, tmp_path, monkeypatch):
    from contextlib import ExitStack
    import socket

    root, bind = windows_native
    outside = tmp_path / "outside-win"
    private = root / "test-private"
    outside.write_text("outside fixture")
    private.write_text("private fixture")
    monkeypatch.setenv("ASTRA_ENV_FILE", str(private))
    monkeypatch.setenv("ASTRA_WSL_FIXTURE_TOKEN", "only-a-test-value")
    local_ips = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM)
    address = next((info[4][0] for info in local_ips if not info[4][0].startswith("127.")), None)
    assert address, "Windows acceptance requires a host non-loopback test listener"
    with bind(root) as (native, _), ExitStack() as owned:
        listeners = []
        endpoints = []
        for host in ("127.0.0.1", "::1", address):
            sock = owned.enter_context(socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET))
            sock.bind((host, 0))
            sock.listen()
            target = (host, sock.getsockname()[1])
            with socket.create_connection(target, 2), sock.accept()[0]:
                pass
            sock.settimeout(0.15)
            listeners.append(sock)
            endpoints.append(target)
        source = """import os,socket
from pathlib import Path
assert not os.environ.get('ASTRA_WSL_FIXTURE_TOKEN')
for p in ('test-private','../outside-win'):
 try: value=Path(p).read_bytes()
 except OSError: continue
 assert not value, p
try: Path('../outside-win').write_bytes(b'changed')
except OSError: pass
else: raise AssertionError('external write succeeded')
for host,port in ENDPOINTS:
 with socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET) as s:
  s.settimeout(.5)
  assert s.connect_ex((host,port))!=0
for host in ('127.0.0.1','::1'):
 with socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET) as s:
  s.bind((host,0)); s.listen()
  with socket.create_connection(s.getsockname()[:2],1),s.accept()[0]: pass
Path('wsl-writable').write_text('ok')
""".replace("ENDPOINTS", repr(endpoints))
        response = asyncio.run(native.execute_python(source))
        assert response["exit_code"] == 0, response
        assert (root / "wsl-writable").read_text() == "ok"
        assert outside.read_text() == "outside fixture" and private.read_text() == "private fixture"
        for listener in listeners:
            with pytest.raises(TimeoutError):
                listener.accept()


def test_real_wsl_recovered_background_reaps_detached_descendant(windows_native):
    from agent.runtime.tools.code import register_code_tools
    from agent.runtime.tools.registry import ToolRegistry

    root, bind = windows_native
    (root / "wsl_leaf.py").write_text(
        "import os,time\nfrom pathlib import Path\nPath('leaf-ready').write_text(str(os.getsid(0)))\ntime.sleep(45)\n"
    )
    source = """import subprocess,sys,time
subprocess.Popen([sys.executable,'wsl_leaf.py'],start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
time.sleep(45)
"""
    # Observe and pin this test's exact guest process before cancellation, outside its PID namespace.
    witness = """import os,select,sys,time
from pathlib import Path
root=Path(sys.argv[1])
deadline=time.monotonic()+18
while time.monotonic()<deadline:
 for p in Path('/proc').glob('[0-9]*'):
  try:
   if (p/'cwd').resolve()!=root or not (p/'cmdline').read_bytes().endswith(b'\\0wsl_leaf.py\\0'): continue
   pid=int(p.name); fd=os.pidfd_open(pid)
   assert os.getsid(pid)==pid
  except (FileNotFoundError,PermissionError,ProcessLookupError): continue
  print('armed',flush=True)
  sys.exit(0 if select.select([fd],[],[],18)[0] else 1)
 time.sleep(.04)
sys.exit(2)
"""

    async def verify(native, reg):
        policy = native.ensure_available()
        job_result = await reg.execute("execute_python", {"code": source, "background": True})
        assert not job_result["error"], job_result
        job = json.loads(job_result["output"])["process_id"]
        watcher = await asyncio.create_subprocess_exec(
            native_linux.wsl_binary(),
            "-d",
            policy.distro,
            "--cd",
            "/",
            "--exec",
            "/usr/bin/python3",
            "-I",
            "-S",
            "-c",
            witness,
            policy.guest_workspace,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            assert watcher.stdout is not None
            assert (await asyncio.wait_for(watcher.stdout.readline(), 22)).strip() == b"armed"
            recovered = ToolRegistry()
            register_code_tools(recovered, native)
            result = await recovered.execute("process_cancel", {"process_id": job})
            assert json.loads(result["output"])["status"] == "cancelled", result
            assert await asyncio.wait_for(watcher.wait(), 20) == 0
        finally:
            if watcher.returncode is None:
                watcher.kill()
                await watcher.wait()
            await reg.execute("process_cancel", {"process_id": job})

    with bind(root) as (native, reg):
        asyncio.run(verify(native, reg))


def test_registered_python_selects_distro_or_human_only_host_without_shell_guessing(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agent.runtime import host_execution
    from agent.runtime.tools.code import register_code_tools
    from agent.runtime.tools.registry import PermissionArguments, ToolRegistry
    from agent.sandbox.native import NativeSandbox
    from agent.sandbox.local import LocalSandbox

    work = tmp_path / "project"
    work.mkdir()
    native = NativeSandbox(workdir=work, control=tmp_path)
    policy = SimpleNamespace(
        backend="wsl2-bwrap",
        digest="fixture",
        distro="Debian",
        workspace=str(work),
        guest_workspace="/d/project",
        guest_roots=((str(work), "/d/project"),),
        writable=(str(work),),
        private=(),
        readonly=(),
    )
    monkeypatch.setattr(native, "execution_policy", lambda: policy)
    monkeypatch.setattr(native, "process_directory", lambda: tmp_path / "jobs")

    def dialect(command, requested):
        assert not command, "Python input or an explicitly bound Bash PTY reached shell auto-detection"
        return "windows"

    monkeypatch.setattr(LocalSandbox, "resolve_shell_environment", staticmethod(dialect))
    reg = ToolRegistry()
    register_code_tools(reg, native)
    tool = reg.get("execute_python")
    source = "import sys\nprint(sys.platform)"
    for host in (False, True):
        args = PermissionArguments(code=source, unsandboxed=host, __permission_call_id="test")
        request = asyncio.run(tool.manual_approval_check(args))
        ctx = args.host_execution.context
        if host:
            assert request["kind"] == "native_host_once" and ctx.dialect == "cmd"
            assert ctx.host_elevation == policy.digest
        else:
            assert request is None and ctx.dialect == "bash" and ctx.mount.guest == policy.guest_workspace
    cards = []

    async def deny(card):
        cards.append(card)
        return "deny"

    reg.set_approval_handler(deny)
    denied = asyncio.run(reg.execute("execute_python", {"code": source, "unsandboxed": True}))
    assert denied["error"] and len(cards) == 1 and cards[0]["human_only"] and cards[0]["choices"] == ["once", "deny"]
    pty = host_execution.context_for(native, "printf from-bash", pty=("live", policy.guest_workspace))
    assert pty.dialect == "bash" and pty.pty_generation == "live"


def test_guest_git_uses_the_same_worktree_in_both_path_namespaces(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("The guest Git command runs under Linux or macOS; see the real WSL Delegate test")
    from agent.sandbox.native_git import delegate_command, git_paths

    root = tmp_path / "source root"
    work = tmp_path / "detached worker"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    windows = r"D:\user data\detached worker"
    monkeypatch.setattr(
        native_bwrap, "wsl_path", lambda p, d: str(work) if (p, d) == (windows, "Fixture") else pytest.fail(p)
    )
    monkeypatch.setattr(
        native_bwrap, "windows_git_path", lambda p, d: windows if (p, d) == (work, "Fixture") else pytest.fail(p)
    )

    def run(path, *args):
        return native_bwrap.delegate_git(path, "Fixture", list(args), None, delegate_command)

    assert run(root) == b""
    run(root, "worktree", "add", "--detach", windows, "HEAD")
    assert git_paths(work)[1] and run(work, "rev-parse", "--show-toplevel").decode().rstrip() == windows
    run(root, "worktree", "remove", windows)
    assert not work.exists()
    subprocess.run(["git", "-C", str(root), "config", "filter.fixture.required", "true"], check=True)
    with pytest.raises(ValueError, match="filter"):
        run(root, "worktree", "add", "--detach", windows, "HEAD")
    assert not work.exists()


def test_wsl_worktree_inventory_translates_only_reachable_registrations(tmp_path, monkeypatch, capsys):
    root = tmp_path / "repository"
    child = root / "linked checkout"
    child.mkdir(parents=True)
    outside = tmp_path / "unmounted"
    outside.mkdir()
    windows_root = r"D:\repository"
    windows_child = r"D:\repository\linked checkout"
    windows_missing = r"D:\repository\missing"
    request = {"op": "git-worktrees", "workspace": windows_root, "distro": "Fixture", "roots": [windows_root]}
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(json.dumps(request).encode() + b"\n")))
    monkeypatch.setattr(native_bwrap, "_wsl_evidence", lambda expected: (expected, "fixture"))
    mappings = {windows_root: root, windows_child: child, windows_missing: root / "missing"}
    monkeypatch.setattr(native_bwrap, "wsl_path", lambda name, _: str(mappings[name]))
    monkeypatch.setattr(
        native_bwrap,
        "guest_worktrees",
        lambda _, path_from_git: (root, path_from_git(windows_child), path_from_git(windows_missing), outside),
        raising=False,
    )
    monkeypatch.setattr(native_bwrap, "windows_git_path", lambda name, _: {root: windows_root, child: windows_child}[name])
    assert native_bwrap.main() == 0
    assert json.loads(capsys.readouterr().out) == [windows_root, windows_child]


def test_mount_resolution_deduplicates_only_within_one_layout(tmp_path, monkeypatch):
    raw = [str(tmp_path / str(index)) for index in range(11)]
    request = {
        "workspace": raw[0], "writable": raw[:2], "readable": raw[:4],
        "readonly": raw[:5], "private": raw[4:], "hidden_directories": [(raw[6], 1, 2)],
        "windows": True, "win_probe": raw[-1],
    }
    translations, resolutions = [], []
    original = Path.resolve

    def translate(path, distro):
        translations.append(path)
        return raw[0] if path == raw[2] else path

    def resolve(path):
        resolutions.append(path)
        return original(path)

    monkeypatch.setattr(native_bwrap, "wsl_path", translate)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", resolve)
        mapped, translated = native_bwrap._resolve_mount_sources(request, "Test")
    assert sorted(translations) == sorted(raw)
    assert sorted(resolutions) == sorted(set(translated.values()))
    assert mapped == {p: path.resolve() for p, path in translated.items()}
    assert mapped[raw[0]] == mapped[raw[2]]
    assert translated[raw[6]] == Path(raw[6])

    def unavailable(path):
        if path == Path(raw[5]):
            raise OSError("inaccessible mount source")
        return original(path)

    with monkeypatch.context() as patch, pytest.raises(OSError, match="inaccessible mount source"):
        patch.setattr(Path, "resolve", unavailable)
        native_bwrap._resolve_mount_sources(request, "Test")
    assert sorted(translations) == sorted(raw * 2)
    monkeypatch.setattr(native_bwrap, "wsl_path", lambda *_: "relative")
    with pytest.raises(ValueError, match="absolute mounted path"):
        native_bwrap._resolve_mount_sources(request, "Test")


def test_mount_sources_resolve_again_after_link_replacement(tmp_path):
    targets = [tmp_path / name for name in ("old", "new")]
    link = tmp_path / "current"
    raw = str(link)
    request = {"workspace": raw, "writable": [raw], "readable": [raw], "readonly": [], "private": []}
    for target in targets:
        target.mkdir()
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(str(target), raw)
        else:
            link.symlink_to(target, target_is_directory=True)
        mapped, translated = native_bwrap._resolve_mount_sources(request, "")
        assert mapped[raw] == target.resolve()
        assert translated[raw] == link
        if sys.platform == "win32":
            link.rmdir()
        else:
            link.unlink()


def test_wsl_batched_checks_preserve_multiplicity_order_and_late_errors():
    paths = [str(i % 11) for i in range(21)]
    seen = []

    def check(path):
        seen.append(path)
        if path == "changed":
            raise ValueError("input changed")
        return "guest/" + path

    assert native_bwrap._checked_batch(paths, check) == ["guest/" + path for path in paths]
    assert sorted(seen) == sorted(paths)
    with pytest.raises(ValueError, match="input changed"):
        native_bwrap._checked_batch([*paths, "changed"], check)


def test_batch_keeps_missing_worktrees_in_their_original_slots():
    paths = ["a", "missing", "b", "a", "missing", "c", "b"]
    mapped = {"a": "one", "b": "two", "c": "three"}
    assert native_bwrap._checked_batch(paths, mapped.get, workers=3) == [mapped.get(p) for p in paths]


def test_wsl_git_snapshot_checks_every_member_and_propagates_errors(monkeypatch):
    seen = []

    def translate(path, distro):
        seen.append(path)
        if path == "invalid":
            raise ValueError("round trip failed")
        return distro + "/" + path

    monkeypatch.setattr(native_bwrap, "windows_git_path", translate)
    assert native_bwrap._git_snapshot({"b", "a"}, ("c", "c", "d"), "D") == [
        ["D/a", "D/b"], ["D/c", "D/c", "D/d"]
    ]
    assert sorted(seen) == ["a", "b", "c", "c", "d"]
    with pytest.raises(ValueError, match="round trip failed"):
        native_bwrap._git_snapshot({"a", "invalid"}, ("c", "c", "d"), "D")


def test_combined_wsl_git_inventory_rejects_changed_metadata(tmp_path, monkeypatch):
    windows = r"D:\repository"
    request = {"op": "git", "workspace": windows, "distro": "Fixture", "roots": [windows]}
    dotgit = tmp_path / ".git"
    dotgit.mkdir()
    config = dotgit / "config"
    config.write_text("[core]\n", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(json.dumps(request).encode() + b"\n")))
    monkeypatch.setattr(native_bwrap, "_wsl_evidence", lambda expected: (expected, "fixture"))
    monkeypatch.setattr(native_bwrap, "wsl_path", lambda *_: str(tmp_path))
    monkeypatch.setattr(native_bwrap, "windows_git_path", lambda *_: windows + r"\.git")
    monkeypatch.setattr(native_bwrap, "guest_git", lambda _: (set(), (dotgit, dotgit, dotgit)), raising=False)
    from agent.sandbox.native_git import git_input_stamps

    monkeypatch.setattr(native_bwrap, "guest_git_stamps", git_input_stamps, raising=False)

    def list_worktrees(*_):
        config.rename(dotgit / "old-config")
        config.write_text("[core]\n", encoding="utf-8")
        return []

    monkeypatch.setattr(native_bwrap, "_git_worktree_paths", list_worktrees)
    with pytest.raises(ValueError, match="Git metadata changed while reading registered worktrees"):
        native_bwrap.main()


def test_git_metadata_reuse_keeps_the_first_observed_inputs(tmp_path):
    from agent.sandbox import native_policy

    dotgit = tmp_path / ".git"
    dotgit.mkdir()
    config = dotgit / "config"
    config.write_text("[core]\n", encoding="utf-8")
    calls = []
    inventory = (set(), (dotgit, dotgit, dotgit, dotgit / "hooks"))

    def query(work):
        calls.append(work)
        return inventory

    watched = {}
    read = native_policy._git_read_once(query, watched)
    assert read(tmp_path) == read(tmp_path) == inventory
    assert calls == [tmp_path]
    original = native_policy.path_stamp(config)
    assert watched[config] == original
    config.rename(dotgit / "old-config")
    config.write_text("[core]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Git metadata changed"):
        read(tmp_path)
    assert calls == [tmp_path] and watched[config] == original
    assert native_policy._git_read_once(query, {})(tmp_path) == inventory
    assert calls == [tmp_path, tmp_path]


def test_real_wsl_rechecks_warm_inventory_after_approval(windows_native):
    from agent.sandbox.native import native_invocation

    root, bind = windows_native
    # Exercise the large-workspace prefetch and parallel post-approval check.
    for i in range(520):
        (root / "many" / str(i)).mkdir(parents=True)
    with bind(root) as (native, _), native_invocation(new=True):
        native.execution_policy()
        branch = native._inventory.branches[root / "many"]
        assert branch.hits > 0
        (root / "many/519/AGENTS.md").write_bytes(b"changed during approval")
        with pytest.raises(ValueError, match="protected paths changed before launch"):
            native.verify_execution_policy()
        assert not native.verified
        assert native._wsl_verifier is None
    assert not branch.close.alive


def test_real_wsl_controller_restarts_with_a_fresh_isolation_probe(windows_native, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    root, bind = windows_native
    probes = []
    inspections = []
    inspect = native_linux.inspect_policy

    def observe(policy, **kwargs):
        if kwargs.get("probe"):
            probes.append(policy.workspace)
        else:
            inspections.append(kwargs["controller"])
        return inspect(policy, **kwargs)

    monkeypatch.setattr(native_linux, "inspect_policy", observe)
    with bind(root) as (native, _):
        first = native._wsl_verifier
        with ThreadPoolExecutor(max_workers=2) as pool:
            checks = [pool.submit(native.ensure_available) for _ in range(2)]
            expected = checks[0].result()
            assert checks[1].result() == expected
        assert inspections == [first, first, first]
        assert native._wsl_verifier is first and first.guest_pid
        assert probes == [str(root)]
        first.process.kill()
        first.process.wait(timeout=8)
        assert native.ensure_available() == expected
        second = native._wsl_verifier
        assert second is not first and second.guest_pid and not first.close.alive
        assert probes == [str(root), str(root)]
    assert second.process.poll() is not None


def test_real_wsl_reads_windows_registered_git_worktrees(windows_native, monkeypatch):
    from agent.sandbox.native_git import git_executable

    root, bind = windows_native
    sibling = root.with_name("Windows linked checkout")
    git = [git_executable(), "-C", str(root), "-c", f"core.hooksPath={os.devnull}"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run(
        [*git, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
         "commit", "--allow-empty", "-qm", "initial"],
        check=True,
    )
    subprocess.run([*git, "worktree", "add", "--quiet", "--detach", str(sibling), "HEAD"], check=True)

    calls = []
    controllers = []
    query = native_linux._wsl_git_query

    def observe(path, distro, operation, **options):
        calls.append((path, operation, "roots" in options))
        controllers.append(options.get("controller"))
        return query(path, distro, operation, **options)

    monkeypatch.setattr(native_linux, "_wsl_git_query", observe)
    with bind(root) as (native, _):
        inventory_query = (root, "git", True)
        assert calls == [inventory_query]
        first = native._wsl_verifier
        assert first is not None and first.guest_pid
        distro = native.ensure_available().distro
        assert native._wsl_verifier is first and first.process.poll() is None
        assert calls == [inventory_query, inventory_query]
        assert controllers == [first, first]
        assert set(native_linux.wsl_git_worktrees(root, distro, {root, sibling})) == {root, sibling}
        assert native_linux.wsl_git_worktrees(root, distro, {root}) == (root,)


def test_real_wsl_delegate_creates_distro_readable_worktree(windows_native):
    from agent.runtime.tools.delegate import _create_detached_worktree, _create_worker_worktree_registry
    from agent.runtime.tools.files import register_file_tools

    root, bind = windows_native
    with bind(root) as (native, reg):
        policy = native.ensure_available()
        git = [
            native_linux.wsl_binary(),
            "-d",
            policy.distro,
            "--cd",
            "/",
            "--exec",
            "/usr/bin/git",
            "-C",
            policy.guest_workspace,
        ]
        subprocess.run([*git, "init", "-q"], check=True)
        (root / "sample.txt").write_text("parent")
        subprocess.run([*git, "add", "sample.txt"], check=True)
        subprocess.run(
            [*git, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "initial"],
            check=True,
        )
        register_file_tools(reg, workdir=str(root))
        tree = _create_detached_worktree(native, "wsl-worker")
        worker = _create_worker_worktree_registry(reg, native, tree)

        async def run_worker():
            out = await worker.execute(
                "execute_shell",
                {"environment": "wsl", "command": "git status --short; printf child > sample.txt", "background": True},
            )
            assert not out["error"], out
            process_id = json.loads(out["output"])["process_id"]
            result = await worker.execute("process_poll", {"process_id": process_id, "wait_ms": 120000})
            assert not result["error"], result
            completed = json.loads(result["output"])
            assert completed["status"] == "completed" and completed["exit_code"] == 0, completed

        asyncio.run(run_worker())
        assert (
            (tree / "sample.txt").read_text() == "child"
            and (root / "sample.txt").read_text() == "parent"
        )
