"""One turn with an agent that speaks the Agent Client Protocol, as a command that runs once and exits.

    python -I acp_run.py [--resume ID] [--model NAME] [--mode NAME]... FOLDER -- COMMAND [ARGUMENT]...

The task text comes in on standard input. Standard output gets one line of JSON when the agent has named its
conversation, filtered tool events during the prompt and a final result.

The agent works with its own tools in FOLDER: it is offered no files, no terminal and no MCP servers from here. A
permission it asks for is refused and written down, never granted, and nobody is signed in from here.
"""

import argparse
import io
import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from functools import partial
from pathlib import Path

if not __package__:  # Launched with -I, with the agent copy as the working directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent.runtime.cli_events import keep_tail, startup_error
from agent.runtime.external_progress import CATEGORIES, Progress

VERSION = 1
SETUP_SECONDS = 120.0  # for all that comes before the task
LOOK_SECONDS = 0.2  # between looks at whether the agent still runs
PIPE_HOLDS = 1 << 20  # at most, on Linux; less on macOS
NEEDS_LOGIN, NOT_FOUND = -32000, -32002


class Failed(Exception):
    def __init__(self, reason: str, *, lost: bool = False) -> None:
        super().__init__(reason)
        self.lost = lost


def say(**line) -> None:
    text = json.dumps(line, ensure_ascii=False)
    # A character cut in two between messages is one again here. Half of one alone could not be saved in the mailbox.
    print(text.encode("utf-16", "surrogatepass").decode("utf-16", "replace"), flush=True)


