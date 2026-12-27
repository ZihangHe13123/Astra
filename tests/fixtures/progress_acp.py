#!/usr/bin/env python3
"""Local ACP server for live desktop and paired phone tests. Two gates let both clients see the same run."""

import json
import sys
import time
from pathlib import Path

root = Path(__file__).parent


def send(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)


def event(call, status, kind="read", **extra):
    send(method="session/update", params={"sessionId": "fixture", "update": {
        "sessionUpdate": "tool_call" if status == "in_progress" else "tool_call_update",
        "toolCallId": f"PRIVATE_TIMELINE_{call}", "kind": kind, "status": status, **extra,
    }})


def wait(marker):
    start = time.monotonic()
    while not (root / marker).exists():
        if time.monotonic() - start > 90:
            raise TimeoutError(marker)
        time.sleep(0.05)


for raw in sys.stdin:
    message = json.loads(raw)
    number, method = message["id"], message["method"]
    if method == "initialize":
        send(id=number, result={"protocolVersion": 1})
    elif method == "session/new":
        send(id=number, result={"sessionId": "fixture", "modes": {"availableModes": [{"id": "auto"}]}})
    elif method == "session/prompt":
        for i in range(24):
            event(i, "in_progress", rawInput={"path": f"/private/PRIVATE_TIMELINE_PATH/record-{i}.md"})
            event(i, "completed", rawOutput={"content": "PRIVATE_TIMELINE_BODY"})
        event(24, "in_progress", "execute", rawInput={"command": "PRIVATE_TIMELINE_COMMAND"})
        event(25, "in_progress", rawInput={"path": "/private/PRIVATE_TIMELINE_PATH/清单.md"})
        (root / "progress-started").touch()
        wait("progress-next")
        event(25, "completed")
        event(25, "completed")
        event(24, "in_progress", "execute")
        wait("progress-end")
        event(24, "completed", "execute")
        send(method="session/update", params={"sessionId": "fixture", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "TIMELINE_REPORT"}}})
        send(id=number, result={"stopReason": "end_turn"})
    else:
        send(id=number, result={})
