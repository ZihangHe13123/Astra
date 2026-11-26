"""Human-owned CLI for an isolated coding task, independent of the regular chat's tools."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

from agent.sandbox.transaction import TOOLS, Transaction


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="astra sandbox", description="Work on a private Docker copy, review it, then discard it."
    )
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("list", help="find this owner's transactions for the current project after an interruption")
    start = sub.add_parser("start", help="copy explicitly selected working files into a new strict task")
    start.add_argument("files", nargs="+", help="ordinary paths relative to the project")
    start.add_argument("--image", default="python:3.12-slim", help="trusted, preinstalled Linux Python image")
    start.add_argument("--timeout", type=int, default=30, help="foreground command timeout, 1–120 seconds")
    for action in ("call", "ask", "status", "review", "discard"):
        child = sub.add_parser(action)
        child.add_argument("id")
        if action == "call":
            child.add_argument("tool", choices=tuple(TOOLS))
            child.add_argument("arguments", help="JSON object with the tool's string arguments")
        if action == "ask":
            child.add_argument("prompt", help="a new model turn operating exclusively on this task copy")
            child.add_argument("--model", help="configured Astra model profile")
    return p


def configured_client(selected: str | None):
    from agent.cli.channel_models import client_for
    from agent.cli.jobs_commands import job_model_key
    from agent.cli.model_catalog import configured_model_catalog

    entry = configured_model_catalog().resolve_persisted(job_model_key(selected or ""))
    if entry is None:
        raise ValueError("no configured model for this strict task")
    return client_for(entry)


async def ask(txn: Transaction, prompt: str, client) -> dict:
    from agent.core.msg import ContentBlock, Msg
    from agent.runtime.react import ReActAgent

    if txn.status()["state"] != "active":
        raise ValueError("ask requires an active strict task")
    # Each model turn gets its own canonical history. Only the task's file copy is shared.
    root = txn.root / "conversations" / uuid.uuid4().hex
    root.mkdir(mode=0o700, parents=True)
    registry = txn.registry()
    agent = ReActAgent(
        "strict-coding",
        client,
        registry,
        system_prompt=(
            "Work only with the selected task files in /workspace using the supplied tools. "
            "Changes stay in this disposable copy. Report observable results and failures. "
            "A human reviews the candidate and controls its lifecycle outside this conversation."
        ),
        max_iterations=12,
        tool_concurrency=1,
        progressive_tools=False,
        minimal_mode=True,
        vision_cache_root=root / "images",
        query_profile_enabled=False,
        timing_log_enabled=False,
        turn_timeout_seconds=240,
    )
    agent._sandbox = txn
    agent.tool_allowlist = set(TOOLS)
    agent.context.set_session(str(root / "session.jsonl"))
    agent.begin_session()
    try:
        reply = await agent.reply(Msg(sender="user", role="user", content=[ContentBlock.text(prompt)]))
        return {"id": txn.id, "answer": reply.get_text() if reply else "", "state": txn.status()["state"]}
    finally:
        agent.end_session()


async def dispatch(args, source: Path, owner: str) -> dict:
    if args.action == "list":
        return {"transactions": Transaction.list_owned(source, owner)}
    if args.action == "start":
        txn = await Transaction.start(source, args.files, owner=owner, image=args.image, timeout=args.timeout)
        return {"id": txn.id, "state": "active", "admitted": txn.status()["admitted"]}
    txn = Transaction.open(source, args.id, owner=owner)
    if args.action == "call":
        values = json.loads(args.arguments)
        if not isinstance(values, dict):
            raise ValueError("tool arguments must be a JSON object")
        return await txn.registry().execute(args.tool, values, task_id=txn.id, execution_origin="human")
    if args.action == "ask":
        return await ask(txn, args.prompt, configured_client(args.model))
    if args.action == "review":
        return await txn.review()
    if args.action == "discard":
        record = await txn.discard()
        return {"id": txn.id, "state": record["state"], "cleanup": record["cleanup"]}
    return await txn.observe()


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    source = Path(os.environ.get("ASTRA_WORKSPACE") or Path.cwd())
    try:
        if args.action in {"start", "call", "ask"}:
            from agent.cli.environment import load_project_env

            load_project_env(Path(__file__).resolve().parents[2])
        result = asyncio.run(dispatch(args, source, "local-cli"))
        # JSON quoting protects the terminal from control sequences in task output/filenames.
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return int(bool(result.get("error")))
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        print(json.dumps({"error": str(exc), "notes": getattr(exc, "__notes__", [])}), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("strict task interrupted; inspect its status or discard it", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
