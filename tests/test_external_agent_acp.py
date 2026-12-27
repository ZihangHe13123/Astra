"""An agent that speaks the Agent Client Protocol takes mailbox tasks through the same worker as Claude Code. Workers and
agent/runtime/acp_run.py are real processes here, running a fake ``agy``."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest
from test_external_agents import ROOT, Desk, eventually

from agent.runtime import external_agents
from agent.runtime.external_agent_worker import AGAIN, RULES, TOLD
from agent.runtime.external_agents import CODE_ROOT, ExternalAgentError, process_mark, still_running
from agent.runtime.peer_link import MAX_TEXT, STOPPED

pytestmark = pytest.mark.skipif(os.name == "nt", reason="outside agents are not supported on Windows yet")
ACP_RUN = ROOT / "agent" / "runtime" / "acp_run.py"

# Files beside it say how it behaves (nothing else about the test may reach it), words in the task what it does. What it
# was sent goes to calls.jsonl, and a file in home/ is a conversation it has saved.
FAKE_AGY = r'''#!{python}
import json, os, pathlib, subprocess, sys, time
here = pathlib.Path(__file__).resolve().parent
home = here / "home"
home.mkdir(exist_ok=True)
flag = lambda name: (here / name).exists()
half = "\ud83d" if flag("half") else ""  # of a character, without the other half

def note(**entry):
    with open(here / "calls.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")

def out(**message):
    print(json.dumps(dict(jsonrpc="2.0", **message)), flush=True)

def update(event, **more):
    out(method="session/update", params=dict(sessionId=session, update=dict(sessionUpdate=event, **more)))

def say(text, message=None, kind="agent_message_chunk"):
    update(kind, content=dict(type="text", text=text), **(dict(messageId=message) if message else {}))

def ask(number, method, **params):
    out(id=number, method=method, params=dict(sessionId=session, **params))
    note(answer=json.loads(sys.stdin.readline()))

def options():
    modes = ["default", "accept-edits", "auto", "plan"]
    if flag("noauto") or flag("modelmodes") and model != "gemini-b":
        modes.remove("auto")
    if flag("nomode"):
        modes = ["default", "plan"]
    if flag("oldmodes"):
        return dict(modes=dict(currentModeId="default", availableModes=[dict(id=m, name=m) for m in modes]))
    return dict(configOptions=[
        dict(id="model", name="Model", category="model", type="select", currentValue=model,
             options=[dict(value="gemini-a", name="A"), dict(value="gemini-b", name="B")]),
        dict(id="mode", name="Mode", category="mode", type="select", currentValue="default",
             options=[dict(group="g", name="G", options=[dict(value=m, name=m) for m in modes])])])

def prompt(number, text):
    with open(home / session, "a") as f:
        f.write(json.dumps(text) + "\n")
    turn = len((home / session).read_text().splitlines())
    say("I will ", "a")
    say("look first.", "a")
    update("tool_call", toolCallId="t1", title="Read a.txt", status="pending")
    if flag("timeline"):
        update("tool_call_update", toolCallId="t1", kind="read", status="in_progress",
               rawInput=dict(path="/private/SECRET_GROUP/检查.md"), content=[dict(text="SECRET_BODY")])
        update("tool_call", toolCallId="SECRET_TOOL_ID", kind="execute", status="in_progress",
               rawInput=dict(command="do SECRET_COMMAND"), title="SECRET_TITLE")
        update("tool_call_update", toolCallId="t1", status="completed", rawOutput="SECRET_BODY")
        update("tool_call_update", toolCallId="t1", status="completed")
        out(method="session/update", params=dict(sessionId="unrelated",
            update=dict(sessionUpdate="tool_call", kind="delete", toolCallId="unrelated")))
        print("SECRET_BROKEN_STREAM", flush=True)
    if "ASK" in text:
        choices = [dict(optionId="yes", name="Allow", kind="allow_once"), dict(optionId="never", name="Never", kind="reject_always")]
        if "ASKED ODDLY" not in text:
            choices.append(dict(optionId="no", name="Reject", kind="reject_once"))
        ask(900, "session/request_permission", options=choices,
            toolCall=dict(toolCallId="t2", title="Run command" + half, rawInput=dict(command="git push")))
        ask(901, "fs/read_text_file", path="/etc/hosts")
    if "SLOW" in text:
        (here / "started").touch()
        deadline = time.monotonic() + 60
        while not flag("go") and time.monotonic() < deadline:
            time.sleep(0.05)
    if "DIE" in text and not flag("well"):
        if flag("timeline"):
            print("SECRET_BODY in stderr", file=sys.stderr, flush=True)
        os._exit(3)
    if "QUOTA" in text and not flag("well"):
        say("Half of it.", "b")
        return out(id=number, error=dict(code=-32603, message="Quota exhausted" + half, data=dict(reset="5h")))
    if "REFUSE" in text and not flag("well"):
        return out(id=number, result=dict(stopReason="refusal"))
    if flag("chunks.json"):
        for kind, *chunk in json.loads((here / "chunks.json").read_text()):
            say(*chunk, kind=kind) if kind != "tool_call" else update(kind, toolCallId="t3", title="Edit", status="pending")
    else:
        say("Done, ", "b")
        say("turn %d" % turn, "b")
    out(id=number, result=dict(stopReason="end_turn"))
    if "LEAVE" in text:
        os._exit(0)

model, session = "gemini-a", ""
note(args=sys.argv[1:], cwd=os.getcwd(), env=sorted(os.environ), pid=os.getpid())
print("a line of its log", file=sys.stderr)
if flag("child"):  # it holds the same input and output open
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", str(here)],
                             start_new_session=flag("apart"))  # as Antigravity 1.6.4 starts each command
    (here / "child.pid").write_text(str(child.pid))
if flag("noise"):
    print("Welcome!", flush=True)
for line in sys.stdin:
    message = json.loads(line)
    number, method, params = message["id"], message["method"], message["params"]
    note(method=method, params=params)
    if method == "initialize":
        if flag("hang"):
            time.sleep(60)
        able = dict(loadSession=True, sessionCapabilities={} if flag("loadonly") else dict(resume={}))
        out(id=number, result=dict(protocolVersion=1, agentCapabilities=able))
    elif flag("nologin"):
        out(id=number, error=dict(code=-32000, message="Authentication required"))
    elif method == "session/new":
        session = "agy-%d" % (len(list(home.iterdir())) + 1)
        (home / session).touch()
        out(id=number, result=dict(sessionId=session + half, **options()))
    elif method in ("session/resume", "session/load"):
        session = params["sessionId"]
        if flag("gone") or not (home / session).exists():
            # As Antigravity 1.6.4 does it: only session/load says what is wrong.
            out(id=number, error=dict(code=-32603, message="Failed to read session") if method == "session/resume"
                else dict(code=-32002, message="Session not found"))
            continue
        if method == "session/load":
            say("OLD ANSWER TOLD AGAIN", "old")
            update("tool_call", toolCallId="replayed", kind="delete", status="completed")
        out(id=number, result=options())
    elif method == "session/set_config_option":
        if params["value"] == "gpt":
            out(id=number, error=dict(code=-32602, message="Unknown model ID: gpt"))
            continue
        if params["configId"] == "model":
            model = params["value"]
        update("config_option_update", **options())
        out(id=number, result=options())
        if flag("unread"):
            os._exit(3)
    elif method == "session/set_mode":
        out(id=number, result={})
    elif method == "session/prompt":
        prompt(number, params["prompt"][0]["text"])
'''


def install_agy(folder):
    command = folder / "agy"
    command.write_text(FAKE_AGY.replace("{python}", sys.executable))
    command.chmod(0o755)
    return command


class AgyDesk(Desk):
    def __init__(self, tmp_path, versioned):
        super().__init__(tmp_path, versioned)
        self.command = install_agy(self.bin)

    def start(self, **changes):
        return super().start(**{"agent": "antigravity", "model": "default", **changes})

    def flag(self, name, on=True):
        (self.bin / name).touch() if on else (self.bin / name).unlink()

    def sent(self, method):
        """The parameters of every such request it got, oldest first."""
        return [call["params"] for call in self.calls() if call.get("method") == method]

    def prompts(self):
        return [params["prompt"][0]["text"] for params in self.sent("session/prompt")]

    def chosen(self):
        return [params["value"] for params in self.sent("session/set_config_option")]

    def give(self, text, **where):
        """Start a worker, hand it this and return the answer once the worker has left."""
        peer_id = self.start(**({"model": where.pop("model")} if "model" in where else {}))
        task_id = (self.follow_up(text, **where) if where else self.asker.send(text, to=peer_id))["task_id"]
        answer = self.answer()
        assert answer["task_id"] == task_id
        self.ended(peer_id)
        return answer


@pytest.fixture(params=[False, True], ids=["legacy", "deliveries"])
def desk(tmp_path, monkeypatch, request):
    desk = AgyDesk(tmp_path, request.param)
    monkeypatch.setenv("ASTRA_ANTIGRAVITY_COMMAND", str(desk.command))
    yield desk
    desk.go()
    for pid, mark in desk.marks.items():
        if still_running(mark):
            with contextlib.suppress(ProcessLookupError):  # it can end by itself just now
                os.kill(pid, signal.SIGTERM)
    eventually(lambda: not desk.processes())  # neither a worker nor acp_run.py nor a fake agy


# The same program with this much less time for all that comes before the task.
SHORTER = ("-c", "import sys, importlib.util as u; s = u.spec_from_file_location('acp_run', sys.argv.pop(1)); "
           "m = u.module_from_spec(s); s.loader.exec_module(m); m.SETUP_SECONDS = 1.5; sys.exit(m.main())", ACP_RUN)


def direct(desk, *before, text="x", command=None, start=(ACP_RUN,), **options):
    """acp_run.py by itself, and the lines it printed."""
    done = subprocess.run([sys.executable, "-I", "-B", *map(str, start), *before, "--", str(desk.copy), str(command or desk.command), "acp"],
                          input=text.encode(), capture_output=True, timeout=30, **options)
    return done.returncode, [json.loads(line) for line in done.stdout.decode("utf-8").split("\n") if line]


def test_work_is_done_sent_back_done_again_and_accepted_in_one_conversation(desk, monkeypatch):
    assert CODE_ROOT == ROOT
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ASTRA_SECRET"):
        monkeypatch.setenv(name, "planted-value")
    first = desk.give("First thing.")
    assert (first["state"], first["note"]) == ("completed", "")
    # Its last message alone, and no cost, since it names none.
    assert first["body"] == "Done, turn 1\n\n[0m 0s · denied operations: none]"
    task_id = first["task_id"]
    assert desk.give("Second thing.", task_id=task_id)["body"].startswith("Done, turn 2\n")
    assert desk.asker.update(task_id, "accepted", "Looked at the diff.", version=desk.version(task_id))["state"] == "accepted"

    started = [call for call in desk.calls() if "args" in call]
    assert [call["args"] for call in started] == [["acp", "--sandbox"]] * 2
    assert {call["cwd"] for call in started} == {str(desk.copy.resolve())}
    assert not {"GEMINI_API_KEY", "GOOGLE_API_KEY", "ASTRA_SECRET", "ASTRA_ANTIGRAVITY_COMMAND"} & set(started[0]["env"])
    hello = desk.sent("initialize")[0]
    assert hello["protocolVersion"] == 1
    assert hello["clientCapabilities"] == {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
    where = {"cwd": str(desk.copy.resolve()), "mcpServers": []}
    assert desk.sent("session/new") == [where] and desk.sent("session/resume") == [{"sessionId": "agy-1", **where}]
    assert not desk.sent("session/load")
    assert desk.chosen() == ["auto", "auto"]  # no model is named, and the mode is set again
    assert desk.prompts() == [f"{TOLD}\n\nFirst thing.\n\n{RULES}\n", f"{TOLD}\n\nSecond thing.\n"]


@pytest.mark.parametrize("words, outcome", [("ASK", {"outcome": "selected", "optionId": "no"}),
                                            ("ASKED ODDLY", {"outcome": "cancelled"})])  # never the lasting refusal
def test_a_permission_it_asks_for_is_refused_once_and_listed(desk, words, outcome):
    answer = desk.give(f"Publish it. {words}")
    assert answer["state"] == "completed" and answer["body"].endswith("denied operations: Run command(git push)]")
    refused, unknown = [call["answer"] for call in desk.calls() if "answer" in call]
    assert refused["result"] == {"outcome": outcome} and unknown["error"]["code"] == -32601


@pytest.mark.parametrize("word, said", [("DIE", "ended with exit code 3"), ("QUOTA", "Quota exhausted {\"reset\": \"5h\"}"),
                                        ("REFUSE", "stopped before it was done (refusal)")])
def test_a_run_that_failed_is_unfinished_and_goes_on_in_its_conversation(desk, word, said):
    stopped = desk.give(f"Big thing. {word}")
    assert (stopped["state"], stopped["note"]) == ("input-required", STOPPED) and said in stopped["body"]
    assert len(desk.prompts()) == 1  # not repeated by itself
    desk.flag("well")
    assert desk.give("Go on.", task_id=stopped["task_id"])["body"].startswith("Done, turn 2\n")
    assert len(desk.sent("session/new")) == 1
    assert desk.prompts()[1] == f"{TOLD}\n\nBig thing. {word}\n\nGo on.\n\n{RULES}\n"


def test_not_signed_in_is_said_and_the_whole_task_is_given_once_it_is(desk):
    desk.flag("nologin")
    stopped = desk.give("Thing.")
    assert stopped["note"] == STOPPED and "Antigravity did not finish: it is not signed in." in stopped["body"]
    assert not desk.sent("authenticate") and not desk.prompts()
    desk.flag("nologin", False)
    assert desk.give("Signed in now.", task_id=stopped["task_id"])["state"] == "completed"
    assert desk.prompts() == [f"{AGAIN}\n\nThing.\n\nSigned in now.\n\n{RULES}\n"]


def test_the_rules_go_out_again_until_a_run_ended_well(desk):
    stopped = desk.give("One.", model="gpt")
    assert stopped["note"] == STOPPED and "Unknown model ID: gpt" in stopped["body"] and not desk.prompts()
    desk.flag("nologin")
    assert "not signed in" in desk.give("Two.", task_id=stopped["task_id"])["body"]
    desk.flag("nologin", False)
    for text in ("Three.", "Four."):
        assert desk.give(text, task_id=stopped["task_id"])["state"] == "completed"
    assert len(desk.sent("session/new")) == 1
    assert desk.prompts() == [f"{TOLD}\n\nOne.\n\nTwo.\n\nThree.\n\n{RULES}\n", f"{TOLD}\n\nFour.\n"]


def test_a_model_it_does_not_list_is_given_to_it_all_the_same(desk):
    assert desk.give("Thing.", model="gemini-a-xhigh")["state"] == "completed"
    assert desk.chosen() == ["gemini-a-xhigh", "auto"]


@pytest.mark.parametrize("flag, mode", [("noauto", "accept-edits"), ("modelmodes", "auto")])
def test_the_mode_is_one_it_has_with_the_model_it_was_given(desk, flag, mode):
    desk.flag(flag)
    assert desk.give("Thing.", model="gemini-b")["state"] == "completed"
    assert desk.chosen() == ["gemini-b", mode]


def test_the_mode_of_an_agent_without_options_is_set_the_older_way(desk):
    desk.flag("oldmodes")
    assert desk.give("Thing.")["state"] == "completed"
    assert desk.sent("session/set_mode") == [{"sessionId": "agy-1", "modeId": "auto"}] and not desk.chosen()


def test_an_agent_with_neither_mode_is_not_used_in_another(desk):
    desk.flag("nomode")
    stopped = desk.give("Thing.")
    assert stopped["note"] == STOPPED and "no mode called 'auto'" in stopped["body"] and "default, plan" in stopped["body"]
    assert not desk.prompts() and not desk.chosen()


def test_a_conversation_that_can_only_be_loaded_is_not_told_again_in_the_reply(desk):
    desk.flag("loadonly")
    desk.flag("noise")  # a line that is no message is passed over
    first = desk.give("One.")
    second = desk.give("Two.", task_id=first["task_id"])
    assert second["body"].startswith("Done, turn 2\n") and "OLD" not in second["body"]
    assert len(desk.sent("session/load")) == 1 and not desk.sent("session/resume") and len(desk.sent("session/new")) == 1


@pytest.mark.parametrize("loadonly", [False, True])
def test_a_lost_conversation_is_unfinished_and_then_starts_again_with_the_whole_task(desk, loadonly):
    if loadonly:
        desk.flag("loadonly")
    task_id = desk.give("One.")["task_id"]
    desk.flag("gone")
    stopped = desk.give("Two.", task_id=task_id)
    assert stopped["note"] == STOPPED and "Session not found" in stopped["body"]
    assert desk.give("Three.", task_id=task_id)["body"].startswith("Done, turn 1\n")
    assert len(desk.sent("session/new")) == 2 and len(desk.sent("session/load")) == 1
    assert desk.prompts()[-1] == f"{AGAIN}\n\nOne.\n\nTwo.\n\nThree.\n\n{RULES}\n"


def killed_with_its_worker(desk):
    peer_id = desk.start()
    task_id = desk.asker.send("SLOW thing.", to=peer_id)["task_id"]
    desk.slow()
    peer = desk.peer(peer_id)
    os.kill(peer["pid"], signal.SIGKILL)
    os.killpg(int(peer["agent_process"].split()[0]), signal.SIGKILL)
    eventually(lambda: not desk.processes())
    desk.go()
    return task_id


def test_the_conversation_is_found_again_after_everything_was_killed(desk):
    task_id = killed_with_its_worker(desk)
    desk.start()
    assert desk.answer()["note"] == STOPPED
    desk.follow_up("Go on.", task_id=task_id)
    assert desk.answer()["body"].startswith("Done, turn 2\n") and len(desk.sent("session/new")) == 1
    assert desk.prompts()[1] == f"{TOLD}\n\nSLOW thing.\n\nGo on.\n\n{RULES}\n"


@pytest.mark.parametrize("killed", [False, True])
def test_the_conversation_is_kept_through_a_second_failure_that_never_reached_it(desk, killed):
    if killed:
        task_id, first = killed_with_its_worker(desk), "SLOW thing."
        desk.flag("nologin")
        desk.start()
        assert desk.answer()["note"] == STOPPED
        desk.follow_up("Two.", task_id=task_id)
        again = desk.answer()
        eventually(lambda: not desk.processes())
    else:
        first = "QUOTA thing."
        task_id = desk.give(first)["task_id"]
        desk.flag("nologin")
        again = desk.give("Two.", task_id=task_id)
    assert "not signed in" in again["body"]
    desk.flag("nologin", False)
    desk.flag("well")
    assert desk.give("Three.", task_id=task_id)["body"].startswith("Done, turn 2\n")
    assert len(desk.sent("session/new")) == 1
    assert desk.prompts()[1] == f"{TOLD}\n\n{first}\n\nTwo.\n\nThree.\n\n{RULES}\n"


def test_after_the_worker_is_killed_the_run_goes_on_and_nothing_starts_beside_it(desk):
    peer_id = desk.start()
    task_id = desk.asker.send("SLOW thing.", to=peer_id)["task_id"]
    desk.slow()
    peer = desk.peer(peer_id)
    pid = peer["agent_process"].split()[0]
    command = subprocess.run(["ps", "-ww", "-o", "command=", "-p", pid], capture_output=True, text=True, check=True).stdout
    assert str(ACP_RUN) in command  # of this checkout
    os.kill(peer["pid"], signal.SIGKILL)
    eventually(lambda: not still_running(desk.marks[peer["pid"]]))
    with pytest.raises(ExternalAgentError, match="has not ended"):
        desk.start()
    desk.go()
    eventually(lambda: not still_running(peer["agent_process"]))
    desk.start()
    assert desk.answer()["note"] == STOPPED
    desk.follow_up("And more.", task_id=task_id)
    assert desk.answer()["body"].startswith("Done, turn 2\n") and len(desk.sent("session/new")) == 1
    assert desk.prompts()[1] == f"{TOLD}\n\nAnd more.\n"  # it had ended well, so it knows the rest


def test_the_agent_does_not_outlive_the_program_that_speaks_to_it(desk):
    peer_id = desk.start()
    desk.asker.send("SLOW thing.", to=peer_id)
    desk.slow()
    agy = process_mark(desk.calls()[0]["pid"])
    assert still_running(agy)
    os.kill(int(desk.peer(peer_id)["agent_process"].split()[0]), signal.SIGKILL)
    stopped = desk.answer()
    assert stopped["note"] == STOPPED and "was ended by signal 9 without a complete result" in stopped["body"]
    desk.ended(peer_id)
    assert not still_running(agy)


@pytest.mark.parametrize("apart", [False, True])
def test_withdrawing_the_task_stops_the_agent_what_it_started_and_the_worker(desk, apart):
    desk.flag("child")
    if apart:
        desk.flag("apart")
    peer_id = desk.start()
    task_id = desk.asker.send("SLOW thing.", to=peer_id)["task_id"]
    desk.slow()
    agy, mark = process_mark(desk.calls()[0]["pid"]), desk.peer(peer_id)["agent_process"]
    desk.asker.update(task_id, "canceled", "Not needed.", version=desk.version(task_id))
    eventually(lambda: not still_running(agy) and not still_running(mark), 6)
    desk.ended(peer_id)
    assert not desk.processes()
    assert desk.asker.claim_inbox() == [] and len(desk.prompts()) == 1


def test_an_agent_that_does_not_answer_is_ended_before_the_task(desk):
    desk.flag("hang")
    code, [result] = direct(desk, start=SHORTER)
    assert code == 1 and result["reason"] == "it did not answer initialize within 1.5 seconds."
    assert not desk.processes()


@pytest.mark.parametrize("flags, text, code, said", [
    (["hang"], "x", 1, "it did not answer initialize within 1.5 seconds."),
    ([], "DIE", 1, "it ended with exit code 3 before it answered session/prompt."),
    (["unread"], "长" * 100_000, 1, "it ended with exit code 3 before it answered session/prompt."),  # more than a pipe holds
    ([], "LEAVE", 0, None),
    (["apart"], "x", 0, None),
    (["apart", "hang"], "x", 1, "it did not answer initialize within 1.5 seconds."),
], ids=["late", "died", "died with the task unread", "answered and left", "answered, in a group of its own", "late, in a group of its own"])
def test_a_process_it_leaves_behind_is_not_waited_for_and_ended(desk, flags, text, code, said):
    for flag in ("child", *flags):
        desk.flag(flag)
    began = time.monotonic()
    ended, lines = direct(desk, "--mode=auto", start=SHORTER, text=text)
    assert time.monotonic() - began < 8
    assert (ended, lines[-1].get("reason")) == (code, said)
    assert lines[-1]["result"] == ("Done, turn 1" if code == 0 else "I will look first." if text == "DIE" else "")
    assert not desk.processes()


def test_a_process_it_leaves_behind_is_ended_when_the_worker_is_gone_too(desk):
    desk.flag("child")
    peer_id = desk.start()
    desk.asker.send("SLOW thing. LEAVE", to=peer_id)
    desk.slow()
    peer, child = desk.peer(peer_id), process_mark(int((desk.bin / "child.pid").read_text()))
    os.kill(peer["pid"], signal.SIGKILL)
    eventually(lambda: not still_running(desk.marks[peer["pid"]]))
    assert still_running(child)
    desk.go()
    eventually(lambda: not still_running(peer["agent_process"]) and not still_running(child), 8)
    assert '"ok": true' in (desk.records / "001.stdout").read_text()


def test_the_task_itself_may_take_longer_than_what_comes_before_it(desk):
    later = threading.Timer(4, desk.go)
    later.start()
    code, lines = direct(desk, start=SHORTER, text="SLOW")
    later.join()
    assert (code, lines[-1]["result"]) == (0, "Done, turn 1") and lines[-1]["seconds"] > 3


def test_a_command_that_is_not_there_is_said(desk, monkeypatch):
    code, [result] = direct(desk, command=desk.root / "missing")
    assert code == 1 and "could not be started" in result["reason"] and "missing" in result["reason"]
    monkeypatch.setenv("ASTRA_ANTIGRAVITY_COMMAND", str(desk.root / "missing"))
    with pytest.raises(ExternalAgentError, match="Antigravity CLI not found.*agy login"):
        desk.start()


def test_a_short_text_a_failed_run_was_given_is_not_taken_for_one_said_before(desk):
    task_id = desk.give("Do A. Go on.")["task_id"]
    desk.flag("nologin")
    assert "not signed in" in desk.give("Go on.", task_id=task_id)["body"]
    desk.flag("nologin", False)
    assert desk.give("Now B.", task_id=task_id)["state"] == "completed"
    assert desk.prompts()[-1] == f"{TOLD}\n\nGo on.\n\nNow B.\n"


def replies(desk, *chunks):
    (desk.bin / "chunks.json").write_text(json.dumps(chunks))


def test_a_reply_arrives_whole_whatever_is_in_it(desk):
    # The last ones end a line for str.splitlines, and an emoji can be cut in two between messages.
    reply = "改好了。\n\n第二行:\t“引号” \\ {\"a\": 1}\r\n\u2028\u2029\x85\x0b\x0c\x1e尾 "
    replies(desk, ["agent_message_chunk", reply, "b"], ["agent_message_chunk", "\ud83d", "b"], ["agent_message_chunk", "\ude00", "b"])
    sent = "中文任务\u2028第二行\n第三行 😀"
    answer = desk.give(sent)
    assert answer["state"] == "completed" and answer["body"].startswith(f"{reply}😀\n\n[")
    assert sent in desk.prompts()[0]


def test_half_a_character_does_not_keep_a_result_from_the_mailbox(desk):
    desk.flag("half")
    replies(desk, ["agent_message_chunk", "All done \ud83d", "b"], ["agent_message_chunk", " \ude00.", "b"])
    first = desk.give("Thing. ASK")
    assert first["state"] == "completed" and first["body"].startswith("All done \ufffd \ufffd.\n\n[")
    assert first["body"].endswith("denied operations: Run command\ufffd(git push)]")
    [known] = desk.asker.agents()
    assert known["agent_session"] == "agy-1\ufffd"
    # No conversation has that name, so this one is said to be lost, and the next begins again.
    assert "Session not found" in desk.give("More.", task_id=first["task_id"])["body"]
    stopped = desk.give("QUOTA", task_id=first["task_id"])
    assert stopped["note"] == STOPPED and "Quota exhausted\ufffd" in stopped["body"]


def test_a_very_long_message_is_kept_whole_and_cut_for_the_mailbox(desk):
    reply = "长" * 3_000_000
    replies(desk, ["agent_message_chunk", reply, "b"])
    body = desk.give("Thing.")["body"]
    whole = desk.records.resolve() / "001.stdout"
    assert len(body) == MAX_TEXT and str(whole) in body
    assert json.loads(whole.read_text(encoding="utf-8").split("\n")[-2])["result"] == reply


@pytest.mark.parametrize("chunks, reply", [
    ([["agent_message_chunk", "One "], ["agent_thought_chunk", "hm"], ["agent_message_chunk", "reply."]], "One reply."),
    ([["agent_message_chunk", "Let me see."], ["tool_call"], ["agent_message_chunk", "Done."]], "Done."),
    ([["agent_message_chunk", "One ", "b"], ["tool_call"], ["agent_message_chunk", "reply.", "b"]], "One reply."),
    ([["agent_message_chunk", "Let me see.", "b"], ["agent_message_chunk", "Done.", "c"]], "Done."),
])
def test_where_a_message_begins(desk, chunks, reply):
    """Its id says so. Without one, a tool call in between does, and a thought does not."""
    replies(desk, *chunks)
    assert direct(desk)[1][-1]["result"] == reply


def test_the_language_settings_of_the_computer_change_nothing(desk):
    replies(desk, ["agent_message_chunk", "好的 é", "b"])
    environment = {**external_agents.allowed_environment(os.environ), "LC_ALL": "en_US.ISO8859-1"}
    code, [named, step, result] = direct(desk, text="中文 é", env=environment)
    assert step["type"] == "step" and step["status"] == "requested"
    assert (code, named, result["result"]) == (0, {"session": "agy-1"}, "好的 é") and desk.prompts() == ["中文 é"]


@pytest.mark.parametrize("failure, reason", [
    ("sys.stderr.write('z' * 200000 + '\\n'); sys.exit('fatal: invalid config.json at line 3')", "invalid config.json at line 3"),
    ("print('Please update this version'); sys.exit(1)", "Please update this version"),
    ("os.kill(os.getpid(), 9)", "signal 9"),
])
def test_acp_startup_diagnostic_reaches_the_mailbox(desk, failure, reason):
    desk.command.write_text(f"#!{sys.executable}\nimport os, sys\n{failure}\n")
    stopped = desk.give("Review")
    assert stopped["note"] == STOPPED and reason in stopped["body"]
    assert (desk.records / "001.stderr").stat().st_size < 10_000


def test_acp_failure_after_a_tool_does_not_copy_its_diagnostics(desk):
    desk.flag("timeline")
    stopped = desk.give("DIE")
    assert stopped["note"] == STOPPED and "exit code 3" in stopped["body"]
    assert "SECRET_" not in stopped["body"]
    assert all(b"SECRET_" not in f.read_bytes() for f in desk.records.iterdir() if f.is_file())


def test_progress_is_scoped_to_one_prompt_and_does_not_change_the_agent_outcome(desk, monkeypatch):
    from agent.cli import sessions
    from agent.ui.queries import query
    from agent.ui.today import task_detail

    home = desk.mailbox.parent
    agent = "antigravity_123456789abc"
    desk.records = home / "external-agents" / agent
    monkeypatch.setenv("ASTRA_HOME", str(home))
    monkeypatch.setenv("ASTRA_PEER_DB", str(desk.mailbox))
    monkeypatch.setattr(sessions, "SESSION_DIR", desk.root / "sessions")
    desk.flag("timeline")
    desk.flag("loadonly")
    peer = desk.start(identity=agent)
    task = desk.asker.send("First. ASK SLOW", to=peer)["task_id"]
    desk.slow()
    request = {"method": "today_task", "params": {"task_id": task}}
    if desk.thread:
        live = query(request)["attempts"][0]["progress"]
        assert (live["returned"], live["running"], live["denied"]) == (1, 1, 1)
        assert live["current"]["category"] == "command"
        assert [s["file"] for s in live["steps"] if "file" in s] == ["检查.md"]
        assert query(request)["attempts"][0]["progress"] == live
        assert "progress" not in task_detail(home, task)["attempts"][0]
    desk.go()
    answer = desk.answer()
    desk.ended(peer)
    assert answer["state"] == "completed" and answer["body"].startswith("Done, turn 1\n")
    assert answer["body"].endswith("denied operations: Run command(git push)]")
    assert desk.start(identity=agent) == peer
    desk.follow_up("Second.", task_id=task)
    assert desk.answer()["body"].startswith("Done, turn 2\n")
    desk.ended(peer)
    assert len(desk.prompts()) == 2 and len(desk.sent("session/new")) == len(desk.sent("session/load")) == 1
    assert desk.peer(peer)["agent_session"] == "agy-1"
    for name in ("001", "002"):
        raw = (desk.records / f"{name}.stdout").read_text()
        assert "SECRET_" not in raw + (desk.records / f"{name}.stderr").read_text()
        assert any(json.loads(line).get("type") == "step" for line in raw.splitlines())
    assert "SECRET_" not in json.dumps(query(request)) + json.dumps(desk.prompts())
    if desk.thread:
        second = query(request)["attempts"]
        assert len(second) == 1 and second[0]["progress"]["returned"] == 1
        assert second[0]["progress"]["denied"] == 0 and len(second[0]["progress"]["steps"]) == 2
        request["params"]["delivery_id"] = answer["message_id"]
        [first] = query(request)["attempts"]
        assert first["progress"]["denied"] == 1 and first["progress"]["running"] == 0
        assert first["denials"] == ["Run command(git push)"] and first["cost"] is None
        assert first["progress"]["last_at"] == live["last_at"]
