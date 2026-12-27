"""Native Phase 1 acceptance through real Seatbelt, isolated settings and benign fixtures."""

import asyncio
import contextlib
from dataclasses import replace
import errno
import json
import os
from pathlib import Path
import re
import select
import shlex
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import pytest

from agent.cli.sandbox_preferences import execute_sandbox_command, resolve_startup_sandbox_mode
from agent.runtime import shell_parse
from agent.runtime.code_mode import register_run_code_tool
from agent.runtime.paths import DESKTOP_WORKSPACES_MARKER
from agent.runtime.process_supervisor import _sandbox_from_spec
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.delegate import register_delegate_tools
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
    private = tmp_path / "private-control"
    private.mkdir(mode=0o700)
    home = root / "relocated" / "state"
    home.mkdir(parents=True)
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(home / "settings.json"))
    monkeypatch.setenv("ASTRA_APPROVAL_DB", str(home / "approval.db"))
    monkeypatch.setenv("AGENT_FILESYSTEM_CONFIG", str(home / "filesystem.json"))
    monkeypatch.setenv("ASTRA_ENV_FILE", str(root / "credentials"))
    monkeypatch.setenv("AGENT_MCP_CONFIG", str(root / "custom-mcp.json"))
    monkeypatch.setenv("ASTRA_API_PORT", "18901")
    monkeypatch.setattr("agent.sandbox.native.control_directory", lambda: private)
    return NativeSandbox(workdir=str(root), control=private)


def registry_for(backend):
    registry = ToolRegistry()
    register_code_tools(registry, backend)
    return registry


def execute(registry, tool, args):
    return asyncio.run(registry.execute(tool, args))


def raw(policy, program, probe_ports=None, args=()):
    with scratch_directory(policy) as scratch:
        rules = profile(policy, scratch) if probe_ports is None else profile(policy, scratch, probe_ports=probe_ports)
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


def test_personal_workspace_and_project_keep_private_state_out_of_native(native):
    from agent.cli.data_commands import prepare_personal_workspace

    state = Path(os.environ["ASTRA_HOME"])
    legacy = state / "personal"
    legacy.mkdir()
    (legacy / "note.txt").write_text("legacy note")
    personal = prepare_personal_workspace()
    secrets = [state / name for name in ("settings.json", "connections/model.json", "sessions/index.db", ".env")]
    for path in secrets:
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}")
    personal_notes = personal / "note.txt"
    assert personal_notes.read_text() == "legacy note"
    for path, sandbox in ((personal, NativeSandbox(workdir=personal)), (Path(native.workdir), native)):
        policy = sandbox.ensure_available()
        denied = [*secrets, legacy / "note.txt"]
        if path != personal:
            denied.append(personal_notes)
        result = raw(policy, """
from pathlib import Path
import sys
for name in sys.argv[1:]:
    for mode in ("rb", "r+b"):
        try:
            open(name, mode).close()
        except PermissionError:
            continue
        raise RuntimeError(f"unexpected access: {name} {mode}")
Path("native-output.txt").write_text("writable")
""", args=tuple(map(str, denied)))
        assert result.returncode == 0, result.stderr
        assert (path / "native-output.txt").read_text() == "writable"


def test_switch_restore_fail_closed_and_save_errors(native, monkeypatch):
    settings = Path(os.environ["AGENT_SETTINGS_PATH"])
    settings.write_text('{"colour":"green"}')
    router = SandboxRouter(
        LocalSandbox(workdir=native.workdir), local_factory=LocalSandbox, docker_factory=DockerSandbox
    )
    text, error = execute_sandbox_command(router, ["native"])
    assert not error and "Seatbelt" in text and "18901" in text and router.mode == "native"
    assert json.loads(settings.read_text()) == {"colour": "green", "sandbox_mode": "native"}
    assert resolve_startup_sandbox_mode("auto") == "native"
    caps = router.capabilities
    assert (
        caps.isolates_host_os
        and caps.mounts_host_workspace
        and not caps.allows_network
        and not caps.allows_host_localhost
    )
    calls = []

    def no_fallback():
        calls.append("unexpected factory")
        raise AssertionError

    def restore():
        return asyncio.run(
            SandboxRouter.from_startup_mode(
                "native",
                timeout=10,
                workdir=native.workdir,
                local_factory=no_fallback,
                docker_factory=no_fallback,
                warn=lambda _: None,
            )
        )

    assert asyncio.run(restore().execute_shell("pwd"))["exit_code"] == 0
    monkeypatch.setenv("ASTRA_API_PORT", "invalid")
    disabled = restore()
    assert disabled.mode == "native" and "unavailable" in execute_sandbox_command(disabled, ["status"])[0]
    record = execute(registry_for(disabled), "execute_python", {"code": "print(7)"})
    assert record["error"] and not calls
    router.switch("off")
    assert execute_sandbox_command(router, ["native"])[1] and router.mode == "local"
    monkeypatch.setenv("ASTRA_API_PORT", "8900")

    def fail_save(_):
        raise OSError("read-only fixture settings")

    monkeypatch.setattr("agent.cli.sandbox_preferences.save_selected_sandbox_mode", fail_save)
    assert "not saved" in execute_sandbox_command(router, ["native"])[1]
    assert router.mode == "native"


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


