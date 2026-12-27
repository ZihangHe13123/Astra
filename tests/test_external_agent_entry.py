"""The personal thread gives work to an agent outside Astra. The backend and the agent's worker are real, the model and
the agent's command are not, and the test plays the desktop."""

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest
from test_backend_task_protocol import _stop_protocol_backend
from test_external_agent_acp import install_agy
from test_external_agent_codex import install_codex
from test_external_agents import FAKE, Desk, eventually
from test_personal_handoff_protocol import Script, item_with, peer, send, start

from agent.cli import external_agent_preferences as preferences
from agent.runtime import conversation_opener
from agent.runtime.external_agents import AGENTS, WORKER_MODULE, ExternalAgentError, checked_model, still_running
from agent.runtime.peer_link import MAX_TEXT, PeerLink
from agent.runtime.work_items import WorkItems

pytestmark = pytest.mark.skipif(os.name == "nt", reason="outside agents are not supported on Windows yet")


def git(folder, *args):
    return subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def reply(user, last, messages):
    """The model calls what the person's words name; anything else gets a short answer."""
    asked = re.search(r"CALL (\w+) (\{.*\}) END", user, re.S)
    if last["role"] == "tool" or asked is None:
        return "heard the other side" if "reply on your task" in user else "all right"
    return asked[1], json.loads(asked[2])


