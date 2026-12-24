"""Executable completion criteria bound to a goal and its original workspace."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from .shell_parse import ParserBudgetExceeded, inspect_shell
from .workspace_file import open_regular_file, relative_file


def normalize_checks(checks: object) -> list[dict]:
    if not isinstance(checks, list) or not 1 <= len(checks) <= 12:
        raise ValueError("Supply between 1 and 12 goal checks.")
    normalized = []
    for check in checks:
        if not isinstance(check, dict):
            raise ValueError("Each goal check must be an object.")
        kind = check.get("type")
        fields = {"command": {"command"}, "artifact": {"path", "sha256"}, "github_job": {"repo", "id", "sha"}}
        if not isinstance(kind, str) or kind not in fields or check.keys() - (fields[kind] | {"type"}):
            raise ValueError("Use a command, artifact or github_job check with its declared fields.")
        if kind == "command":
            command = check.get("command")
            if not isinstance(command, str) or not command.strip() or len(command) > 2000 or "\0" in command:
                raise ValueError("Supply a bounded command to execute in the goal workspace.")
            if hides := _hides_failure(command):
                raise ValueError(f"This check could pass although a step failed. {hides}")
            result = {"type": kind, "command": command.strip()}
        elif kind == "artifact":
            result = {"type": kind, "path": relative_file(check.get("path"))}
            if "sha256" in check:
                if not isinstance(check["sha256"], str) or not re.fullmatch("[0-9a-fA-F]{64}", check["sha256"]):
                    raise ValueError("Artifact sha256 must be a full SHA-256 digest.")
                result["sha256"] = check["sha256"].lower()
        else:
            repo, ident, sha = check.get("repo"), check.get("id"), check.get("sha")
            if (not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*", repo)
                    or len(repo) > 140 or type(ident) is not int or not 0 < ident <= 2**63-1
                    or not isinstance(sha, str) or not re.fullmatch("[0-9a-fA-F]{40}", sha)):
                raise ValueError("A GitHub Actions job needs owner/repo, a numeric job id and its full commit SHA.")
            result = {"type": kind, "repo": repo, "id": ident, "sha": sha.lower()}
        if result in normalized:
            raise ValueError("Each goal check must be distinct.")
        normalized.append(result)
    return normalized


def label(check: dict) -> str:
    if check["type"] == "github_job":
        return f"{check['repo']} job {check['id']} @ {check['sha'][:12]}"
    return check.get("command") or check["path"]


def _artifact(root: Path, check: dict) -> tuple[str, str]:
    path = root / check["path"]
    try:
        with open_regular_file(path) as stream:
            before = os.fstat(stream.fileno())
            if not before.st_size:
                return "failed", "File is empty."
            if expected := check.get("sha256"):
                checksum = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    checksum.update(chunk)
                digest = checksum.hexdigest()
                after = path.lstat()
                if (not os.path.samestat(before, after) or before.st_size != after.st_size
                        or before.st_mtime_ns != after.st_mtime_ns):
                    return "pending", "File changed during verification."
                if digest != expected:
                    return "failed", f"SHA-256 mismatch ({digest})."
            return "passed", f"{before.st_size} bytes" + (f", SHA-256 {expected}" if expected else "")
    except FileNotFoundError:
        return "failed", "File is missing."
    except (OSError, ValueError) as exc:
        return "failed", f"Cannot verify this file ({type(exc).__name__})."


def _hides_failure(command: str) -> str:
    """Suggest a rewrite while the person or model can still change the check."""
    if sys.platform == "win32":
        return ""
    try:
        shell = inspect_shell(command)
    except (ValueError, ParserBudgetExceeded):
        return ""
    if not shell.commands:
        return ""
    conditional = chain = False
    jobs = waited = 0
    ended = False
    for part in shell.commands:
        ops, words = part.operators_before, part.raw_words
        condition = words[:1] in {("if",), ("elif",), ("while",), ("until",)}
        if "&" in ops:
            jobs += 1
            if words in {("wait", "$!"), ("wait", '"$!"')}:
                waited += 1
        # A delayed wait or service cleanup is unambiguous only with a single job.
        if jobs == 1 and words[:1] in {("wait",), ("kill",)}:
            ended = len(words) > 1
        if "||" in ops:
            chain = False  # The author supplied a failure branch.
        elif "&&" in ops:
            chain = True
        elif not part.piped:
            if chain and not conditional:
                return "Put the steps joined by && in a separate check so later steps cannot hide their failure."
            conditional = condition
            chain = False
        nested = sum(not shell.substitutions[i].arithmetic for i in part.substitutions)
        if not nested:
            continue
        if condition:
            words = words[1:]
        if nested == 1 and len(words) == 1 and re.match(r"[a-zA-Z_][a-zA-Z_0-9]*=", words[0]):
            continue
        # Empty or negated comparisons can succeed even when the substitution failed.
        if (nested == 1 and words[:1] in {("test",), ("[",), ("[[",)}
                and not {"-z", "!", "!=", '""', "''"} & set(words)):
            continue
        return 'Save the output in a variable first, then use it in the next step, e.g. `V=$(cmd); test -z "$V"`.'
    if shell.background and shell.source[shell.commands[-1].end:].lstrip().startswith("&"):
        jobs += 1
    if jobs != waited and not (jobs == 1 and ended):
        return "Follow a background job with wait $!, or stop the one service a check starts with kill."
    return ""


def _command_check(command: str) -> str:
    """Use errexit for POSIX sequences, including checks bound by earlier versions."""
    if sys.platform == "win32":
        return command
    try:
        if len(inspect_shell(command).commands) < 2:
            return command  # Its exit code is already the one that counts.
    except (ValueError, ParserBudgetExceeded):
        return command
    return f"set -e\n{command}"


async def _shell(check: dict, execute: Callable[..., Awaitable[dict]]) -> tuple[str, str]:
    github = check["type"] == "github_job"
    if github:
        command = (f"gh api --hostname github.com repos/{check['repo']}/actions/jobs/{check['id']}"
                   ' --jq "{id,head_sha,status,conclusion}"')
    else:
        command = _command_check(check["command"])
    result = await execute("execute_shell", {"command": command, "foreground_yield_ms": 0})
    execution = result.get("execution")
    if not isinstance(execution, dict):
        return "pending", f"No execution receipt ({result.get('code') or 'unavailable'})."
    code = execution.get("exit_code")
    if execution.get("status") != "completed" or type(code) is not int:
        return "pending", f"No completed execution receipt ({result.get('code') or execution.get('status') or 'unavailable'})."
    if code != 0:
        return ("pending", f"GitHub job lookup exited {code}.") if github else ("failed", f"Exit code {code}.")
    if result.get("error"):
        return "pending", "The tool reported an error."
    if execution.get("pipeline_upstream") == "unverified":
        return "pending", "Exit code 0 with pipefail disabled. Verify the upstream command directly."
    if not github:
        return "passed", "Exit code 0."
    try:
        job = json.loads(result["output"])
    except (KeyError, TypeError, ValueError):
        job = None
    if (not isinstance(job, dict) or type(job.get("id")) is not int or job["id"] != check["id"]
            or str(job.get("head_sha") or "").lower() != check["sha"]):
        return "pending", "GitHub did not return the selected job and commit."
    if job.get("status") != "completed":
        status = str(job.get("status") or "unknown")
        return ("running" if status in {"queued", "in_progress", "waiting", "pending", "requested"} else "pending",
                f"GitHub job status: {status[:50]}.")
    conclusion = job.get("conclusion")
    if conclusion == "success":
        return "passed", "GitHub job completed successfully."
    if isinstance(conclusion, str) and conclusion in {
            "failure", "skipped", "neutral", "cancelled", "timed_out", "action_required", "stale", "startup_failure"}:
        return "failed", f"GitHub job concluded {conclusion}."
    return "pending", "GitHub has no final conclusion."


def waiting_for_workspace(goal: dict) -> list[dict]:
    return [{"check": check, "state": "pending", "detail": "Open the original goal workspace to verify this check."}
            for check in goal["checks"]]


async def evaluate_checks(goal: dict, workspace: Callable[[], Path], execute: Callable[..., Awaitable[dict]]) -> list[dict]:
    results = {}
    root = Path(goal["workspace"])
    # Build/test commands can create or replace artifacts. Inspect their final state, then report in declaration order.
    order = {"command": 0, "artifact": 1, "github_job": 2}
    for index, check in sorted(enumerate(goal["checks"]), key=lambda item: order[item[1]["type"]]):
        if workspace() != root:
            return waiting_for_workspace(goal)
        elif check["type"] == "artifact":
            state, detail = await asyncio.to_thread(_artifact, root, check)
        else:
            try:
                state, detail = await _shell(check, execute)
            except (OSError, RuntimeError) as exc:
                state, detail = "pending", f"The verifier could not execute this check ({type(exc).__name__})."
        results[index] = {"check": check, "state": "pending" if state == "running" else state, "detail": detail,
                          **({"poll": True} if state == "running" else {})}
    return [results[index] for index in range(len(results))] if workspace() == root else waiting_for_workspace(goal)


def receipt_lines(results: list[dict]) -> str:
    return "\n".join(f"[{r['state']}] {label(r['check'])}: {r['detail']}" for r in results)


async def verify_with_checks(goal: dict, messages: list[dict], *, workspace: Callable[[], Path],
                             execute: Callable[..., Awaitable[dict]], save: Callable[[list[dict]], Awaitable[bool]],
                             judge: Callable[[dict, list[dict]], Awaitable[dict]], poll_ci: bool = False) -> dict:
    receipts = []
    if poll_ci and goal.get("check_receipts"):
        previous = goal["check_receipts"]
        waiting = [r["check"] for r in previous if r.get("poll")]
        if waiting:
            fresh = iter(await evaluate_checks({**goal, "checks": waiting}, workspace, execute))
            receipts = [next(fresh) if r.get("poll") else r for r in previous]
    # Before a final decision, rerun every check against the current workspace.
    if not receipts or all(r["state"] == "passed" for r in receipts):
        receipts = await evaluate_checks(goal, workspace, execute)
    if not await save(receipts):
        return {"superseded": True}
    failed = [row for row in receipts if row["state"] == "failed"]
    if failed:
        evidence = receipt_lines(failed)
        return {"met": False, "verifier": "goal-checks", "evidence": evidence, "next_step": "Resolve the failed checks.\n" + evidence}
    if pending := [row for row in receipts if row["state"] != "passed"]:
        return {"pending_checks": True, "poll_ci": all(r.get("poll") for r in pending), "evidence": receipt_lines(receipts)}
    return await judge({**goal, "check_receipts": receipts}, messages)


def parse_gated_goal(argument: str) -> dict:
    try:
        data = json.loads(argument)
    except ValueError as exc:
        raise ValueError('Use /goal gated {"objective":"...","checks":[{"type":"artifact","path":"report.pdf"}]}') from exc
    if (not isinstance(data, dict) or data.keys() - {"objective", "checks", "criteria", "max_rounds"}
            or not isinstance(data.get("objective"), str) or not data["objective"].strip()
            or not isinstance(data.get("criteria", ""), str) or type(data.get("max_rounds", 0)) is not int):
        raise ValueError("Supply an objective and checks, with optional criteria and integer max_rounds.")
    return {**data, "checks": normalize_checks(data.get("checks"))}