class Connection:
    """JSON-RPC, one message a line. Whatever the agent sends while an answer is awaited is dealt with here."""

    def __init__(self, command: list[str], folder: str) -> None:
        self.process = subprocess.Popen(command, cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, bufsize=0)
        self.tool_seen = False
        self.notice = ""
        self.diagnostics = bytearray()
        self.log_reader = threading.Thread(target=self.read_errors, daemon=True)
        self.log_reader.start()
        self.session = ""
        self.progress = Progress(say)
        self.unsent = bytearray()
        self.lines = self.read()  # one reader for all calls
        self.over = False  # whether it has nothing more to say
        self.deadline: float | None = time.monotonic() + SETUP_SECONDS  # None once it has the task
        self.number, self.late = 0, False
        self.reply, self.message = "", None  # the last message and its id
        self.apart = True  # whether text without an id begins a new one
        self.denials: list[str] = []

    def read_errors(self) -> None:
        # The agent may fill stderr even while closing down, after its final RPC reply.
        assert self.process.stderr is not None
        with self.process.stderr as stream:
            while chunk := stream.read(65536):
                if not self.tool_seen:
                    keep_tail(self.diagnostics, chunk)

    def send(self, **message) -> None:
        self.unsent += json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n"  # goes out while the answer is awaited

    def read(self) -> Iterator[bytes | bytearray]:
        """Its lines, until it has ended and all it wrote is read, or it is late. The end of the pipes does not tell that:
        a process it leaves behind can hold them open. So nothing here waits for them alone, neither to read nor to write."""
        assert self.process.stdin is not None and self.process.stdout is not None
        to_agent, from_agent = self.process.stdin.fileno(), self.process.stdout.fileno()
        begun, left = bytearray(), PIPE_HOLDS
        while left > 0:
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self.late = True
                break
            ended = self.process.poll() is not None  # looked at first, so that all it wrote is in the pipe by then
            if ended:
                self.unsent.clear()
            readable, writable, _ = select.select([from_agent], [to_agent] if self.unsent else [], [], 0 if ended else LOOK_SECONDS)
            if writable:
                try:
                    del self.unsent[:os.write(to_agent, self.unsent[:512])]  # as much as surely does not block
                except BrokenPipeError:
                    self.unsent.clear()
            if readable:
                chunk = os.read(from_agent, 1 << 16)
                if not chunk:
                    break
                left -= len(chunk) if ended else 0  # whoever is left could write for ever
                begun += chunk
                if b"\n" in chunk:
                    *lines, begun = begun.split(b"\n")
                    yield from lines
            elif ended:
                break
        self.over = True
        if begun:
            yield begun

    def call(self, method: str, **params) -> dict:
        self.number += 1
        self.send(id=self.number, method=method, params=params)
        for line in self.lines:
            text = line.decode("utf-8", "replace").strip()
            try:
                message = json.loads(text)
            except (ValueError, RecursionError):
                message = None
            if not isinstance(message, dict):
                # Some CLIs print an upgrade or setup error instead of starting RPC. Never copy a broken JSON stream.
                if method == "initialize" and text and text[0] not in "[{":
                    self.notice = text[:500]
                continue
            elif "method" in message:
                self.heard(message)
            elif message.get("id") == self.number:
                error = message.get("error")
                if not error:
                    return message.get("result") or {}
                if error.get("code") == NEEDS_LOGIN:
                    raise Failed("it is not signed in.")
                more = f" {json.dumps(error['data'], ensure_ascii=False)}" if error.get("data") else ""
                raise Failed(f"it answered {method} with an error: {error.get('message')}{more}"[:1600],
                             lost=error.get("code") == NOT_FOUND and method in ("session/resume", "session/load"))
        if self.late:
            raise Failed(f"it did not answer {method} within {SETUP_SECONDS:g} seconds.")
        try:
            code = self.process.wait(10)
            ended = f"was ended by signal {-code}" if code < 0 else f"ended with exit code {code}"
            raise Failed(f"it {ended} before it answered {method}.")
        except subprocess.TimeoutExpired:
            raise Failed(f"it closed its output before it answered {method}.") from None

    def heard(self, message: dict) -> None:
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return
        active = self.deadline is None and params.get("sessionId", self.session) == self.session
        if message["method"] == "session/update":
            update = params.get("update")
            if isinstance(update, dict) and update.get("sessionUpdate") in ("tool_call", "tool_call_update"):
                self.tool_seen = True  # includes replays and calls with no usable ID
            if self.deadline is None and isinstance(update, dict):  # ignore replay during load
                self.update(update, record=active)
        elif "id" not in message:
            pass
        elif message["method"] == "session/request_permission":
            self.tool_seen = True
            call = params.get("toolCall") or {}
            if active and isinstance(call, dict):
                self.tool(call, "denied")
            given = call.get("rawInput")
            given = given if isinstance(given, dict) else {}
            detail = next((str(given[key]) for key in ("command", "path", "file_path", "url") if given.get(key)), "")
            title = str(call.get("title") or call.get("kind") or "unknown")
            self.denials.append(f"{title}({detail})" if detail and detail not in title else title)
            # Once, never always: that could be saved as the user's own rule.
            once = next((o["optionId"] for o in params.get("options") or [] if o.get("kind") == "reject_once"), None)
            outcome = {"outcome": "selected", "optionId": once} if once else {"outcome": "cancelled"}
            self.send(id=message["id"], result={"outcome": outcome})
        else:
            self.send(id=message["id"], error={"code": -32601, "message": "Method not found"})

    def tool(self, data: dict, status: str) -> None:
        kind = data.get("kind")
        category = "command" if kind == "execute" else kind if isinstance(kind, str) and kind in CATEGORIES else "tool"
        given = data.get("rawInput")
        path = (given.get("path") or given.get("file_path")) if isinstance(given, dict) else None
        locations = data.get("locations")
        if not path and isinstance(locations, list) and locations and isinstance(locations[0], dict):
            path = locations[0].get("path")
        self.progress.step(data.get("toolCallId"), status, category, path=path)

    def update(self, update: dict, *, record: bool) -> None:
        kind = update.get("sessionUpdate")
        if record and kind in ("tool_call", "tool_call_update"):
            status = str(update.get("status", "pending" if kind == "tool_call" else ""))
            self.tool(update, {"pending": "requested", "in_progress": "started",
                               "completed": "returned", "failed": "failed"}.get(status, ""))
        if kind != "agent_message_chunk":
            self.apart = self.apart or update.get("sessionUpdate") in ("tool_call", "plan")
            return
        content = update.get("content") or {}
        if content.get("type") != "text":
            return
        message = update.get("messageId")
        if message != self.message or (self.apart and message is None):  # not every agent gives ids
            self.reply, self.message = "", message
        self.apart = False
        self.reply += content.get("text") or ""


def reopened(connection: Connection, ways: list[str], **params) -> dict:
    """Antigravity 1.6.4 answers session/resume with a general error when the conversation is gone, and only session/load
    says so. The last way decides."""
    for way in ways[:-1]:
        try:
            return connection.call(way, **params)
        except Failed as exc:
            if connection.over:
                raise
            print(exc, file=sys.stderr)
    return connection.call(ways[-1], **params)


def choose(connection: Connection, session: dict, category: str, wanted: list[str]) -> None:
    """Set the first of the wanted values the agent offers for its model or its mode. Another one is never used silently:
    in its default mode an agent may ask before every edit, and all of that is refused here."""
    if not wanted:
        return
    offered, set_it, key = {}, None, ""
    for option in session.get("configOptions") or []:
        if category in (option.get("category"), option.get("id")) and option.get("type", "select") == "select":
            values = [v for entry in option.get("options") or [] for v in (entry.get("options") or [entry])]  # may be in groups
            offered = {v["value"]: v.get("name") for v in values}
            set_it, key = partial(connection.call, "session/set_config_option", sessionId=session["sessionId"],
                                  configId=option["id"]), "value"
            break
    else:
        if category == "mode" and session.get("modes"):
            offered = {mode["id"]: mode.get("name") for mode in session["modes"].get("availableModes") or []}
            set_it, key = partial(connection.call, "session/set_mode", sessionId=session["sessionId"]), "modeId"
    value = next((name for name in wanted if name in offered), None)
    if category == "model" and set_it is not None:
        value = wanted[0]  # it takes names it does not list here, such as gemini-4-neon-xhigh, and says when it knows none
    if value is None or set_it is None:
        raise Failed(f"it has no {category} called {wanted[0]!r}. It offers: {', '.join(offered) or 'no choice'}.")
    # The answer has all options again: another model can come with other modes.
    session["configOptions"] = set_it(**{key: value}).get("configOptions") or session.get("configOptions")