def test_supervisor_reports_changed_inputs_before_running_command(native, monkeypatch):
    from agent.runtime.tools.processes import ProcessManager

    start = ProcessManager.start_supervised

    async def change_port(manager, spec, **kwargs):
        # The parent has prepared its launch record. The supervisor will see a new port.
        monkeypatch.setenv("ASTRA_API_PORT", "19387")
        return await start(manager, spec, **kwargs)

    monkeypatch.setattr(ProcessManager, "start_supervised", change_port)
    result = execute(registry_for(native), "execute_shell", {"command": "printf x > receipt.txt"})
    assert result["execution"]["exit_code"] == -1
    assert not (Path(native.workdir) / "receipt.txt").exists()
    assert "Native policy inputs changed before launch" in result["error"]
    assert "restart the backend" in result["error"]
    assert "runtime_diagnostics" in result["error"]
    assert "unsandboxed" not in result["error"]


@pytest.mark.parametrize(("command", "stderr", "section"), [
    ("/bin/ps -p 1", b"Operation not permitted", "startup"),
    ("pgrep -x missing", b"Cannot get process list", "startup"),
    ("ps aux | grep astra", b"Operation not permitted", "startup"),
    ("pgrep -x missing | head -5", b"Cannot get process list", "startup"),
    ("ps -p 1; cat private.txt", b"Permission denied", "sandbox"),
    ("echo pgrep", b"pgrep: Operation not permitted", "sandbox"),
])
def test_native_failure_points_to_the_relevant_diagnostic(native, monkeypatch, command, stderr, section):
    async def fail(*args, **kwargs):
        return 1, b"", stderr, False

    monkeypatch.setattr("agent.sandbox.native.run_owned_job", fail)
    result = execute(registry_for(native), "execute_shell", {"command": command, "foreground_yield_ms": 0})
    assert result["execution"]["exit_code"] == 1
    assert stderr.decode() in result["error"]
    assert "runtime_diagnostics" in result["error"] and f'section="{section}"' in result["error"]
    assert "unsandboxed" not in result["error"]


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
        extra / "CLAUDE.md",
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
                    [str(extra / "ok"), str(root / "ok")],
                    str(nested),
                ]
            ),
        ),
    )
    assert result.returncode == 0, result.stderr
    assert outside.read_text() == "preserve" and (nested / "real.txt").read_text() == "guidance"


@contextlib.contextmanager
def _network_listeners():
    # Only an address of this Mac with a listener owned by this test is used for external-route coverage.
    interface_ips = subprocess.check_output(["/sbin/ifconfig"], text=True)
    target = next(
        addr for addr in re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)", interface_ips) if not addr.startswith("127.")
    )
    with contextlib.ExitStack() as stack:
        listeners = {}
        for label, host, port in [
            ("loopback-v4", "127.0.0.1", 0),
            ("loopback-v6", "::1", 0),
            ("interface", target, 0),
            ("8900-v4", "127.0.0.1", 8900),
            ("8900-v6", "::1", 8900),
            ("18901-v4", "127.0.0.1", 18901),
            ("18901-v6", "::1", 18901),
        ]:
            sock = stack.enter_context(socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET))
            if ":" in host:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            sock.listen()
            listeners[label] = sock
        yield listeners


