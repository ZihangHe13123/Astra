"""An outside agent takes mailbox tasks through its worker process. Workers here are real processes running a fake CLI."""

import contextlib
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent.runtime import external_agents
from agent.runtime.external_agents import CODE_ROOT, ExternalAgentError, process_mark, start_external_agent, still_running
from agent.runtime.external_agent_worker import TOLD
from agent.runtime.peer_link import MAX_TEXT, STOPPED, PeerLink

pytestmark = pytest.mark.skipif(os.name == "nt", reason="outside agents are not supported on Windows yet")
ROOT = Path(__file__).resolve().parents[1]

# It keeps its notes beside itself, as nothing about the test may reach it through its environment.
FAKE = '''#!{python}
import json, os, pathlib, subprocess, sys, time
names = sorted(os.environ)
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
option = lambda name: args[args.index(name) + 1] if name in args else ""
text = sys.stdin.read()
session = option("--resume") or option("--session-id")
saved = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"], "projects", "copy", session + ".jsonl")
with open(here / "calls.jsonl", "a") as f:
    f.write(json.dumps(dict(args=args, text=text, session=session, resumed="--resume" in args, cwd=os.getcwd(),
                            pid=os.getpid(), env=names, token=os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"))) + "\\n")
if "NOLOGIN" in text and not (here / "login").exists():
    sys.exit("Not logged in")
if "--resume" in args and not saved.exists():
    sys.exit("No conversation found with session ID: " + session)
if "DEAF" in text and not (here / "hears").exists():
    (here / "started").touch()
    time.sleep(60)
if "EXPIRED" in text and not (here / "login").exists():
    print(json.dumps(dict(type="result", is_error=True, result="Please run /login", session_id=session)))
    sys.exit(1)
saved.parent.mkdir(parents=True, exist_ok=True)
with open(saved, "a") as f:
    f.write(json.dumps(dict(type="user", message=dict(role="user", content=text))) + "\\n")
if "SLOW" in text:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    (here / "child").write_text(str(child.pid))
    (here / "started").touch()
    deadline = time.monotonic() + 60
    while not (here / "go").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    child.kill()
    child.wait()
if "BADJSON" in text:
    print('{{"type": "result", "resu')
    sys.exit(0)
bad = "FAIL" in text
turns = len(saved.read_text().splitlines())
reply = "x" * 30000 if "LONG" in text else "Usage limit reached" if bad else "Done, turn %d" % turns
# Like the real one: the time is this run's, the cost the whole conversation's so far.
denied = [dict(tool_name="Bash", tool_use_id="t", tool_input=dict(command="git push"))] if "DENY" in text else []
print(json.dumps(dict(type="result", is_error=bad, result=reply, session_id=session, duration_ms=61000,
                      total_cost_usd=0 if "FREE" in text else 0.25 * turns, num_turns=1, permission_denials=denied)))
sys.exit(1 if bad else 0)
'''


def eventually(check, seconds=15.0):
    deadline = time.monotonic() + seconds
    while not (found := check()):
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.05)
    return found


