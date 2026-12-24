"""Project credentials must not travel via ordinary child or Native supervisor environments."""

import asyncio
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent.cli.environment import load_project_env
from agent.runtime import process_env
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.local import LocalSandbox


KEYS = ("DEEPSEEK_API_KEY", "ASTRA_163_AUTH_CODE", "ASTRA_MAIL_WORK_PASSWORD", "MY_PROVIDER_TOKEN")
SETTINGS = {"EXAMPLE_SERVER": "http://127.0.0.1:8", "HTTPS_PROXY": "http://127.0.0.1:9",
            "DELEGATE_INVESTIGATE_MAX_TOKENS": "100"}


@pytest.fixture
def project(tmp_path, monkeypatch):
    work = tmp_path / "workspace"
    work.mkdir()
    monkeypatch.chdir(work)
    for name in (*KEYS, *SETTINGS):
        monkeypatch.delenv(name, raising=False)
    for name, path in {"HOME": tmp_path / "home", "ASTRA_HOME": tmp_path / "state",
                       "ASTRA_ENV_FILE": tmp_path / ".env", "AGENT_LOG_DIR": tmp_path / "logs",
                       "AGENT_FILESYSTEM_CONFIG": tmp_path / "files.json",
                       "AGENT_SETTINGS_PATH": tmp_path / "settings.json",
                       "ASTRA_APPROVAL_DB": tmp_path / "approvals.db"}.items():
        monkeypatch.setenv(name, str(path))
    (tmp_path / "home").mkdir()
    sentinel = f"fixture-{os.getpid()}-{os.urandom(12).hex()}"
    values = {**dict.fromkeys(KEYS, sentinel), **SETTINGS}
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return work, sentinel


def test_credential_names_are_whole_words():
    for word in ("KEY", "APIKEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "PASSPHRASE",
                 "CREDENTIAL", "CREDENTIALS", "AUTH", "COOKIE", "COOKIES"):
        assert process_env.is_credential_name(word)
        assert process_env.is_credential_name(f"service_{word.lower()}_test")
    for name in ("DELEGATE_INVESTIGATE_MAX_TOKENS", "EXAMPLE_SERVER", "HTTPS_PROXY", "MONKEY", "AUTHOR"):
        assert not process_env.is_credential_name(name)


def test_implicit_child_environment_after_each_load(project, monkeypatch):
    work, sentinel = project
    monkeypatch.setenv("DEEPSEEK_API_KEY", "stale")
    monkeypatch.setenv("MY_PROVIDER_TOKEN", "existing")
    monkeypatch.setenv("SHELL_ONLY_TOKEN", "exported")
    for _ in range(2):
        load_project_env(work)
        assert all(os.getenv(k) == sentinel for k in KEYS[:-1])
        assert os.getenv("MY_PROVIDER_TOKEN") == "existing"
        assert all(os.getenv(k) == v for k, v in SETTINGS.items())
        query = f"import os,json; print(json.dumps([k for k in {KEYS!r} if k in os.environ])); " \
                f"print(json.dumps([os.getenv(k) for k in {[*SETTINGS, 'SHELL_ONLY_TOKEN']!r}]))"
        keys, settings = subprocess.check_output([sys.executable, "-c", query], text=True).splitlines()
        assert json.loads(keys) == []
        assert json.loads(settings) == [*SETTINGS.values(), "exported"]
        env = process_env.inherited_environment()
        assert not set(KEYS).intersection(env) and env["SHELL_ONLY_TOKEN"] == "exported"


@pytest.mark.parametrize("declared", [False, True])
def test_stdio_mcp_environment_contains_only_requested_credentials(project, tmp_path, declared):
    from agent.runtime.mcp import MCPManager

    work, _ = project
    load_project_env(work)
    which = KEYS[0]
    server = tmp_path / "server.py"
    server.write_text(
        "import os, json\nfrom pathlib import Path\nfrom mcp.server.fastmcp import FastMCP\n"
        f"Path({str(tmp_path / 'names.json')!r}).write_text(json.dumps("
        f"sorted(set(os.environ).intersection({[*KEYS, *SETTINGS]!r}))))\n"
        "server = FastMCP('fixture')\n@server.tool()\ndef ping() -> str:\n    return 'ok'\nserver.run()\n"
    )
    env = {which: "${" + which + "}"} if declared else {}
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"servers": {"peer": {
        "command": sys.executable, "args": ["-I", str(server)], "env": env,
    }}}))

    async def run():
        manager = MCPManager(config)
        registry = ToolRegistry()
        try:
            await manager.load(registry)
            assert "mcp__peer__ping" in registry.tool_names
        finally:
            await manager.close()

    asyncio.run(run())
    names = json.loads((tmp_path / "names.json").read_text())
    assert names == sorted([*SETTINGS, which] if declared else SETTINGS)


