import asyncio
import base64
import sys
from types import ModuleType, SimpleNamespace

import pytest

from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox import local, native_linux, wsl
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.local import LocalSandbox, SandboxError

# Taken before the shared fixture replaces it with a fixed answer.
_read_registration = wsl.registered_distributions.__wrapped__


@pytest.mark.skipif(sys.platform == "win32", reason="native Bash integration")
def test_pipeline_keeps_producer_failure_and_allows_explicit_override(tmp_path):
    sandbox = LocalSandbox(workdir=str(tmp_path))
    failed = asyncio.run(sandbox.execute_shell("(echo 'test failed'; exit 7) | tail -n 1"))
    assert failed["exit_code"] == 7
    assert "test failed" in failed["output"]
    allowed = asyncio.run(sandbox.execute_shell("set +o pipefail; (echo 'handled'; exit 7) | tail -n 1"))
    assert allowed["exit_code"] == 0


def test_auto_routes_linux_commands_and_paths_to_wsl(monkeypatch):
    monkeypatch.setattr("agent.sandbox.local.sys.platform", "win32")

    assert LocalSandbox.resolve_shell_environment("ls -la /home/example", "auto") == "wsl"
    assert LocalSandbox.resolve_shell_environment("ps aux | grep python", "auto") == "wsl"
    assert LocalSandbox.resolve_shell_environment("Get-ChildItem -Force", "auto") == "windows"
    assert LocalSandbox.resolve_shell_environment("dir C:\\\\Users", "auto") == "windows"


def test_explicit_shell_environment_overrides_detection(monkeypatch):
    monkeypatch.setattr("agent.sandbox.local.sys.platform", "win32")

    assert LocalSandbox.resolve_shell_environment("ls", "windows") == "windows"
    assert LocalSandbox.resolve_shell_environment("dir", "wsl") == "wsl"


def test_auto_uses_posix_on_non_windows(monkeypatch):
    monkeypatch.setattr("agent.sandbox.local.sys.platform", "darwin")

    assert LocalSandbox.resolve_shell_environment("pwd", "auto") == "posix"


def test_explicit_windows_shell_is_rejected_on_posix(monkeypatch):
    monkeypatch.setattr("agent.sandbox.local.sys.platform", "darwin")

    with pytest.raises(ValueError, match="unavailable"):
        LocalSandbox.resolve_shell_environment("dir", "windows")


def test_explicit_wsl_shell_is_rejected_on_posix(monkeypatch):
    monkeypatch.setattr("agent.sandbox.local.sys.platform", "darwin")

    with pytest.raises(ValueError, match="unavailable"):
        LocalSandbox.resolve_shell_environment("pwd", "wsl")


def test_explicit_posix_shell_is_rejected_on_windows(monkeypatch):
    monkeypatch.setattr("agent.sandbox.local.sys.platform", "win32")

    with pytest.raises(ValueError, match="unavailable"):
        LocalSandbox.resolve_shell_environment("pwd", "posix")


def test_docker_allows_auto_and_posix(monkeypatch):
    sandbox = DockerSandbox()

    async def fake_ensure_image():
        pass

    launches = []

    # The launch receives the context under which the host check approved the command.
    async def fake_exec(command, on_output=None, *, data=None, approved=None):
        launches.append(approved)
        return {"output": command, "error": "", "exit_code": 0}

    monkeypatch.setattr(sandbox, "_ensure_image", fake_ensure_image)
    monkeypatch.setattr(sandbox, "_exec", fake_exec)

    assert asyncio.run(sandbox.execute_shell("pwd", "auto"))["output"] == "pwd"
    assert asyncio.run(sandbox.execute_shell("pwd", "posix"))["output"] == "pwd"
    # Both were approved for this container's own workspace mount, not as host commands.
    assert [approved.mount for approved in launches] == [sandbox.capabilities.mount] * 2