def _connection_codes(policy, listeners, *, probe_ports=None):
    endpoints = [sock.getsockname()[:2] for sock in listeners.values()]
    program = """
import json, socket, sys
codes=[]
for host,port in json.loads(sys.argv[1]):
    with socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET) as sock:
        sock.settimeout(1)
        codes.append(sock.connect_ex((host,port)))
print(json.dumps(codes))
"""
    result = raw(policy, program, probe_ports=probe_ports, args=(json.dumps(endpoints),))
    assert result.returncode == 0, result.stderr
    return dict(zip(listeners, json.loads(result.stdout), strict=True))


def _assert_no_connections(listeners):
    ready = select.select(listeners.values(), [], [], 0)[0]
    pending = [label for label, sock in listeners.items() if sock in ready]
    assert not pending


def test_real_loopback_and_nonloopback_network_matrix(native, monkeypatch):
    policy = native.ensure_available()
    with _network_listeners() as listeners:
        assert not native.capabilities.allows_host_localhost and policy.network_reason
        for use in (None, ()):
            codes = _connection_codes(policy, listeners, probe_ports=use)
            assert all(code in {errno.EACCES, errno.EPERM} for code in codes.values()), f"{use=}, {codes=}"
            _assert_no_connections(listeners)
        loopback = listeners["loopback-v4"]
        monkeypatch.setenv("ASTRA_API_PORT", str(loopback.getsockname()[1]))
        changed = native.ensure_available()
        assert changed.digest != policy.digest
        codes = _connection_codes(changed, {"loopback-v4": loopback})
        assert codes["loopback-v4"] in {errno.EACCES, errno.EPERM}, codes
        _assert_no_connections(listeners)


def test_probe_only_localhost_candidate_excludes_management_ports(native):
    policy = native.ensure_available()
    with _network_listeners() as listeners, socket.socket() as unrelated:
        # Include the protected endpoints in the request to exercise the policy exclusions.
        ports = tuple(sock.getsockname()[1] for sock in listeners.values())
        unrelated.bind(("127.0.0.1", 0))
        unrelated.listen()
        listeners["unrequested"] = unrelated
        codes = _connection_codes(policy, listeners, probe_ports=ports)
        # The non-loopback interface result is diagnostic. Only the probe uses this profile.
        assert codes["loopback-v4"] == codes["loopback-v6"] == 0, f"{codes=}"
        for label in ("8900-v4", "8900-v6", "18901-v4", "18901-v6", "unrequested"):
            assert codes[label] in {errno.EPERM, errno.EACCES}, f"{codes=}"


def test_loopback_denied_for_python_and_child_processes(native):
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


def test_native_rules_compile_c_with_system_headers(native):
    if not Path("/Library/Developer/CommandLineTools/usr/bin/cc").is_file():
        pytest.skip("Command Line Tools not installed")
    (Path(native.workdir) / "hello.c").write_text('#include <stdio.h>\nint main(void) { puts("compiled"); }\n')
    result = asyncio.run(native.execute_shell("cc hello.c -o hello && ./hello"))
    assert result["exit_code"] == 0 and result["output"].strip() == "compiled", result


@pytest.mark.parametrize("program", [
    """from concurrent.futures import ProcessPoolExecutor
def square(x):
    return x*x
if __name__ == "__main__":
    with ProcessPoolExecutor(2) as pool:
        print(sum(pool.map(square, [3, 4])))
""",
    """from multiprocessing import Manager, Process
def fill(shared):
    shared["answer"] = 25
if __name__ == "__main__":
    with Manager() as manager:
        shared = manager.dict()
        child = Process(target=fill, args=(shared,))
        child.start()
        child.join(5)
        assert child.exitcode == 0
        print(shared["answer"])
""",
], ids=["pool", "manager"])
def test_native_rules_multiprocessing(native, program):
    (Path(native.workdir) / "parallel.py").write_text(program)
    result = asyncio.run(native.execute_shell("python3 parallel.py"))
    assert result["exit_code"] == 0 and result["output"].strip() == "25", result


def test_native_rules_local_socket(native):
    result = raw(native.ensure_available(), """
import os, socket
path = os.path.join(os.environ["TMPDIR"], "s"*31)
with socket.socket(socket.AF_UNIX) as server, socket.socket(socket.AF_UNIX) as client:
    server.settimeout(2)
    client.settimeout(2)
    server.bind(path)
    server.listen()
    client.connect(path)
    with server.accept()[0] as peer:
        peer.sendall(b"ok")
    assert client.recv(2) == b"ok"
""")
    assert result.returncode == 0, result.stderr