class Room(Desk):
    """A personal thread that can give work to the fake agent, with a project and a copy of it."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.mailbox = Path(os.environ["ASTRA_PEER_DB"])
        self.asker = PeerLink(self.mailbox)  # joins only where a test asks for work itself
        self.project = tmp_path / "work" / "proj"
        (self.project / "app").mkdir(parents=True)
        (self.project / "app" / "a.txt").write_text("a")
        (self.project / "CLAUDE.md").write_text("the project's own")
        git(self.project, "init", "-q", "-b", "main")
        git(self.project, "add", ".")
        git(self.project, "commit", "-qm", "first")
        self.copies = tmp_path / "astra" / ".astra-workspaces" / "worktrees"
        self.copy = self.copies / "proj-1"
        git(self.project, "worktree", "add", "-q", "-b", "astra/one", str(self.copy), "HEAD")
        self.script = Script(reply)
        self.backends = []

    def open(self, home="thread", *, personal=True, **env):
        proc, _, seen, wait = start(self.root / home, self.script.server_port, "personal" if personal else "session_other",
                                    personal=personal, ASTRA_TOOL_DISCLOSURE="full", **env)
        self.backends.append(proc)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=40)
        return Side(proc, seen, wait)

    def workers(self):
        listed = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, check=True).stdout
        return [int(line.split(None, 1)[0]) for line in listed.splitlines() if WORKER_MODULE in line and str(self.root) in line]


class Side:
    def __init__(self, proc, seen, wait):
        self.proc, self.seen, self.wait = proc, seen, wait

    def command(self, text):
        send(self.proc, {"type": "command", "cmd": text})
        name = text.split()[0][1:]
        return self.wait(lambda e: e.get("type") == "tool_result" and e.get("name") == name, timeout=20)

    def ask(self, tool, **arguments):
        send(self.proc, {"type": "message", "text": f"CALL {tool} {json.dumps(arguments)} END"})

    def result(self, tool="peer_send"):
        found = self.wait(lambda e: e.get("type") == "tool_result" and e.get("name") == tool, timeout=40)
        self.wait(lambda e: e.get("type") == "done", timeout=20)
        return found

    def call(self, tool, **arguments):
        self.ask(tool, **arguments)
        return self.result(tool)

    def pending(self, task):
        items = json.loads(self.call("peer_list")["output"])["results_to_check"]
        return next(item["version"] for item in items if item["task_id"] == task)

    def asked_desktop(self):
        return [e for e in self.seen if e.get("type") == "open_conversation_request"]

    def answer_copy(self, workspace, project, branch="astra/one"):
        asked = self.wait(lambda e: e.get("type") == "open_conversation_request", timeout=20)
        send(self.proc, {"type": "open_conversation_response", "request_id": asked["request_id"],
                         "workspace": str(workspace), "branch": branch, "project": str(project)})
        return asked


@pytest.fixture
def room(tmp_path, monkeypatch):
    room = Room(tmp_path)
    monkeypatch.setenv("ASTRA_CLAUDE_CODE_COMMAND", str(room.command))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    yield room
    room.go()
    for proc in room.backends:
        _stop_protocol_backend(proc)
    room.script.shutdown()
    room.script.server_close()
    for pid in room.workers():  # only this test's: they name its temporary directory
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    eventually(lambda: not room.processes())


def excluded(call):
    return json.loads(call["args"][call["args"].index("--settings") + 1])["claudeMdExcludes"]


def model_of(call):
    return call["args"][call["args"].index("--model") + 1]


def test_work_is_given_sent_back_and_accepted_without_opening_a_conversation(room):
    item = WorkItems(room.mailbox).save(title="Fix the test")["item_id"]
    thread = room.open()
    assert "cc (Claude Code): ON" in thread.command("/agents cc on")["output"]
    inner = room.copy / "app"
    thread.ask("peer_send", agent="cc", workspace="proj", item_id=item, text="Fix the test.")
    asked = thread.answer_copy(inner, room.project / "app")
    assert (asked["where"], asked["copy_only"]) == ("proj", True) and not {"session", "isolated", "model"} & set(asked)
    given = json.loads(thread.result()["output"])
    assert (given["to"], given["workspace"], given["branch"]) == ("cc", str(inner), "astra/one")
    back = thread.wait(peer("in", "completed"), timeout=30)
    assert back["peer"] == "cc" and back["text"].startswith("Done, turn 1")
    thread.wait(lambda e: e.get("type") == "chunk" and e.get("content") == "heard the other side", timeout=20)
    shown = thread.wait(item_with("to-check"), timeout=20) if not any(map(item_with("to-check"), thread.seen)) else next(
        filter(item_with("to-check"), thread.seen))
    assert shown["items"][0]["tasks"][0]["agent"] == "cc"
    eventually(lambda: not room.workers())
    [known] = room.asker.agents()
    assert not known["online"] and known["workspace"] == str(inner.resolve())

    # Switched off, nothing goes back either. What it was doing is not concerned.
    thread.command("/agents cc off")
    first_ref = thread.pending(given["task_id"])
    refused = thread.call("peer_send", task_id=first_ref, text="One case is missing.")
    assert "/agents cc on" in refused["error"] and not room.workers() and len(room.calls()) == 1
    thread.command("/agents cc on")
    thread.command("/agents cc model sonnet")

    again = json.loads(thread.call("peer_send", task_id=first_ref, text="One case is missing.")["output"])
    assert (again["task_id"], again["state"]) == (given["task_id"], "working")
    thread.wait(lambda e: peer("in", "completed")(e) and e["text"].startswith("Done, turn 2"), timeout=30)
    accepted = thread.call("peer_task_update", task_id=thread.pending(given["task_id"]), state="accepted", text="Read the diff.")
    assert json.loads(accepted["output"])["state"] == "accepted"
    assert len(thread.asked_desktop()) == 1
    first_report = json.loads(thread.call("peer_list", task_id=first_ref)["output"])
    assert first_report["number"] == 1 and first_report["stale"] and "version" not in first_report
    assert first_report["decision"]["reason"] == "One case is missing."
    current = json.loads(thread.call("peer_list", task_id=given["task_id"])["output"])
    assert current["number"] == 2 and current["state"] == "accepted"
    for report in (first_report, current):
        assert report["work_branch"] == "astra/one"
        assert len(report["attempts"]) == 1 and report["attempts"][0]["seconds"] == 61
        assert report["attempts"][0]["cost"] == 0.25 and report["attempts"][0]["currency"] == "USD"

    one, two = room.calls()
    assert not one["resumed"] and two["resumed"] and one["session"] == two["session"]
    assert model_of(one) == model_of(two) == "opus"  # rework keeps the model it began with
    assert one["cwd"] == two["cwd"] == str(inner.resolve())
    for part in (str(inner), "astra/one", str(room.project / "app"), "last commit", "Files Git ignores"):
        assert part in one["text"], part
    assert "Commit there" not in one["text"] and "Do not commit" in one["text"]
    assert "One case is missing." in two["text"] and "separate copy" not in two["text"]
    # What lies above the copy is left out, what lies in it is not, though the agent works in a folder inside it.
    top = room.copy.resolve()
    for call in (one, two):
        for above in (top.parent, room.root.resolve() / "astra", Path("/")):
            for name in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".claude/CLAUDE.md", ".claude/rules/**"):
                assert str(above / name) in excluded(call)
        assert not [path for path in excluded(call) if path.startswith(f"{top}/")]
    [records] = (Path(os.environ["ASTRA_HOME"]) / "external-agents").iterdir()
    assert known["peer_id"].endswith(f":{records.name}") and (records / "002.task").read_text() == two["text"]


def test_each_agent_has_its_own_switch_and_antigravity_reports_to_the_thread(room, monkeypatch):
    monkeypatch.setenv("ASTRA_ANTIGRAVITY_COMMAND", str(install_agy(room.bin)))
    thread = room.open()

    def refused(agent):
        return f"/agents {agent} on" in thread.call("peer_send", agent=agent, workspace="proj", text="Fix it.")["error"]

    assert "cc (Claude Code): ON" in thread.command("/agents cc on")["output"] and refused("antigravity")
    thread.command("/agents cc off")
    switched = thread.command("/agents antigravity on")["output"]
    assert "antigravity (Antigravity): ON" in switched and "Google" in switched and refused("cc")
    assert not thread.asked_desktop() and not room.workers() and not room.calls()

    thread.ask("peer_send", agent="antigravity", workspace="proj", text="Fix the test.")
    thread.answer_copy(room.copy, room.project)
    given = json.loads(thread.result()["output"])
    assert given["to"] == "antigravity"
    back = thread.wait(peer("in", "completed"), timeout=30)
    assert back["peer"] == "antigravity" and back["text"].startswith("Done, turn 1")
    thread.wait(lambda e: e.get("type") == "chunk" and e.get("content") == "heard the other side", timeout=20)
    eventually(lambda: not room.workers())
    assert not thread.call("peer_send", task_id=thread.pending(given["task_id"]), text="One case is missing.")["error"]
    thread.wait(lambda e: peer("in", "completed")(e) and e["text"].startswith("Done, turn 2"), timeout=30)
    accepted = thread.call("peer_task_update", task_id=thread.pending(given["task_id"]), state="accepted", text="Read the diff.")
    assert json.loads(accepted["output"])["state"] == "accepted" and len(thread.asked_desktop()) == 1
    report = json.loads(thread.call("peer_list", task_id=given["task_id"])["output"])
    assert report["number"] == 2 and report["attempts"][0]["cost"] is None
    one, two = [call["params"]["prompt"][0]["text"] for call in room.calls() if call.get("method") == "session/prompt"]
    assert "Fix the test." in one and str(room.copy) in one and "Do not commit" in one
    assert "One case is missing." in two and "Fix the test." not in two


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("followup", [{}, {"read_only": False}], ids=["omitted", "default-false"])
def test_codex_dispatch_from_personal_thread_is_opt_in_and_rework_keeps_the_same_mode(room, monkeypatch, review, followup):
    monkeypatch.setenv("ASTRA_CODEX_COMMAND", str(install_codex(room.bin)))
    thread = room.open()
    options = {"agent": "codex", "workspace": "proj", "text": "Verify the change."}
    if review:
        options["read_only"] = True
    assert "/agents codex on" in thread.call("peer_send", **options)["error"]
    enabled = thread.command("/agents codex on")["output"]
    assert "OpenAI" in enabled and "read-only" in enabled and "/guidance refresh --now" in enabled
    assert all(term in enabled.lower() for term in (".rules", "allow", "forbid", "mcp"))
    assert thread.call("peer_send", agent="cc", workspace="proj", text="Wrong agent.", read_only=True)["error"]
    assert not thread.asked_desktop() and not room.calls()
    thread.command("/agents codex model test-model")
    thread.ask("peer_send", **options)
    assert thread.answer_copy(room.copy, room.project)["copy_only"]
    task = json.loads(thread.result()["output"])
    assert task["to"] == "codex"
    back = thread.wait(peer("in", "completed"), timeout=30)
    assert back["peer"] == "codex" and back["text"].startswith("review 🚀")
    thread.wait(lambda e: e.get("type") == "chunk" and e.get("content") == "heard the other side", timeout=20)
    eventually(lambda: not room.workers())
    ref = thread.pending(task["task_id"])
    for invalid in (True, 0, "false"):
        assert thread.call("peer_send", task_id=ref, text="Change access.", read_only=invalid)["error"]
    thread.command("/agents codex off")
    assert "/agents codex on" in thread.call("peer_send", task_id=ref, text="Again.")["error"]
    assert len(room.calls()) == 1
    thread.command("/agents codex on")
    thread.command("/agents codex model another-model")
    assert not thread.call("peer_send", task_id=ref, text="Again.", **followup)["error"]
    thread.wait(lambda e: peer("in", "completed")(e) and e["text"].startswith("updated report"), timeout=30)
    accepted = thread.call("peer_task_update", task_id=thread.pending(task["task_id"]), state="accepted", text="Checked.")
    assert json.loads(accepted["output"])["state"] == "accepted"
    report = json.loads(thread.call("peer_list", task_id=task["task_id"])["output"])
    assert report["number"] == 2 and report["attempts"][0]["cost"] is None
    one, two = room.calls()
    assert one["model"] == two["model"] == "test-model"
    assert one["mode"] == two["mode"] == ("read-only" if review else "workspace-write")
    assert one["session"] == two["session"] and len(thread.asked_desktop()) == 1
    assert "Verify the change." in one["text"] and "Again." in two["text"]
    assert not any(e.get("tool_name") == "execute_shell" for e in thread.seen
                   if e.get("type") == "tool_approval_request")


def test_a_default_false_read_only_does_not_change_other_new_assignments(room):
    room.asker.join("project", "Project")
    thread = room.open()
    for agent in ("cc", "antigravity"):
        options = dict(agent=agent, workspace="proj", text="Fix it.")
        error = thread.call("peer_send", **options, read_only=False)["error"]
        assert f"/agents {agent} on" in error  # still subject to that agent's opt-in
        assert "read_only" in thread.call("peer_send", **options, read_only=True)["error"]
    assert not thread.asked_desktop() and not room.calls()
    result = thread.call("peer_send", to=room.asker.peer_id, read_only=False, text="Ordinary task")
    assert not result["error"]
    assert [row["body"] for row in room.asker.claim_inbox()] == ["Ordinary task"]
    thread.command("/agents cc on")
    thread.ask("peer_send", agent="cc", workspace="proj", read_only=False, text="Fix it.")
    assert thread.answer_copy(room.copy, room.project)["copy_only"]
    assert not thread.result()["error"]
    assert thread.wait(peer("in", "completed"), timeout=30)["peer"] == "cc"
    assert "--read-only" not in room.calls()[0]["args"]


def test_what_cannot_be_done_is_said_before_a_copy_is_made(room, tmp_path):
    items = WorkItems(room.mailbox)
    closed = items.save(title="over")["item_id"]
    items.close(closed, "done")
    thread = room.open()

    def refused(**changes):
        return thread.call("peer_send", **{"agent": "cc", "workspace": "proj", "text": "Fix it.", **changes})["error"]

    assert "/agents cc on" in refused()
    thread.command("/agents cc on")
    assert "closed" in refused(item_id=closed) and "No work item" in refused(item_id="w-none")
    assert "not a model name" in refused(model="--dangerously-skip-permissions")
    assert "at most" in refused(text="x" * (MAX_TEXT - 10))
    assert "task_id" in refused(workspace="", to="cc")
    room.command.rename(room.bin / "elsewhere")
    assert "CLI not found" in refused()
    assert "not found" in thread.command("/agents")["output"]
    assert not thread.asked_desktop() and not room.workers() and not room.calls() and not room.asker.agents()


def test_codex_missing_command_is_detected_before_copy_or_dispatch(room, monkeypatch):
    monkeypatch.setenv("ASTRA_CODEX_COMMAND", str(room.bin / "missing-codex"))
    thread = room.open()
    assert "not found" in thread.command("/agents codex on")["output"]
    result = thread.call("peer_send", agent="codex", workspace="proj", text="Review", read_only=True)
    assert "Codex CLI not found" in result["error"]
    assert not thread.asked_desktop() and not room.workers() and not room.calls() and not room.asker.agents()


def test_after_the_copy_is_made_a_failure_names_it(room):
    thread = room.open()
    thread.command("/agents cc on")
    thread.ask("peer_send", agent="cc", workspace="proj", text="Fix it.")
    missing = room.copies / "gone"
    thread.answer_copy(missing, room.project, "astra/two")
    error = thread.result()["error"]
    assert "does not exist" in error and str(missing) in error and "astra/two" in error and "Nothing was sent" in error
    # Its place in the list closes while the desktop makes the copy: only sending can notice that.
    items = WorkItems(room.mailbox)
    item = items.save(title="short")["item_id"]
    thread.ask("peer_send", agent="cc", workspace="proj", text="Fix it.", item_id=item)
    asked = thread.wait(lambda e: e.get("type") == "open_conversation_request", timeout=20)
    items.close(item, "dropped")
    send(thread.proc, {"type": "open_conversation_response", "request_id": asked["request_id"], "workspace": str(room.copy),
                       "branch": "astra/one", "project": str(room.project)})
    error = thread.result()["error"]
    assert "is closed" in error and str(room.copy) in error and "leaves by itself" in error and not room.calls()


def test_an_answer_that_names_no_copy_starts_nothing(room):
    thread = room.open()
    thread.command("/agents cc on")
    thread.ask("peer_send", agent="cc", workspace="proj", text="Fix it.")
    asked = thread.wait(lambda e: e.get("type") == "open_conversation_request", timeout=20)
    send(thread.proc, {"type": "open_conversation_response", "request_id": asked["request_id"], "session": "session_x",
                       "workspace": str(room.copy)})
    assert "named no copy" in thread.result()["error"] and not room.workers()


def test_the_result_arrives_after_the_backend_was_closed_in_the_middle(room):
    thread = room.open()
    thread.command("/agents cc on")
    thread.command("/agents cc model sonnet")
    thread.ask("peer_send", agent="cc", workspace="proj", text="SLOW work")
    thread.answer_copy(room.copy, room.project)
    assert not thread.result()["error"]
    room.slow()
    _stop_protocol_backend(thread.proc)
    assert len(room.workers()) == 1
    room.go()
    eventually(lambda: not room.workers())
    again = room.open("again", AGENT_SESSION_DIR=str(room.root / "thread" / "sessions"))
    back = again.wait(peer("in", "completed"), timeout=30) if not any(map(peer("in", "completed"), again.seen)) else next(
        filter(peer("in", "completed"), again.seen))
    assert back["peer"] == "cc" and back["text"].startswith("Done, turn 1")
    assert model_of(room.calls()[0]) == "sonnet"  # the saved one


def test_the_model_named_for_the_work_comes_before_the_saved_one(room):
    thread = room.open()
    thread.command("/agents cc on")
    thread.command("/agents cc model sonnet")
    thread.ask("peer_send", agent="cc", workspace="proj", text="work", model="haiku")
    thread.answer_copy(room.copy, room.project)
    assert not thread.result()["error"]
    thread.wait(peer("in", "completed"), timeout=30)
    assert model_of(room.calls()[0]) == "haiku"


def test_an_ordinary_conversation_cannot_give_an_open_agent_work(room):
    room.asker.join("personal", "个人对话")
    peer_id = room.start(name="cc")
    other = room.open("other", personal=False)
    listed = json.loads(other.call("peer_list")["output"])["open_sessions"]
    assert {entry["name"]: entry["agent"] for entry in listed}["cc"] == "cc"
    [offered] = [t for t in room.script.requests[-1]["tools"] if t["function"]["name"] == "peer_send"]
    assert not {"agent", "workspace", "read_only"} & set(offered["function"]["parameters"]["properties"])
    for target in ("cc", peer_id):
        assert "personal thread" in other.call("peer_send", to=target, text="do this")["error"]
    # A model may give it all the same. Whether the argument or the request is refused, nothing starts.
    assert other.call("peer_send", agent="cc", workspace="proj", text="do this")["error"]
    assert not other.asked_desktop() and not room.calls() and len(room.workers()) == 1


def test_an_open_agent_is_given_no_new_task_once_switched_off_but_hears_more_on_its_own(room):
    room.asker.join("personal", "个人对话")
    peer_id = room.start(name="cc")
    task = room.asker.send("SLOW work", to=peer_id)["task_id"]
    room.slow()
    room.asker.leave()
    thread = room.open()
    assert "/agents cc on" in thread.call("peer_send", to="cc", text="another")["error"]
    assert not thread.call("peer_send", task_id=task, text="Mind the docs.")["error"]
    room.go()
    thread.wait(peer("in", "completed"), timeout=30)
    assert "Mind the docs." in room.calls()[1]["text"] and len(room.calls()) == 2 and not thread.asked_desktop()


def test_rework_waits_for_a_previous_run_that_outlived_its_worker(room):
    room.asker.join("personal", "个人对话")
    peer_id = room.start(name="cc")
    task = room.asker.send("SLOW work", to=peer_id)["task_id"]
    room.slow()
    known = room.peer(peer_id)
    os.kill(known["pid"], signal.SIGKILL)
    eventually(lambda: not still_running(room.marks[known["pid"]]))
    with room.asker._db(write=True) as db:  # as it is once its last sign of life is old
        db.execute("UPDATE peers SET heartbeat_at=0 WHERE peer_id=?", (peer_id,))
    room.asker.leave()
    thread = room.open()
    thread.command("/agents cc on")
    error = thread.call("peer_send", task_id=task, text="Go on.")["error"]
    assert "has not ended" in error and "Nothing was started" in error and str(room.copy.resolve()) in error
    assert still_running(known["agent_process"]) and not room.workers() and not thread.asked_desktop()


LEFT_JUST_NOW = """
from agent.runtime.peer_link import PeerLink
closed_target, left = PeerLink.closed_target, [1]
def patched(self, **target):
    if left[0]:
        left[0] -= 1
        return None
    return closed_target(self, **target)
