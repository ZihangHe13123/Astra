"""One Claude Code print-mode turn. Only filtered progress and the final result go to the worker's file."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

if not __package__:  # launched with -I from inside the assigned project copy
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent.runtime.cli_events import events, startup_error
from agent.runtime.external_agents import _cc_denial
from agent.runtime.external_progress import MAX_CALLS, Progress

TOOLS = {"Read": "read", "Write": "write", "Edit": "edit", "MultiEdit": "edit", "NotebookEdit": "edit",
         "Grep": "search", "Glob": "search", "WebSearch": "search", "WebFetch": "fetch", "Bash": "command",
         "PowerShell": "command", "Agent": "agent", "Task": "agent"}


def emit(**entry) -> None:
    print(json.dumps(entry), flush=True)


class Turn:
    def __init__(self):
        self.progress = Progress(emit)
        self.parents: dict[str, int] = {}
        self.categories: dict[str, str] = {}
        self.early: dict[str, str] = {}
        self.result: dict | None = None
        self.starting = True

    def incomplete(self) -> None:
        # A background task can produce another result. Never fall back to a preliminary one after a cut.
        self.result = None
        self.starting = False  # a malformed or oversized event may have contained a tool result

    def step(self, parent: int, key: object, state: str, *, name: object = None, path: object = None) -> None:
        if not isinstance(key, str) or not key or len(key) > 480:
            return
        # Different agents can use the same ID. Only a root Agent/Task can introduce a visible child.
        call = f"{parent}:{key}"
        if name is not None:
            if not isinstance(name, str) or len(self.categories) >= MAX_CALLS:
                return
            category = TOOLS.get(name, "tool")
            if category == "agent":
                if parent:
                    return
                self.parents.setdefault(key, len(self.parents) + 1)
                state = "launched"
            self.categories.setdefault(call, category)
        if call not in self.categories:
            if len(self.early) < MAX_CALLS:
                self.early.setdefault(call, state)
            return
        category = self.categories[call]
        child = self.parents.get(key, 0) if category == "agent" else parent
        self.progress.step(call, state, category, path=path, child=child)
        if earlier := self.early.pop(call, ""):
            self.progress.step(call, earlier, category, child=child)

    def receive(self, event: dict) -> None:
        message = event.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        # A replay, orphan result or child can carry tool data even if it never produces a visible step.
        if ("tool_use_result" in event or event.get("parent_tool_use_id") or event.get("tool_use_id")
                or event.get("permission_denials")):
            self.starting = False
        elif self.starting and isinstance(blocks, list):
            self.starting = not any(isinstance(b, dict) and b.get("type") in ("tool_use", "tool_result") for b in blocks)
        if event.get("isReplay") or event.get("is_replay"):
            return
        parent_id = event.get("parent_tool_use_id")
        if parent_id is not None and (not isinstance(parent_id, str) or parent_id not in self.parents):
            return
        parent = self.parents[parent_id] if parent_id is not None else 0
        kind = event.get("type")
        if kind == "result" and not parent:
            denials = event.get("permission_denials")
            denied = denials if isinstance(denials, list) else []
            for denial in denied:
                if isinstance(denial, dict):
                    self.step(0, denial.get("tool_use_id"), "denied")
            # Keep only the fields the existing result reader consumes. A denial may also contain a whole edit.
            self.result = {"type": "result", "is_error": event.get("is_error") is not False}
            for field in ("result", "session_id"):
                if isinstance(event.get(field), str):
                    self.result[field] = event[field]
            for field in ("duration_ms", "total_cost_usd"):
                if type(event.get(field)) in (float, int):
                    self.result[field] = event[field]
            errors = event.get("errors")
            if isinstance(errors, list):
                self.result["errors"] = [e for e in errors if isinstance(e, str)]
            self.result["permission_denials"] = [_cc_denial(d) for d in denied]
        elif kind == "system":
            key = event.get("tool_use_id")
            if event.get("subtype") == "permission_denied":
                self.step(parent, key, "denied")
            elif not parent and event.get("subtype") == "task_notification" and isinstance(key, str) and key in self.parents:
                status = event.get("status")
                if status in ("completed", "failed"):
                    self.step(0, key, "returned" if status == "completed" else "failed")
        elif kind in ("assistant", "user"):
            if not isinstance(blocks, list):
                return
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if kind == "assistant" and block.get("type") == "tool_use":
                    given = block.get("input")
                    self.step(parent, block.get("id"), "requested", name=block.get("name"),
                              path=given.get("file_path") if isinstance(given, dict) else None)
                elif kind == "user" and block.get("type") == "tool_result":
                    # In particular, do not read content or tool_use_result.file.
                    key = block.get("tool_use_id")
                    info = event.get("tool_use_result")
                    if isinstance(info, dict) and (info.get("isAsync") or info.get("status") == "async_launched"):
                        continue
                    if not parent and isinstance(key, str) and key in self.parents and not block.get("is_error"):
                        # A launch acknowledgement alone does not establish that a child finished.
                        if not isinstance(info, dict) or info.get("status") != "completed":
                            continue
                    self.step(parent, key, "failed" if block.get("is_error") else "returned")


def main(args: list[str]) -> int:
    # Inherit the gated task stdin and the worker-created process group. Keep consuming the CLI if the worker dies.
    stopped = False

    def stop(*_):
        # The worker signals the whole group and waits up to three seconds for its leader. Stay alive
        # to drain the CLI while it saves its session. Never publish a buffered or late result.
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    turn = Turn()
    diagnostics, tail = bytearray(), bytearray()
    try:
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            for event in events(proc, diagnostics, limit=32 * 1024 * 1024, incomplete=turn.incomplete, stderr_tail=tail):
                if not stopped:
                    turn.receive(event)
    except OSError as exc:
        print(f"{args[0]}: {exc.strerror}", file=sys.stderr)
        return 1
    if stopped:
        return 128 + signal.SIGTERM
    if turn.result is not None and proc.returncode >= 0:
        emit(**turn.result)
    if proc.returncode or not turn.result or turn.result.get("is_error"):
        detail = startup_error(tail) if turn.starting and tail else ""
        if detail:
            print(detail, file=sys.stderr)
        # Keep the existing login and lost-session signals even if a long log pushed them out of the tail.
        for reason in ("No conversation found", "Not logged in", "Please run /login"):
            if reason.encode() in diagnostics:
                if reason not in detail:
                    print(reason, file=sys.stderr)
                break
    if proc.returncode < 0 and sys.platform != "win32":
        # Let the worker observe the original signal. sys.exit(-9) would turn it into exit code 247.
        number = -proc.returncode
        if number != signal.SIGKILL:
            signal.signal(number, signal.SIG_DFL)
        signal.raise_signal(number)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
