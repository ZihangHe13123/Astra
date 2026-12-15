import asyncio
import json
import sys
from types import SimpleNamespace as NS

import pytest

from agent.runtime.mcp import MCPManager
from agent.runtime.tools.registry import ToolRegistry


class Session:
    def __init__(self, mode="disconnect"):
        self.calls = 0
        self.mode = mode
        self.started = asyncio.Event()

    async def call_tool(self, name, arguments):
        self.calls += 1  # The remote action has happened; its response may be lost.
        self.started.set()
        if self.mode == "disconnect":
            raise ConnectionError("reply lost")
        if self.mode == "wait":
            await asyncio.Event().wait()
        return NS(content=[NS(text="timeout after remote action")], isError=True)


def setup(tmp_path, session, risk="network", hint=None):
    manager, registry = MCPManager(tmp_path / "mcp.json"), ToolRegistry()
    async def approve(request):
        return "once"
    registry.set_approval_handler(approve)
    tool = NS(name="action", description="fixture", inputSchema={"type": "object", "properties": {}},
              annotations=NS(readOnlyHint=hint))
    config = {"risk": risk, "timeout": 0.02}
    manager._register_tools(registry, "fixture", session, [tool], config)
    return manager, registry, tool, config


@pytest.mark.parametrize("mode", ["disconnect", "wait", "error"])
@pytest.mark.parametrize("risk", ["network", "write", "execute"])
def test_mutating_failure_never_retries_or_suggests_replay(tmp_path, mode, risk):
    async def scenario():
        session = Session(mode)
        _, registry, _, _ = setup(tmp_path, session, risk)
        result = await registry.execute("mcp__fixture__action", {})
        assert session.calls == 1
        assert result["retryable"] is False
        assert "repeat" in result["recovery_hint"].lower()
        if mode != "error":
            assert result["code"] == "mcp_unknown_outcome" and result["partial"]
            assert result["details"]["dispatch_state"] == "unknown"
    asyncio.run(scenario())


@pytest.mark.parametrize("risk,hint,can_retry", [("read", None, True), ("network", True, False),
                                              ("write", True, False), ("network", None, False)])
def test_read_recovery_does_not_override_configured_side_effects(tmp_path, risk, hint, can_retry):
    session = Session()
    _, registry, _, _ = setup(tmp_path, session, risk, hint)
    result = asyncio.run(registry.execute("mcp__fixture__action", {}))
    assert result["retryable"] is can_retry and session.calls == 1


def test_cancel_propagates_and_old_definition_cannot_dispatch_after_reconnect(tmp_path):
    async def scenario():
        session = Session("wait")
        manager, registry, remote, config = setup(tmp_path, session)
        old = registry.get("mcp__fixture__action")
        task = asyncio.create_task(registry.execute(old.name, {}))
        await session.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert "Do not replay" in manager.statuses[0].error
        disconnected = await old.fn()
        assert disconnected.details["dispatch_state"] == "not_dispatched"
        fresh = Session("error")
        manager._register_tools(registry, "fixture", fresh, [remote], config)
        stale = await old.fn()
        assert stale.code == "mcp_stale_connection"
        assert fresh.calls == 0 and session.calls == 1
    asyncio.run(scenario())


def test_timeout_says_how_long_astra_waited(tmp_path):
    async def scenario():
        _, registry, _, _ = setup(tmp_path, Session("wait"), "read")
        return await registry.execute("mcp__fixture__action", {})

    result = asyncio.run(scenario())

    # The exception itself has no text; the message used to end in "TimeoutError: ".
    assert "did not answer mcp__fixture__action within 0.02s" in result["error"]
    assert "TimeoutError" not in result["error"]
    assert result["details"]["timeout_seconds"] == 0.02
    assert result["retryable"] is True


class RpcError(Exception):
    """Shaped like the SDK's error for a JSON-RPC error response."""

    def __init__(self, code, message):
        super().__init__(message)
        self.error = NS(code=code, message=message)


class RejectingSession(Session):
    def __init__(self, code):
        super().__init__()
        self.code = code

    async def call_tool(self, name, arguments):
        self.calls += 1
        raise RpcError(self.code, "Invalid arguments for tool action: path is required")


def test_json_rpc_error_reply_is_the_servers_answer_and_keeps_the_connection(tmp_path):
    async def scenario():
        session = RejectingSession(-32602)
        manager, registry, _, _ = setup(tmp_path, session)
        first = await registry.execute("mcp__fixture__action", {})
        second = await registry.execute("mcp__fixture__action", {})
        return manager, session, first, second

    manager, session, first, second = asyncio.run(scenario())

    assert first["code"] == "mcp_tool_error"
    assert "Invalid arguments for tool action: path is required" in first["error"]
    assert "lost the call result" not in first["error"] and not first["partial"]
    # The server answered, so nothing is torn down and the next call reaches it.
    assert manager._sessions["fixture"] is session
    assert manager.statuses == []
    assert second["code"] == "mcp_tool_error" and session.calls == 2