class Desk:
    """The session that asks, and what it needs to have an outside agent work for it."""

    def __init__(self, tmp_path, versioned=False):
        self.root = tmp_path
        self.bin = tmp_path / "bin"
        self.copy = tmp_path / "copy"
        self.records = tmp_path / "records"
        self.bin.mkdir()
        self.copy.mkdir()
        self.command = self.bin / "claude"
        self.command.write_text(FAKE.format(python=sys.executable))
        self.command.chmod(0o755)
        self.mailbox = tmp_path / "state" / "peers.db"
        self.asker = PeerLink(self.mailbox)
        self.thread = tmp_path / "sessions/personal.json" if versioned else None
        self.asker.join("personal", "个人对话", path=self.thread)
        self.marks = {}
        self.answers = []

    def version(self, task_id):
        """Read the same current reference an initiating client gets from peer_list."""
        rows = self.asker.tasks() + self.asker.unchecked()
        return next(r.get("version", "") for r in rows if r["task_id"] == task_id)

    def follow_up(self, text, *, task_id):
        return self.asker.send(text, task_id=task_id, version=self.version(task_id))

    def start(self, **changes):
        options = {"mailbox": self.mailbox, "identity": "agent_1", "name": "修测试", "agent": "cc", "model": "opus",
                   "workspace": self.copy, "records": self.records, **changes}
        peer_id = start_external_agent(**options)
        pid = self.peer(peer_id)["pid"]
        self.marks[pid] = process_mark(pid)
        return peer_id

    def start_patched(self, peer_id, patch):
        """A worker as the start function makes it, in which something goes wrong at one exact moment."""
        code = (f"import os, signal, sqlite3, sys\nimport {external_agents.WORKER_MODULE} as w\nmark = w.process_mark\n"
                f"{patch}\nsys.exit(w.main())")
        options = {"mailbox": self.mailbox, "peer-id": peer_id, "name": "n", "agent": "cc", "model": "opus",
                   "workspace": self.copy.resolve(), "records": self.records, "command": self.command}
        worker = subprocess.Popen([sys.executable, "-c", code, *(f"--{k}={v}" for k, v in options.items())], cwd=ROOT,
                                  stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        assert worker.stdin is not None
        worker.stdin.write(json.dumps({"CLAUDE_CONFIG_DIR": str(self.root / "config")}))
        worker.stdin.close()
        eventually(lambda: self.peer(peer_id)["pid"] == worker.pid and self.peer(peer_id)["online"])
        return worker

    def peer(self, peer_id):
        return next(a for a in self.asker.agents() if a["peer_id"] == peer_id)

    def calls(self):
        path = self.bin / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def answer(self):
        if not self.answers:
            self.asker.heartbeat("idle")
            self.answers = eventually(self.asker.claim_inbox)
        return self.answers.pop(0)

    def ended(self, peer_id):
        """The worker reported and left by itself."""
        eventually(lambda: not still_running(self.marks[self.peer(peer_id)["pid"]]))
        assert not self.peer(peer_id)["online"]

    def slow(self):
        eventually((self.bin / "started").exists)
        (self.bin / "started").unlink()

    def go(self):
        (self.bin / "go").touch()

    def processes(self):
        """What this desk started and still runs. Only its own processes name its temporary directory."""
        listed = subprocess.run(["ps", "-axww", "-o", "pid=,stat=,command="], capture_output=True, text=True, check=True).stdout
        rows = [line.split(None, 2) for line in listed.splitlines()]
        return [int(r[0]) for r in rows if len(r) == 3 and str(self.root) in r[2] and not r[1].startswith("Z")]


@pytest.fixture(params=[False, True], ids=["legacy", "deliveries"])
def desk(tmp_path, monkeypatch, request):
    desk = Desk(tmp_path, request.param)
    monkeypatch.setenv("ASTRA_CLAUDE_CODE_COMMAND", str(desk.command))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    yield desk
    desk.go()  # a fake still waiting ends by itself
    for pid, mark in desk.marks.items():
        if still_running(mark):
            with contextlib.suppress(ProcessLookupError):  # it can end by itself just now
                os.kill(pid, signal.SIGTERM)
    eventually(lambda: not desk.processes())


def test_work_is_done_sent_back_done_again_and_accepted_in_one_conversation(desk):
    peer_id = desk.start()
    assert peer_id == f"{desk.asker.site}:agent_1"
    [open_now] = desk.asker.peers()
    assert (open_now["name"], open_now["status"]) == ("修测试", "busy")
    task_id = desk.asker.send("Fix the test. DENY", to=peer_id)["task_id"]
    first = desk.answer()
    assert (first["state"], first["note"]) == ("completed", "")
    assert first["body"] == "Done, turn 1\n\n[1m 1s · $0.25 · denied operations: Bash(git push)]"
    desk.ended(peer_id)
    closed = desk.asker.closed_target(task_id=task_id)
    assert (closed["agent"], closed["model"], closed["workspace"]) == ("cc", "opus", str(desk.copy.resolve()))

    assert desk.start() == peer_id
    desk.follow_up("Also the other one.", task_id=task_id)
    assert desk.answer()["body"] == "Done, turn 2\n\n[1m 1s · $0.25 · denied operations: none]"  # of this run alone
    assert desk.asker.update(task_id, "accepted", "Looked at the diff.", version=desk.version(task_id))["state"] == "accepted"
    desk.ended(peer_id)

    one, two = desk.calls()
    settings = one["args"][one["args"].index("--settings") + 1]
    assert list(json.loads(settings)) == ["claudeMdExcludes"]
    common = ["-p", "--model", "opus", "--permission-mode", "auto", "--settings", settings]
    assert one["args"] == [*common, "--session-id", one["session"], "--output-format", "stream-json", "--verbose"]
    assert two["args"] == [*common, "--resume", one["session"], "--output-format", "stream-json", "--verbose"]
    assert one["text"].startswith(f"{TOLD}\n\nFix the test. DENY\n") and "Do not commit, merge or push" in one["text"]
    assert two["text"] == f"{TOLD}\n\nAlso the other one.\n"  # what the conversation knows is not repeated
    assert one["cwd"] == two["cwd"] == str(desk.copy.resolve())
    assert desk.peer(peer_id)["agent_session"] == one["session"] and not desk.peer(peer_id)["agent_process"]
    kept = {p.name for p in desk.records.iterdir()}
    assert kept == {"worker.log", *(f"{n}.{end}" for n in ("001", "002") for end in ("task", "stdout", "stderr"))}
    assert {stat.S_IMODE(p.stat().st_mode) for p in desk.records.iterdir()} == {0o600}
    assert stat.S_IMODE(desk.records.stat().st_mode) == 0o700
    assert (desk.records / "002.task").read_text() == two["text"]


def test_a_cost_of_nothing_is_still_shown(desk):
    desk.asker.send("FREE work", to=desk.start())
    assert desk.answer()["body"] == "Done, turn 1\n\n[1m 1s · $0.00 · denied operations: none]"


def test_half_a_character_does_not_keep_a_result_from_the_mailbox(desk):
    said = dict(type="result", is_error=False, result="\ud83d\ude00 done \ud83d", session_id="s", duration_ms=1000,
                total_cost_usd=0.1, permission_denials=[dict(tool_name="Bash", tool_input=dict(command="echo \ude00"))])
    desk.command.write_text(f"#!{sys.executable}\nimport sys\nsys.stdin.read()\nprint({json.dumps(said)!r})\n")
    desk.asker.send("work", to=desk.start())
    assert desk.answer()["body"] == "\U0001f600 done \ufffd\n\n[0m 1s · $0.10 · denied operations: Bash(echo \ufffd)]"


def test_the_result_waits_while_the_asker_is_closed(desk):
    peer_id = desk.start()
    desk.asker.send("SLOW work", to=peer_id)
    desk.slow()
    desk.asker.leave()
    desk.go()
    desk.ended(peer_id)
    again = PeerLink(desk.mailbox)
    again.join("personal", "个人对话", path=desk.thread)
    [result] = again.claim_inbox()
    assert result["state"] == "completed" and result["body"].startswith("Done, turn 1")


def test_what_is_said_during_a_run_is_done_before_the_result_is_reported(desk):
    peer_id = desk.start()
    task_id = desk.asker.send("SLOW work", to=peer_id)["task_id"]
    desk.slow()
    other = desk.asker.send("Another matter", to=peer_id)["task_id"]
    desk.follow_up("Mind the docs too.", task_id=task_id)
    desk.follow_up("And the changelog.", task_id=task_id)
    desk.go()
    first, second = desk.answer(), desk.answer()
    assert (first["task_id"], first["state"], second["task_id"], second["state"]) == (task_id, "completed", other, "completed")
    assert first["body"] == "Done, turn 2\n\n[2m 2s · $0.50 · denied operations: none]"
    one, two, three = desk.calls()
    assert not one["resumed"] and two["resumed"] and three["resumed"]
    assert one["session"] == two["session"] == three["session"]
    assert two["text"].endswith("Mind the docs too.\n\nAnd the changelog.\n") and three["text"] == f"{TOLD}\n\nAnother matter\n"
    desk.ended(peer_id)


def test_a_failure_on_what_was_added_passes_the_earlier_report_on(desk):
    peer_id = desk.start()
    task_id = desk.asker.send("SLOW work", to=peer_id)["task_id"]
    desk.slow()
    desk.follow_up("FAIL on this", task_id=task_id)
    desk.go()
    stopped = desk.answer()
    assert stopped["note"] == STOPPED and "Usage limit reached" in stopped["body"] and "Done, turn 1" in stopped["body"]
    desk.ended(peer_id)
    assert len(desk.calls()) == 2


# A run that left no result has a cost nobody can tell apart, so it shows in the next one.
@pytest.mark.parametrize("trouble, said, next_cost", [("FAIL", "Usage limit reached", "$0.25"),
                                                      ("BADJSON", "without a complete result", "$0.50")])
def test_a_run_that_failed_is_unfinished_and_goes_on_in_its_conversation(desk, trouble, said, next_cost):
    peer_id = desk.start()
    task_id = desk.asker.send(f"{trouble} work", to=peer_id)["task_id"]
    stopped = desk.answer()
    assert (stopped["state"], stopped["note"]) == ("input-required", STOPPED) and said in stopped["body"]
    desk.ended(peer_id)
    assert len(desk.calls()) == 1  # not repeated by itself
    desk.start()
    desk.follow_up("Go on.", task_id=task_id)
    result = desk.answer()
    assert result["state"] == "completed" and f" · {next_cost} · " in result["body"]
    one, two = desk.calls()
    assert two["resumed"] and two["session"] == one["session"]


def test_a_run_that_never_began_a_conversation_starts_one_the_next_time(desk):
    peer_id = desk.start()
    task_id = desk.asker.send("NOLOGIN work", to=peer_id)["task_id"]
    assert "Not logged in" in desk.answer()["body"]
    noted = desk.peer(peer_id)["agent_session"]
    assert noted == desk.calls()[0]["session"]
    desk.ended(peer_id)
    (desk.bin / "login").touch()
    desk.start()
    desk.follow_up("Logged in now.", task_id=task_id)
    assert desk.answer()["state"] == "completed"
    two = desk.calls()[1]
    assert not two["resumed"] and two["session"] != noted
    assert two["text"].count("NOLOGIN work") == 1 and "Logged in now." in two["text"] and "Do not commit" in two["text"]


def test_a_lost_conversation_is_unfinished_and_then_starts_again_with_the_whole_task(desk):
    peer_id = desk.start()
    task_id = desk.asker.send("First part", to=peer_id)["task_id"]
    desk.answer()
    desk.ended(peer_id)
    [saved] = (desk.root / "config").rglob("*.jsonl")
    saved.unlink()
    desk.start()
    desk.follow_up("Second part", task_id=task_id)
    stopped = desk.answer()
    assert stopped["note"] == STOPPED and "no longer has the conversation" in stopped["body"]
    desk.ended(peer_id)
    desk.start()
    desk.follow_up("Go on.", task_id=task_id)
    result = desk.answer()
    assert result["state"] == "completed" and " · $0.25 · " in result["body"]  # the new conversation counts from zero
    one, two, three = desk.calls()
    assert two["resumed"] and not three["resumed"] and three["session"] != one["session"]
    positions = [three["text"].index(part) for part in ("First part", "Second part", "Go on.")]
    assert positions == sorted(positions) and three["text"].count("Second part") == 1


def test_after_the_worker_is_killed_nothing_starts_until_its_agent_has_ended(desk):
    peer_id = desk.start()
    task_id = desk.asker.send("SLOW work", to=peer_id)["task_id"]
    desk.slow()
    worker, mark = desk.peer(peer_id)["pid"], desk.peer(peer_id)["agent_process"]
    cli = desk.calls()[0]["pid"]
    assert int(mark.split()[0]) == os.getpgid(cli) != cli  # cc_run leads the group the CLI runs in
    os.kill(worker, signal.SIGKILL)
    eventually(lambda: not still_running(desk.marks[worker]))
    assert still_running(mark)
    before = set(desk.processes())
    for identity in ("agent_1", "agent_2"):  # nor may another agent work in the same folder
        with pytest.raises(ExternalAgentError, match="has not ended"):
            desk.start(identity=identity)
    assert set(desk.processes()) == before and still_running(mark)

    desk.go()
    eventually(lambda: not still_running(mark))
    desk.start()
    stopped = desk.answer()
    assert (stopped["task_id"], stopped["state"], stopped["note"]) == (task_id, "input-required", STOPPED)
    desk.follow_up("Go on.", task_id=task_id)
    body = desk.answer()["body"]
    assert body.startswith("Done, turn 2") and " · $0.25 · " in body  # the killed worker's agent had left its result
    one, two = desk.calls()
    assert two["resumed"] and two["session"] == one["session"]


def test_a_pid_used_again_by_another_process_does_not_block(desk):
    peer_id = desk.start()
    desk.asker.send("work", to=peer_id)
    desk.answer()
    desk.ended(peer_id)
    with sqlite3.connect(desk.mailbox) as db:
        db.execute("UPDATE peers SET agent_process=? WHERE peer_id=?", (f"{os.getpid()} darwin:1:1", peer_id))
    db.close()
    assert desk.start() == peer_id and not desk.peer(peer_id)["agent_process"]


def test_withdrawing_the_task_stops_the_agent_and_the_worker(desk):
    peer_id = desk.start()
    task_id = desk.asker.send("SLOW work", to=peer_id)["task_id"]
    desk.slow()
    child = process_mark(int((desk.bin / "child").read_text()))
    mark = desk.peer(peer_id)["agent_process"]
    assert still_running(mark) and still_running(child)
    desk.asker.update(task_id, "canceled", "Not needed.", version=desk.version(task_id))
    eventually(lambda: not still_running(mark), 6)
    desk.ended(peer_id)
    assert not still_running(child) and not desk.peer(peer_id)["agent_process"]
    assert desk.asker.claim_inbox() == [] and len(desk.calls()) == 1


def test_a_worker_told_to_stop_gives_its_task_back(desk):
    peer_id = desk.start()
    task_id = desk.asker.send("SLOW work", to=peer_id)["task_id"]
    desk.slow()
    mark = desk.peer(peer_id)["agent_process"]
    os.kill(desk.peer(peer_id)["pid"], signal.SIGTERM)
    stopped = desk.answer()
    assert (stopped["task_id"], stopped["note"]) == (task_id, STOPPED) and "told to stop" in stopped["body"]
    assert not still_running(mark)
    desk.ended(peer_id)


def test_the_worker_and_the_agent_get_no_settings_or_keys(desk, monkeypatch):
    secrets = ("ASTRA_HOME", "ASTRA_SECRET", "AGENT_SETTINGS_PATH", "AGENT_PYTHON", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
               "ANTHROPIC_BASE_URL", "DEEPSEEK_API_KEY", "LLM_API_KEY", "CLAUDE_API_KEY", "PYTHONPATH", "CLAUDECODE")
    for name in secrets:
        monkeypatch.setenv(name, "planted-value")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "login-token")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    seen = {}
    popen = subprocess.Popen

    def watched(arguments, **options):
        if external_agents.WORKER_MODULE in arguments:
            seen.update(options["env"], arguments=" ".join(arguments))
        return popen(arguments, **options)

    monkeypatch.setattr(external_agents.subprocess, "Popen", watched)
    peer_id = desk.start()
    if sys.platform == "darwin":  # what the running process really has, as the system shows it
        actual = subprocess.run(["ps", "-Eww", "-o", "command=", "-p", str(desk.peer(peer_id)["pid"])],
                                capture_output=True, text=True, check=True).stdout
        assert f"PYTHONPATH={CODE_ROOT}" in actual
    else:
        actual = Path(f"/proc/{desk.peer(peer_id)['pid']}/environ").read_text()
    assert "planted-value" not in actual and "login-token" not in actual
    assert seen.pop("arguments").count("login-token") == 0
    allowed = {"HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "LANG", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
               "http_proxy", "https_proxy", "all_proxy", "no_proxy"}
    assert {n for n in seen if not n.startswith("LC_")} <= allowed | {"PYTHONPATH"}

    desk.asker.send("work", to=peer_id)
    desk.answer()
    [call] = desk.calls()
    # macOS adds the last one to a program itself.
    assert {n for n in call["env"] if not n.startswith("LC_")} <= allowed | {
        "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "__CF_USER_TEXT_ENCODING"}
    assert {"HOME", "PATH", "https_proxy", "LC_ALL", "CLAUDE_CODE_DISABLE_AUTO_MEMORY"} <= set(call["env"])
    assert call["token"] == "login-token"
    assert not any("login-token" in p.read_text() for p in desk.records.iterdir())


def test_the_worker_runs_the_code_of_this_checkout(desk):
    assert CODE_ROOT == ROOT
    peer_id = desk.start()
    pid = desk.peer(peer_id)["pid"]
    if sys.platform == "darwin":
        listed = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True).stdout
        assert f"n{ROOT}" in listed.splitlines()
    # -m finds the module on the path given to it; a copy elsewhere would report another file.
    found = subprocess.run([sys.executable, "-c", f"import {external_agents.WORKER_MODULE} as w; print(w.__file__)"],
                           cwd=desk.copy, env={"PYTHONPATH": str(CODE_ROOT)}, capture_output=True, text=True, check=True).stdout
    assert Path(found.strip()) == ROOT / "agent/runtime/external_agent_worker.py"


