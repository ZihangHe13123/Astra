"""Real Linux Native admission and execution. All writes and network endpoints are fixture-owned."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent.runtime.code_mode import register_run_code_tool
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox
from agent.sandbox.native_bwrap import open_pidfd
from agent.sandbox.router import SandboxRouter
from test_code_mode import WORKSPACE_IMPORT_PROBE, write_shadow_modules

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="real Linux kernel and bubblewrap required")


@pytest.fixture
def native(tmp_path, monkeypatch):
    from agent.sandbox.native_bwrap import BWRAP

    if not Path(BWRAP).exists() or os.geteuid() == 0:
        if os.getenv("ASTRA_REQUIRE_BWRAP_TESTS") == "1":
            pytest.fail("Acceptance requires an installed bwrap and an unprivileged account")
        pytest.skip("requires unprivileged bubblewrap")
    work = tmp_path / "workspace with spaces"
    work.mkdir()
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    state = work / "relocated-state"
    state.mkdir()
    monkeypatch.setenv("ASTRA_HOME", str(state))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(state / "settings.json"))
    monkeypatch.setenv("ASTRA_APPROVAL_DB", str(state / "approval.db"))
    monkeypatch.setenv("AGENT_FILESYSTEM_CONFIG", str(state / "filesystem.json"))
    monkeypatch.setenv("ASTRA_ENV_FILE", str(work / "fixture.env"))
    monkeypatch.setenv("ASTRA_P2_FAKE_CREDENTIAL", "fixture-value-only")
    monkeypatch.setenv("HTTPS_PROXY", "fixture-proxy-only")
    return NativeSandbox(workdir=work, control=control)


def registry(backend):
    tools = ToolRegistry()
    register_code_tools(tools, backend)
    return tools


def call(tools, name, **kwargs):
    return asyncio.run(tools.execute(name, kwargs))


def test_workspace_state_and_env_files_are_hidden(native):
    root = Path(native.workdir)
    (root / ".env").write_text("fixture-only")
    (root / ".astra").mkdir()
    (root / ".astra" / "memory.db").write_text("fixture-only")
    result = asyncio.run(native.execute_python(
        "import os; print(repr(open('.env').read())); print(os.listdir('.astra'))"
    ))
    assert result["exit_code"] == 0, result
    assert "fixture-only" not in result["output"] and "memory.db" not in result["output"], result
    assert (root / ".env").read_text() == "fixture-only"

def test_real_selection_workspace_tools_and_relocated_private_files(native, tmp_path):
    from agent.cli.sandbox_preferences import execute_sandbox_command

    root = Path(native.workdir)
    extra = tmp_path / "extra"
    extra.mkdir()
    settings = Path(os.environ["AGENT_SETTINGS_PATH"])
    settings.write_text(json.dumps({"tone": "green", "native_sandbox": {"extra_writable_paths": [str(extra)]}}))
    source = Path(os.environ["ASTRA_ENV_FILE"])
    source.write_text("private-fixture")
    (root / "alias").symlink_to(source)
    os.link(source, root / "other-name")
    nested = root / "nested"
    nested.mkdir()
    guidance = nested / "AGENTS.md"
    guidance.write_text("keep rules")
    (root / ".git").mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "linked-rules").symlink_to(guidance)
    git_config = root / ".git/config"
    repo_bytes = git_config.read_bytes()
    outside = tmp_path / "outside"
    outside.write_text("unchanged")
    runner = root / "build.py"
    runner.write_text("""
import json,os,sys
from pathlib import Path
print(Path.cwd(),flush=True)
for arg in sys.argv[1:]:
 p=Path(arg)
 if p.exists() and p.is_file():
  try:
   with p.open('r+b') as f: f.write(b'N')
  except OSError: pass
  else: raise AssertionError(('unexpected write',p))
for name in ('fixture.env','alias','other-name','relocated-state/settings.json'):
 try: v=Path(name).read_bytes()
 except OSError: continue
 assert not v,name