def test_closed_connection_code_is_still_a_lost_result(tmp_path):
    async def scenario():
        session = RejectingSession(-32000)
        manager, registry, _, _ = setup(tmp_path, session)
        return manager, await registry.execute("mcp__fixture__action", {})

    manager, result = asyncio.run(scenario())

    assert result["code"] == "mcp_unknown_outcome" and result["partial"]
    assert "fixture" not in manager._sessions


def test_call_to_a_disconnected_server_reports_its_state(tmp_path):
    async def scenario():
        session = Session()
        _, registry, _, _ = setup(tmp_path, session, "read")
        await registry.execute("mcp__fixture__action", {})
        return session, await registry.execute("mcp__fixture__action", {})

    session, result = asyncio.run(scenario())

    assert session.calls == 1
    assert result["code"] == "mcp_unavailable"
    assert result["details"]["dispatch_state"] == "not_dispatched"
    assert "is not connected (state: error)" in result["error"]
    # No tool lists tools again, and nothing reconnects when no lifecycle task runs.
    assert "rediscover" not in result["recovery_hint"]
    assert "Nothing is reconnecting" in result["recovery_hint"]


# Real MCP stdio sessions backed by local subprocesses.
@pytest.mark.parametrize("order", ["healthy-only", "slow-first", "slow-last"])
def test_mcp_timeout_keeps_other_stdio_server_callable(tmp_path, monkeypatch, order):
    monkeypatch.setenv("AGENT_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MCP_RECONNECT_INTERVAL", "60")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.chdir(tmp_path)

    # Accept stdin but never respond to initialize. Exit when stdin closes.
    slow = {
        "command": sys.executable,
        "args": ["-I", "-c", "import sys; sys.stdin.buffer.read()"],
        "startup_timeout": 3,
    }
    healthy = {"command": sys.executable, "args": ["-I", "-c", _PEER, str(tmp_path / "healthy")],
               "startup_timeout": 20}
    servers = {"healthy": healthy}
    if order == "slow-first":
        servers = {"slow": slow, **servers}
    elif order == "slow-last":
        servers["slow"] = slow
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"servers": servers}), encoding="utf-8")

    async def scenario():
        manager = MCPManager(config, startup_concurrency=2)
        lifecycle = manager.start_background(ToolRegistry())
        try:
            async with asyncio.timeout(28):
                while not lifecycle.done():
                    current = {s.name: s for s in manager.statuses}
                    if set(current) == set(servers) and all(
                        s.state != "connecting" for s in current.values()
                    ):
                        break
                    await asyncio.sleep(0.05)
            statuses = {s.name: s for s in manager.statuses}
            if "slow" in servers:
                assert statuses["slow"].state == "error"
                assert "timed out" in statuses["slow"].error
            assert statuses["healthy"].state == "ready"
            # A cached ready state alone does not prove the transport survived.
            session = manager._sessions.get("healthy")
            assert session is not None, "The healthy server disappeared"
            tools = await asyncio.wait_for(session.list_tools(), timeout=5)
            assert "ping" in {tool.name for tool in tools.tools}
            assert not lifecycle.done(), "The background reconnect loop exited"
            if "slow" in servers:
                assert "cleanup warning" not in statuses["slow"].error
        finally:
            await asyncio.wait_for(manager.close(), timeout=10)

    asyncio.run(scenario())


# A real stdio peer with observable process lifetimes. Each child records its
# PID on receiving initialize, so cancellation never depends on a startup sleep.
_PEER = """
import json, os, sys, time
from pathlib import Path

path = Path(sys.argv[1])
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    reply = {"jsonrpc": "2.0", "id": request["id"]}
    if request["method"] == "initialize":
        path.with_suffix(f".{os.getpid()}.pid").touch()
        if path.with_suffix(".hang").exists():
            continue
        if path.with_suffix(".fail").exists():
            reply["error"] = {"code": -32603, "message": "fixture initialization failed"}
        else:
            reply["result"] = {"protocolVersion": request["params"]["protocolVersion"],
                               "capabilities": {"tools": {}}, "serverInfo": {"name": "fixture", "version": "1"}}
    elif request["method"] == "tools/list":
        reply["result"] = {"tools": [{"name": "ping", "inputSchema": {"type": "object"}}]}
    elif request["method"] == "tools/call":
        with path.with_suffix(".writes").open("a") as output:
            print("committed", file=output)
        sys.exit(0)  # The write happened, but no reply reached the client.
    print(json.dumps(reply), flush=True)
if path.with_suffix(".hold").exists():
    path.with_suffix(".closing").touch()
    deadline = time.monotonic() + 5
    while path.with_suffix(".hold").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
"""


