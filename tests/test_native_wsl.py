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

from agent.runtime.supervisor_launch import launch_input, open_launch
from agent.sandbox import native_bwrap, native_linux
from agent.sandbox.capabilities import NativeWorkspaceMount


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le"])
def test_distro_identity_uses_actual_wsl_version_and_default_marker(encoding):
    listing = "  NAME                     状态               版本\r\n* Debian Sandbox           正在运行            2\r\n  Ubuntu-Old               已停止              1\r\n  Another                  Stopped             2\r\n"
    raw = listing.encode(encoding)
    assert native_linux.select_wsl_distribution(raw, "") == "Debian Sandbox"
    assert native_linux.select_wsl_distribution(raw, "another") == "Another"
    for wrong in ("Ubuntu-Old", "missing"):
        with pytest.raises(ValueError):
            native_linux.select_wsl_distribution(raw, wrong)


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

    @contextmanager
    def bind(work):
        native = NativeSandbox(workdir=work, control=state)
        try:
            native.ensure_available()
        except (OSError, ValueError) as exc:
            if os.environ.get("ASTRA_REQUIRE_WSL2_TESTS") == "1":
                raise
            pytest.skip("WSL2 admission did not produce positive evidence: " + str(exc))
        reg = ToolRegistry()
        register_code_tools(reg, native)
        try:
            yield native, reg
        finally:
            asyncio.run(native.close())

    return root, bind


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
        nbformat.write(book, root / "sample.ipynb")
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


def test_real_wsl_unc_workspace_in_selected_distribution(windows_native):
    _, bind = windows_native
    distro = native_linux.selected_distro()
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
    request = {"op": "git-worktrees", "workspace": windows_root, "distro": "Fixture", "roots": [windows_root]}
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(json.dumps(request).encode() + b"\n")))
    monkeypatch.setattr(native_bwrap, "_wsl_evidence", lambda expected: (expected, "fixture"))
    monkeypatch.setattr(native_bwrap, "wsl_path", lambda name, _: {windows_root: str(root)}[name])
    monkeypatch.setattr(native_bwrap, "guest_worktrees", lambda _: (root, child, root / "missing", outside), raising=False)
    monkeypatch.setattr(native_bwrap, "windows_git_path", lambda name, _: {root: windows_root, child: windows_child}[name])
    assert native_bwrap.main() == 0
    assert json.loads(capsys.readouterr().out) == [windows_root, windows_child]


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
        out = asyncio.run(
            worker.execute(
                "execute_shell", {"environment": "wsl", "command": "git status --short; printf child > sample.txt"}
            )
        )
        assert (
            not out["error"]
            and (tree / "sample.txt").read_text() == "child"
            and (root / "sample.txt").read_text() == "parent"
        )
