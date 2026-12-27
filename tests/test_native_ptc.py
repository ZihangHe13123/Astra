"""Native PTC acceptance through real macOS Seatbelt and launchd jobs."""

import asyncio
import errno
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.runtime import code_mode
from agent.runtime.code_mode import register_run_code_tool
from agent.runtime.react import ReActAgent
from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.registry import ToolDef, ToolRegistry, approval_conversation_scope
from agent.sandbox.native import NativeSandbox
from agent.sandbox.native_job import DarwinProcesses
from agent.sandbox.native_ptc import start_native_ptc
from test_code_mode import WORKSPACE_IMPORT_PROBE, write_shadow_modules
from test_native_seatbelt import native_fixture as native_fixture, registry_for


pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="real macOS Seatbelt PTC")


@pytest.fixture
def ptc(native, tmp_path, monkeypatch):
    monkeypatch.delenv("RUN_CODE_ALLOW_HOST", raising=False)
    registry = ToolRegistry(max_inline_chars=120_000)
    register_file_tools(registry, native.workdir, sandbox=native)
    agent = ReActAgent("native-ptc", SimpleNamespace(), registry)
    agent._sandbox = native
    register_run_code_tool(registry, lambda: agent)
    token = approval_conversation_scope.set((str(tmp_path / "ptc-session.json"), "main"))
    try:
        yield registry
    finally:
        approval_conversation_scope.reset(token)


def _run(registry, code, **kwargs):
    return registry.execute("run_code", {"code": code, "description": "Run isolated PTC fixture", **kwargs})


def test_seatbelt_warm_continuation_and_state_stay_in_native(native, monkeypatch):
    from test_code_continuations import verify_native_continuation

    verify_native_continuation(native, registry_for(native), monkeypatch)


def test_seatbelt_ptc_reads_workspace_files_in_parallel(native, ptc):
    root = Path(native.workdir)
    (root / "a.txt").write_text("synthetic alpha", encoding="utf-8")
    (root / "b.txt").write_text("synthetic beta", encoding="utf-8")
    result = asyncio.run(_run(ptc, """
a, b = await tools.gather(tools.read_file(path="a.txt"), tools.read_file(path="b.txt"))
print("workspace files read")
return ["synthetic alpha" in a, "synthetic beta" in b]
"""))
    assert not result["error"], result
    printed, _, returned = result["output"].partition("\n")
    assert printed == "workspace files read" and json.loads(returned) == [True, True]