def test_native_rules_port_and_project_listing(native):
    (Path(native.workdir) / ".env").write_text("FAKE_KEY=fixture\n")
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        owner = asyncio.run(native.execute_shell(f"lsof -nP -t -iTCP:{port} -sTCP:LISTEN"))
        assert str(os.getpid()) in owner["output"].splitlines(), owner
    # The listing alone would also work with the file's metadata denied; naming the file would not.
    files = asyncio.run(native.execute_shell("ls -la && ls -l .env"))
    assert files["exit_code"] == 0 and sum(row.endswith(" .env") for row in files["output"].splitlines()) == 2, files


def test_native_rules_private_key_metadata(native, tmp_path, monkeypatch):
    home = tmp_path / "fake-home"
    key = home / ".ssh" / "id_ed25519"
    key.parent.mkdir(parents=True)
    key.write_text("fixture")
    monkeypatch.setenv("HOME", str(home))
    policy = native.ensure_available()
    assert str(key.parent) in policy.private
    result = raw(policy, """
import os, sys
try:
    os.stat(sys.argv[1])
except PermissionError:
    pass
else:
    raise AssertionError("private key metadata visible")
""", args=(str(key),))
    assert result.returncode == 0, result.stderr


def test_native_rules_no_outside_socket_or_project_listener(native):
    policy = native.ensure_available()
    with tempfile.TemporaryDirectory(dir="/private/tmp") as directory, socket.socket(socket.AF_UNIX) as server:
        path = Path(directory) / "socket"
        server.bind(str(path))
        server.listen()
        work = Path(native.workdir)
        (work / "linked-file").symlink_to(path)
        (work / "linked-dir").symlink_to(path.parent)
        result = raw(policy, """
import socket, sys
for target in (sys.argv[1], "linked-file", "linked-dir/socket"):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(2)
        try:
            s.connect(target)
        except PermissionError:
            continue
        raise AssertionError(target)
with socket.socket(socket.AF_UNIX) as s:
    try:
        s.bind("project.sock")
    except PermissionError:
        pass
    else:
        raise AssertionError("listener in workspace")
""", args=(str(path),))
        assert result.returncode == 0, result.stderr


def test_native_rules_proxy_socket_only(native):
    policy = native.ensure_available()
    with scratch_directory(policy) as scratch, socket.socket(socket.AF_UNIX) as proxy, socket.socket(socket.AF_UNIX) as other:
        endpoint = scratch / "api.sock"
        proxy.bind(str(endpoint))
        proxy.listen()
        other.bind(str(scratch / "other.sock"))
        other.listen()
        rules = profile(policy, scratch, proxy_socket=endpoint)
        program = """
import os, socket
def path(name):
    return os.path.join(os.environ["TMPDIR"], name)
with socket.socket(socket.AF_UNIX) as client:
    client.connect(path("api.sock"))
for method, name in [("bind", "new.sock"), ("connect", "other.sock")]:
    with socket.socket(socket.AF_UNIX) as s:
        try:
            getattr(s, method)(path(name))
        except PermissionError:
            continue
        raise AssertionError(method)
"""
        result = subprocess.run([LAUNCHER, "-p", rules, sys.executable, "-I", "-c", program],
                                env=child_environment(scratch, Path(native.workdir)), cwd=native.workdir,
                                timeout=10, capture_output=True)
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("prefix", ["loky-", "mp-", "other-"])
def test_native_rules_semaphores(native, prefix):
    import _multiprocessing

    name = "/" + prefix + os.urandom(6).hex()
    held = _multiprocessing.SemLock(1, 1, 5, name, False)
    try:
        result = raw(native.ensure_available(), """
import _multiprocessing as m, sys
try:
    sem = m.SemLock._rebuild(0, 1, 5, sys.argv[1])
except PermissionError:
    print("denied")
else:
    print("opened")
""", args=(name,))
        assert held.name == name
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == ("denied" if prefix == "other-" else "opened")
    finally:
        _multiprocessing.sem_unlink(name)


