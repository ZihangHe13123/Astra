"""The process that does mailbox tasks with one outside agent: ``python -m agent.runtime.external_agent_worker``.

Started by ``external_agents.start_external_agent``. It joins the mailbox, takes the task it is sent, runs the agent
on it, reports what came of it and leaves. A run that failed goes back to the session that asked and is never repeated
from here. The agent runs in a process group of its own and is noted in the mailbox, because it goes on when this
process is killed; nobody may start a second one beside it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TypeVar

from agent.launcher.common import _descendants
from agent.runtime.external_agents import (AGENTS, ExternalAgentError, Outcome, allowed_environment, process_mark,
                                           refuse_second_run, stop_group, stop_marked)
from agent.runtime.instance_lock import InstanceAlreadyRunning, InstanceLock
from agent.runtime.peer_deliveries import Attempt
from agent.runtime.peer_link import HEARTBEAT_SECONDS, MAX_TEXT, PeerError, PeerLink

IDLE_SECONDS = 30.0  # without a task, before it leaves
LOCK_SECONDS = 5.0  # for the worker before this one to finish leaving
CHECK_SECONDS = 1.0  # between looks at whether the task was withdrawn
POLL_SECONDS = 0.2
STOP_GRACE_SECONDS = 3.0  # for the agent to stop what it started itself
RULES = ("---\nRules for this work: change files only in the current directory. Do not commit, merge or push. Your last reply is "
         "your report to the session that gave you this task: say what you changed, what you ran and what came of it, and what "
         "you did not verify.")
# Every text begins with one of these: Claude Code takes one that begins with "/rename" for its own command, does that and
# reports success.
TOLD = "[From the session that gave you this work:]"
AGAIN = ("[Your earlier conversation on this task is not available, so this has all its messages, oldest first. Part of the work "
         "may already be done in the current directory; look before you change anything.]")
MORE = ("[This arrived while you were working. Your last reply has not been passed on yet: after this, report on the whole task "
        "again, not only on this part.]")
# The agent starts only when it is noted in the mailbox: were this process killed before that, the gate would read the
# end of its input and exit. exec keeps the pid and the start time. Python ignores two signals the agent should not.
_GATE = ("import os,signal,sys\n"
         "if os.read(0,1)!=b'1': sys.exit(1)\n"
         "for s in (signal.SIGPIPE,signal.SIGXFSZ): signal.signal(s,signal.SIG_DFL)\n"
         "f=os.open(sys.argv[1],os.O_RDONLY); os.dup2(f,0); os.close(f)\n"
         "try: os.execv(sys.argv[2],sys.argv[2:])\n"
         "except OSError as e: sys.exit(f'{sys.argv[2]}: {e.strerror}')\n")

T = TypeVar("T")


def log(text: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}", file=sys.stderr, flush=True)


def patient(call: Callable[[], T]) -> T:
    """A mailbox call that must not be lost because the file is busy for longer than SQLite waits. Each is one
    transaction, so one that failed did nothing."""
    for _ in range(4):
        try:
            return call()
        except sqlite3.OperationalError as exc:
            log(f"mailbox: {exc}")
            time.sleep(0.5)
    return call()


def private_file(path: Path) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)


def footer(runs: list[Outcome], *, priced: bool) -> str:
    seconds = round(sum(run.seconds for run in runs))
    denials = [" ".join(denial.split())[:120] for run in runs for denial in run.denials]
    shown = "; ".join(denials[:10]) + (f"; and {len(denials) - 10} more" if len(denials) > 10 else "")
    cost = f" · ${sum(run.cost for run in runs):.2f}" if priced and all(run.cost_known for run in runs) else ""
    elapsed = f"{seconds // 60}m {seconds % 60}s" if all(run.seconds_known for run in runs) else "duration unknown"
    return f"[{elapsed}{cost} · denied operations: {shown or 'none'}]"


class Worker:
    def __init__(self, options: argparse.Namespace, environment: dict[str, str]):
        self.options = options
        self.agent = AGENTS[options.agent]
        self.environment = environment  # the agent's
        self.records = Path(options.records)
        self.stopping = False
        site, _, self.session = options.peer_id.partition(":")
        self.link = PeerLink(options.mailbox, site=site)
        self.link.model, self.link.agent = options.model, options.agent
        self.link.agent_read_only = options.read_only
        self._beaten = 0.0
        self._last_output = Path()
        self._attempt_id = ""

    def stop(self, *_: object) -> None:
        self.stopping = True

    def beat(self) -> None:
        if time.monotonic() - self._beaten >= HEARTBEAT_SECONDS:
            self._beaten = time.monotonic()
            try:
                self.link.heartbeat("busy")
            except sqlite3.OperationalError as exc:
                log(f"heartbeat: {exc}")

    # -- one at a time ---------------------------------------------------------------------

    def lock(self) -> list[InstanceLock]:
        """One worker per peer and per folder, held by the kernel until this process ends."""
        folder = Path(self.options.mailbox).parent / "external-agents"
        locks = [InstanceLock(folder / f"{hashlib.sha256(key.encode()).hexdigest()[:24]}.lock")
                 for key in sorted((f"peer {self.options.peer_id}", f"folder {self.options.workspace}"))]
        deadline = time.monotonic() + LOCK_SECONDS
        while True:
            try:
                for lock in locks:
                    lock.acquire()
                return locks
            except InstanceAlreadyRunning:
                for lock in locks:
                    lock.release()
                if self.stopping or time.monotonic() >= deadline:
                    raise ExternalAgentError(f"Another worker is already open as {self.options.peer_id} or works in "
                                             f"{self.options.workspace}.") from None
                time.sleep(POLL_SECONDS)

    # -- the mailbox -----------------------------------------------------------------------

    def run(self) -> None:
        locks = self.lock()
        try:
            refuse_second_run(self.link, self.options.peer_id, self.options.workspace)
            patient(lambda: self.link.join(self.session, self.options.name, workspace=self.options.workspace, status="busy"))
            try:
                patient(lambda: self.link.save_agent(process=""))
                self.serve()
            finally:
                patient(self.link.leave)
        finally:
            for lock in locks:
                lock.release()

    def serve(self) -> None:
        deadline = time.monotonic() + IDLE_SECONDS
        while not self.stopping:
            self.beat()
            if rows := patient(lambda: self.link.claim_inbox(leave_unread=True)):
                self.work(rows)
                deadline = 0.0  # it only goes on for what has arrived meanwhile
            elif time.monotonic() >= deadline:
                if patient(lambda: self.link.leave(unless_mail=True)):
                    return
            else:
                time.sleep(POLL_SECONDS)

    def work(self, rows: list[dict]) -> None:
        """Do one task until it is reported, given back or withdrawn. Its messages stay unread until the agent is given
        them, so none is lost with a run that never began, not even when this process is killed."""
        task_id = rows[0]["task_id"]
        runs: list[Outcome] = []

        def give_back(reason: str, attempt: Attempt | None = None) -> None:
            log(f"{task_id} not finished: {reason}")
            answer = runs[-1].reply if runs else ""
            patient(lambda: self.link.stop_unfinished([task_id], reason, answer, attempt=attempt))

        while rows[0]["assignee"] == self.link.peer_id and not any(row["state"] == "canceled" for row in rows):
            if self.stopping:
                return give_back("its worker process was told to stop.")
            try:
                outcome = self.run_agent(task_id, rows, more=bool(runs))
            except ExternalAgentError as exc:
                return give_back(str(exc))
            except Exception as exc:
                give_back(f"its worker process ran into an error: {type(exc).__name__}: {exc}")
                raise
            if outcome is None:
                log(f"{task_id} was withdrawn")
                return
            attempt = (Attempt(self._attempt_id, outcome.seconds if outcome.seconds_known else None,
                               outcome.cost if outcome.cost_known else None, outcome.denials) if self._attempt_id else None)
            if not outcome.ok:
                return give_back(f"{outcome.reason}\nRecords: {self.records}", attempt)
            runs.append(outcome)
            try:
                patient(lambda attempt=attempt: self.link.update(task_id, "completed", self.report(runs), attempt=attempt))
                log(f"{task_id} completed")
                return
            except PeerError as exc:
                if not patient(lambda: self.link.can_report(task_id)):
                    log(f"{task_id} was withdrawn")
                    return
                refused = str(exc)
            # Not reported because more was said meanwhile. That belongs to the same work.
            rows = patient(lambda: self.link.claim_inbox(task_id=task_id, leave_unread=True))
            if not rows:
                return give_back(f"its result could not be reported: {refused}")
        patient(lambda: self.link.mark_read(rows))  # a withdrawal; there is nothing to give the agent

    def report(self, runs: list[Outcome]) -> str:
        end = "\n\n" + footer(runs, priced=self.agent.own_cost is not None)
        reply = runs[-1].reply.strip() or "(It ended without a closing reply.)"
        if len(reply) + len(end) > MAX_TEXT:
            end = f"\n\n[Cut here. The whole reply is in {self._last_output}, under \"result\".]{end}"
            reply = reply[:MAX_TEXT - len(end)]
        return reply + end

    # -- the agent -------------------------------------------------------------------------

    def kept(self) -> list[Path]:
        return sorted(self.records.glob("[0-9]*.stdout"), key=lambda path: int(path.stem))

    def outcomes(self) -> list[Outcome]:
        """What the runs kept in the records came to, oldest first."""
        return [self.agent.read(path.read_text(encoding="utf-8", errors="replace"), "", 0) for path in self.kept()]

    def resumable(self, session: str) -> bool:
        """The id is noted before the agent starts, so a run that failed early leaves one no conversation belongs to.
        It exists when the agent has saved it, or once finished a run in it (should it save elsewhere one day)."""
        return self.agent.has_session(session, self.environment) or any(
            outcome.ok and outcome.session == session for outcome in self.outcomes())

    def named(self) -> str:
        """The conversation the agent last named in a run, also in one that failed or whose end nobody here saw; empty
        when it has said since that it is gone."""
        session = ""
        for outcome in self.outcomes():
            session = "" if outcome.session_lost else outcome.session or session
        return session

    def finished(self, session: str) -> float:
        """When the last run that ended well in this conversation did so; 0 when none has."""
        return max((path.stat().st_mtime for path, outcome in zip(self.kept(), self.outcomes())
                    if outcome.ok and outcome.session == session), default=0.0)

    def missed(self, session: str, task_id: str) -> list[str]:
        """What was given to the agent on this task but is not in its conversation: it was stopped, or failed, before it
        took that in. When that cannot be seen, all of it: hearing something twice does less harm than never."""
        heard = self.agent.heard
        if heard is None:  # by the clock: a run that ended well had taken in all that was read before its end
            return patient(lambda: self.link.instructions(task_id, since=self.finished(session)))
        told = patient(lambda: self.link.instructions(task_id))
        try:
            return [text for text in told if not heard(session, self.environment, text)]
        except OSError as exc:
            log(f"conversation: {exc}")
            return told

    def new_run(self, text: str) -> Path:
        """Keep the task text under the next free number; the run's other files share its name."""
        number = max((int(p.name.partition(".")[0]) for p in self.records.glob("[0-9]*.task")), default=0)
        while True:
            number += 1
            path = self.records / f"{number:03d}.task"
            try:
                handle = private_file(path)
            except FileExistsError:
                continue
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                file.write(text)
            return path

    def run_agent(self, task_id: str, rows: list[dict], *, more: bool) -> Outcome | None:
        """One run with these messages, in the earlier conversation if there is one. None when the task was withdrawn."""
        refuse_second_run(self.link, self.options.peer_id, self.options.workspace)
        messages = [row["body"] for row in rows]
        saved = next(p["agent_session"] for p in patient(self.link.agents) if p["peer_id"] == self.link.peer_id)
        session = saved or (self.named() if self.agent.names_sessions else "")
        if session and self.resumable(session):
            recovery = "resumed"
            arguments = self.agent.resume(self.options.command, self.options.model, session, self.options.workspace)
            parts = [MORE if more else TOLD, *self.missed(session, task_id), *messages]
            if self.agent.heard is None and not self.finished(session):
                parts.append(RULES)  # the run they went out with may have failed before the agent took anything in
        else:
            session = "" if self.agent.names_sessions else str(uuid.uuid4())
            arguments = self.agent.first(self.options.command, self.options.model, session, self.options.workspace)
            earlier = patient(lambda: self.link.instructions(task_id))
            recovery = "recovered" if earlier else "new"
            parts = [AGAIN if earlier else TOLD, *earlier, *messages, RULES]
            patient(lambda: self.link.save_agent(session=session))
            saved = session
        if self.link.agent_read_only:
            arguments.append("--read-only")
            parts.append("[Read-only review. Do not change files. Report your findings and what you checked.]")
        try:
            earlier_runs = self.outcomes() if self.agent.own_cost is not None else []
            task = self.new_run("\n\n".join(parts) + "\n")
            self._last_output = task.with_suffix(".stdout")
            log(f"{task_id} run {task.stem}, session {session}")
            operation = uuid.uuid4().hex
            try:
                self._attempt_id = patient(lambda: self.link.begin_attempt(task_id, operation, recovery))
            except PeerError:
                # A withdrawal can commit after the claim but before this run is registered.
                if not patient(lambda: self.link.can_report(task_id)):
                    return None
                raise
            code = self.execute(task_id, task, arguments, lambda: patient(lambda: self.link.mark_read(rows)))
        except OSError as exc:
            raise ExternalAgentError(f"the agent could not be started: {exc}") from exc
        if code is None:
            if patient(lambda: self.link.can_report(task_id)):
                return Outcome(ok=False, reason="its worker process was told to stop, and stopped the agent.")
            return None
        stdout, stderr = (task.with_suffix(end).read_text(encoding="utf-8", errors="replace") for end in (".stdout", ".stderr"))
        outcome = self.agent.read(stdout, stderr, code)
        if self.agent.own_cost is not None:
            outcome = replace(outcome, cost=self.agent.own_cost(outcome, earlier_runs))
        if outcome.session_lost:
            patient(lambda: self.link.save_agent(session=""))
        elif outcome.session and outcome.session != saved and (outcome.ok or not saved):
            # The agent can confirm its new thread before the first model call fails. Keep that ID
            # even if the run log goes away. A failed resume must never replace an existing ID.
            patient(lambda: self.link.save_agent(session=outcome.session))
        return outcome

    def execute(self, task_id: str, task: Path, arguments: list[str], given: Callable[[], None]) -> int | None:
        """Run the command to its end and return its exit code, or None when it was stopped from here. ``given`` is called
        when the command has been let go with the task text."""
        # Files, not pipes: an agent that outlives this process can still write its result.
        with (os.fdopen(private_file(task.with_suffix(".stdout")), "wb") as stdout,
              os.fdopen(private_file(task.with_suffix(".stderr")), "wb") as stderr):
            if self._attempt_id:
                # Never infer a file's task or delivery from its number or mtime. This precedes even a very fast child.
                stdout.write((json.dumps({"type": "attempt", "id": self._attempt_id}) + "\n").encode())
                stdout.flush()
            process = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _GATE, str(task), *arguments], cwd=self.options.workspace,
                env=self.environment, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, start_new_session=True)
        try:
            mark = process_mark(process.pid)
            if not mark:
                raise ExternalAgentError("the agent's process could not be identified, so it was not started.")
            patient(lambda: self.link.save_agent(process=mark))
            if self.stopping or not patient(lambda: self.link.can_report(task_id)):
                return None
            assert process.stdin is not None
            process.stdin.write(b"1")
            process.stdin.close()
            given()
            checked = time.monotonic()
            while process.poll() is None:
                self.beat()
                if self.stopping:
                    return None
                if time.monotonic() - checked >= CHECK_SECONDS:
                    checked = time.monotonic()
                    try:
                        if not self.link.can_report(task_id):
                            return None
                    except sqlite3.OperationalError as exc:
                        log(f"mailbox: {exc}")
                time.sleep(POLL_SECONDS)
            return process.returncode
        finally:
            self.end(process)
            try:
                patient(lambda: self.link.save_agent(process=""))
            except sqlite3.OperationalError as exc:
                log(f"mailbox: {exc}")  # what stays noted is a process that has ended

    @staticmethod
    def end(process: subprocess.Popen) -> None:
        """Leave nothing of the run behind. The group is the one made for it above; its number is not used again
        while it has members, and it is only signalled right after the process was seen running or collected. An agent may
        give each command a group of its own, and once it has ended nothing tells whose those were."""
        below: list[str] = []
        if process.poll() is None:
            below = [process_mark(pid) for pid in _descendants(process.pid)]
            stop_group(process.pid)
            try:
                process.wait(STOP_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                pass
        stop_group(process.pid, force=True)
        process.wait()
        stop_marked(below)


def main() -> int:
    parser = argparse.ArgumentParser(prog="external_agent_worker")
    parser.add_argument("--read-only", action="store_true")
    for option in ("mailbox", "peer-id", "name", "agent", "model", "workspace", "records", "command"):
        parser.add_argument(f"--{option}", required=True)
    options = parser.parse_args()
    worker = Worker(options, {**allowed_environment(os.environ), **json.loads(sys.stdin.read() or "{}")})
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, worker.stop)
    try:
        worker.run()
    except ExternalAgentError as exc:
        print(exc, file=sys.stderr, flush=True)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