def test_seatbelt_ptc_kernel_denies_external_and_protected_writes_and_host_network(
    native, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FAKE_NATIVE_PTC_SECRET", "synthetic")
    monkeypatch.setenv("HTTPS_PROXY", "synthetic")
    root = Path(native.workdir)
    outside = tmp_path / "outside.txt"
    protected = root / "AGENTS.md"
    git_config = root / ".git" / "config"
    subprocess.run(["git", "init", "-q", "--template=", str(root)], check=True)
    before_git_config = git_config.read_bytes()
    for path in (outside, protected):
        path.write_text("sentinel", encoding="utf-8")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        paths = [str(path) for path in (outside, protected, git_config)]
        code = f"""
import os, socket
denied = []
for candidate in {paths!r}:
    try:
        with open(candidate, "r+b") as stream:
            stream.write(b"unexpected")
    except OSError as exc:
        denied.append(exc.errno)
try:
    socket.create_connection(("127.0.0.1", {port}), timeout=1).close()
except OSError as exc:
    network = exc.errno
else:
    network = 0
return [os.getenv("FAKE_NATIVE_PTC_SECRET"), os.getenv("HTTPS_PROXY"), denied, network]
"""

        async def probe():
            # Send a fixture through the real PTC wrapper to check kernel
            # denials independently of the registry's source preflight.
            policy = native.ensure_available()
            process = await start_native_ptc(
                native, policy, code_mode._PTC_WRAPPER, message_limit=code_mode._RPC_MESSAGE_LIMIT,
            )
            try:
                process.stdin.write((json.dumps({"code": code}) + "\n").encode())
                await process.stdin.drain()
                result = json.loads(await asyncio.wait_for(process.stderr.readline(), 5))
                process.stdin.close()
                assert await asyncio.wait_for(process.wait(), 5) == 0
                assert result["type"] == "done" and not result.get("error"), result
                return result["result"]
            finally:
                if process.returncode is None:
                    await process.stop()

        credential, proxy, denied, network = asyncio.run(probe())
        assert credential is None and proxy is None
        assert len(denied) == 3 and set(denied) <= {errno.EPERM, errno.EACCES}
        assert network == errno.EPERM
        listener.setblocking(False)
        with pytest.raises(BlockingIOError):
            listener.accept()
    assert all(path.read_text(encoding="utf-8") == "sentinel" for path in (outside, protected))
    assert git_config.read_bytes() == before_git_config


def test_seatbelt_ptc_unavailable_cannot_reach_host_execution(native, tmp_path, monkeypatch):
    registry = ToolRegistry()
    backend = NativeSandbox(workdir=tmp_path / "missing", control=native.ensure_available().control)
    agent = SimpleNamespace(_sandbox=backend, tools=registry)
    register_run_code_tool(registry, lambda: agent)
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    marker = tmp_path / "host-fallback"
    result = asyncio.run(_run(registry, f"from pathlib import Path\nPath({str(marker)!r}).touch()"))
    assert result["code"] == "sandbox_denied" and "Native unavailable" in result["error"]
    assert not marker.exists()


def test_seatbelt_ptc_drains_large_replies_and_the_final_frame(ptc, monkeypatch):
    text = "岛" * (25 * 1024)
    ptc.register(ToolDef(
        "fixture_text", "Read a large synthetic text response", {"type": "object", "properties": {}},
        lambda: text, max_inline_chars=120_000,
    ))
    ptc.register(ToolDef(
        "fixture_length", "Measure synthetic text", {
            "type": "object",
            "properties": {"value": {"type": "string"}, "index": {"type": "integer"}},
            "required": ["value", "index"],
        },
        lambda value, index: len(value),
    ))
    monkeypatch.setenv("RUN_CODE_MAX_OUTPUT_CHARS", "120000")
    monkeypatch.setattr(code_mode, "_RPC_MESSAGE_LIMIT", 200_000)
    result = asyncio.run(_run(ptc, """
content = await tools.fixture_text()
# Together these requests exceed queue capacity, while each frame fits.
for index in range(4):
    assert int(await tools.fixture_length(value=content, index=index)) == len(content)
return content
"""))
    assert not result["error"], result
    assert len(text.encode("utf-8")) > 70 * 1024
    assert json.loads(result["output"]) == text


@pytest.mark.parametrize("case, start_witness", [
    ("quiet-child", 'pid = subprocess.Popen(["/bin/sleep", "30"]).pid'),
    ("noisy-child", """pid = subprocess.Popen([
    "/bin/sh", "-c", "echo noise >&2; : > noisy-child-ready; while true; do echo noise >&2; sleep 0.05; done",
]).pid
while not Path("noisy-child-ready").exists():
    await asyncio.sleep(0.01)"""),
    ("thread", "threading.Thread(target=time.sleep, args=(30,), daemon=False).start()\npid = os.getpid()"),
], ids=["quiet-child", "noisy-child", "thread"])
def test_seatbelt_ptc_returns_and_reaps_after_done(native, ptc, monkeypatch, case, start_witness):
    monkeypatch.delenv("RUN_CODE_TIMEOUT_SECONDS", raising=False)
    root = Path(native.workdir)
    marker = root / "ptc-witness"
    allow_return = root / "return-now"
    kernel = DarwinProcesses()
    program = f"""
import os, subprocess, threading, time
from pathlib import Path
{start_witness}
Path("ptc-witness-pending").write_text(str(pid))
Path("ptc-witness-pending").replace(Path({marker.name!r}))
while not Path({allow_return.name!r}).exists():
    await asyncio.sleep(0.01)
return "finished"
"""

    async def run():
        start = time.perf_counter()
        task = asyncio.create_task(_run(ptc, program))
        try:
            while not marker.exists() and not task.done():
                await asyncio.sleep(0.01)
            assert marker.exists(), task.result()
            coalition = kernel.coalition(int(marker.read_text()))
            assert coalition is not None and coalition != kernel.coalition(os.getpid())
            assert kernel.active(coalition) >= 1
            allow_return.touch()
            result = await task
            elapsed = time.perf_counter() - start
            assert not result["error"] and result["output"] == '"finished"', result
            assert elapsed < 10
            assert kernel.active(coalition) == 0
            print(f"PTC_TIMING seatbelt {case} {elapsed:.3f}s")
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), timeout=10))


def test_seatbelt_ptc_imports_workspace_modules_after_the_standard_library(native, ptc):
    markers = write_shadow_modules(Path(native.workdir))
    result = asyncio.run(_run(ptc, WORKSPACE_IMPORT_PROBE))
    assert not result["error"], result
    assert json.loads(result["output"]) == ["workspace", "1"]
    assert all(not marker.exists() for marker in markers)


def test_seatbelt_ptc_reports_an_oversized_rpc_message(ptc, monkeypatch):
    monkeypatch.setattr(code_mode, "_RPC_MESSAGE_LIMIT", 1024)
    result = asyncio.run(_run(ptc, "return 'z' * 2_000"))
    assert result["code"] == "run_code_message_limit", result
    assert result["error"] == (
        "[run_code] message_limit: A message from the program to the host exceeded 1,024 bytes. "
        "Write large data to a workspace file and pass only its path."
    )
    assert not result["retryable"]
    assert "pass only its path" in result["recovery_hint"]


def test_seatbelt_ptc_timeout_reaps_the_coalition(native, ptc, monkeypatch):
    monkeypatch.setenv("RUN_CODE_TIMEOUT_SECONDS", "2")
    marker = Path(native.workdir) / "child-pid"
    kernel = DarwinProcesses()
    native.ensure_available()

    async def scenario():
        task = asyncio.create_task(_run(ptc, """
import subprocess
from pathlib import Path
child = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
Path("child-pid").write_text(str(child.pid))
await asyncio.sleep(30)
"""))
        try:
            while not marker.exists() and not task.done():
                await asyncio.sleep(0.01)
            assert marker.exists(), task.result()
            pid = int(marker.read_text())
            coalition = kernel.coalition(pid)
            assert coalition is not None and coalition != kernel.coalition(os.getpid())
            assert kernel.active(coalition) >= 1
            result = await task
            assert result["code"] == "run_code_timeout", result
            assert kernel.active(coalition) == 0
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_native_program_preserves_multiline_literals(ptc):
    code = 'payload = """first\n    next\n\nlast"""\nawait asyncio.sleep(0)\nreturn payload'
    result = asyncio.run(_run(ptc, code))
    assert not result["error"], result
    assert json.loads(result["output"]) == "first\n    next\n\nlast"
