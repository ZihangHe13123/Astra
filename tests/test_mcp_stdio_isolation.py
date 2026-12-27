"""Check MCP log isolation with real stdio child processes."""

import asyncio
import json
import sys

import pytest

from agent.runtime import mcp as runtime
from agent.runtime.tools.registry import ToolRegistry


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


def test_stdio_logs_keep_distinct_portable_names_across_reconnects(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    monkeypatch.setenv("AGENT_LOG_DIR", str(logs))
    names = ("group/files", r"group\files", "group_files", "Group_files", "文档" * 90, "../local:tools")
    config = tmp_path / "mcp.json"
    servers = {
        name: {"command": sys.executable, "args": ["-I", "-c", _PEER, str(tmp_path / f"p{i}")]}
        for i, name in enumerate(names)
    }
    config.write_text(json.dumps({"servers": servers}), encoding="utf-8")

    async def run():
        manager = runtime.MCPManager(config)
        try:
            await asyncio.wait_for(manager.load(ToolRegistry()), 15)
            assert {s.name for s in manager.statuses if s.state == "ready"} == set(names), manager.statuses
            for name in names:
                page = await asyncio.wait_for(manager._sessions[name].list_tools(), 5)
                assert [tool.name for tool in page.tools] == ["ping"]
        finally:
            await asyncio.wait_for(manager.close(), 10)

    asyncio.run(run())
    first = {path.name: path.read_bytes() for path in logs.iterdir()}
    assert len({name.casefold() for name in first}) == len(names)
    assert "mcp-group_files.log" in first
    assert all(name.isascii() and not set(name) & set('<>:"/\\|?*') and len(name) < 128 for name in first)
    asyncio.run(run())
    assert set(logs.iterdir()) == {logs / name for name in first}
    for name, initial in first.items():
        current = (logs / name).read_bytes()
        assert initial and current.startswith(initial) and len(current) > len(initial)


def test_stdio_log_does_not_append_through_a_link(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setenv("AGENT_LOG_DIR", str(logs))
    target = tmp_path / "unchanged.txt"
    target.write_bytes(b"unchanged")
    try:
        (logs / "mcp-plain.log").symlink_to(target)
    except (NotImplementedError, OSError):
        pytest.skip("symbolic links unavailable")
    config = tmp_path / "mcp.json"
    raw = {"command": sys.executable, "args": ["-I", "-c", _PEER, str(tmp_path / "probe")]}
    config.write_text(json.dumps({"servers": {"plain": raw}}), encoding="utf-8")

    async def run():
        manager = runtime.MCPManager(config)
        try:
            await asyncio.wait_for(manager.load(ToolRegistry()), 10)
            assert manager.statuses[0].state == "error"
        finally:
            await asyncio.wait_for(manager.close(), 10)

    asyncio.run(run())
    assert target.read_bytes() == b"unchanged"
    assert not list(tmp_path.glob("probe.*.pid"))