def test_posix_shell_executes_with_native_bash(monkeypatch):
    class FakeProcess:
        def __init__(self):
            self.returncode = 0
            self.stdin = None
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self):
            return self.returncode

    created = []

    async def fake_exec(*args, **kwargs):
        created.append(args)
        return FakeProcess()

    async def unexpected_shell(*args, **kwargs):
        raise AssertionError("POSIX commands must execute with Bash")

    monkeypatch.setattr("agent.sandbox.local.sys.platform", "darwin")
    monkeypatch.setattr("agent.sandbox.local.asyncio.create_subprocess_exec", fake_exec)
    monkeypatch.setattr("agent.sandbox.local.asyncio.create_subprocess_shell", unexpected_shell)

    result = asyncio.run(LocalSandbox().execute_shell("pwd", "auto"))

    assert created == [("/bin/bash", "-o", "pipefail", "-lc", "pwd")]
    assert result["environment"] == "posix"


@pytest.fixture
def no_wsl(monkeypatch):
    monkeypatch.setattr(wsl, "registered_distributions", lambda: ())


@pytest.mark.parametrize("configured", ["", "AGENT_WSL_DISTRO"])
def test_linux_style_commands_stay_in_windows_without_a_distribution(monkeypatch, no_wsl, configured):
    # A configured name does not show that the distribution is installed.
    if configured:
        monkeypatch.setenv(configured, "Ubuntu")
    monkeypatch.setattr("agent.sandbox.local.sys.platform", "win32")

    for command in ("ls -la", "mkdir notes", "cat a.txt | grep x", "dir > /dev/null", "type /tmp/a", "bash run.sh"):
        assert LocalSandbox.resolve_shell_environment(command) == "windows"
    assert LocalSandbox.resolve_shell_environment("ls", "windows") == "windows"
    with pytest.raises(ValueError, match="environment='windows'"):
        LocalSandbox.resolve_shell_environment("ls", "wsl")


def test_a_command_without_wsl_starts_cmd_and_never_wsl(tmp_path, monkeypatch, no_wsl):
    started = []

    class Started(Exception):
        pass

    async def shell(command, **kwargs):
        started.append(command)
        raise Started

    async def program(*args, **kwargs):
        raise AssertionError(f"started {args[0]} instead of the Windows shell")

    sandbox = LocalSandbox(workdir=str(tmp_path))
    monkeypatch.setattr(local, "sys", SimpleNamespace(platform="win32", executable=sys.executable))
    monkeypatch.setattr(local.asyncio, "create_subprocess_shell", shell)
    monkeypatch.setattr(local.asyncio, "create_subprocess_exec", program)
    with pytest.raises(Started):
        asyncio.run(sandbox.execute_shell("mkdir notes"))
    assert started == ["mkdir notes"]


@pytest.mark.skipif(sys.platform != "win32", reason="runs cmd.exe")
def test_mkdir_works_on_windows_without_wsl(tmp_path, no_wsl):
    result = asyncio.run(LocalSandbox(workdir=str(tmp_path)).execute_shell("mkdir notes"))
    assert result["exit_code"] == 0 and result["environment"] == "windows"
    assert (tmp_path / "notes").is_dir()


def test_everything_else_that_needs_wsl_says_so_without_starting_it(tmp_path, monkeypatch, no_wsl):
    from agent.runtime.tools import image, web

    for name in ("BROWSER_EXTRACT_ARGV", "BROWSER_EXTRACT_CMD", "WSL_EXTRACT_CMD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setattr("agent.sandbox.local.sys.platform", "win32")
    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("started a process"))
    monkeypatch.setattr("subprocess.check_output", lambda *a, **k: pytest.fail("started a process"))

    with pytest.raises(SandboxError, match="no usable Linux distribution"):
        LocalSandbox._persistent_bash_args()
    with pytest.raises(ValueError, match="Use a Windows path"):
        image._resolve_image_path("/home/me/photo.png", tmp_path)
    with pytest.raises(ValueError, match="none is installed"):
        native_linux.selected_distro()
    page = asyncio.run(web.create_browser_extract_fn()("https://example.com"))
    ready, reason = asyncio.run(web.create_browser_status_fn()())
    assert "No browser extractor is set up" in page and not ready and "WSL" in reason


