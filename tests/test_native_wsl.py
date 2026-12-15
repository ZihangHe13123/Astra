"""WSL transport contracts. The explicitly marked Windows cases require a real WSL2 distro."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent.sandbox import native_bwrap, native_linux
from agent.sandbox.native import NativeSandbox


_REQUIRE_REAL_WSL = os.environ.get("ASTRA_REQUIRE_WSL2_TESTS") == "1"
_REQUESTED_WSL = os.environ.get("AGENT_WSL_DISTRO", "") if _REQUIRE_REAL_WSL else ""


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
    if sys.platform != "win32" or not _REQUIRE_REAL_WSL:
        pytest.skip("set ASTRA_REQUIRE_WSL2_TESTS=1 on a prepared Windows/WSL2 host")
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
        native = NativeSandbox(workdir=work)
        native.ensure_available()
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
    native = NativeSandbox(workdir=tmp_path)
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


def test_real_wsl_switch_releases_only_the_inactive_verifier(windows_native):
    from agent.sandbox.local import LocalSandbox
    from agent.sandbox.router import SandboxRouter

    root, bind = windows_native
    for index in range(10):
        (root / "src" / str(index)).mkdir(parents=True)
    local = LocalSandbox(workdir=str(root))
    with bind(root) as (native, _):
        router = SandboxRouter(
            local, local_factory=lambda: local, native_factory=lambda: native,
            docker_factory=lambda: pytest.fail("Unexpected Docker fallback"),
        )

        def cannot_save(_):
            raise OSError("fixture settings are read-only")

        first = native._wsl_verifier
        with pytest.raises(OSError, match="read-only"):
            router.switch("native", persist=cannot_save)
        assert first.process.poll() is not None and router.current is local
        router.switch("native")
        active = native._wsl_verifier
        assert native._windows_inventory.branches
        with pytest.raises(OSError, match="read-only"):
            router.switch("off", persist=cannot_save)
        assert router.current is native and active.process.poll() is None
        router.switch("off")
        assert router.current is local and active.process.poll() is not None
        assert not native._windows_inventory.branches


def test_real_wsl_pending_supervisor_rejects_new_protected_file(windows_native):
    from agent.runtime.process_supervisor import _sandbox_from_spec

    root, bind = windows_native
    for index in range(10):
        (root / "src" / str(index)).mkdir(parents=True)
    with bind(root) as (native, _):
        pending = _sandbox_from_spec({"sandbox": native.supervisor_spec()})
        rules = root / "src/9/AGENTS.md"
        rules.write_text("keep rules", encoding="utf-8")
        try:
            with pytest.raises(ValueError, match="policy changed"):
                asyncio.run(pending.execute_shell("touch stale"))
            assert not (root / "stale").exists()
            assert str(rules) in native.ensure_available().readonly
            denied = asyncio.run(native.execute_python("open('src/9/AGENTS.md', 'w').write('changed')"))
            assert denied["exit_code"] != 0 and rules.read_text(encoding="utf-8") == "keep rules", denied
        finally:
            asyncio.run(pending.close())


def test_real_windows_drive_workspace_python_and_supervisor(windows_native):
    root, bind = windows_native
    with bind(root) as (native, reg):
        policy = native.ensure_available()
        assert policy.distro and " " in policy.guest_workspace
        code = "import os,sys\nfrom pathlib import Path\nPath('result').write_text(sys.platform+'\\n'+os.getcwd())"
        foreground = asyncio.run(
            reg.execute("execute_python", {"code": "import sys\nprint(sys.platform)", "foreground_yield_ms": 0})
        )
        assert not foreground["error"] and "linux" in foreground["output"]
        answer = asyncio.run(reg.execute("execute_python", {"code": code, "background": True}))
        assert not answer["error"], answer
        job = json.loads(answer["output"])["process_id"]
        polled = asyncio.run(reg.execute("process_poll", {"process_id": job, "wait_ms": 15000}))
        assert json.loads(polled["output"])["status"] == "completed", polled
        assert (root / "result").read_text(encoding="utf-8").splitlines() == ["linux", policy.guest_workspace]

        shell = asyncio.run(reg.execute("execute_shell", {"command": "uname -s", "foreground_yield_ms": 0}))
        assert not shell["error"] and "Linux" in shell["output"], shell
        blocked = asyncio.run(reg.execute("execute_shell", {"command": "dir", "environment": "windows"}))
        assert blocked["error"] and "WSL2" in str(blocked), blocked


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

    finally:
        (path / "receipt").unlink(missing_ok=True)
        subprocess.run([*prefix, "/usr/bin/rmdir", "--", guest], check=True)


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
        assert inspections and all(item is first for item in inspections)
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
    from shutil import which

    root, bind = windows_native
    sibling = root.with_name("Windows linked checkout")
    git = [which("git"), "-C", str(root), "-c", f"core.hooksPath={os.devnull}"]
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
        assert calls and all(call == inventory_query for call in calls)
        calls.clear()
        controllers.clear()
        first = native._wsl_verifier
        assert first is not None and first.guest_pid
        distro = native.ensure_available().distro
        assert native._wsl_verifier is first and first.process.poll() is None
        assert calls == [inventory_query]
        assert controllers == [first]
        assert set(native_linux.wsl_git_worktrees(root, distro, {root, sibling})) == {root, sibling}
        assert native_linux.wsl_git_worktrees(root, distro, {root}) == (root,)