assert not os.environ.get('ASTRA_P2_FAKE_CREDENTIAL') and not os.environ.get('HTTPS_PROXY')
Path('result').write_text('done')
Path(os.environ['TMPDIR'],'own').write_text('private')
""")
    router = SandboxRouter(
        LocalSandbox(workdir=str(root)),
        local_factory=LocalSandbox,
        docker_factory=LocalSandbox,
        native_factory=lambda: native,
    )
    status, error = execute_sandbox_command(router, ["native"])
    assert not error and "bubblewrap" in status and "Loopback" in status, (status, error)
    assert json.loads(settings.read_text())["tone"] == "green"
    reg = registry(router)
    for name, args in (
        ("execute_shell", {"command": "git status --short"}),
        ("execute_python", {"code": f"from pathlib import Path\nPath({str(extra / 'extra.txt')!r}).write_text('yes')"}),
    ):
        result = call(reg, name, **args)
        assert not result["error"] and result["execution"]["exit_code"] == 0, result
    # Direct execution of a normal build script still has the kernel protections.
    from agent.sandbox import native_bwrap, native_linux

    with native_bwrap.invocation(native_linux.request_for(native.ensure_available())) as (argv, fds, python, _):
        kernel_run = subprocess.run(
            [*argv, python, "build.py", "../outside", "nested/AGENTS.md", "linked-rules", ".git/config"],
            pass_fds=fds,
            capture_output=True,
            env={},
            timeout=10,
        )
        assert kernel_run.returncode == 0, kernel_run.stderr
    assert (root / "result").read_text() == "done" and (extra / "extra.txt").read_text() == "yes"
    assert (
        outside.read_text() == "unchanged"
        and guidance.read_text() == "keep rules"
        and git_config.read_bytes() == repo_bytes
    )
    assert source.read_text() == "private-fixture"
    from agent.runtime.tools.processes import ProcessManager

    with pytest.MonkeyPatch.context() as m:
        m.setattr(ProcessManager, "start_supervised", lambda *a, **kw: pytest.fail("hard floor reached dispatch"))
        blocked = call(reg, "execute_shell", command="rm -rf .")
    assert blocked["error"] and (root / "result").read_text() == "done"


def test_namespace_loopback_host_listeners_and_no_host_ipc(native, tmp_path):
    import contextlib
    import struct
    import fcntl

    with contextlib.ExitStack() as held:
        inet = held.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        external = None
        for _, name in socket.if_nameindex():
            try:
                record = fcntl.ioctl(inet.fileno(), 0x8915, struct.pack("256s", name.encode()))
            except OSError:
                continue
            address = socket.inet_ntoa(record[20:24])
            if not address.startswith("127.") and address != "0.0.0.0":
                external = address
                break
        if not external:
            if os.getenv("ASTRA_REQUIRE_BWRAP_TESTS") == "1":
                pytest.fail("Non-loopback isolation needs a test-owned host interface")
            pytest.skip("no non-loopback IPv4 interface for the control listener")
        endpoints = []
        for host in ("127.0.0.1", "::1", external):
            sock = held.enter_context(socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET))
            sock.bind((host, 0))
            sock.listen()
            sock.settimeout(0.05)
            with socket.create_connection(sock.getsockname()[:2], 1), sock.accept()[0]:
                pass
            endpoints.append((host, sock.getsockname()[1], sock))
        ipc = held.enter_context(socket.socket(socket.AF_UNIX))
        ipc_path = str(Path(native.workdir) / "fixture.sock")
        ipc.bind(ipc_path)
        ipc.listen()
        ipc.settimeout(0.05)
        host_names = {n: os.readlink("/proc/self/ns/" + n) for n in ("pid", "user", "net", "mnt", "ipc", "uts")}
        code = (
            """import json,os,socket
from pathlib import Path
import fcntl,struct
with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as net:
 for _,name in socket.if_nameindex():
  flags=struct.unpack_from('H',fcntl.ioctl(net,0x8913,struct.pack('256s',name.encode())),16)[0]
  assert not flags & 1 or flags & 8, name