def started(before: dict[int, str]) -> dict[int, str]:
    """What the agent has started and still runs, with when it began: all below this program, all in its group, and what
    of ``before`` is left. An agent may give each command a group of its own, and once it has ended nothing tells whose
    those were. The worker ends them too, but it may have been killed meanwhile."""
    if os.name == "nt":
        return {}  # no agent is started there
    try:
        listed = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,lstart="], stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"what the agent left running is not known: {exc}", file=sys.stderr)
        return {}
    rows = {int(pid): (int(parent), int(group), began)
            for pid, parent, group, began in (line.split(None, 3) for line in listed.splitlines())}
    found, more = set(), {os.getpid()}
    while more:
        found |= more
        more = {pid for pid, (parent, _, _) in rows.items() if parent in more} - found
    found |= {pid for pid, (_, group, began) in rows.items() if group == os.getpgrp() or before.get(pid) == began}
    return {pid: rows[pid][2] for pid in found - {os.getpid()}}


def end_all(running: dict[int, str]) -> None:
    if os.name == "nt":
        return
    for pid in running:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass  # ended already, as ps itself has


def run(options: argparse.Namespace, text: str) -> dict:
    began = time.monotonic()
    result = {"type": "result", "ok": False, "result": ""}
    try:
        connection = Connection(options.command, options.folder)
    except OSError as exc:
        return {**result, "reason": f"it could not be started: {exc}"}

    try:
        hello = connection.call("initialize", protocolVersion=VERSION, clientInfo={"name": "astra", "version": "1"},
                                clientCapabilities={"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False})
        if hello.get("protocolVersion") != VERSION:
            raise Failed(f"it speaks version {hello.get('protocolVersion')} of the protocol, and only {VERSION} is known here.")
        able = hello.get("agentCapabilities") or {}
        where = {"cwd": options.folder, "mcpServers": []}
        if options.resume:
            resume = (able.get("sessionCapabilities") or {}).get("resume") is not None  # {} says yes
            ways = [way for way, there in (("session/resume", resume), ("session/load", able.get("loadSession"))) if there]
            if not ways:
                raise Failed("it cannot go on with an earlier conversation.", lost=True)
            session = {**reopened(connection, ways, sessionId=options.resume, **where), "sessionId": options.resume}
        else:
            session = connection.call("session/new", **where)
        say(session=session["sessionId"])
        choose(connection, session, "model", [options.model] if options.model else [])
        choose(connection, session, "mode", options.mode)
        connection.session = session["sessionId"]
        connection.deadline = None
        ended = connection.call("session/prompt", sessionId=session["sessionId"],
                                prompt=[{"type": "text", "text": text}]).get("stopReason")
        result["ok"] = ended == "end_turn"
        if not result["ok"]:
            result["reason"] = f"it stopped before it was done ({ended})."
    except Failed as exc:
        result.update(reason=str(exc), lost=exc.lost)
    finally:
        running = started({})
        if connection.late:
            connection.process.kill()
        assert connection.process.stdin is not None
        connection.process.stdin.close()
        try:
            connection.process.wait(10)
        except subprocess.TimeoutExpired:
            connection.process.kill()
            connection.process.wait()
        end_all(started(running))
    if not result["ok"] and not connection.tool_seen:
        connection.log_reader.join(LOOK_SECONDS)  # a surviving child can hold the pipe open
        tail = bytearray(connection.notice.encode("utf-8") + b"\n") + connection.diagnostics
        if message := startup_error(tail):
            print(message, file=sys.stderr)
    return {**result, "result": connection.reply.strip(), "denials": connection.denials,
            "seconds": round(time.monotonic() - began, 1)}


def main() -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--resume", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--mode", action="append", default=[])
    parser.add_argument("folder")
    parser.add_argument("command", nargs="+")
    options = parser.parse_args()
    # Whatever the computer's language settings are.
    assert isinstance(sys.stdin, io.TextIOWrapper) and isinstance(sys.stdout, io.TextIOWrapper)
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    if os.name != "nt" and os.getpgrp() != os.getpid():
        os.setpgid(0, 0)  # the worker has given it a group of its own already; without one, others would be ended too
    result = run(options, sys.stdin.read())
    say(**result)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