def test_a_reply_too_long_for_the_mailbox_names_the_whole_one(desk):
    peer_id = desk.start()
    desk.asker.send("LONG work", to=peer_id)
    body = desk.answer()["body"]
    whole = desk.records.resolve() / "001.stdout"
    assert len(body) == MAX_TEXT and str(whole) in body and body.endswith("denied operations: none]")
    assert len(json.loads(whole.read_text().splitlines()[-1])["result"]) == 30_000


def test_a_second_worker_for_the_same_agent_or_folder_is_refused(desk):
    peer_id = desk.start()
    with ThreadPoolExecutor(2) as pool:  # each waits a while for the first to leave
        tries = [pool.submit(start_external_agent, mailbox=desk.mailbox, identity=identity, name="n", agent="cc", model="opus",
                             workspace=folder, records=desk.records)
                 for identity, folder in (("agent_1", desk.bin), ("agent_2", desk.copy))]
    for tried in tries:
        with pytest.raises(ExternalAgentError, match="Another worker is already open"):
            tried.result()
    assert desk.peer(peer_id)["online"] and len(desk.processes()) == 1


def test_a_failed_start_says_why_and_leaves_nothing(desk, monkeypatch):
    with pytest.raises(ExternalAgentError, match="Unknown agent"):
        desk.start(agent="nobody")
    with pytest.raises(ExternalAgentError, match="not a model name"):
        desk.start(model="--continue")
    with pytest.raises(ExternalAgentError, match="does not exist"):
        desk.start(workspace=desk.root / "missing")
    with pytest.raises(ExternalAgentError, match="was not online after 0 seconds"):
        desk.start(timeout=0)
    assert desk.processes() == [] and desk.asker.peers() == []
    monkeypatch.setenv("ASTRA_CLAUDE_CODE_COMMAND", str(desk.root / "missing"))
    with pytest.raises(ExternalAgentError, match="CLI not found"):
        desk.start()
    monkeypatch.setenv("ASTRA_CLAUDE_CODE_COMMAND", str(desk.command))
    monkeypatch.setattr(external_agents, "WORKER_MODULE", "agent.runtime.no_such_worker")
    with pytest.raises(ExternalAgentError, match="no_such_worker"):
        desk.start()