@pytest.mark.parametrize(("entries", "default", "expected"), [
    ({}, None, ()),
    ({"{a}": "Ubuntu"}, "{A}", ("Ubuntu",)),
    ({"{a}": "Ubuntu", "{b}": "Debian"}, "{b}", ("Debian", "Ubuntu")),
    # Docker Desktop alone gives no Bash; next to a real one it must not win as the default.
    ({"{a}": "docker-desktop", "{b}": "docker-desktop-data"}, "{a}", ()),
    ({"{a}": "docker-desktop", "{b}": "Ubuntu-24.04"}, "{a}", ("Ubuntu-24.04",)),
    ({"{a}": None, "{b}": "Debian"}, None, ("Debian",)),
])
def test_the_registration_names_the_usable_distributions(monkeypatch, entries, default, expected):
    class Key:
        def __init__(self, values=None):
            self.values = values

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

    root = Key()

    def open_key(parent, name):
        if parent == "user":
            if not entries:
                raise FileNotFoundError(name)
            return root
        return Key({"DistributionName": entries[name]})

    def query(key, name):
        value = default if key is root else key.values[name]
        if value is None:
            raise FileNotFoundError(name)
        return value, 1

    registry = ModuleType("winreg")
    vars(registry).update(
        HKEY_CURRENT_USER="user", OpenKey=open_key, QueryValueEx=query,
        EnumKey=lambda key, index: list(entries)[index], QueryInfoKey=lambda key: (len(entries), 0, 0),
    )
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(wsl, "sys", SimpleNamespace(platform="win32"))
    assert _read_registration() == expected


@pytest.mark.parametrize(("configured", "expected"), [("", "Debian"), ("ubuntu", "Ubuntu"), ("Missing", None)])
def test_a_configured_name_counts_only_when_it_is_installed(monkeypatch, configured, expected):
    monkeypatch.setattr(wsl, "registered_distributions", lambda: ("Debian", "Ubuntu"))
    monkeypatch.setenv("AGENT_WSL_DISTRO", configured)
    assert wsl.wsl_distribution() == expected
    if expected:
        assert LocalSandbox._wsl_args("ls")[:4] == ["wsl.exe", "-d", expected, "--"]


def test_wsl_args_use_configured_distro(monkeypatch):
    monkeypatch.setattr(wsl, "registered_distributions", lambda: ("Debian", "Ubuntu-24.04"))
    monkeypatch.setenv("AGENT_WSL_DISTRO", "Ubuntu-24.04")

    encoded = base64.b64encode("ls /home".encode("utf-8")).decode("ascii")
    assert LocalSandbox._wsl_args("ls /home") == [
        "wsl.exe", "-d", "Ubuntu-24.04", "--", "bash", "-lc",
        f"set -o pipefail; echo {encoded} | base64 -d | bash -o pipefail",
    ]


def test_decode_output_handles_utf16_wsl_prefix_and_utf8_linux_error():
    raw = (
        "wsl: localhost proxy warning\r\n".encode("utf-16-le")
        + b"strings: /home/missing.png: No such file or directory\n"
    )

    decoded = LocalSandbox._decode_output(raw)

    assert "wsl: localhost proxy warning" in decoded
    assert "strings: /home/missing.png: No such file or directory" in decoded
    assert "瑳楲杮" not in decoded


def test_nonzero_shell_exit_is_reported_as_tool_error():
    class FailingSandbox:
        async def execute_shell(self, command: str, environment: str = "auto") -> dict:
            return {
                "output": "",
                "error": "command not found",
                "exit_code": 1,
                "environment": "windows",
            }

    registry = ToolRegistry()
    register_code_tools(registry, FailingSandbox())

    result = asyncio.run(registry.execute("execute_shell", {"command": "ls"}))

    assert result["output"] == ""
    assert "Shell command failed in windows environment" in result["error"]
    assert "command not found" in result["error"]
