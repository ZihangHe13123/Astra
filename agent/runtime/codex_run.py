"""One Codex CLI turn. Forward only the thread ID, command states and final report to the external worker.

Run in the worker's process group with the task on stdin. The CLI owns its credentials, settings and
session history. Its JSONL includes tool inputs and file contents, so never copy the stream into the report.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

if not __package__:  # -I excludes both the checkout and the project's own code.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent.runtime.cli_events import events

# Local integrations run outside the command sandbox. Do not let one start or install an MCP server
# after discovery, or invoke a local hook/notification command in the course of an unattended task.
_NO_EXTENSIONS = ("--disable", "plugins", "--disable", "apps", "--disable", "hooks",
                  "--disable", "skill_mcp_dependency_install", "-c", "notify=[]")


def say(**event) -> None:
    print(json.dumps(event), flush=True)


def valid_thread(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _failure_hint(error: object) -> str:
    """A turn failure can contain a whole provider response, including request URLs. Publish only known reasons."""
    if not isinstance(error, dict):
        return ""
    message = str(error.get("message") or "").lower().replace("_", " ")
    if "refresh token" in message and "sign in again" in message:
        return "Codex could not renew your sign-in. Run codex logout, then codex login."
    if "to use codex with your chatgpt plan" in message:
        return "the current ChatGPT plan does not include Codex. Check the account and plan."
    if "workspace is out of credits" in message:
        return "the workspace is out of credits. Ask a workspace owner to check the balance."
    if "spend cap" in message:
        return "the workspace spend cap has been reached. Ask a workspace owner to review the cap."
    if "usage limit" in message or "insufficient quota" in message or "quota exceeded" in message:
        return "the Codex usage limit has been reached. Check the remaining allowance or wait for it to reset."
    if any(part in message for part in ("401 unauthorized", "token has been invalidated", "token expired",
                                        "token invalidated", "not logged in", "codex login")):
        return "Codex needs you to sign in again with codex login."
    if "model is at capacity" in message:
        return "the selected model is at capacity. Try again later."
    if "model" in message and any(part in message for part in (
            "not supported", "unsupported", "not found", "does not exist", "not available", "do not have access")):
        return "the selected model is unavailable. Check its name and this account's access before choosing another model."
    return ""


def _disable_servers(command: str, folder: str, env: dict[str, str]) -> list[str] | None:
    """An empty mcp_servers table *merges* with the user's servers. Disable each by name instead.

    Ask the CLI for its effective configuration in this copy on each turn. Never log or forward
    the rest of that response (including server environments), and leave stdin for the task.
    """
    try:
        result = subprocess.run([command, "mcp", "list", "--json", *_NO_EXTENSIONS],
                                cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=15, check=True)
        servers = json.loads(result.stdout)
    except (subprocess.SubprocessError, ValueError, RecursionError):
        return None
    if not isinstance(servers, list):
        return None
    names = set()
    for server in servers:
        name = server.get("name") if isinstance(server, dict) else None
        if not isinstance(name, str) or not name or re.search(r"[\ud800-\udfff]", name):
            return None
        # Quote the key inside a TOML table so dots and other punctuation cannot set other options.
        # TOML needs the actual Unicode character, not a pair of JSON surrogate escapes.
        names.add(json.dumps(name, ensure_ascii=False))
    entries = ",".join(name + "={enabled=false}" for name in sorted(names))
    return ["-c", "mcp_servers={" + entries + "}"] if entries else []


def run(options: argparse.Namespace, directory: Path) -> dict:
    session = options.session
    if session and not valid_thread(session):
        return {"reason": "the saved conversation ID is invalid."}
    report = directory / "report.md"
    # The default workspace sandbox also permits the shared /tmp and the caller's TMPDIR.
    # Give builds a private scratch directory, never another task's temporary checkout.
    scratch = directory / "tmp"
    scratch.mkdir(mode=0o700)
    env = {**os.environ, "TMPDIR": str(scratch)}
    servers = _disable_servers(options.command, options.folder, env)
    if servers is None:
        return {"reason": "could not isolate local MCP servers. Check the local MCP settings and Codex CLI version."}
    # --cd and --sandbox belong before resume. Never fall back to the user's most recent conversation.
    # An allow rule can execute outside the sandbox even with approvals set to never.
    args = [options.command, "exec", "--cd", options.folder, "--sandbox",
            "read-only" if options.read_only else "workspace-write",
            "--ignore-rules", "-c", 'approval_policy="never"', *_NO_EXTENSIONS, *servers,
            "-c", "sandbox_workspace_write.network_access=false", "-c", "sandbox_workspace_write.writable_roots=[]",
            "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
            "--json", "--output-last-message", str(report)]
    if options.model != "default":
        args += ["--model", options.model]
    if session:
        args += ["resume", session]
    args.append("-")
    thread = ""
    failure = ""
    started = completed = failed = False
    denials: list[str] = []
    errors = bytearray()
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as proc:
        for event in events(proc, errors):
            kind = event.get("type")
            if kind == "thread.started":
                named = event.get("thread_id")
                if thread or not valid_thread(named) or (session and named != session):
                    failed = True
                    continue
                thread = str(named)
                say(session=thread)
            elif kind == "turn.started":
                # A terminal message from an earlier turn cannot complete a later interrupted turn.
                started = bool(thread)
                completed = False
            elif kind == "turn.failed":
                failed = True
                failure = _failure_hint(event.get("error")) or failure
            elif kind == "turn.completed":
                completed = started
            elif started and not completed and not failed and kind in ("item.started", "item.completed"):
                item = event.get("item")
                if not isinstance(item, dict) or item.get("type") != "command_execution":
                    continue
                code = item.get("exit_code")
                denied = item.get("status") == "declined" or (
                    item.get("status") == "failed" and str(item.get("aggregated_output") or "").strip()
                    == "Command denied by sandbox")
                if denied and len(denials) < 20:
                    denials.append("Command denied by sandbox")
                # Only the CLI's per-run item number, never arbitrary text from a tool.
                label = item.get("id")
                item_id = label if isinstance(label, str) and re.fullmatch(r"item_[0-9]{1,20}", label) else None
                say(type="command", status="denied" if denied else "started" if kind == "item.started" else "returned",
                    item_id=item_id, exit_code=code if type(code) is int else None, at=time.time())
    detail = errors.decode("utf-8", "replace").lower()
    if proc.returncode and session and not thread and f"no rollout found for thread id {session}" in detail:
        return {"reason": "the original Codex conversation is no longer available.", "lost": True}
    if proc.returncode and not thread and "unexpected argument" in detail and "--ignore-rules" in detail:
        return {"reason": "this Codex CLI cannot isolate local rules. Update the CLI before trying again."}
    if proc.returncode and ("codex login" in detail or "not logged in" in detail):
        return {"reason": "sign in with codex login before trying again."}
    if proc.returncode or failed or not completed:
        reason = failure or f"the turn did not finish with a confirmed result (exit {proc.returncode})."
        return {"reason": reason, "denials": denials}
    # An agent_message can be an interim progress update. Only -o holds this turn's final answer.
    answer = report.read_text(encoding="utf-8", errors="replace").strip() if report.is_file() else ""
    if not answer:
        return {"reason": "it returned no final report.", "denials": denials}
    return {"ok": True, "result": answer, "denials": denials}


def main() -> None:
    parser = argparse.ArgumentParser()
    for name in ("command", "folder", "session", "model"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--read-only", action="store_true")
    options = parser.parse_args()
    # Withdrawal signals the entire process group. Unwind the temporary directory as the CLI exits.
    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    start = time.monotonic()
    try:
        # A late scratch write during removal must not replace a confirmed report or the actual failure.
        with tempfile.TemporaryDirectory(prefix="astra-codex-", ignore_cleanup_errors=True) as directory:
            outcome = run(options, Path(directory))
    except OSError as exc:
        outcome = {"reason": f"could not run Codex or read its reply ({exc.strerror})."}
    say(**{"type": "result", "ok": False, "result": "", "seconds": round(time.monotonic() - start, 1), **outcome})


if __name__ == "__main__":
    main()