PeerLink.closed_target = patched
runpy.run_module("agent.cli.backend", run_name="__main__")
"""


def test_an_agent_that_leaves_between_the_look_and_the_message_is_said_in_words(room):
    room.asker.join("personal", "个人对话")
    peer_id = room.start(name="cc")
    task = room.asker.send("work", to=peer_id)["task_id"]
    room.answer()
    room.ended(peer_id)
    room.asker.leave()
    thread = room.open(bootstrap=LEFT_JUST_NOW)
    thread.command("/agents cc on")
    error = thread.call("peer_send", task_id=task, text="Go on.")["error"]
    assert "nothing was sent" in error and "Send this again" in error and len(room.calls()) == 1
    assert not thread.call("peer_send", task_id=task, text="Go on.")["error"]
    thread.wait(peer("in", "completed"), timeout=30)
    assert len(room.calls()) == 2


SLOW_START = """
import time
from agent.runtime import external_agents
begin = external_agents.start_external_agent
def slowly(**options):
    print('{"type": "test_starting"}', flush=True)
    time.sleep(1.0)
    return begin(**options)
external_agents.start_external_agent = slowly
runpy.run_module("agent.cli.backend", run_name="__main__")
"""


def test_a_turn_cancelled_while_the_agent_starts_gives_it_nothing(room):
    thread = room.open(bootstrap=SLOW_START)
    thread.command("/agents cc on")
    thread.ask("peer_send", agent="cc", workspace="proj", text="work")
    thread.answer_copy(room.copy, room.project)
    thread.wait(lambda e: e.get("type") == "test_starting", timeout=20)
    send(thread.proc, {"type": "command", "cmd": "/cancel"})
    thread.wait(lambda e: e.get("type") == "done", timeout=20)
    # What is left is a worker without a task. It leaves by itself: see test_a_worker_nobody_sends_anything_leaves.
    [known] = eventually(room.asker.agents)
    time.sleep(1)
    assert not known["agent_process"] and not room.calls()
    with room.asker._db() as db:
        assert db.execute("SELECT COUNT(*) FROM peer_tasks").fetchone()[0] == 0


def _finished_agent(room):
    room.asker.join("personal", "个人对话")
    peer_id = room.start(name="cc")
    task = room.asker.send("work", to=peer_id)["task_id"]
    room.answer()
    room.ended(peer_id)
    room.asker.leave()
    return peer_id, task


START_LOCKED_ONCE = """
import sqlite3
from agent.runtime import external_agents
begin, fail = external_agents.start_external_agent, [1]
def locked(**options):
    if fail[0]:
        fail[0] -= 1
        raise sqlite3.OperationalError("database is locked")
    return begin(**options)