def test_native_rules_signals_stay_in_job(native):
    policy = native.ensure_available()
    with contextlib.ExitStack() as stack:
        scratch = stack.enter_context(scratch_directory(policy))
        peers = []
        for launcher in ([], [LAUNCHER, "-p", profile(policy, scratch)]):
            p = stack.enter_context(subprocess.Popen(
                [*launcher, sys.executable, "-I", "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
                cwd=policy.workspace, env=child_environment(scratch, Path(policy.workspace)),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            ))
            assert select.select([p.stdout], [], [], 5)[0] and p.stdout.readline() == b"ready\n"
            peers.append(p)
        result = raw(policy, """
import os, sys
for pid in sys.argv[1:]:
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        continue
    raise AssertionError("external signal allowed")
""", args=tuple(str(p.pid) for p in peers))
        assert result.returncode == 0, result.stderr
        assert all(p.poll() is None for p in peers)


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


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_registered_guards_and_direct_boundary(native, monkeypatch, tier):
    root = Path(native.workdir)
    target = root / "AGENTS.md"
    target.write_text("original")
    registry = registry_for(native)
    registry.approval_tier = tier
    cards = []
    decision = "deny"

    async def answer(card):
        cards.append(card)
        return decision

    registry.set_approval_handler(answer)

    def shell(command):
        return execute(registry, "execute_shell", {"command": command, "foreground_yield_ms": 0})

    def python(code):
        return execute(registry, "execute_python", {"code": code, "foreground_yield_ms": 0})

    assert "ordinary" in shell("printf ordinary")["output"] and not cards
    assert "1729" in python("print(1729)")["output"] and not cards
    for fn, source in (
        (shell, "printf new > AGENTS.md"),
        (python, "open('AGENTS.md','w').write('new')"),
        (shell, "printf 'word\u200b'"),
    ):
        assert fn(source)["code"] == "approval_denied"
        assert cards[-1]["human_only"] and cards[-1]["choices"] == ["once", "deny"]
    decision = "once"
    result = python("open('AGENTS.md','w').write('new')")
    assert result.get("error") or result["execution"]["exit_code"] != 0
    assert target.read_text() == "original"
    decision = "deny"
    # This fixture puts ASTRA_HOME inside the main workspace; keep the bulk-Git fixture separate.
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "edit").write_text("local")
    bulk = shell("git -C repo reset --hard HEAD")
    assert bulk["code"] == "approval_denied", bulk
    assert cards[-1]["human_only"]
    with pytest.raises(Exception, match="one-time human approval"):
        asyncio.run(native.execute_shell("printf new > AGENTS.md"))
    total = len(cards)

    # A recording dispatch boundary is installed before exercising the catastrophic input.
    def forbidden(*_, **__):
        pytest.fail("hard refusal reached a user execution boundary")

    monkeypatch.setattr(native, "execute_shell_stream", forbidden)
    assert shell("rm -rf .")["error"] and len(cards) == total and target.read_text() == "original"
    with monkeypatch.context() as m:
        m.setattr(shell_parse, "HARD_LIMITS", replace(shell_parse.HARD_LIMITS, max_steps=4))
        assert shell("printf ordinary")["code"] == "shell_hardline_incomplete" and len(cards) == total
    monkeypatch.setattr(shell_parse, "REVIEW_LIMITS", replace(shell_parse.REVIEW_LIMITS, max_steps=4))
    assert shell("printf ordinary")["code"] == "approval_denied" and cards[-1]["kind"] == "shell_review_budget"
    registry.set_approval_handler(None)
    assert shell("printf ordinary")["code"] == "approval_required"
    assert not registry.approved_permission_scopes


def test_native_persistent_bash_transports_long_input(native):
    native.persistent_bash_timeout = 5
    registry = registry_for(native)

    async def scenario():
        try:
            payload = "n" * 10240
            out = await registry.execute("bash", {"command": f"export LONG_VALUE='{payload}'; printf %s \"$LONG_VALUE\""})
            assert not out["error"] and out["output"] == payload
            out = await registry.execute("bash", {"command": 'test -t 0 && printf %s "${#LONG_VALUE}"'})
            assert not out["error"] and out["output"] == "10240"
        finally:
            await native.close()

    asyncio.run(scenario())