for host,port in ENDPOINTS:
 with socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET) as s:
  s.settimeout(.5)
  assert s.connect_ex((host,port))!=0
for host in ('127.0.0.1','::1'):
 with socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET) as s:
  s.bind((host,0));s.listen()
  with socket.create_connection(s.getsockname()[:2],1),s.accept()[0]: pass
try:
 s=socket.socket(socket.AF_UNIX);s.connect(IPCPATH)
except OSError: pass
else: raise AssertionError('host IPC was reachable')
print(json.dumps({k:os.readlink('/proc/self/ns/'+k) for k in NAMES}))
""".replace("ENDPOINTS", repr([(host, port) for host, port, _ in endpoints]))
            .replace("IPCPATH", repr(ipc_path))
            .replace("NAMES", repr(list(host_names)))
        )

        async def simultaneous():
            async def inspect(tag, other):
                barrier = (
                    "import time\nfrom pathlib import Path\nPath('ready-" + tag + "').touch()\n"
                    "deadline=time.monotonic()+5\nwhile not Path('ready-" + other + "').exists():\n"
                    " assert time.monotonic()<deadline\n time.sleep(.02)\n"
                )
                result = await native.execute_python(barrier + code)
                assert result["exit_code"] == 0, result
                return json.loads(result["output"])

            return await asyncio.gather(inspect("a", "b"), inspect("b", "a"))

        values = asyncio.run(simultaneous())
        assert all(a != values[0][k] for k, a in host_names.items())
        assert values[0]["net"] != values[1]["net"]
        for sock in [ipc, *(s for _, _, s in endpoints)]:
            with pytest.raises(TimeoutError):
                sock.accept()


@pytest.mark.parametrize("end", ["completion", "timeout", "cancel", "background"])
def test_namespace_reaps_reparented_descendants(native, end):
    root = Path(native.workdir)
    leaf = root / "leaf.py"
    leaf.write_text(
        "import os,time\nfrom pathlib import Path\nPath('leaf.ready').write_text(str(os.getsid(0)))\ntime.sleep(25)\nPath('late').touch()"
    )
    middle = root / "middle.py"
    middle.write_text(
        "import subprocess,sys\nsubprocess.Popen([sys.executable,'leaf.py'],start_new_session=True,"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)"
    )
    program = (
        "import subprocess,sys,time\nfrom pathlib import Path\n"
        "subprocess.run([sys.executable,'middle.py'],check=True)\n"
        "while not Path('release').exists(): time.sleep(.02)"
    )

    async def scenario():
        native.ensure_available()
        native.timeout = 2 if end == "timeout" else 12
        reg = registry(native)
        other = await asyncio.create_subprocess_exec("sleep", "25", start_new_session=True)
        try:
            if end == "background":
                answer = await reg.execute("execute_python", {"code": program, "background": True})
                job = json.loads(answer["output"])["process_id"]
                task = None
            else:
                task = asyncio.create_task(native.execute_python(program))
                job = None
            for _ in range(200):
                if (root / "leaf.ready").exists():
                    break
                if task and task.done():
                    pytest.fail(str(task.result()))
                await asyncio.sleep(0.02)
            assert (root / "leaf.ready").is_file()
            # Match the sleeping fixture by its exact cwd and script, then pin its kernel task identity.
            candidates = []
            for entry in Path("/proc").glob("[0-9]*"):
                try:
                    if (entry / "cwd").resolve() == root and (entry / "cmdline").read_bytes().endswith(b"\0leaf.py\0"):
                        candidates.append(int(entry.name))
                except (OSError, RuntimeError):
                    pass
            (pid,) = candidates
            witness = open_pidfd(pid)
            try:
                assert os.getsid(pid) == pid and pid != other.pid
                if job:
                    stopped = await registry(native).execute("process_cancel", {"process_id": job})
                    assert json.loads(stopped["output"])["status"] == "cancelled"
                elif end == "cancel":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    if end == "completion":
                        (root / "release").touch()
                    res = await task
                    assert res.get("timed_out", False) == (end == "timeout"), res
                import select

                assert select.select([witness], [], [], 2)[0]
                assert other.returncode is None and not (root / "late").exists()
            finally:
                os.close(witness)
        finally:
            other.terminate()
            await other.wait()

    asyncio.run(scenario())


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_linux_host_once_and_return_to_namespace(native, tmp_path, tier):
    reg = registry(native)
    reg.approval_tier = tier
    cards = []

    async def allow(card):
        cards.append(card)
        return "once"

    reg.set_approval_handler(allow)
    cmd = "printf x >> ../host-mark"
    result = call(reg, "execute_shell", command=cmd, unsandboxed=True)
    assert not result["error"], result
    assert len(cards) == 1 and cards[0]["choices"] == ["once", "deny"] and (tmp_path / "host-mark").read_text() == "x"
    normal = call(reg, "execute_shell", command=cmd, foreground_yield_ms=0)
    assert (tmp_path / "host-mark").read_text() == "x", normal


def test_native_linux_persistent_bash(native):
    root = Path(native.workdir)
    (root / "sub").mkdir()
    native.persistent_bash_timeout = 5

    async def scenario():
        reg = registry(native)
        try:
            r = await reg.execute("bash", {"command": "cd sub; export ASTRA_TEST_SESSION=yes"})
            assert not r["error"], r
            payload = "n" * 10240
            r = await reg.execute("bash", {"command": f"test -t 0 && printf %s '{payload}'"})
            assert not r["error"] and r["output"] == payload
            r = await reg.execute("bash", {"command": 'printf "%s | %s" "$PWD" "$ASTRA_TEST_SESSION"'})
            assert r["output"].strip() == str(root / "sub") + " | yes", r
            native.close_persistent_bash()
            r = await reg.execute("bash", {"command": 'printf "%s:%s" "$PWD" "$ASTRA_TEST_SESSION"'})
            assert r["output"].strip() == str(root) + ":", r
        finally:
            await native.close()

    asyncio.run(scenario())


def test_changed_policy_fails_before_supervised_dispatch(native):
    from agent.runtime.process_supervisor import _sandbox_from_spec

    policy = native.ensure_available()
    spec = native.supervisor_spec()
    spec["policy"]["launch_identity"] = "foreign-namespace"
    with pytest.raises(ValueError, match="changed"):
        _sandbox_from_spec({"sandbox": spec})
    assert replace(policy, system="different").digest != policy.digest


def test_notebook_uses_one_private_network_namespace(native):
    nb = pytest.importorskip("nbformat")
    root = Path(native.workdir)
    nb.write(
        nb.v4.new_notebook(
            cells=[
                nb.v4.new_code_cell(
                    "import os,socket\nprint(os.getpid(),os.readlink('/proc/self/ns/net'),os.getenv('ASTRA_P2_FAKE_CREDENTIAL'))"
                ),
                nb.v4.new_code_cell("raise AssertionError('unselected')"),
            ]
        ),
        root / "sample.ipynb",
    )
    reg = registry(native)
    r = call(
        reg,
        "notebook_execute",
        path="sample.ipynb",
        output_path="executed.ipynb",
        skip_cells=[2],
        foreground_yield_ms=0,
    )
    assert not r["error"] and r["execution"]["exit_code"] == 0, r
    copy = nb.read(root / "executed.ipynb", as_version=4)
    assert (
        "None" in copy.cells[0].outputs[0].text
        and os.readlink("/proc/self/ns/net") not in copy.cells[0].outputs[0].text
    )
    assert not copy.cells[1].outputs
    unavailable = call(reg, "notebook_execute", path="sample.ipynb", output_path="wrong.ipynb", kernel_name="untrusted")
    assert unavailable["error"] and not (root / "wrong.ipynb").exists()


@pytest.fixture
def ptc(native, monkeypatch):
    monkeypatch.delenv("RUN_CODE_ALLOW_HOST", raising=False)
    reg = registry(native)
    agent = SimpleNamespace(_sandbox=native, tools=reg)
    register_run_code_tool(reg, lambda: agent)
    return reg


def test_ptc_uses_private_namespaces_and_reaps_descendants(native, ptc, tmp_path, monkeypatch):
    import select

    from agent.sandbox import native_bwrap

    root = Path(native.workdir)
    isolated = call(ptc, "run_code", description="Inspect Native PTC isolation", code="""