external_agents.start_external_agent = locked
runpy.run_module("agent.cli.backend", run_name="__main__")
"""

START_OS_ERROR = """
from agent.runtime import external_agents
def broken(**options):
    raise OSError("cannot spawn worker")
external_agents.start_external_agent = broken
runpy.run_module("agent.cli.backend", run_name="__main__")
"""

SEND_LOCKED_ONCE = """
import sqlite3
from agent.runtime.peer_link import PeerLink
deliver, fail = PeerLink.send, [1]
def locked(self, *args, **kwargs):
    if fail[0]:
        fail[0] -= 1
        raise sqlite3.OperationalError("database is locked")
    return deliver(self, *args, **kwargs)
PeerLink.send = locked
runpy.run_module("agent.cli.backend", run_name="__main__")
"""

START_THEN_SEND_PEER_ERROR = """
import sqlite3
from agent.runtime import external_agents
from agent.runtime.peer_link import PeerError, PeerLink
begin, fail_start = external_agents.start_external_agent, [1]
def locked_start(**options):
    if fail_start[0]:
        fail_start[0] -= 1
        raise sqlite3.OperationalError("database is locked")
    return begin(**options)
external_agents.start_external_agent = locked_start
deliver, fail_send = PeerLink.send, [1]
def refused_send(self, *args, **kwargs):
    if fail_send[0]:
        fail_send[0] -= 1
        raise PeerError("mailbox refused")
    return deliver(self, *args, **kwargs)
