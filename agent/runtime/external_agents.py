"""Agents outside Astra that take tasks from the peer mailbox: how each is run, and starting the process that runs one.

``start_external_agent`` opens such an agent as a peer. Its worker (agent/runtime/external_agent_worker.py) joins the
mailbox (agent/runtime/peer_link.py), does the task it is sent with the agent's own command line, reports back and
exits. Work sent back later needs a new worker, which goes on in the agent's earlier conversation.

An agent runs with an allowed list of variables, never with Astra's settings or anybody's API keys, and without any
option that skips its permission checks. Astra does not read its login.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from agent.runtime.peer_link import PeerLink
from agent.runtime.process_env import pid_alive
from agent.runtime.process_identity import darwin_process_start_token, linux_process_start_token

START_SECONDS = 15.0  # for the worker to appear in the mailbox
STOP_SECONDS = 10.0  # for a worker told to stop: it may have to stop its agent first
CODE_ROOT = Path(__file__).resolve().parents[2]
WORKER_MODULE = "agent.runtime.external_agent_worker"
_ENVIRONMENT = frozenset(
    ["HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "LANG"]
    + [name for proxy in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY") for name in (proxy, proxy.lower())])


class ExternalAgentError(RuntimeError):
    """An agent that could not be started; the message is written for the person and the model."""


@dataclass(frozen=True)
class Outcome:
    """One run of an agent, whichever agent it was."""

    ok: bool
    reply: str = ""
    session: str = ""  # as the agent named it; empty when it did not say
    reason: str = ""  # why it is not ok
    denials: tuple[str, ...] = ()
    seconds: float = 0.0
    cost: float = 0.0  # as the agent counts it; see ExternalAgent.own_cost
    cost_known: bool = False
    seconds_known: bool = False
    session_lost: bool = False  # the agent does not have the conversation it should go on with


@dataclass(frozen=True)
class ExternalAgent:
    """What differs between agents that run once and exit."""

    label: str  # its product name
    provider: str  # who is sent the task and the code
    default_model: str
    find: Callable[[], str]  # its command; raises ExternalAgentError with what to do about it
    environment: Callable[[], dict[str, str]]  # variables only this agent gets
    first: Callable[[str, str, str, str], list[str]]  # command, model, new session id, folder it works in
    resume: Callable[[str, str, str, str], list[str]]  # command, model, session id, folder it works in
    read: Callable[[str, str, int], Outcome]  # stdout, stderr, exit code
    has_session: Callable[[str, Mapping[str, str]], bool]  # session id, its environment
    heard: Callable[[str, Mapping[str, str], str], bool] | None  # the same and a text: whether its conversation was told that
    # What this run cost, given the ones before it, oldest first; None: it names no cost.
    own_cost: Callable[[Outcome, list[Outcome]], float] | None
    names_sessions: bool = False  # it names a new conversation itself, instead of taking the id it is given


# -- Claude Code ---------------------------------------------------------------------------


def _cc_find() -> str:
    # Imported here: the worker needs neither this module nor the variable that can name another command.
    from agent.runtime.claude_code_provider import LOGIN_HINT, claude_command

    command = claude_command()
    if command is None:
        raise ExternalAgentError("Claude Code CLI not found. " + LOGIN_HINT)
    return os.path.abspath(command)


def _cc_environment() -> dict[str, str]:
    from agent.runtime.claude_code_provider import KEPT_ENV

    return {**{name: os.environ[name] for name in KEPT_ENV if name in os.environ}, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}


def _cc_foreign_rules(folder: str) -> list[str]:
    """Patterns for the instruction files above the copy ``folder`` is in. The CLI reads those of every folder above its
    own, and a copy lies inside the Astra checkout when Astra runs from source. The copy's own files stay, and the
    user's in ~/.claude: a copy can lie below the home folder."""
    folder = os.path.realpath(folder)
    try:
        found = subprocess.run(["git", "-C", folder, "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=10)
        top = found.stdout.rstrip("\n") if found.returncode == 0 else ""
    except (OSError, ValueError, subprocess.SubprocessError):
        top = ""
    home = os.path.realpath(Path.home())
    patterns = []
    for above in Path(os.path.realpath(top or folder)).parents:
        names = ["CLAUDE.md", "CLAUDE.local.md", "AGENTS.md"]
        if str(above) != home:
            names += [".claude/CLAUDE.md", ".claude/AGENTS.md", ".claude/rules/**"]
        # A character with a meaning in patterns is matched as any one character, which needs no escaping rules.
        base = re.sub(r"[][(){}*?!+@|\\]", "?", above.as_posix().rstrip("/"))
        patterns += [f"{base}/{name}" for name in names]
    return patterns


def _cc_arguments(command: str, model: str, folder: str, *session: str) -> list[str]:
    return [sys.executable, "-I", "-B", str(CODE_ROOT / "agent" / "runtime" / "cc_run.py"),
            command, "-p", "--model", model, "--permission-mode", "auto",
            "--settings", json.dumps({"claudeMdExcludes": _cc_foreign_rules(folder)}), *session,
            "--output-format", "stream-json", "--verbose"]


def _cc_payload(stdout: str) -> dict | None:
    # A filtered run ends with exactly one result. Older CLI output is a single object or a verbose array.
    filtered = stdout.startswith(('{"type": "attempt",', '{"type": "step",'))
    if filtered:
        stdout = stdout.rstrip().rpartition("\n")[2]
    try:
        # Half of a character that was cut in two could not be saved in the mailbox.
        whole = json.dumps(json.loads(stdout), ensure_ascii=False).encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        payload = json.loads(whole)
    except ValueError:
        return None
    if isinstance(payload, list):  # every message, when the user's settings make the CLI verbose
        payload = next((m for m in reversed(payload) if isinstance(m, dict) and m.get("type") == "result"), None)
    if not isinstance(payload, dict) or (filtered and payload.get("type") != "result"):
        return None
    return payload


def _cc_denial(denial: object) -> str:
    if not isinstance(denial, dict):
        return str(denial)
    given = denial.get("tool_input")
    detail = next((str(given[key]) for key in ("command", "file_path", "url") if given.get(key)), "") if isinstance(given, dict) else ""
    name = str(denial.get("tool_name") or "unknown")
    return f"{name}({detail})" if detail else name


def _measured(value: object) -> bool:
    import math
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value and math.isfinite(value)


def _number(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) else 0.0


def _cc_read(stdout: str, stderr: str, code: int) -> Outcome:
    payload = _cc_payload(stdout)
    said = payload or {}
    reply = said.get("result")
    reply = reply if isinstance(reply, str) else ""
    errors = said.get("errors")
    detail = "\n".join(part for part in (reply, *map(str, errors if isinstance(errors, list) else []), stderr.strip()) if part)
    ok = code == 0 and said.get("is_error") is False and isinstance(said.get("result"), str)
    lost = not ok and "No conversation found" in detail
    ended = f"was ended by signal {-code}" if code < 0 else f"exited with code {code}"
    if ok:
        reason = ""
    elif lost:
        reason = "Claude Code no longer has the conversation this work was done in."
    elif payload is None:
        reason = f"Claude Code {ended} without a complete result."
    else:
        reason = f"Claude Code reported an error and {ended}."
    if not ok and detail:
        reason += f" It said: {detail[-1500:]}"
    denials = said.get("permission_denials")
    return Outcome(ok=ok, reply=reply, session=str(said.get("session_id") or ""), reason=reason,
                   denials=tuple(map(_cc_denial, denials if isinstance(denials, list) else [])),
                   seconds=_number(said.get("duration_ms")) / 1000, cost=_number(said.get("total_cost_usd")),
                   cost_known=_measured(said.get("total_cost_usd")), seconds_known=_measured(said.get("duration_ms")),
                   session_lost=lost)


def _cc_saved(session: str, environment: Mapping[str, str]) -> list[str]:
    """The file the CLI keeps this conversation in, if it does."""
    home = environment.get("CLAUDE_CONFIG_DIR") or os.path.join(environment.get("HOME") or str(Path.home()), ".claude")
    return glob.glob(os.path.join(glob.escape(home), "projects", "*", f"{glob.escape(session)}.jsonl"))


def _cc_heard(session: str, environment: Mapping[str, str], text: str) -> bool:
    """Whether a user turn saved in this conversation holds the text. Spacing may differ from what was sent."""
    wanted = " ".join(text.split())
    for path in _cc_saved(session, environment):
        with open(path, encoding="utf-8", errors="replace") as lines:
            for line in lines:
                try:
                    entry = json.loads(line)
                    content = entry["message"]["content"] if entry["type"] == "user" else ""
                except (ValueError, KeyError, TypeError):
                    continue
                if isinstance(content, list):
                    content = " ".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
                if wanted in " ".join(str(content).split()):
                    return True
    return False


def _cc_own_cost(outcome: Outcome, earlier: list[Outcome]) -> float:
    """The CLI reports the cost of the whole conversation so far, so what it had come to before is taken off. The cost
    of a run that was killed and left no result cannot be told apart; it is counted in the next one."""
    before = next((run.cost for run in reversed(earlier) if run.session == outcome.session and run.cost), 0.0)
    # A lower total than before can only mean that the CLI began to count again.
    return outcome.cost - before if outcome.cost >= before else outcome.cost


# -- one-turn CLI adapters ------------------------------------------------------------------


def _codex_find() -> str:
    named = os.environ.get("ASTRA_CODEX_COMMAND")
    command = shutil.which(named or "codex")
    if not command and not named:
        for folder in (Path.home() / ".local/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
            if command := shutil.which(str(folder / "codex")):
                break
    if not command:
        raise ExternalAgentError("Codex CLI not found. Install the Codex CLI and sign in with `codex login`.")
    return os.path.abspath(command)


def _codex_arguments(command: str, model: str, session: str, folder: str) -> list[str]:
    return [sys.executable, "-I", "-B", str(CODE_ROOT / "agent" / "runtime" / "codex_run.py"),
            f"--command={command}", f"--model={model}", f"--session={session}", f"--folder={folder}"]


def _acp_arguments(agent: list[str], model: str, folder: str, *session: str, modes: tuple[str, ...]) -> list[str]:
    """The program that has one turn with it over the protocol: to the worker, an agent that runs once and exits."""
    # -B: -I leaves out the variable that keeps Python from writing into the packaged app.
    return [sys.executable, "-I", "-B", str(CODE_ROOT / "agent" / "runtime" / "acp_run.py"), *session,
            *([] if model == "default" else [f"--model={model}"]), *(f"--mode={mode}" for mode in modes), "--", folder, *agent]


def _adapter_read(label: str, stdout: str, stderr: str, code: int) -> Outcome:
    session, said = "", None
    for line in stdout.split("\n"):  # splitlines would also cut at characters a reply may hold
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # cut off when it was ended
        session = entry.get("session") or session
        said = entry if entry.get("type") == "result" else said
    if said is None:
        ended = f"was ended by signal {-code}" if code < 0 else f"exited with code {code}"
        reason = f"The connection to {label} {ended} without a complete result. {stderr.strip()[-1500:]}"
        return Outcome(ok=False, session=session, reason=reason.strip())
    reason = "" if said["ok"] else f"{label} did not finish: {said['reason']}"
    if reason and stderr.strip():
        reason += f" Its log ends: {stderr.strip()[-800:]}"
    return Outcome(ok=said["ok"], reply=said["result"], session=session, reason=reason, denials=tuple(said.get("denials") or ()),
                   seconds=said.get("seconds") or 0.0, seconds_known=_measured(said.get("seconds")),
                   session_lost=bool(said.get("lost")))


def _antigravity_find() -> str:
    named = os.environ.get("ASTRA_ANTIGRAVITY_COMMAND")
    command = shutil.which(named or "agy") or (None if named else shutil.which(str(Path.home() / ".local" / "bin" / "agy")))
    if command is None:
        raise ExternalAgentError("Antigravity CLI not found. The user has to install it (https://antigravity.google/docs/cli) and "
                                 "sign in with `agy login`.")
    return os.path.abspath(command)


def _antigravity(command: str, model: str, folder: str, *session: str) -> list[str]:
    # auto needs the sandbox; what cannot run there it may run outside, after its own review. Without auto, edits in the
    # folder still go through.
    return _acp_arguments([command, "acp", "--sandbox"], model, folder, *session, modes=("auto", "accept-edits"))


AGENTS = {
    "cc": ExternalAgent(
        label="Claude Code", provider="Anthropic", default_model="opus", find=_cc_find, environment=_cc_environment,
        first=lambda command, model, session, folder: _cc_arguments(command, model, folder, "--session-id", session),
        resume=lambda command, model, session, folder: _cc_arguments(command, model, folder, "--resume", session),
        read=_cc_read, has_session=lambda session, environment: bool(_cc_saved(session, environment)), heard=_cc_heard,
        own_cost=_cc_own_cost),
    "antigravity": ExternalAgent(
        label="Antigravity", provider="Google", default_model="default", find=_antigravity_find, environment=dict,
        first=lambda command, model, session, folder: _antigravity(command, model, folder),
        resume=lambda command, model, session, folder: _antigravity(command, model, folder, f"--resume={session}"),
        read=partial(_adapter_read, "Antigravity"), has_session=lambda session, environment: True,
        heard=None, own_cost=None, names_sessions=True),
    "codex": ExternalAgent(
        label="Codex", provider="OpenAI", default_model="default", find=_codex_find,
        environment=lambda: {"CODEX_HOME": os.environ["CODEX_HOME"]} if os.environ.get("CODEX_HOME") else {},
        first=_codex_arguments, resume=_codex_arguments,
        read=partial(_adapter_read, "Codex"), has_session=lambda session, environment: True,
        heard=None, own_cost=None, names_sessions=True),
}


# -- processes -----------------------------------------------------------------------------


def find_agent(agent: str) -> tuple[ExternalAgent, str]:
    """An agent and its command on this computer; raises ExternalAgentError when it cannot be used here."""
    if os.name == "nt":
        raise ExternalAgentError("Outside agents are not supported on Windows yet.")
    kind = AGENTS.get(agent)
    if kind is None:
        raise ExternalAgentError(f"Unknown agent {agent!r}. Known agents: {', '.join(AGENTS)}.")
    return kind, kind.find()


def checked_model(model: str) -> str:
    """The name as the agent's command line can be given it: never one it would take for an option."""
    name = model.strip()
    if not name or name.startswith("-") or len(name) > 200 or re.search(r"[\s\x00-\x1f\x7f]", name):
        raise ExternalAgentError(f"{model!r} is not a model name: it needs one word that does not begin with \"-\".")
    return name


def allowed_environment(source: Mapping[str, str]) -> dict[str, str]:
    """What the worker and its agent may know of the environment Astra runs in."""
    return {name: value for name, value in source.items() if name in _ENVIRONMENT or name.startswith("LC_")}


def process_mark(pid: int, *, require_live: bool = False) -> str:
    """A process as the mailbox notes it: its pid and when it started, since pids are used again. Empty if unknown."""
    lookup = darwin_process_start_token if sys.platform == "darwin" else linux_process_start_token
    token = lookup(pid, require_live=require_live)
    return f"{pid} {token}" if token else ""


def _matches_running_process(mark: str) -> bool | None:
    """An exited process can still have a PID until its parent collects it."""
    number, _, start = mark.partition(" ")
    if not (start and 0 < len(number) <= 10 and number.isascii() and number.isdecimal() and 0 < int(number) < 2**31):
        return False
    pid = int(number)
    try:
        current = process_mark(pid, require_live=True)
    except ProcessLookupError:
        return False
    if current:
        return current == mark
    # If the start time cannot be inspected, avoid both a second writer and
    # sending a signal to a process whose identity we cannot confirm.
    return None if pid_alive(pid) else False


def still_running(mark: str) -> bool:
    """Whether the process of a mark still runs. One that cannot be examined counts as running."""
    return _matches_running_process(mark) is not False


def refuse_second_run(link: PeerLink, peer_id: str, workspace: str) -> None:
    """An agent outlives a worker that was killed. Nothing else may work in its folder until it has ended."""
    for peer in link.agents():
        same = peer["peer_id"] == peer_id or os.path.realpath(peer["workspace"]) == os.path.realpath(workspace)
        if same and still_running(peer["agent_process"]):
            raise ExternalAgentError(
                f"The previous run of {peer['name']} has not ended: its process {peer['agent_process'].split()[0]} still works "
                f"in {peer['workspace']}. Nothing was started. Try again when it has ended.")


def _stop(process: subprocess.Popen) -> None:
    """End a worker that did not come up. It gets the time to stop an agent it may already have started."""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def start_external_agent(*, mailbox: str | Path, identity: str, name: str, agent: str, model: str, workspace: str | Path,
                         records: str | Path, timeout: float = START_SECONDS, read_only: bool = False) -> str:
    """Open an outside agent as a peer and return its ``peer_id`` once it is online; ``PeerLink.send`` then gives it work.

    ``identity`` is the session part of a peer_id, or a whole one; the same identity goes on with the same conversation.
    ``records`` keeps what each run was told and said. The worker leaves by itself when it is sent nothing for a while,
    and does not depend on this process. Blocks for up to ``timeout``; raises ExternalAgentError with nothing left running.
    """
    kind, command = find_agent(agent)
    if not isinstance(read_only, bool) or (read_only and agent != "codex"):
        raise ExternalAgentError("Only Codex supports read_only for outside work.")
    if not identity.strip():
        raise ExternalAgentError("An outside agent needs an identity.")
    model = checked_model(model)
    folder = os.path.realpath(workspace)
    if not os.path.isdir(folder):
        raise ExternalAgentError(f"The folder to work in does not exist: {folder}")
    mailbox, records = Path(mailbox).resolve(), Path(records).resolve()
    link = PeerLink(mailbox)
    peer_id = identity if ":" in identity else f"{link.site}:{identity}"
    refuse_second_run(link, peer_id, folder)
    try:
        records.mkdir(mode=0o700, parents=True, exist_ok=True)
        log = os.open(records / "worker.log", os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    except OSError as exc:
        raise ExternalAgentError(f"The records folder cannot be used: {exc}") from exc
    options = {"mailbox": mailbox, "peer-id": peer_id, "name": name, "agent": agent, "model": model, "workspace": folder,
               "records": records, "command": command}
    try:
        written = os.fstat(log).st_size
        try:
            process = subprocess.Popen(
                [sys.executable, "-m", WORKER_MODULE, *(f"--{option}={value}" for option, value in options.items()),
                 *(["--read-only"] if read_only else [])],
                # Pin imports to this checkout, whichever one is installed.
                cwd=CODE_ROOT, env={**allowed_environment(os.environ), "PYTHONPATH": str(CODE_ROOT)},
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log, start_new_session=True)
        except OSError as exc:
            raise ExternalAgentError(f"The worker for {agent} could not be started: {exc}") from exc
        try:
            assert process.stdin is not None
            try:
                # Through the pipe, because one of them can be a login token: not for the worker's own
                # environment, and arguments are visible to every user of the computer.
                process.stdin.write(json.dumps(kind.environment()).encode())
                process.stdin.close()
            except BrokenPipeError:
                pass  # it ended already; said below
            deadline = time.monotonic() + timeout
            while not any(p["peer_id"] == peer_id and p["pid"] == process.pid and p["online"] for p in link.agents()):
                code = process.poll()
                if code is not None:
                    os.lseek(log, written, os.SEEK_SET)  # writes go to the end all the same
                    said = os.read(log, 20_000).decode(errors="replace").strip()
                    raise ExternalAgentError(f"The worker for {agent} did not start. {said[-2000:] or f'It exited with code {code}.'}")
                if time.monotonic() >= deadline:
                    raise ExternalAgentError(f"The worker for {agent} was not online after {timeout:g} seconds and was stopped. "
                                             f"Its log: {records / 'worker.log'}")
                time.sleep(0.05)
        except BaseException:
            _stop(process)
            raise
    finally:
        os.close(log)
    # Collects its exit status, so an ended worker does not stay in the process table.
    threading.Thread(target=process.wait, name=f"external-agent-{process.pid}", daemon=True).start()
    return peer_id


def stop_marked(marks: list[str]) -> None:
    """End those of these processes that still run."""
    if os.name == "nt":
        return  # as below
    for mark in marks:
        if mark and _matches_running_process(mark) is True:
            try:
                os.kill(int(mark.split()[0]), signal.SIGKILL)
            except OSError:
                pass


def stop_group(pid: int, *, force: bool = False) -> None:
    if os.name == "nt":
        return  # no agent is started there
    try:
        os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):  # PermissionError: macOS, when only ended members are left
        pass