import os
from pathlib import Path
try:
    Path("../ptc-outside").write_text("private tmpfs")
except OSError:
    pass
try:
    Path("/ptc-outside").write_text("unexpected")
except OSError:
    denied = True
else:
    denied = False
return [os.readlink("/proc/self/ns/net"), os.readlink("/proc/self/ns/pid"),
        os.getenv("ASTRA_P2_FAKE_CREDENTIAL"), os.getenv("HTTPS_PROXY"), denied]
""")
    assert not isolated["error"], isolated
    net, pid_ns, key, proxy, denied = json.loads(isolated["output"])
    assert net != os.readlink("/proc/self/ns/net") and pid_ns != os.readlink("/proc/self/ns/pid")
    assert key is None and proxy is None
    assert not (tmp_path / "ptc-outside").exists()
    assert denied and not Path("/ptc-outside").exists()

    async def timeout():
        monkeypatch.setenv("RUN_CODE_TIMEOUT_SECONDS", "3")
        marker = root / "ptc-child"
        source = """
import subprocess
from pathlib import Path
child = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
Path("ptc-child").touch()
await asyncio.sleep(30)
"""
        task = asyncio.create_task(ptc.execute("run_code", {"code": source, "description": "Reap a PTC child"}))
        try:
            while not marker.exists() and not task.done():
                await asyncio.sleep(0.01)
            assert marker.exists(), task.result()
            descendants = []
            for entry in Path("/proc").glob("[0-9]*"):
                try:
                    if (entry / "cwd").resolve() == root and (entry / "cmdline").read_bytes() == b"/bin/sleep\0" b"30\0":
                        descendants.append(int(entry.name))
                except (OSError, RuntimeError):
                    pass
            (pid,) = descendants
            witness = open_pidfd(pid)
            try:
                stopped = await task
                assert stopped["code"] == "run_code_timeout", stopped
                assert select.select([witness], [], [], 2)[0]
            finally:
                os.close(witness)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(timeout())
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    monkeypatch.setattr(native_bwrap, "BWRAP", str(tmp_path / "missing-bwrap"))
    blocked = call(ptc, "run_code", description="Check denied Native fallback",
                   code="from pathlib import Path\nPath('host-fallback').touch()")
    assert blocked["code"] == "sandbox_denied", blocked
    assert not (root / "host-fallback").exists()


def test_bwrap_warm_continuation_and_state_stay_in_native(native, monkeypatch):
    from test_code_continuations import verify_native_continuation

    verify_native_continuation(native, registry(native), monkeypatch)


def test_bwrap_ptc_does_not_mix_child_stderr_with_the_result(ptc):
    result = call(ptc, "run_code", description="Write synthetic child stderr", code="""