def test_unsupported_elevation_entries_before_side_effects(native, monkeypatch):
    registry = registry_for(native)
    agent = SimpleNamespace(_sandbox=native, tools=registry)
    register_run_code_tool(registry, lambda: agent)
    register_delegate_tools(registry, llm_getter=lambda: pytest.fail("delegate launched"), sandbox=native)
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    for tool, args in [
        ("execute_shell", {"command": "pwd", "unsandboxed": True}),
        ("bash", {"command": "pwd", "unsandboxed": True}),
        ("notebook_execute", {"path": "absent.ipynb", "output_path": "unexpected.ipynb", "unsandboxed": True}),
        ("run_code", {"code": "from pathlib import Path\nPath('elevated-ptc').touch()",
                      "description": "fixture", "unsandboxed": True}),
        ("delegate_task", {"goal": "fixture", "isolation": "worktree", "unsandboxed": True}),
    ]:
        result = execute(registry, tool, args)
        assert result["error"], (tool, result)
        if tool == "run_code":
            assert result["code"] == "invalid_arguments" and "unsandboxed" in result["error"]
        if tool == "execute_shell":
            assert result["code"] == "approval_required"
    root = Path(native.workdir)
    assert not (root / "unexpected.ipynb").exists() and not (root / "elevated-ptc").exists()
    assert native._persistent_bash_shell is None
    monkeypatch.setenv("FAKE_NATIVE_PTC_SECRET", "synthetic")
    result = execute(registry, "run_code", {
        "code": "import os\nreturn [os.getenv('FAKE_NATIVE_PTC_SECRET'), 88]",
        "description": "Inspect isolated PTC environment",
    })
    assert not result["error"] and json.loads(result["output"]) == [None, 88], result


def test_unknown_supervisor_spec_fails_closed():
    for config in ({}, {"type": "future"}):
        with pytest.raises(ValueError, match="sandbox type"):
            _sandbox_from_spec({"sandbox": config})


def test_bound_router_switch_and_changed_policy(native, tmp_path):
    router = SandboxRouter(
        native, local_factory=lambda: LocalSandbox(workdir=native.workdir), docker_factory=DockerSandbox
    )
    registry = registry_for(router)
    secret = Path(os.environ["ASTRA_ENV_FILE"])
    secret.write_text("fixture")
    changed_config = False
    calls = []

    async def answer(card):
        calls.append(card)
        router.switch("off")
        if changed_config:
            extra = tmp_path / "additional"
            extra.mkdir()
            Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(
                json.dumps({"native_sandbox": {"extra_writable_paths": [str(extra)]}})
            )
        return "once"

    registry.set_approval_handler(answer)
    # The only behavior visible after switching is the bound child's isolated HOME.
    code = "import os\nprint(os.environ['HOME'])\n# label\u200b"
    first = execute(registry, "execute_python", {"code": code, "foreground_yield_ms": 0})
    assert first["execution"]["exit_code"] == 0 and Path(first["output"].strip()).name.startswith("astra-")
    assert router.mode == "local"
    changed_config = True
    router.switch("native")
    second = execute(registry, "execute_python", {"code": code, "foreground_yield_ms": 0})
    assert second["error"] and len(calls) == 2 and not registry.approved_permission_scopes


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
    native_child = NativeSandbox(workdir=child, control=native._control)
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
    spec["policy"]["ports"] = []
    with pytest.raises(ValueError, match="policy changed"):
        _sandbox_from_spec({"sandbox": spec})


def test_native_api_uses_saved_selection(native, monkeypatch):
    from agent.cli import api_server

    Path(os.environ["AGENT_SETTINGS_PATH"]).write_text('{"sandbox_mode":"native"}')
    router = asyncio.run(api_server._execution_sandbox(native.workdir))
    try:
        assert isinstance(router.current, NativeSandbox)
        registry = registry_for(router.current)
        assert execute(registry, "execute_shell", {"command": "pwd"})["execution"]["exit_code"] == 0
        monkeypatch.setenv("ASTRA_API_PORT", "unavailable")
        assert execute(registry, "execute_shell", {"command": "touch api-marker"})["error"]
        assert not (Path(native.workdir) / "api-marker").exists()
    finally:
        asyncio.run(router.close())