@pytest.mark.parametrize("kind", ["job", "claude", "docker", "strict_docker", "git", "supervisor", "local_supervisor"])
def test_child_environment_of_each_launcher(project, tmp_path, monkeypatch, kind):
    work, _ = project
    load_project_env(work)
    if kind == "job":
        from agent.runtime.jobs.scheduler import worker_environment
        store = SimpleNamespace(home=tmp_path, run_dir=lambda _: tmp_path / "run")
        env = worker_environment(store, {"id": "one", "spec": {"workdir": str(work)}})
    elif kind == "claude":
        from agent.runtime.claude_code_provider import child_environment
        env = child_environment()
    elif kind == "docker":
        from agent.sandbox.docker_endpoint import docker_env
        env = docker_env("npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///tmp/fixture.sock")
    elif kind == "strict_docker":
        from agent.sandbox import strict_docker
        monkeypatch.setattr(strict_docker.shutil, "which", lambda *a, **kw: sys.executable)
        _, env = strict_docker._docker_command(work)
    else:
        from agent.runtime.tools import git, processes
        captured = {}

        class LaunchObserved(Exception):
            pass

        def capture(argv, **options):
            captured.update(options["env"])
            raise LaunchObserved

        manager = processes.ProcessManager(artifact_dir=tmp_path / "jobs")
        with monkeypatch.context() as patch, pytest.raises(LaunchObserved):
            patch.setattr(subprocess, "Popen", capture)
            if kind == "git":
                git._run_git_blocking(("status",), str(work), 5)
            else:
                sandbox = "local" if kind == "local_supervisor" else "native"
                asyncio.run(manager.start_supervised({"sandbox": {"type": sandbox}}, kind="shell", label="fixture"))
        env = captured
    assert set(KEYS).intersection(env) == (set(KEYS) if kind == "local_supervisor" else set())
    assert env["EXAMPLE_SERVER"] == SETTINGS["EXAMPLE_SERVER"]


@pytest.mark.parametrize("tool", ["execute_shell", "execute_python", "run_code"])
def test_local_programs_still_have_credentials(project, monkeypatch, tool):
    from agent.runtime.code_mode import execute_run_code

    work, _ = project
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    load_project_env(work)
    sandbox = LocalSandbox(workdir=str(work))
    registry = ToolRegistry()
    register_code_tools(registry, sandbox)
    registry.approval_tier = "yolo"
    check = f"all(os.getenv(n) for n in {KEYS!r})"
    if tool == "run_code":
        agent = SimpleNamespace(tools=registry, _sandbox=sandbox)
        output = asyncio.run(execute_run_code(agent, f"import os\nreturn int({check})", "check fixture"))
        assert output.strip() == "1"
    else:
        if tool == "execute_python":
            args = {"code": f"import os\nprint(int({check}))"}
        elif os.name == "nt":
            args = {"command": "if defined MY_PROVIDER_TOKEN echo 1", "environment": "windows"}
        else:
            args = {"command": " && ".join(f'test -n "${name}"' for name in KEYS) + " && echo 1"}
        result = asyncio.run(registry.execute(tool, args))
        assert result.get("output", "").strip() == "1"
        # Some commands run without a supervisor, directly from this process.
        run = sandbox.execute_python(args["code"]) if tool == "execute_python" else sandbox.execute_shell(**args)
        assert asyncio.run(run)["output"].strip() == "1"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Native job and process metadata")
@pytest.mark.parametrize("tool", ["execute_shell", "execute_python"])
def test_native_command_sees_its_supervisor_without_the_fixture_key(project, tool):
    from agent.sandbox.native import NativeSandbox

    work, sentinel = project
    load_project_env(work)
    # The job sent to launchd has a separate root. Limit the marker check to
    # these two test trees, never the ancestors of the pytest process.
    probe = """
import ctypes, os, struct
libc = ctypes.CDLL(None)
query = (ctypes.c_int * 4)(1, 14, 0, 0)
size = ctypes.c_size_t(1 << 22)
table = ctypes.create_string_buffer(size.value)
assert libc.sysctl(query, 4, table, ctypes.byref(size), None, 0) == 0
data = table.raw[:size.value]
# Darwin kinfo_proc on 64-bit macOS. Only PID and parent are used for selection.
parent = {struct.unpack_from("i", data, i+40)[0]: struct.unpack_from("i", data, i+560)[0]
          for i in range(0, len(data), 648)}
test = %d
guard = os.getpid()
while guard != test and parent.get(guard, 0) > 1:
    guard = parent[guard]
owned = {test, guard}
while children := {pid for pid, ppid in parent.items() if ppid in owned} - owned:
    owned.update(children)
saw_supervisor = leaked = False
for pid in owned - {os.getpid()}:
    query = (ctypes.c_int * 3)(1, 49, pid)
    size = ctypes.c_size_t(1 << 20)
    block = ctypes.create_string_buffer(size.value)
    if libc.sysctl(query, 3, block, ctypes.byref(size), None, 0) == 0:
        started = block.raw[:size.value]
        saw_supervisor |= b"agent.runtime.process_supervisor" in started and b"--spec" in started
        leaked |= %r in started.split(bytes(1))
print("supervisor", saw_supervisor, "fixture", leaked)
""" % (os.getpid(), f"DEEPSEEK_API_KEY={sentinel}".encode())
    if tool == "execute_shell":
        (work / "probe.py").write_text(probe)
        args = {"command": "python3 probe.py"}
    else:
        args = {"code": probe}
    registry = ToolRegistry()
    register_code_tools(registry, NativeSandbox(workdir=str(work)))
    result = asyncio.run(registry.execute(tool, args))
    assert result["output"].strip() == "supervisor True fixture False"