def test_a_task_that_begins_like_one_of_the_agents_own_commands_is_given_as_words(desk):
    peer_id = desk.start()
    task_id = desk.asker.send("/rename this function", to=peer_id)["task_id"]
    assert desk.answer()["state"] == "completed"
    desk.ended(peer_id)
    desk.start()
    desk.follow_up("/compact the table", task_id=task_id)
    assert desk.answer()["state"] == "completed"
    assert not any(call["text"].startswith("/") for call in desk.calls())


def test_rework_is_given_again_when_the_agent_was_killed_with_its_worker_before_taking_it_in(desk):
    peer_id, task_id = begun(desk)
    desk.start()
    desk.follow_up("DEAF rework", task_id=task_id)
    desk.slow()
    peer = desk.peer(peer_id)
    os.kill(peer["pid"], signal.SIGKILL)
    # Kill the real CLI too, before it read the request. The adapter then observes EOF and exits.
    os.kill(desk.calls()[-1]["pid"], signal.SIGKILL)
    eventually(lambda: not still_running(desk.marks[peer["pid"]]) and not still_running(peer["agent_process"]))
    (desk.bin / "hears").touch()
    assert goes_on(desk, task_id, stopped=True) == f"{TOLD}\n\nDEAF rework\n\nGo on.\n"