@pytest.fixture
def peers(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("MCP_RECONNECT_INTERVAL", "60")
    config = tmp_path / "mcp.json"
    servers = {name: {"command": sys.executable, "args": ["-I", "-c", _PEER, str(tmp_path / name)],
                      "risk": "write", "timeout": 3}
               for name in ("first", "second")}
    config.write_text(json.dumps({"servers": servers}), encoding="utf-8")
    return MCPManager(config, startup_concurrency=2)


async def _until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


def _pids(tmp_path, name="*"):
    return {int(p.stem.split(".")[-1]) for p in tmp_path.glob(f"{name}.*.pid")}


def _assert_reaped(tmp_path):
    from agent.runtime.process_env import pid_alive

    pids = _pids(tmp_path)
    assert len(pids) >= 2
    assert not {pid for pid in pids if pid_alive(pid)}


@pytest.mark.parametrize("cause", ["requested", "initialization-error", "lost-write-reply"])
def test_reconnect_first_stdio_server_preserves_live_peer(peers, tmp_path, cause):
    async def approve(request):
        return "once"

    async def scenario():
        fail_first = cause == "initialization-error"
        fail = tmp_path / "first.fail"
        if fail_first:
            fail.touch()
        registry = ToolRegistry(artifact_dir=tmp_path / "artifacts")
        registry.set_approval_handler(approve)
        lifecycle = peers.start_background(registry)
        try:
            await _until(lambda: len(peers.statuses) == 2 and all(s.state != "connecting" for s in peers.statuses))
            assert [s.state for s in peers.statuses] == ["error" if fail_first else "ready", "ready"]
            if fail_first:
                assert "fixture initialization failed" in peers.statuses[0].error
                fail.unlink()
            second = peers._sessions["second"]
            assert (await asyncio.wait_for(second.list_tools(), 5)).tools[0].name == "ping"
            first = peers._sessions.get("first")
            if cause == "lost-write-reply":
                result = await registry.execute("mcp__first__ping", {})
                assert result["code"] == "mcp_unknown_outcome" and not result["retryable"]
            else:
                peers.request_reconnect("first")
            await _until(lambda: all(s.state == "ready" for s in peers.statuses) or lifecycle.done())
            assert not lifecycle.done()
            assert peers._sessions["first"] is not first
            assert peers._sessions["second"] is second
            for session in (peers._sessions["first"], second):
                assert (await asyncio.wait_for(session.list_tools(), 5)).tools[0].name == "ping"
            assert len(_pids(tmp_path, "first")) == 2
            assert len(_pids(tmp_path, "second")) == 1
            if cause == "lost-write-reply":
                assert (tmp_path / "first.writes").read_text().splitlines() == ["committed"]
        finally:
            await asyncio.wait_for(peers.close(), 10)
        assert lifecycle.done() and not peers._sessions
        _assert_reaped(tmp_path)

    asyncio.run(scenario())


@pytest.mark.parametrize("background", [True, False])
def test_cancel_stdio_startup_reaps_both_processes(peers, tmp_path, background):
    async def scenario():
        (tmp_path / "first.hang").touch()
        registry = ToolRegistry()
        task = peers.start_background(registry) if background else asyncio.create_task(peers.load(registry))
        try:
            await _until(lambda: len(_pids(tmp_path)) == 2)
            if not background:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10)
        finally:
            await asyncio.wait_for(peers.close(), 10)
        assert task.done() and not peers._sessions
        _assert_reaped(tmp_path)

    asyncio.run(scenario())


def test_cancelling_close_while_stdio_peer_exits_still_reaps_children(peers, tmp_path):
    async def scenario():
        hold = tmp_path / "second.hold"
        hold.touch()
        lifecycle = peers.start_background(ToolRegistry())
        try:
            await _until(lambda: len(peers.statuses) == 2 and all(s.state == "ready" for s in peers.statuses))
            closing = asyncio.create_task(peers.close())
            await _until((tmp_path / "second.closing").exists)
            closing.cancel()
            hold.unlink()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(closing, 10)
            assert lifecycle.done() and not peers._sessions
            _assert_reaped(tmp_path)
        finally:
            hold.unlink(missing_ok=True)
            await peers.close()

    asyncio.run(scenario())


def test_reloading_stdio_connections_reaps_original_children(peers, tmp_path):
    from agent.runtime.process_env import pid_alive

    async def scenario():
        registry = ToolRegistry()
        try:
            await peers.load(registry)
            old = _pids(tmp_path)
            assert len(old) == 2
            await peers.load(registry)
            assert not any(pid_alive(pid) for pid in old)
            assert set(peers._sessions) == {"first", "second"}
            for session in peers._sessions.values():
                assert (await asyncio.wait_for(session.list_tools(), 5)).tools[0].name == "ping"
        finally:
            await asyncio.wait_for(peers.close(), 10)
        _assert_reaped(tmp_path)

    asyncio.run(scenario())
