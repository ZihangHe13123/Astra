"""Human-owned CLI for an isolated coding task, independent of the regular chat's tools."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
import uuid
from pathlib import Path

from agent.sandbox.transaction import TOOLS, Transaction


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="astra sandbox",
        description="Work on a private Docker copy, review or discard it, and explicitly approve eligible writebacks.",
    )
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("list", help="find this owner's transactions for the current project after an interruption")
    start = sub.add_parser("start", help="copy explicitly selected working files into a new strict task")
    start.add_argument("files", nargs="+", help="ordinary paths relative to the project")
    start.add_argument("--image", default="python:3.12-slim", help="trusted, preinstalled Linux Python image")
    start.add_argument("--timeout", type=int, default=30, help="foreground command timeout, 1–120 seconds")
    start.add_argument("--allow-writeback", action="store_true", help="enable a later separate host approval")
    start.add_argument(
        "--new",
        dest="new_paths",
        action="append",
        metavar="PATH",
        help="declare one absent output under an existing directory",
    )
    for action in ("call", "ask", "status", "review", "discard", "purge", "plan", "apply", "reconcile", "restore-missing"):
        child = sub.add_parser(action)
        child.add_argument("id")
        if action == "purge":
            child.add_argument(
                "--include-originals", action="store_true", help="also remove the originals retained after writeback"
            )
        if action == "plan":
            child.add_argument("paths", nargs="+", help="exact selection of changed files")
            child.add_argument(
                "--full", action="store_true", help="include exact bytes for binary or incomplete previews"
            )
        if action in {"apply", "restore-missing"}:
            child.add_argument("approval_digest")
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


def _task_client(client, source: Path, conversation: Path):
    from agent.runtime.claude_code_provider import COMMAND_ENV, ClaudeCodeProvider, claude_command
    from agent.runtime.llm import LLMClient
    from agent.sandbox.strict_docker import host_search_dirs
    from agent.sandbox.strict_files import within_directory

    provider = getattr(client, "provider", None)
    if not isinstance(provider, ClaudeCodeProvider):
        return client
    source = source.resolve()
    if within_directory(conversation, source):
        raise PermissionError("strict model workspace must be outside the source")
    search_path = os.pathsep.join(host_search_dirs(source))
    command = provider.command or claude_command(search_path=search_path)
    if not command:
        raise ValueError("strict task requires the installed Claude Code CLI for this model")
    executable = Path(command).resolve()
    if within_directory(Path(command), source):
        raise PermissionError(f"strict tasks require {COMMAND_ENV} to name a Claude Code CLI outside the source")
    configured = os.getenv("CLAUDE_CONFIG_DIR", "").strip()
    credentials = Path(configured).expanduser() if configured else Path.home() / ".claude"
    if within_directory(credentials, source):
        raise PermissionError("strict tasks require the Claude Code configuration outside the source")
    work = conversation / "model-workdir"
    work.mkdir(mode=0o700)
    return LLMClient(
        client.config,
        provider=ClaudeCodeProvider(
            client.config,
            command=str(executable),
            private_workspace=str(work),
            search_path=search_path,
            config_directory=str(credentials.resolve()) if configured else None,
        ),
    )


async def ask(txn: Transaction, prompt: str, client) -> dict:
    from agent.core.msg import ContentBlock, Msg
    from agent.runtime.react import ReActAgent

    state = txn.status()
    if state["state"] != "active":
        raise ValueError("ask requires an active strict task")
    # Each model turn gets its own canonical history. Only the task's file copy is shared.
    root = txn.root / "conversations" / uuid.uuid4().hex
    root.mkdir(mode=0o700, parents=True)
    client = _task_client(client, Path(state["source"]), root)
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
        txn = await Transaction.start(
            source,
            args.files,
            owner=owner,
            image=args.image,
            timeout=args.timeout,
            allow_writeback=args.allow_writeback,
            new_paths=args.new_paths,
        )
        result = {"id": txn.id, "state": "active", "admitted": txn.status()["admitted"]}
        if args.allow_writeback:
            result.update(may_request_writeback=True, declared_new=sorted(args.new_paths or []))
        return result
    txn = Transaction.open(source, args.id, owner=owner)
    if args.action in {"plan", "apply", "reconcile", "restore-missing"}:
        from agent.sandbox import writeback

        if args.action == "plan":
            return writeback.plan(txn, args.paths, full=args.full)
        if args.action == "reconcile":
            return writeback.reconcile(txn)
        operation = writeback.apply if args.action == "apply" else writeback.restore_missing
        return operation(txn, args.approval_digest, confirm_on_terminal)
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
    if args.action == "purge":
        return txn.purge(source, include_originals=args.include_originals)
    return await txn.observe()


def confirm_on_terminal(action: str, review: dict) -> bool:
    if not sys.stdin.isatty():
        raise PermissionError("writeback approval requires the operator's controlling terminal")
    phrase = f"{action.upper()} {secrets.token_hex(4)}"
    with open("/dev/tty", "w", encoding="utf-8") as display, open("/dev/tty", encoding="utf-8") as keyboard:
        print(json.dumps(review, ensure_ascii=True, indent=2), file=display)
        print(f"To {action} exactly these files, type {phrase}", file=display, flush=True)
        return keyboard.readline(100).rstrip("\r\n") == phrase


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    source = Path(os.environ.get("ASTRA_WORKSPACE") or Path.cwd())
    try:
        if args.action in {"start", "call", "ask", "plan", "apply", "restore-missing"}:
            from agent.cli.environment import load_project_env

            load_project_env(Path(__file__).resolve().parents[2])
        result = asyncio.run(dispatch(args, source, "local-cli"))
        # JSON quoting protects the terminal from control sequences in task output/filenames.
        print(json.dumps(result, ensure_ascii=True, indent=2))
        if args.action in {"reconcile", "restore-missing"} and result.get("state") in {
            "writeback_unknown",
            "writeback_partial",
        }:
            return 3
        return int(bool(result.get("error")))
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        print(json.dumps({"error": str(exc), "notes": getattr(exc, "__notes__", [])}), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("strict task interrupted; inspect its status or discard it", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