def test_a_command_that_cannot_run_gives_the_task_back(desk):
    desk.command.write_text("#!/no/such/interpreter\n")
    peer_id = desk.start()
    desk.asker.send("work", to=peer_id)
    stopped = desk.answer()
    assert stopped["note"] == STOPPED and str(desk.command) in stopped["body"]
    desk.ended(peer_id)
    desk.command.write_text(FAKE.format(python=sys.executable))
    desk.start()
    desk.follow_up("Go on.", task_id=stopped["task_id"])
    assert desk.answer()["state"] == "completed"
    assert [desk.calls()[-1]["text"].count(part) for part in ("work\n", "Go on.")] == [1, 1]


def test_a_worker_nobody_sends_anything_leaves(desk):
    # The same process with a shorter wait.
    code = (f"import sys, {external_agents.WORKER_MODULE} as w; w.IDLE_SECONDS = 1.0; sys.exit(w.main())")
    options = {"mailbox": desk.mailbox, "peer-id": f"{desk.asker.site}:agent_1", "name": "n", "agent": "cc", "model": "opus",
               "workspace": desk.copy, "records": desk.records, "command": desk.command}
    ended = subprocess.run([sys.executable, "-c", code, *(f"--{k}={v}" for k, v in options.items())], cwd=ROOT, input="{}",
                           text=True, capture_output=True, timeout=20)
    assert (ended.returncode, ended.stderr) == (0, "")
    assert desk.asker.peers() == [] and [p["agent"] for p in desk.asker.agents()] == ["cc"] and desk.calls() == []


