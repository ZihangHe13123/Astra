#!/usr/bin/env python3
"""Synthetic stream-json from local, offline Claude Code samples. Its tool result deliberately contains a whole file."""
import json
import os
import signal
import sys
import time
from pathlib import Path

folder = Path(__file__).parent
args = sys.argv[1:]
stream = args[args.index("--output-format") + 1] == "stream-json"
if stream:
    assert "--verbose" in args
resume = "--resume" in args
session = args[args.index("--resume" if resume else "--session-id") + 1]
task = sys.stdin.read()
with (folder / "calls.jsonl").open("a") as f:
    print(json.dumps({"pid": os.getpid(), "group": os.getpgrp(), "text": task, "session": session, "resumed": resume,
                      "args": args}), file=f)


def emit(kind, **more):
    if stream:
        print(json.dumps(dict(type=kind, session_id=session, **more)), flush=True)


def use(name, key, parent=None, **more):
    block = dict(type="tool_use", name=name, id=key, input={"file_path": "/private/HIDDEN_DIRECTORY/检查.md",
                                                           "content": "HIDDEN_ARGUMENT"})
    emit("assistant", message={"content": [block]}, parent_tool_use_id=parent, **more)


def done(key, parent=None, error=False, **info):
    block = dict(type="tool_result", tool_use_id=key, content="HIDDEN_BODY", is_error=error)
    emit("user", message={"content": [block]}, parent_tool_use_id=parent, tool_use_result=info)


emit("system", subtype="init")
use("Edit", "replayed", isReplay=True)
emit("system", subtype="task_progress", description="HIDDEN_BODY")
if resume:
    use("Grep", "same")
    done("same")
else:
    use("Read", "same")
    done("same", file={"content": "HIDDEN_BODY"})
    done("same")
    use("Agent", "outer")
    done("outer", isAsync=True, status="async_launched")
    use("Agent", "sibling")
    done("sibling", isAsync=True, status="async_launched")
    use("Read", "nested", "outer")
    use("Edit", "nested", "sibling")
    use("Agent", "grandparent", "outer")
    use("Bash", "invisible", "grandparent")
    done("invisible", "grandparent")
    done("nested", "outer")
    done("nested", "sibling", error=True)
    emit("system", subtype="task_notification", tool_use_id="sibling", status="completed", summary="HIDDEN_BODY")
    use("Bash", "blocked")
    emit("system", subtype="permission_denied", tool_use_id="blocked", message="HIDDEN_BODY")
    done("blocked", error=True)
    if stream and "HUGE" in task:
        print('{"type":"user","message":{"content":"' + "z" * 3_000_000 + 'HIDDEN_BODY"}}', flush=True)
        print('not-json HIDDEN_BODY', flush=True)
        print("HIDDEN_BODY" * 30000, file=sys.stderr)
    emit("result", is_error=False, result="PRELIMINARY", total_cost_usd=0.05, duration_ms=22)

if "DRAIN_ON_STOP" in task:
    def finish(*_):
        time.sleep(0.25)  # the CLI needs time to persist its conversation and accumulated cost
        (folder / "saved").write_text(session)
        emit("result", is_error=False, result="HIDDEN_LATE_REPLY")
        sys.exit(0)

    signal.signal(signal.SIGTERM, finish)

if "WAIT" in task or (folder / "hold").exists():
    (folder / "started").touch()
    deadline = time.monotonic() + 60
    while not (folder / "go").exists() and time.monotonic() < deadline:
        time.sleep(0.04)
if "CUT" in task and stream:
    print('{"type":"result","result":"unfinished HIDDEN_BODY', end="", flush=True)
    sys.exit(1)
if not resume:
    emit("system", subtype="task_notification", tool_use_id="outer", status="completed", summary="HIDDEN_BODY")

denials = [] if resume else [{"tool_name": "Bash", "tool_use_id": "blocked",
                             "tool_input": {"command": "git push", "content": "HIDDEN_BODY"}}]
print(json.dumps(dict(type="result", session_id=session, is_error=False, result="Updated" if resume else "Final answer",
                      total_cost_usd=0.75 if resume else 0.5, duration_ms=2300, permission_denials=denials,
                      usage={"example": "HIDDEN_BODY"})), flush=True)