PeerLink.send = refused_send
runpy.run_module("agent.cli.backend", run_name="__main__")
"""


def test_rework_start_sqlite_error_explains_and_allows_retry(room):
    _, task = _finished_agent(room)
    thread = room.open(bootstrap=START_LOCKED_ONCE)
    thread.command("/agents cc on")
    error = thread.call("peer_send", task_id=task, text="One case is missing.")["error"]
    assert "database is locked" in error and "Nothing was sent" in error and str(room.copy.resolve()) in error
    assert not room.workers() and len(room.calls()) == 1
    with room.asker._db() as db:
        assert db.execute("SELECT state FROM peer_tasks WHERE task_id=?", (task,)).fetchone()[0] == "completed"
    again = thread.call("peer_send", task_id=task, text="One case is missing.")
    assert not again["error"] and json.loads(again["output"])["task_id"] == task
    thread.wait(lambda e: peer("in", "completed")(e) and e["text"].startswith("Done, turn 2"), timeout=30)
    assert len(room.calls()) == 2 and room.calls()[1]["resumed"]


def test_rework_start_os_error_explains(room):
    _, task = _finished_agent(room)
    thread = room.open(bootstrap=START_OS_ERROR)
    thread.command("/agents cc on")
    error = thread.call("peer_send", task_id=task, text="One case is missing.")["error"]
    assert "cannot spawn worker" in error and "Nothing was sent" in error and str(room.copy.resolve()) in error
    assert not room.workers() and len(room.calls()) == 1
    with room.asker._db() as db:
        assert db.execute("SELECT state FROM peer_tasks WHERE task_id=?", (task,)).fetchone()[0] == "completed"


def test_rework_missing_copy_explains_without_claiming_it_remains(room):
    _, task = _finished_agent(room)
    copy_path = str(room.copy.resolve())
    shutil.rmtree(room.copy)
    thread = room.open()
    thread.command("/agents cc on")
    error = thread.call("peer_send", task_id=task, text="One case is missing.")["error"]
    assert "does not exist" in error and "Nothing was sent" in error and copy_path in error
    assert "still there" not in error and not room.workers() and len(room.calls()) == 1
    with room.asker._db() as db:
        assert db.execute("SELECT state FROM peer_tasks WHERE task_id=?", (task,)).fetchone()[0] == "completed"


def test_rework_send_sqlite_error_explains_and_allows_retry(room):
    _, task = _finished_agent(room)
    thread = room.open(bootstrap=SEND_LOCKED_ONCE)
    thread.command("/agents cc on")
    error = thread.call("peer_send", task_id=task, text="One case is missing.")["error"]
    assert "database is locked" in error and "Nothing was sent" in error and "leaves by itself" in error
    assert str(room.copy.resolve()) in error and len(room.workers()) == 1 and len(room.calls()) == 1
    with room.asker._db() as db:
        assert db.execute("SELECT state FROM peer_tasks WHERE task_id=?", (task,)).fetchone()[0] == "completed"
    again = thread.call("peer_send", task_id=task, text="One case is missing.")
    assert not again["error"] and json.loads(again["output"])["task_id"] == task
    thread.wait(lambda e: peer("in", "completed")(e) and e["text"].startswith("Done, turn 2"), timeout=30)
    assert len(room.calls()) == 2 and room.calls()[1]["resumed"]


def test_new_task_to_offline_agent_explains_start_and_send_errors(room):
    peer_id, _ = _finished_agent(room)
    thread = room.open(bootstrap=START_THEN_SEND_PEER_ERROR)
    thread.command("/agents cc on")
    start_error = thread.call("peer_send", to=peer_id, text="Second task.")["error"]
    assert "database is locked" in start_error and "Nothing was sent" in start_error and str(room.copy.resolve()) in start_error
    assert not room.workers() and len(room.calls()) == 1
    send_error = thread.call("peer_send", to=peer_id, text="Second task.")["error"]
    assert "mailbox refused" in send_error and "Nothing was sent" in send_error and "leaves by itself" in send_error
    assert str(room.copy.resolve()) in send_error and len(room.workers()) == 1 and len(room.calls()) == 1
    with room.asker._db() as db:
        assert db.execute("SELECT COUNT(*) FROM peer_tasks").fetchone()[0] == 1


def test_a_copy_is_waited_for_longer_than_a_conversation_and_missed_in_its_own_words(monkeypatch):
    monkeypatch.setattr(conversation_opener, "COPY_TIMEOUT_SECONDS", 0.5)
    opener = conversation_opener.ConversationOpener(lambda event: None, timeout=0.01)

    async def missed(**options):
        began = time.monotonic()
        with pytest.raises(conversation_opener.ConversationOpenError) as said:
            await opener.request("proj", **options)
        return str(said.value), time.monotonic() - began

    words, waited = asyncio.run(missed(copy_only=True))
    assert "copy" in words and "open the conversation" not in words and waited >= 0.5
    words, waited = asyncio.run(missed())
    assert "did not open the conversation" in words and waited < 0.5


# -- the command and its settings ----------------------------------------------------------


@pytest.fixture
def settings(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(path))
    command = tmp_path / "claude"
    command.write_text(FAKE.format(python="/bin/sh"))
    command.chmod(0o755)
    monkeypatch.setenv("ASTRA_CLAUDE_CODE_COMMAND", str(command))
    return path


def run(text):
    return preferences.execute_agents_command(text.split())


def test_agents_command_switches_and_names_a_model_and_keeps_other_settings(settings):
    others = {"theme": "nord", "external_agents": {"later": {"enabled": True}, "cc": {"note": 1}}}
    settings.write_text(json.dumps(others))
    shown = run("")[0]
    assert "OFF" in shown and "opus (default)" in shown and str(settings.parent / "claude") in shown
    output, error = run("cc on")
    assert not error and "ON" in output and "Anthropic" in output and "your own" in output
    assert "sonnet" in run("cc model sonnet")[0] and preferences.agent_refusal("cc") == ""
    assert json.loads(settings.read_text()) == {"theme": "nord", "external_agents": {
        "later": {"enabled": True}, "cc": {"note": 1, "enabled": True, "model": "sonnet"}}}
    assert "OFF" in run("cc off")[0] and preferences.load_agent_preference("cc").model == "sonnet"
    for wrong in ("cc", "cc model", "cc model a b", "cc maybe", "cc on now", "unknown-agent on"):
        assert run(wrong)[0] == "" and "Usage" in run(wrong)[1], wrong
    before = settings.read_text()
    assert "not a model name" in run("cc model --resume")[1] and settings.read_text() == before


def test_the_settings_of_one_agent_leave_the_other_alone(settings, monkeypatch):
    monkeypatch.setenv("ASTRA_ANTIGRAVITY_COMMAND", str(install_agy(settings.parent)))
    shown = run("")[0]
    assert "Model: the one set in Antigravity itself" in shown
    assert "cc (Claude Code): OFF" in shown and "antigravity (Antigravity): OFF" in shown
    assert "codex (Codex): OFF" in shown and "Model: the one set in Codex itself" in shown
    assert "OpenAI" in run("codex on")[0]
    assert preferences.agent_model("codex") == "default"
    run("codex model first")
    assert preferences.agent_model("codex") == "first" and preferences.agent_model("codex", "override") == "override"
    assert "the one set in Codex itself" in run("codex model default")[0]
    run("codex off")
    run("antigravity on")
    assert preferences.agent_refusal("antigravity") == "" and "not switched on" in preferences.agent_refusal("cc")
    run("cc on")
    run("cc model sonnet")
    assert (preferences.agent_model("antigravity"), preferences.agent_model("cc")) == ("default", "sonnet")
    assert "Model: gemini-4-neon-xhigh" in run("antigravity model gemini-4-neon-xhigh")[0]
    assert "Model: the one set in Antigravity itself" in run("antigravity model default")[0]
    run("antigravity off")
    assert "not switched on" in preferences.agent_refusal("antigravity") and preferences.agent_refusal("cc") == ""


@pytest.mark.parametrize("content", [None, "", "{", "[]", "\xff", '{"external_agents": []}', '{"external_agents": {"cc": true}}',
                                     '{"external_agents": {"cc": {"enabled": "yes", "model": 3}}}'])
def test_settings_that_say_nothing_clear_count_as_off(settings, content):
    if content is not None:
        settings.write_bytes(content.encode("latin-1"))
    assert preferences.load_agent_preference("cc") == preferences.AgentPreference()
    assert "not switched on" in preferences.agent_refusal("cc") and "OFF" in run("")[0]


def test_the_model_comes_from_the_call_the_settings_or_the_default(settings):
    assert preferences.agent_model("cc") == "opus"
    settings.write_text(json.dumps({"external_agents": {"cc": {"model": "sonnet"}}}))
    assert (preferences.agent_model("cc"), preferences.agent_model("cc", "haiku")) == ("sonnet", "haiku")
    settings.write_text(json.dumps({"external_agents": {"cc": {"model": "--continue"}}}))  # written by hand
    with pytest.raises(ExternalAgentError, match="not a model name"):
        preferences.agent_model("cc")
    for name in ("-p", " --model", "", "two words", "a\nb"):
        with pytest.raises(ExternalAgentError):
            checked_model(name)
    assert checked_model("claude-opus-5[1m]") == "claude-opus-5[1m]"


def test_only_rules_above_the_copy_are_left_out_wherever_it_lies(tmp_path, monkeypatch):
    def rules(folder):
        arguments = AGENTS["cc"].first("claude", "opus", "s", str(folder))
        return excluded({"args": arguments})

    home = tmp_path.resolve() / "home"
    plain = home / "a [b] (c)" / "plain"
    plain.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    found = rules(plain)  # not in a repository: the folder itself counts as the copy
    assert f"{home}/a ?b? ?c?/CLAUDE.md" in found and not [path for path in found if "/plain/" in path]
    # The user's own rules are kept, where the home folder is above the copy too.
    assert f"{home}/CLAUDE.md" in found and not [path for path in found if path.startswith(f"{home}/.claude/")]
    git(plain, "init", "-q")
    (plain / "sub").mkdir()
    link = tmp_path / "link"
    link.symlink_to(plain)
    assert rules(plain / "sub") == rules(plain) == rules(link / "sub") == found


def test_two_runs_after_a_supplement_are_one_version_and_stale_actions_do_not_restart(room):
    thread = room.open()
    thread.command("/agents cc on")
    thread.ask("peer_send", agent="cc", workspace="proj", text="SLOW DENY work")
    thread.answer_copy(room.copy, room.project)
    given = json.loads(thread.result()["output"])
    room.slow()
    assert not thread.call("peer_send", task_id=given["version"], text="check the appendix")["error"]
    room.go()
    thread.wait(peer("in", "completed"), timeout=30)
    eventually(lambda: not room.workers())
    latest = json.loads(thread.call("peer_list", task_id=given["task_id"])["output"])
    assert latest["number"] == 1 and len(latest["instructions"]) == 2
    assert [r["status"] for r in latest["attempts"]] == ["continued", "completed"]
    assert latest["attempts"][0]["denials"] == ["Bash(git push)"]
    assert all(r["cost"] == 0.25 for r in latest["attempts"])
    assert thread.call("peer_task_update", task_id=given["task_id"], state="accepted", text="guess")["error"]
    assert thread.call("peer_send", task_id=given["version"], text="different")["error"]
    assert not room.workers() and len(room.calls()) == 2
    assert not thread.call("peer_task_update", task_id=latest["version"], state="accepted", text="read both")["error"]