def test_windows_is_refused_in_words(desk, monkeypatch):
    options = {"mailbox": desk.mailbox, "identity": "a", "name": "n", "agent": "cc", "model": "opus", "workspace": str(desk.copy),
               "records": str(desk.records)}
    with monkeypatch.context() as patched:
        patched.setattr(external_agents.os, "name", "nt")
        with pytest.raises(ExternalAgentError, match="Windows"):
            start_external_agent(**options)


STOPPED_EARLY = """
def patched(pid):
    os.kill(os.getpid(), signal.SIGTERM)
    return mark(pid)
w.process_mark = patched
"""


def test_rework_claimed_but_never_given_to_the_agent_is_not_lost(desk):
    peer_id = desk.start()
    task_id = desk.asker.send("First part", to=peer_id)["task_id"]
    assert desk.answer()["state"] == "completed"
    desk.ended(peer_id)

    worker = desk.start_patched(peer_id, STOPPED_EARLY)
    desk.follow_up("REWORK: rename the helper", task_id=task_id)
    stopped = desk.answer()
    assert stopped["note"] == STOPPED and "told to stop" in stopped["body"]
    worker.wait(15)
    assert len(desk.calls()) == 1  # the agent never ran in this round

    desk.start()
    desk.follow_up("Go on.", task_id=task_id)
    assert desk.answer()["state"] == "completed"
    last = desk.calls()[-1]
    assert last["resumed"]
    assert "REWORK: rename the helper" in last["text"]
    assert last["text"] == f"{TOLD}\n\nREWORK: rename the helper\n\nGo on.\n"  # in order, each once


