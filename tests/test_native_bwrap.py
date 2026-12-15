"""Real Linux Native admission and execution. All writes and network endpoints are fixture-owned."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

import pytest

from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox
from agent.sandbox.native_bwrap import open_pidfd
from agent.sandbox.router import SandboxRouter

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="real Linux kernel and bubblewrap required")


@pytest.fixture
def native(tmp_path, monkeypatch):
    from agent.sandbox.native_bwrap import BWRAP
    from agent.sandbox.native_control import control_directory

    if not Path(BWRAP).exists() or os.geteuid() == 0:
        if os.getenv("ASTRA_REQUIRE_BWRAP_TESTS") == "1":
            pytest.fail("Acceptance requires an installed bwrap and an unprivileged account")
        pytest.skip("requires unprivileged bubblewrap")
    work = tmp_path / "workspace with spaces"
    work.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    control_directory.cache_clear()
    state = work / "relocated-state"
    state.mkdir()
    monkeypatch.setenv("ASTRA_HOME", str(state))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(state / "settings.json"))
    monkeypatch.setenv("ASTRA_APPROVAL_DB", str(state / "approval.db"))
    monkeypatch.setenv("AGENT_FILESYSTEM_CONFIG", str(state / "filesystem.json"))
    monkeypatch.setenv("ASTRA_ENV_FILE", str(work / "fixture.env"))
    monkeypatch.setenv("ASTRA_FIXTURE_SECRET", "fixture-value-only")
    monkeypatch.setenv("HTTPS_PROXY", "fixture-proxy-only")
    try:
        yield NativeSandbox(workdir=work)
    finally:
        control_directory.cache_clear()


def registry(backend):
    tools = ToolRegistry()
    register_code_tools(tools, backend)
    return tools


def call(tools, name, **kwargs):
    return asyncio.run(tools.execute(name, kwargs))


def test_changed_mounts_invalidate_saved_launch_and_workspace(native):
    from agent.runtime.process_supervisor import _sandbox_from_spec

    root = Path(native.workdir)
    pending = _sandbox_from_spec({"sandbox": native.supervisor_spec()})
    (root / ".env").write_text("fixture-only")
    with pytest.raises(ValueError, match="policy changed"):
        asyncio.run(pending.execute_shell("touch marker"))
    assert not (root / "marker").exists()
    result = asyncio.run(native.execute_python("print(open('.env').read())"))
    assert result["exit_code"] == 0 and not result["output"].strip(), result
    root.rename(root.with_name("previous"))
    root.mkdir()
    with pytest.raises(ValueError, match="identity changed"):
        asyncio.run(native.execute_shell("touch marker"))
    assert not (root / "marker").exists()


def test_real_selection_workspace_tools_and_relocated_private_files(native, tmp_path):
    from agent.cli.sandbox_preferences import execute_sandbox_command

    root = Path(native.workdir)
    settings = Path(os.environ["AGENT_SETTINGS_PATH"])
    settings.write_text(json.dumps({"tone": "green"}))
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
assert not os.environ.get('ASTRA_FIXTURE_SECRET') and not os.environ.get('HTTPS_PROXY')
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
    assert not error and "bubblewrap" in status and "private loopback" in status, (status, error)
    assert json.loads(settings.read_text())["tone"] == "green"
    reg = registry(router)
    for name, args in (
        ("execute_shell", {"command": "git status --short"}),
        ("execute_python", {"code": "from pathlib import Path; Path('built').write_text('yes')"}),
    ):
        result = call(reg, name, **args)
        assert not result["error"] and result["execution"]["exit_code"] == 0, result
    # Direct execution of a normal build script still has the kernel protections.
    from agent.sandbox import native_bwrap, native_linux

    with native_bwrap.invocation(native_linux.request_for(native.ensure_available())) as (argv, fds, python):
        kernel_run = subprocess.run(
            [*argv, python, "build.py", "../outside", "nested/AGENTS.md", "linked-rules", ".git/config"],
            pass_fds=fds,
            capture_output=True,
            env={},
            timeout=10,
        )
        assert kernel_run.returncode == 0, kernel_run.stderr
    assert (root / "result").read_text() == "done" and (root / "built").read_text() == "yes"
    assert (
        outside.read_text() == "unchanged"
        and guidance.read_text() == "keep rules"
        and git_config.read_bytes() == repo_bytes
    )
    assert source.read_text() == "private-fixture"


def test_namespace_loopback_host_listeners_and_no_host_ipc(native):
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
 s=NativeSandbox(workdir=sys.argv[1])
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
        [sys.executable, "-c", runner, str(root)],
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