def test_native_timeout_and_supervisor_cancellation(native):
    import time

    root = Path(native.workdir)
    (root / "child.py").write_text(
        "import time\nfrom pathlib import Path\nPath('child-started').touch()\ntime.sleep(3)\nPath('child-finished').touch()\n"
    )
    native.timeout = 0.3
    timed = asyncio.run(native.execute_shell("/bin/sleep 4"))
    assert timed["timed_out"] and timed["exit_code"] == -1
    registry = registry_for(native)
    result = execute(
        registry,
        "execute_python",
        {"code": "import subprocess,sys\nsubprocess.run([sys.executable, 'child.py'], check=True)", "background": True},
    )
    uid = json.loads(result["output"])["process_id"]
    deadline = time.monotonic() + 6
    while not (root / "child-started").exists() and time.monotonic() < deadline:
        time.sleep(0.03)
    assert (root / "child-started").exists()
    fresh = registry_for(native)
    execute(fresh, "process_cancel", {"process_id": uid})
    terminal = json.loads(execute(fresh, "process_poll", {"process_id": uid, "wait_ms": 5000})["output"])
    assert terminal["status"] == "cancelled", terminal
    time.sleep(3)
    assert not (root / "child-finished").exists()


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


def test_extra_root_bulk_guard(native, tmp_path, monkeypatch):
    extra = tmp_path / "shared"
    group = extra / "discard"
    group.mkdir(parents=True)
    for name in ("one", "two"):
        (group / name).write_text("preserve")
    Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(
        json.dumps({"native_sandbox": {"extra_writable_paths": [str(extra)]}})
    )
    registry = registry_for(native)
    cards = []

    async def refuse(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(refuse)

    def forbidden(*args, **kwargs):
        pytest.fail("A rejected request reached the Native launcher")

    monkeypatch.setattr(native, "execute_python_stream", forbidden)
    for path, expected in ((group, "approval_denied"), (extra, "shell_hardline_denied")):
        result = execute(
            registry,
            "execute_python",
            {"code": f"import shutil; shutil.rmtree({str(path)!r})", "foreground_yield_ms": 0},
        )
        assert result["code"] == expected, result
    assert len(cards) == 1 and cards[0]["human_only"]
    assert all((group / n).read_text() == "preserve" for n in ("one", "two"))


def test_running_job_keeps_network_boundary_after_management_port_change(native, monkeypatch):
    import time

    work = Path(native.workdir)
    program = """
import errno, os, socket, time
from pathlib import Path
Path("ready").write_text(os.environ["TMPDIR"])
for _ in range(160):
    if Path("port").exists():
        break
    time.sleep(0.05)
with socket.socket() as sock:
    result = sock.connect_ex(("127.0.0.1", int(Path("port").read_text())))
Path("outcome").write_text(str(result))
"""
    registry = registry_for(native)
    job = json.loads(execute(registry, "execute_python", {"code": program, "background": True})["output"])
    until = time.monotonic() + 5
    while not (work / "ready").exists() and time.monotonic() < until:
        time.sleep(0.02)
    assert (work / "ready").exists()
    scratch = Path((work / "ready").read_text())
    assert scratch.is_dir()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        monkeypatch.setenv("ASTRA_API_PORT", str(port))
        assert port in native.ensure_available().ports
        listener.listen()
        pending = work / "publish"
        pending.write_text(str(port))
        pending.replace(work / "port")
        terminal = json.loads(
            execute(registry, "process_poll", {"process_id": job["process_id"], "wait_ms": 9000})["output"]
        )
        assert terminal["status"] == "completed", terminal
        assert int((work / "outcome").read_text()) in {errno.EPERM, errno.EACCES}
        assert not select.select([listener], [], [], 0)[0]
    assert not scratch.exists()


def test_missing_launcher_never_selects_local(native, monkeypatch, tmp_path):
    import agent.sandbox.native_seatbelt as seatbelt
    from agent.runtime.capabilities import CapabilityState, build_runtime_capabilities

    def sandbox_state():
        return build_runtime_capabilities(SimpleNamespace(tools=ToolRegistry()), sandbox=native).get("sandbox").state

    assert sandbox_state() is CapabilityState.AVAILABLE
    monkeypatch.setattr(seatbelt, "LAUNCHER", str(tmp_path / "absent-launcher"))
    with pytest.raises(ValueError, match="Native unavailable"):
        native.ensure_available()
    # The selection stays Native, and diagnostics report it as degraded rather than available.
    assert sandbox_state() is CapabilityState.DEGRADED
    registry = registry_for(native)
    dispatches = []
    result = asyncio.run(
        registry.execute("execute_shell", {"command": "pwd"}, on_start=lambda: dispatches.append("user"))
    )
    assert result["error"] and not dispatches


def test_same_spelling_new_write_root_invalidates_a_waiting_card(native, tmp_path):
    extra = tmp_path / "allowed"
    extra.mkdir()
    Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(
        json.dumps({"native_sandbox": {"extra_writable_paths": [str(extra)]}})
    )
    registry = registry_for(native)

    async def replace_directory(card):
        assert card["human_only"]
        extra.rename(tmp_path / "previous")
        extra.mkdir()
        return "once"

    registry.set_approval_handler(replace_directory)
    result = execute(
        registry,
        "execute_python",
        {"code": "from pathlib import Path\nPath('sentinel').touch() #\u200b", "foreground_yield_ms": 0},
    )
    assert result["error"] and (tmp_path / "previous").is_dir()
    assert not (Path(native.workdir) / "sentinel").exists()


@pytest.mark.parametrize("elevated", [False, True], ids=["native", "host-once"])
@pytest.mark.parametrize("end", ["normal", "timeout", "cancel", "supervised"])
def test_detached_descendants_are_collected_without_touching_other_runs(native, end, elevated):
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
            args = {"code": parent, "unsandboxed": elevated}
            if end == "supervised":
                launched = await registry.execute("execute_python", {**args, "background": True})
                job = json.loads(launched["output"])["process_id"]
            task = None if job else asyncio.create_task(
                registry.execute("execute_python", {**args, "foreground_yield_ms": 0}) if elevated else native.execute_python(parent)
            )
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
            assert len(cards) == int(elevated)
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
                stopped = result.get("execution", {}).get("status") == "timed_out" if elevated else result.get("timed_out", False)
                assert stopped == (end == "timeout"), result
            assert kernel.active(coalition) == 0 and kernel.version(pid) != version
            assert other.returncode is None and not (root / "late").exists()
        finally:
            if other.returncode is None:
                other.terminate()
            await other.wait()

    asyncio.run(run())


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


@pytest.mark.parametrize("inside_project", [True, False], ids=["state-in-checkout", "state-elsewhere"])
def test_a_project_copy_made_by_the_desktop_runs_and_sees_neither_state_nor_the_personal_folder(
        native, tmp_path, monkeypatch, inside_project):
    """The personal thread's ``isolated`` conversations work in <state>-workspaces/worktrees (ui-gui/src/main/project-copy.ts)."""
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=project, check=True,
                       capture_output=True)

    project = tmp_path / "project"
    project.mkdir()
    (project / "a.txt").write_text("committed", encoding="utf-8")
    (project / ".gitignore").write_text(".astra*/\n", encoding="utf-8")
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-qm", "first")
    state = (project if inside_project else tmp_path / "home") / ".astra"
    state.mkdir(parents=True)
    (state / "secret").write_text("state-secret", encoding="utf-8")
    monkeypatch.setenv("ASTRA_HOME", str(state))
    workspaces = state.with_name(".astra-workspaces")
    personal = workspaces / "personal"
    (personal / ".astra").mkdir(parents=True)
    (personal / "notes.txt").write_text("personal-secret", encoding="utf-8")
    (workspaces / DESKTOP_WORKSPACES_MARKER).touch()
    copy = workspaces / "worktrees" / "project-1"
    copy.parent.mkdir()
    git("worktree", "add", "-q", "-b", "astra/1", str(copy), "HEAD")

    def run(folder, command):
        return execute(registry_for(NativeSandbox(workdir=str(folder), control=tmp_path / "private-control")), "execute_shell", {"command": command})

    done = run(copy, "cat a.txt && printf changed > a.txt && git status --short")
    assert not done["error"], done
    assert "committed" in done["output"] and "M a.txt" in done["output"]
    assert (copy / "a.txt").read_text(encoding="utf-8") == "changed"
    for secret in (personal / "notes.txt", state / "secret"):
        assert "-secret" not in json.dumps(run(copy, f"cat {shlex.quote(str(secret))}"))
    assert run(copy, f"printf x > {shlex.quote(str(project / 'a.txt'))}")["error"]
    # The project itself still runs with a copy of it around, and leaves the copy alone.
    assert "committed" in run(project, "cat a.txt")["output"]
    assert run(project, f"printf x > {shlex.quote(str(copy / 'a.txt'))}")["error"]
    assert (copy / "a.txt").read_text(encoding="utf-8") == "changed"