def begun(desk):
    """A task with a first result, so that what follows goes to an existing conversation."""
    peer_id = desk.start()
    task_id = desk.asker.send("First part", to=peer_id)["task_id"]
    assert desk.answer()["state"] == "completed"
    desk.ended(peer_id)
    return peer_id, task_id


def goes_on(desk, task_id, stopped=False):
    """What the agent is told once the asker goes on. ``stopped``: the asker hears only now that the work stopped."""
    desk.start()
    if stopped:
        assert desk.answer()["note"] == STOPPED
    desk.follow_up("Go on.", task_id=task_id)
    assert desk.answer()["state"] == "completed"
    last = desk.calls()[-1]
    assert last["resumed"]
    return last["text"]


BUSY_MAILBOX = """
save = w.PeerLink.save_agent
def patched(self, **noted):
    if noted.get("process"):
        raise sqlite3.OperationalError("database is locked")
    save(self, **noted)
w.PeerLink.save_agent = patched
"""


def test_rework_is_not_lost_when_the_agents_process_cannot_be_noted(desk):
    peer_id, task_id = begun(desk)
    worker = desk.start_patched(peer_id, BUSY_MAILBOX)
    desk.follow_up("REWORK", task_id=task_id)
    stopped = desk.answer()
    assert stopped["note"] == STOPPED and "database is locked" in stopped["body"]
    assert worker.wait(15) == 1 and len(desk.calls()) == 1
    assert goes_on(desk, task_id) == f"{TOLD}\n\nREWORK\n\nGo on.\n"


def test_rework_the_agent_was_stopped_before_taking_in_is_given_again(desk):
    peer_id, task_id = begun(desk)
    desk.start()
    desk.follow_up("DEAF rework", task_id=task_id)
    desk.slow()
    os.kill(desk.peer(peer_id)["pid"], signal.SIGTERM)
    assert "told to stop" in desk.answer()["body"]
    desk.ended(peer_id)
    (desk.bin / "hears").touch()
    assert goes_on(desk, task_id) == f"{TOLD}\n\nDEAF rework\n\nGo on.\n"


def test_rework_the_agent_had_taken_in_when_it_was_stopped_is_not_repeated(desk):
    peer_id, task_id = begun(desk)
    desk.start()
    desk.follow_up("SLOW rework", task_id=task_id)
    desk.slow()
    os.kill(desk.peer(peer_id)["pid"], signal.SIGTERM)
    assert "told to stop" in desk.answer()["body"]
    desk.ended(peer_id)
    assert goes_on(desk, task_id) == f"{TOLD}\n\nGo on.\n"


def test_rework_refused_with_a_complete_error_result_is_given_again(desk):
    peer_id, task_id = begun(desk)
    desk.start()
    desk.follow_up("EXPIRED rework", task_id=task_id)
    assert "Please run /login" in desk.answer()["body"]
    desk.ended(peer_id)
    (desk.bin / "login").touch()
    assert goes_on(desk, task_id) == f"{TOLD}\n\nEXPIRED rework\n\nGo on.\n"


KILLED_EARLY = """
w.process_mark = lambda pid: os.kill(os.getpid(), signal.SIGKILL)
"""


def test_rework_is_done_by_the_next_worker_when_this_one_was_killed_before_the_agent_began(desk):
    peer_id, task_id = begun(desk)
    worker = desk.start_patched(peer_id, KILLED_EARLY)
    desk.follow_up("REWORK", task_id=task_id)
    assert worker.wait(15) == -signal.SIGKILL and len(desk.calls()) == 1
    desk.start()
    result = desk.answer()
    assert (result["task_id"], result["state"]) == (task_id, "completed")
    last = desk.calls()[-1]
    assert len(desk.calls()) == 2 and last["resumed"] and last["text"] == f"{TOLD}\n\nREWORK\n"
    assert desk.asker.claim_inbox() == []


def test_a_conversation_whose_cost_is_counted_from_zero_again_has_no_negative_cost():
    own_cost = external_agents.AGENTS["cc"].own_cost
    runs = [external_agents.Outcome(ok=True, session=session, cost=cost)
            for session, cost in (("a", 2.0), ("b", 9.0), ("a", 0.5), ("a", 0.0), ("a", 0.75))]
    assert [own_cost(run, runs[:n]) for n, run in enumerate(runs)] == [2.0, 9.0, 0.5, 0.0, 0.25]