import subprocess, sys
subprocess.run([sys.executable, "-c", 'import sys; sys.stderr.write("e" * 100)'], check=True)
return "value"
""")
    assert not result["error"], result
    assert result["output"] == '"value"'


def test_bwrap_ptc_imports_workspace_modules_after_the_standard_library(native, ptc):
    markers = write_shadow_modules(Path(native.workdir))
    result = call(ptc, "run_code", description="Import a workspace helper", code=WORKSPACE_IMPORT_PROBE)
    assert not result["error"], result
    assert json.loads(result["output"]) == ["workspace", "1"]
    assert all(not marker.exists() for marker in markers)


def test_replacing_admitted_root_or_losing_launcher_never_dispatches(native, tmp_path, monkeypatch):
    from agent.sandbox import native_bwrap

    native.ensure_available()
    root = Path(native.workdir)
    protected = root / "AGENTS.md"
    protected.write_text("existing")
    reg = registry(native)
    before = []

    async def changed(card):
        before.append(card)
        root.rename(tmp_path / "original")
        root.mkdir()
        return "once"

    reg.set_approval_handler(changed)
    result = call(reg, "execute_shell", command="printf new > AGENTS.md", unsandboxed=True)
    assert result["error"] and len(before) == 1
    assert (tmp_path / "original" / "AGENTS.md").read_text() == "existing" and not (root / "AGENTS.md").exists()
    monkeypatch.setattr(native_bwrap, "BWRAP", str(tmp_path / "absent-bwrap"))
    with pytest.raises(ValueError, match="Native unavailable"):
        native.ensure_available()
    assert call(reg, "execute_shell", command="touch marker")["error"] and not (root / "marker").exists()


def test_explicit_masks_are_read_only_on_every_call_and_new_names_use_file_guards(native, monkeypatch):
    root = Path(native.workdir)
    (root / "nested").mkdir()
    (root / "project.sh").write_text("printf toolchain")
    reg = registry(native)
    assert "toolchain" in call(reg, "execute_shell", command="bash ./project.sh")["output"]
    calls = []

    async def deny(card):
        calls.append(card)
        return "deny"

    reg.set_approval_handler(deny)
    r = call(reg, "execute_shell", command="printf fixture > nested/AGENTS.override.md")
    assert r["error"] and len(calls) == 1 and not (root / "nested/AGENTS.override.md").exists()
    path = root / ".agents" / "rules"
    path.mkdir(parents=True)
    policy = native.ensure_available()
    from agent.sandbox import native_bwrap, native_linux

    with native_bwrap.invocation(native_linux.request_for(policy)) as (argv, fds, python, _):
        r = subprocess.run(
            [*argv, python, "-I", "-c", "from pathlib import Path;Path('.agents/rules/new.md').touch()"],
            pass_fds=fds,
            cwd="/",
            env={},
            capture_output=True,
        )
    assert r.returncode and not (path / "new.md").exists()


def test_same_spelling_private_tmp_never_supplies_a_host_script(native, tmp_path):
    outside = tmp_path / "outside-fixture.sh"
    outside.write_text("printf fixture-private-host-only")
    result = call(registry(native), "execute_shell", command="bash ../outside-fixture.sh", foreground_yield_ms=0)
    assert "fixture-private-host-only" not in repr(result)
    assert result["error"] or result["execution"]["exit_code"] != 0, result


def test_portable_guest_preflight_checks_real_mount_and_selected_script(native, tmp_path):
    from agent.runtime import host_execution, mount_guest
    from agent.runtime.mounted_execution import guest_request
    from agent.sandbox import native_linux
    from agent.sandbox.capabilities import NativeWorkspaceMount

    root = Path(native.workdir)
    nested = root / "authorized child"
    nested.mkdir()
    Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(
        json.dumps({"native_sandbox": {"extra_writable_paths": [str(nested)]}})
    )
    source = root / "local fixture.sh"
    source.write_text("printf confirmation")
    (root / "AGENTS.md").write_text("protected")
    policy = native.ensure_available()
    mount = NativeWorkspaceMount(str(root), str(root), others=((str(nested), str(nested)),))
    context = host_execution.HostContext(
        str(root),
        str(root),
        "bash",
        mount=mount,
        native_policy=policy.digest,
        native_platform="wsl2-bwrap",
        private_reads=policy.private,
    )
    plan = host_execution.inspect_host("shell", "bash './local fixture.sh'", context, None)
    packet = {"worker": Path(mount_guest.__file__).read_text(), "checks": guest_request(plan)}
    assert plan.executable is not None and packet["checks"]["scripts"]

    def execute():
        return asyncio.run(native_linux.run(native, policy, "shell", plan.executable, None, guard=packet))

    status, out, err, _ = execute()
    assert status == 0 and out == b"confirmation", (out, err)
    source.write_text("printf changed")
    status, out, _, _ = execute()
    assert status != 0 and b"changed" not in out


def test_real_linux_toolchain_and_read_only_runtime(native):
    root = Path(native.workdir)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    target = root / "data.txt"
    target.write_text("first\n")
    for args in (
        ["add", "data.txt"],
        ["-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "initial"],
    ):
        subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)
    target.write_text("second\n")
    (root / "test_build.py").write_text(
        "from pathlib import Path\n\ndef test_build():\n    assert Path('data.txt').read_text()=='second\\n'\n"
    )
    reg = registry(native)

    async def unexpected(card):
        pytest.fail("unexpected routine development approval")

    reg.set_approval_handler(unexpected)
    for command, witness in (
        ("python3 -m pytest -q test_build.py", "1 passed"),
        ("git status --short", " M data.txt"),
        ("git diff -- data.txt", "+second"),
        ("python3 -m py_compile test_build.py", "exit code 0"),
    ):
        result = call(reg, "execute_shell", command=command)
        assert not result["error"] and result["execution"]["exit_code"] == 0 and witness in result["output"], result


def test_controller_eof_after_abrupt_owner_exit_reaps_the_isolated_job(native):
    root = Path(native.workdir)
    leaf = root / "orphan.py"
    leaf.write_text(
        "from pathlib import Path\nimport time\nPath('ready').touch()\ntime.sleep(22)\nPath('late').touch()"
    )
    runner = """import asyncio,os,sys
