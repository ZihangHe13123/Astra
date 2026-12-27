#!/usr/bin/env python3
"""Deterministic stand-in used by external worker tests and desktop/paired-phone acceptance."""

import json
import os
import sys
import time
import uuid
from pathlib import Path

here = Path(__file__).resolve().parent
args = sys.argv[1:]


def option(short, long):
    return next((args[args.index(k) + 1] for k in (short, long) if k in args), "")


def say(kind, **more):
    print(json.dumps(dict(type=kind, **more)), flush=True)


if args[:2] == ["mcp", "list"]:
    assert "--json" in args and not sys.stdin.read()
    servers = here / "servers"
    print(servers.read_text() if servers.exists() else "[]")
    sys.exit(0)

text = sys.stdin.read()
resuming = "resume" in args
session = args[args.index("resume") + 1] if resuming else str(uuid.uuid4())
mode = option("-s", "--sandbox")
report = Path(option("-o", "--output-last-message"))
with (here / "calls.jsonl").open("a") as f:
    print(
        json.dumps(
            dict(
                args=args,
                session=session,
                resumed=resuming,
                mode=mode,
                text=text,
                cwd=os.getcwd(),
                model=option("-m", "--model"),
                env=sorted(os.environ),
                home=os.environ.get("CODEX_HOME"),
                temporary=os.environ.get("TMPDIR"),
            )
        ),
        file=f,
    )
assert args[0] == "exec" and args[-1] == "-" and "--json" in args
assert mode in ("workspace-write", "read-only") and "--last" not in args
if resuming:
    assert args.index(mode) < args.index("resume")
    if (here / "lost").exists():
        sys.exit(f"Error: thread/resume: thread/resume failed: no rollout found for thread id {session} (code -32600)")
if (here / "login").exists():
    sys.exit("Not logged in. Run codex login. SECRET_IN_STDERR")
if (here / "outdated").exists():
    sys.exit("error: unexpected argument '--ignore-rules' found. SECRET_IN_STDERR")
if (here / "wrong").exists():
    session = str(uuid.uuid4())
if (here / "invalid").exists():
    session = "--last"
say("thread.started", thread_id=session)
say("item.completed", item=dict(type="error", message="nonfatal warning"))
if "REPLAY" in text:
    say("item.completed", item=dict(type="command_execution", id="item_99", status="completed", exit_code=99))
say("turn.started")
if "OVERLONG" in text:
    sys.stderr.write("SECRET_ERROR" * 30000)
    print('{"text":"' + 'x' * 2200000 + 'SECRET_LINE"}', flush=True)
    print("[]", flush=True)
    say("item.completed", item=dict(type="command_execution", id="item_0", status="completed", exit_code=0))
say("item.completed", item=dict(type="agent_message", text="interim SECRET_IN_PROGRESS"))
if "WAIT" in text:
    if os.environ.get("TMPDIR"):
        (Path(os.environ["TMPDIR"]) / ("fixture-" + here.parent.name)).write_text("temporary code")
    (here / "started").touch()
    while not (here / "go").exists():
        time.sleep(0.05)
if (here / "timeline").exists():
    say("item.started", item=dict(type="command_execution", id="item_8", command="cat PRIVATE_FILE"))
    say("item.completed", item=dict(type="command_execution", id="item_8", status="completed" if not resuming else "failed",
                                    exit_code=7 if resuming else 0, aggregated_output="SECRET_CODEX_MARKER"))
if "INTERLEAVED" in text:
    for item_id in ("item_7", "item_8"):
        say("item.started", item=dict(type="command_execution", id=item_id, command="SECRET_ARGUMENT"))
    say("item.completed", item=dict(type="command_execution", id="item_8", exit_code=0, status="completed"))
    if "DUPLICATE" in text:
        say("item.completed", item=dict(type="command_execution", id="item_8", status="completed", exit_code=0))
        say("item.started", item=dict(type="command_execution", id="item_8"))
        say("item.completed", item=dict(type="command_execution", id="item_9", status="failed", exit_code=7,
                                        aggregated_output="SECRET_CONTENT"))
    say("item.started", item=dict(type="command_execution", id="/private/SECRET_PATH"))
say(
    "item.completed",
    item=dict(
        type="command_execution",
        id="item_7",
        command="rg SECRET_ARGUMENT",
        exit_code=1,
        status="failed",
        aggregated_output="Command denied by sandbox",
    ),
)
if (here / "fail").exists():
    say("turn.failed", error=dict(message=(here / "fail").read_text() or "SECRET_FAILURE"))
    sys.exit(1)
if not (here / "missing").exists():
    msg = "review \U0001f680" if not resuming else "updated report"
    if "LONG" in text:
        msg += "x" * 30000
    report.write_text(msg)
    say("item.completed", item=dict(type="agent_message", text=msg))
if (here / "partial").exists():
    print('{"type":"turn.compl')
    sys.exit(0)
say("turn.completed", usage=dict(input_tokens=23, output_tokens=4))
if (here / "unfinished").exists():
    say("turn.started")
if (here / "badexit").exists():
    sys.exit(7)