def test_withdrawal_before_attempt_registration_allows_next_task(desk):
    peer = desk.start()
    desk.asker.send("prepare", to=peer)
    desk.answer()
    desk.ended(peer)
    worker = desk.start_patched(peer, """
new_run = w.Worker.new_run
def pause_once(self, text):
    path = new_run(self, text)
    here = w.Path(self.options.command).parent
    if not (here / 'paused').exists():
        (here / 'paused').touch()
        deadline = w.time.monotonic() + 15
        while not (here / 'go').exists() and w.time.monotonic() < deadline:
            w.time.sleep(0.02)
    return path
w.Worker.new_run = pause_once
""")
    try:
        task = desk.asker.send("withdraw this", to=peer)
        eventually((desk.bin / "paused").exists)
        other = desk.asker.send("work B", to=peer)
        desk.asker.update(task["task_id"], "canceled", "not needed", version=task.get("version", ""))
    finally:
        desk.go()
        code = worker.wait(25)
    assert code == 0
    [result] = desk.asker.claim_inbox()
    assert (result["task_id"], result["state"]) == (other["task_id"], "completed")
    assert len(desk.calls()) == 2 and "work B" in desk.calls()[-1]["text"]
    assert "withdraw this" not in desk.calls()[-1]["text"]


def test_late_result_after_false_loss_of_worker_heartbeat(desk):
    peer = desk.start()
    task = desk.asker.send("SLOW work", to=peer)["task_id"]
    desk.slow()
    with contextlib.closing(sqlite3.connect(desk.mailbox)) as db, db:
        db.execute("UPDATE peers SET heartbeat_at=0 WHERE peer_id=?", (peer,))
    assert desk.asker.reclaim([task])
    assert desk.answer()["note"] == STOPPED
    desk.go()
    desk.ended(peer)
    [result] = desk.asker.claim_inbox()
    assert (result["state"], result["task_id"]) == ("completed", task)
    with contextlib.closing(sqlite3.connect(desk.mailbox)) as db:
        attempts = db.execute("SELECT status,delivery_id FROM peer_attempts WHERE task_id=?", (task,)).fetchall()
        assert attempts == ([("completed", result["message_id"])] if desk.thread else [])
    assert len(desk.calls()) == 1


@pytest.mark.parametrize("state, blocked, may_stop", [
    ("S", True, True), ("Z", False, False), ("X", False, False),
    ("reused", False, False), ("missing", False, False), ("unreadable", True, False),
])
def test_external_agent_mark_differentiates_ended_and_uninspectable_processes(
    tmp_path, monkeypatch, state, blocked, may_stop,
):
    from functools import partial
    from types import SimpleNamespace

    from agent.runtime.process_identity import linux_process_start_token

    # A synthetic /proc tree and a recording signal API. An unreaped child
    # still answers the zero-signal existence check just like a running one.
    pid = 42123
    boot = tmp_path / "sys" / "kernel" / "random" / "boot_id"
    boot.parent.mkdir(parents=True)
    boot.write_text("boot-fixture")
    entry = tmp_path / str(pid) / "stat"
    entry.parent.mkdir()

    def publish(status, started):
        entry.write_text(f"{pid} (worker (fixture)) {status} " + "0 " * 18 + str(started))

    signals = []

    def signal_probe(number, action):
        assert number == pid
        if state == "missing":
            raise ProcessLookupError(pid)
        if action:
            signals.append(action)

    monkeypatch.setattr(external_agents, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(external_agents, "linux_process_start_token",
                        partial(linux_process_start_token, proc_root=tmp_path))
    monkeypatch.setattr(os, "kill", signal_probe)
    publish("S", 123)
    mark = process_mark(pid)
    assert mark
    if state in {"missing", "unreadable"}:
        entry.unlink()
    else:
        publish("S" if state == "reused" else state, 124 if state == "reused" else 123)

    assert still_running(mark) is blocked
    record = dict(peer_id="agent", workspace=str(tmp_path), name="fixture", agent_process=mark)
    link = SimpleNamespace(agents=lambda: [record])
    if blocked:
        with pytest.raises(ExternalAgentError, match="previous run"):
            external_agents.refuse_second_run(link, "agent", str(tmp_path))
    else:
        external_agents.refuse_second_run(link, "agent", str(tmp_path))
    external_agents.stop_marked([mark])
    assert signals == ([signal.SIGKILL] if may_stop else [])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux waitid without reaping")
def test_unreaped_child_no_longer_blocks_external_agent_start():
    # Never inspect unrelated host processes. The child waits until its
    # initial mark is captured and is reaped in all cases by its owner.
    with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.buffer.read(1)"],
                          stdin=subprocess.PIPE) as child:
        assert child.stdin is not None
        try:
            mark = process_mark(child.pid)
            assert mark and still_running(mark)
        finally:
            child.stdin.close()
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        assert not still_running(mark)
    assert not still_running(mark)