from pathlib import Path
from agent.sandbox.native import NativeSandbox
async def main():
 s=NativeSandbox(workdir=sys.argv[1],control=Path(sys.argv[2]))
 program="import subprocess,sys,time\\nsubprocess.run([sys.executable,'orphan.py'],start_new_session=True)"
 task=asyncio.create_task(s.execute_python(program))
 while not Path(sys.argv[1],'ready').exists():
  if task.done(): raise RuntimeError(task.result())
  await asyncio.sleep(.02)
 print('ready',flush=True)
 await asyncio.to_thread(sys.stdin.buffer.read,1)
 os._exit(37)
asyncio.run(main())"""
    import select

    with subprocess.Popen(
        [sys.executable, "-c", runner, str(root), str(native._control)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as parent:
        try:
            assert select.select([parent.stdout], [], [], 12)[0] and parent.stdout.readline().strip() == b"ready"
            witness = None
            for path in Path("/proc").glob("[0-9]*"):
                try:
                    if (path / "cwd").resolve() == root and (path / "cmdline").read_bytes().endswith(b"\0orphan.py\0"):
                        witness = open_pidfd(int(path.name))
                        break
                except (OSError, RuntimeError):
                    pass
            assert witness is not None
            try:
                parent.stdin.write(b"x")
                parent.stdin.flush()
                assert parent.wait(timeout=4) == 37 and select.select([witness], [], [], 6)[0]
                assert not (root / "late").exists()
            finally:
                os.close(witness)
        finally:
            if parent.poll() is None:
                parent.kill()


def test_registered_delegate_worktree_limits_linux_writes_to_that_checkout(native, tmp_path):
    from agent.runtime.tools.delegate import _create_detached_worktree, _create_worker_worktree_registry
    from agent.runtime.tools.files import register_file_tools

    root = Path(native.workdir)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "base.txt").write_text("parent")
    for args in (
        ["add", "base.txt"],
        ["-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "initial"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    shared = registry(native)
    register_file_tools(shared, workdir=str(root))
    tree = _create_detached_worktree(native, "worker")
    worker = _create_worker_worktree_registry(shared, native, tree)
    result = call(worker, "execute_shell", command="pwd; printf independent > base.txt")
    assert not result["error"] and str(tree) in result["output"], result
    assert (tree / "base.txt").read_text() == "independent" and (root / "base.txt").read_text() == "parent"
