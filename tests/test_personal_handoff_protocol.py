"""Work the personal thread hands over survives being cut off, and its result is checked before it counts.

Real backends on both sides; the test plays the desktop between them, as in test_personal_thread_protocol.
"""

import json
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from http.server import ThreadingHTTPServer

import pytest
from test_backend_task_protocol import _SlowOpenAIHandler, _start_question_protocol_backend, _stop_protocol_backend
from test_session_lifecycle_protocol import send

from agent.runtime.conversation_branches import first_run
from agent.runtime.peer_link import PeerLink
from agent.runtime.work_items import WorkItems

MODEL = "Qwen3.6-35B-A3B"


class Script(ThreadingHTTPServer):
    """Answers each model request with ``reply(user, last, messages)``: text, or a tool name with its arguments."""

    def __init__(self, reply):
        self.reply = reply
        self.requests: list[dict] = []
        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class Handler(_SlowOpenAIHandler):
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        if "messages" not in payload:
            self._json({"total_tokens": 100})
            return
        self.server.requests.append(payload)
        messages = payload["messages"]
        user = str(next(m for m in reversed(messages) if m["role"] == "user")["content"])
        answer = self.server.reply(user, messages[-1], messages)
        delta, finish = {"content": answer}, "stop"
        if isinstance(answer, tuple):
            name, arguments = answer
            finish = "tool_calls"
            delta = {"content": "", "tool_calls": [{"index": 0, "id": f"call-{len(self.server.requests)}", "type": "function",
                                                    "function": {"name": name, "arguments": json.dumps(arguments)}}]}
        chunk = {"id": "fixture", "object": "chat.completion.chunk", "model": MODEL,
                 "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode())
        except (BrokenPipeError, ConnectionResetError):
            pass


def start(home, port, name, *, personal=False, workdir=None, bootstrap=None, **env):
    home.mkdir(exist_ok=True)
    return _start_question_protocol_backend(home, port, name, workdir=workdir, bootstrap_code=bootstrap, env_overrides={
        "ASTRA_CHANNEL_CONFIG": str(home / "no-channels.json"), "ASTRA_CONTEXT_INDEX_EMBEDDING": "off",
        "ASTRA_TUI_RESTART": "1", **({"ASTRA_PERSONAL_THREAD": "1"} if personal else {}), **env})


def peer(direction, state):
    return lambda e: e.get("type") == "peer_message" and e["direction"] == direction and e["state"] == state


def item_with(task_state):
    return lambda e: e.get("type") == "work_items" and [t["state"] for i in e["items"] for t in i["tasks"]] == [task_state]


@pytest.fixture
def backends():
    running = []
    yield running
    for proc in reversed(running):
        _stop_protocol_backend(proc)


def test_cut_off_work_is_picked_up_in_the_same_conversation_and_accepted_after_a_check(tmp_path, backends):
    release = threading.Event()

    def reply(user, last, messages):
        said = str(last["content"])
        if "task for you" in user:
            if "接着做完" in user:
                return "全部通过了。"
            release.wait(40)  # the conversation is closed while the model is still at it
            return "too late"
        if last["role"] == "tool" and '"next": "Sent to' in said:
            return "已经交过去了。"
        if last["role"] == "tool" and '"state": "accepted"' in said:
            return "核对过了，都通过。"
        if last["role"] == "tool":
            item = re.search(r'"item_id": "(w-\w+)"', said)
            return ("peer_send", {"workspace": "proj", "isolated": True, "model": MODEL, "item_id": item[1],
                                  "text": "把检查修到通过"}) if item else f"TOOL_SAID {said[:300]}"
        if "reply on your task" in user:
            task = re.search(r"reply on your task (\S+)", user)[1]
            if "Not finished" in user:
                return f"那边停下了，任务 {task}。"
            return ("peer_task_update", {"task_id": task, "state": "accepted", "text": "看过结果，没有重跑"})
        if "继续" in user:
            known = re.findall(r"reply on your task (\S+)", json.dumps(messages, ensure_ascii=False))
            return ("peer_send", {"task_id": known[-1], "text": "接着做完"})
        return ("work_items", {"action": "save", "title": "修好检查", "goal": "检查全部通过"})

    script = Script(reply)
    port, project = script.server_port, tmp_path / "proj"
    project.mkdir()
    thread, _, _, wait_thread = start(tmp_path / "thread", port, "personal", personal=True)
    backends.append(thread)
    try:
        wait_thread(lambda e: e.get("type") == "startup_banner", timeout=30)
        assert wait_thread(lambda e: e.get("type") == "work_items", timeout=20)["items"] == []
        send(thread, {"type": "message", "text": "把 proj 的检查修好"})
        asked = wait_thread(lambda e: e.get("type") == "open_conversation_request", timeout=20)
        assert (asked["where"], asked["isolated"]) == ("proj", True) and asked["model"].endswith(MODEL)
        worker_home = tmp_path / "worker"
        worker, _, _, wait_worker = start(worker_home, port, "session_worker", workdir=project, ASTRA_SESSION_MODEL=asked["model"])
        backends.append(worker)
        send(thread, {"type": "open_conversation_response", "request_id": asked["request_id"],
                      "session": "session_worker", "workspace": str(project), "branch": "astra/abc"})
        given = wait_worker(peer("in", "submitted"), timeout=40)
        assert given["text"].startswith("把检查修到通过") and "astra/abc" in given["text"]
        shown = wait_thread(item_with("working"), timeout=20)["items"][0]
        assert (shown["title"], shown["tasks"][0]["session"]) == ("修好检查", "session_worker")

        # The conversation is closed in the middle: the task comes back as not finished, never as completed.
        wait_worker(lambda e: e.get("type") == "peer_tasks" and e["tasks"], timeout=20)
        _stop_protocol_backend(worker)
        release.set()
        back = wait_thread(lambda e: peer("in", "input-required")(e) and e.get("note") == "stopped", timeout=60)
        assert "conversation was closed" in back["text"]
        wait_thread(item_with("stopped"), timeout=20)
        wait_thread(lambda e: e.get("type") == "chunk" and "那边停下了" in e.get("content", ""), timeout=30)
        wait_thread(lambda e: e.get("type") == "done", timeout=20)

        # Nothing runs again by itself. When the user wants it, the desktop is asked for that same conversation.
        send(thread, {"type": "message", "text": "继续吧"})
        again = wait_thread(lambda e: e.get("type") == "open_conversation_request" and e["request_id"] != asked["request_id"],
                            timeout=20)
        assert (again["session"], again["where"], again["model"]) == ("session_worker", "", asked["model"])
        worker, _, seen_worker, wait_worker = start(tmp_path / "worker2", port, "session_worker", workdir=project,
                                          AGENT_SESSION_DIR=str(worker_home / "sessions"))
        backends.append(worker)
        send(thread, {"type": "open_conversation_response", "request_id": again["request_id"],
                      "session": "session_worker", "workspace": str(project)})
        assert wait_worker(peer("in", "working"), timeout=40)["text"] == "接着做完"
        wait_thread(peer("in", "completed"), timeout=40)
        continued = [r for r in script.requests if "接着做完" in str(r["messages"][-1]["content"])][0]
        assert "把检查修到通过" in json.dumps(continued["messages"], ensure_ascii=False)  # it still knows what it was asked

        # The thread was told what it had asked for and what for, and closes the task after its check.
        wait_thread(peer("out", "accepted"), timeout=30)
        checked = [r for r in script.requests if "own claim" in str(r["messages"][-1]["content"])][0]
        assert "检查全部通过" in str(checked["messages"][-1]["content"])
        assert wait_thread(item_with("accepted"), timeout=20)["items"][0]["tasks"][0]["review"] == "看过结果，没有重跑"
        assert not [e for e in seen_worker if peer("in", "accepted")(e)]

        # Both conversations joined before they had begun. By now each can be told from any other, should it be moved.
        with sqlite3.connect(os.environ["ASTRA_PEER_DB"]) as db:
            known = dict(db.execute("SELECT name, first FROM conversations"))
        assert known == {"personal": first_run(tmp_path / "thread/sessions/personal.json"),
                         "session_worker": first_run(worker_home / "sessions/session_worker.json")} and all(known.values())
    finally:
        release.set()
        script.shutdown()


def test_a_turn_that_hits_its_step_limit_is_reported_as_unfinished(tmp_path, backends):
    def reply(user, last, messages):
        if "Tool execution has been stopped" in user:
            return "做了一半，还差两处。"
        if "task for you" in user:
            return ("peer_list", {})
        if "reply on your task" in user:
            return "那边没做完。"
        return ("peer_send", {"to": "worker", "text": "改三处"}) if last["role"] != "tool" else "交出去了。"

    script = Script(reply)
    try:
        worker, _, _, wait_worker = start(tmp_path / "worker", script.server_port, "session_worker", AGENT_MAX_REACT_ITERATIONS="2",
                                          ASTRA_TOOL_DISCLOSURE="full")
        backends.append(worker)
        asker, _, seen, wait_asker = start(tmp_path / "asker", script.server_port, "session_asker", ASTRA_TOOL_DISCLOSURE="full")
        backends.append(asker)
        for wait in (wait_worker, wait_asker):
            wait(lambda e: e.get("type") == "peer_tasks", timeout=40)
        send(worker, {"type": "command", "cmd": "/peers name worker"})
        wait_worker(lambda e: e.get("type") == "tool_result" and e.get("name") == "peers", timeout=20)
        send(asker, {"type": "message", "text": "让它改三处"})
        back = wait_asker(lambda e: e.get("type") == "peer_message" and e["direction"] == "in", timeout=60)
        assert (back["state"], back["note"]) == ("input-required", "stopped")
        assert "ended early" in back["text"] and "还差两处" in back["text"]
        time.sleep(1)
        assert not [e for e in seen if peer("in", "completed")(e)]
    finally:
        script.shutdown()


def test_a_task_comes_back_when_the_process_doing_it_dies(tmp_path, backends):
    held = threading.Event()

    def reply(user, last, messages):
        if "task for you" in user:
            held.wait(40)
            return "too late"
        if "reply on your task" in user:
            return "那边断了。"
        return ("peer_send", {"to": "worker", "text": "改三处"}) if last["role"] != "tool" else "交出去了。"

    # The same waits, shorter.
    quick = ("import runpy\nfrom agent.runtime import peer_link\npeer_link.ONLINE_SECONDS, peer_link.LOST_SECONDS = 7.0, 2.0\n"
             "runpy.run_module('agent.cli.backend', run_name='__main__')")
    script = Script(reply)
    try:
        worker, _, _, wait_worker = start(tmp_path / "worker", script.server_port, "session_worker")
        backends.append(worker)
        asker, _, seen, wait_asker = start(tmp_path / "asker", script.server_port, "session_asker", bootstrap=quick,
                                           ASTRA_TOOL_DISCLOSURE="full")
        backends.append(asker)
        for wait in (wait_worker, wait_asker):
            wait(lambda e: e.get("type") == "peer_tasks", timeout=40)
        send(worker, {"type": "command", "cmd": "/peers name worker"})
        wait_worker(lambda e: e.get("type") == "tool_result" and e.get("name") == "peers", timeout=20)
        send(asker, {"type": "message", "text": "让它改三处"})
        wait_worker(peer("in", "submitted"), timeout=30)
        assert not [e for e in seen if peer("in", "input-required")(e)]
        worker.kill()
        back = wait_asker(lambda e: e.get("type") == "peer_message" and e["direction"] == "in", timeout=40)
        assert (back["peer"], back["state"], back["note"]) == ("worker", "input-required", "stopped")
        assert "What it had already done is not known" in back["text"]
        wait_asker(lambda e: e.get("type") == "chunk" and e.get("content") == "那边断了。", timeout=30)
    finally:
        held.set()
        script.shutdown()


def worker_with_mailbox(tmp_path, backends, script):
    """A real project backend. Leave the personal side's mail in SQLite until the test reads it."""
    asker = PeerLink(os.environ["ASTRA_PEER_DB"])
    asker.join("personal", "个人对话")
    worker, _, seen, wait = start(tmp_path / "worker", script.server_port, "session_worker", AGENT_MAX_REACT_ITERATIONS="4")
    backends.append(worker)
    wait(lambda e: e.get("type") == "peer_tasks", timeout=30)
    [project] = asker.peers()
    task = asker.send("check the project", to=project["peer_id"])["task_id"]
    return asker, task, worker, seen, wait


@pytest.mark.parametrize("first_ends", ["done", "cancel"])
def test_tasks_waiting_together_are_done_one_by_one_each_for_its_own_session(tmp_path, backends, first_ends):
    entered, release = threading.Event(), threading.Event()

    def reply(user, last, messages):
        if "check the project" in user:
            entered.set()
            release.wait(30)
        return "RESULT-OF " + re.search(r"task for you (\S+)", user)[1]

    script = Script(reply)
    try:
        asker, first, worker, seen, wait = worker_with_mailbox(tmp_path, backends, script)
        other = PeerLink(os.environ["ASTRA_PEER_DB"])
        other.join("another", "另一个对话")
        assert entered.wait(15)
        target = asker.tasks()[0]["with"]
        theirs = other.send("PRIVATE-TO-OTHER", to=target)["task_id"]
        mine = asker.send("one more for you", to=target)["task_id"]
        if first_ends == "cancel":
            send(worker, {"type": "command", "cmd": "/cancel"})
        else:
            release.set()
        for task in (theirs, mine):
            wait(lambda e, task=task: e.get("type") == "peer_message" and e["direction"] == "out" and e["task_id"] == task)
        assert [m["body"] for m in other.claim_inbox()] == [f"RESULT-OF {theirs}"]
        heard = {m["task_id"]: m for m in asker.claim_inbox()}
        assert set(heard) == {first, mine} and heard[mine]["body"] == f"RESULT-OF {mine}"
        assert theirs not in json.dumps(list(heard.values())) and "PRIVATE-TO-OTHER" not in json.dumps(list(heard.values()))
        assert heard[first]["note"] == ("stopped" if first_ends == "cancel" else "unreported")
        asked = [str(r["messages"][-1]["content"]) for r in script.requests]
        assert [re.findall(r"task for you (\S+)", text) for text in asked] == [[first], [theirs], [mine]]
    finally:
        release.set()
        script.shutdown()


@pytest.mark.parametrize("end", ["cancel", "limit", "error"])
def test_stopping_a_separate_turn_does_not_report_on_pending_work(tmp_path, backends, end):
    entered, release = threading.Event(), threading.Event()

    def reply(user, last, messages):
        if "Tool execution has been stopped" in user:
            return "LOCAL-ONLY-LIMIT"
        if "task for you" in user:
            if last["role"] == "tool":
                return "Waiting for the build."
            return "peer_task_update", {"task_id": re.search(r"task for you (\S+)", user)[1], "state": "working"}
        if "unrelated question" in user:
            return "LOCAL-ONLY-PREVIOUS"
        if end == "limit":
            return "peer_list", {}
        if end == "error":
            return ""  # empty model response
        entered.set()
        release.wait(30)
        return "too late"

    script = Script(reply)
    try:
        asker, task, worker, seen, wait = worker_with_mailbox(tmp_path, backends, script)
        wait(peer("out", "working"))
        wait(lambda e: e.get("type") == "done")
        assert [m["state"] for m in asker.claim_inbox()] == ["working"]
        send(worker, {"type": "message", "text": "unrelated question"})
        wait(lambda e: e.get("content") == "LOCAL-ONLY-PREVIOUS")
        wait(lambda e: e.get("type") == "done")
        send(worker, {"type": "message", "text": "one more question"})
        if end == "cancel":
            assert entered.wait(10)
            send(worker, {"type": "command", "cmd": "/cancel"})
        if end == "error":
            wait(lambda e: e.get("type") == "error", timeout=25)
        if end == "limit":
            wait(lambda e: e.get("content") == "LOCAL-ONLY-LIMIT")
        wait(lambda e: e.get("type") == "done")
        wait(lambda e: e.get("type") == "model_info")  # sent after the turn's hand-off report
        assert asker.claim_inbox() == []
        assert [(t["task_id"], t["state"]) for t in asker.tasks()] == [(task, "working")]
    finally:
        release.set()
        script.shutdown()


def test_taking_over_discards_queued_rework_but_leaves_the_current_reply_alone(tmp_path, backends):
    entered, release = threading.Event(), threading.Event()

    def reply(user, last, messages):
        if "fresh task" in user:
            return "another answer"
        if last["role"] == "tool":
            entered.set()
            release.wait(30)
            return "still finishing the first reply"
        return "peer_task_update", {"task_id": re.search(r"task for you (\S+)", user)[1],
                                    "state": "completed", "text": "result A"}

    script = Script(reply)
    try:
        asker, task, worker, seen, wait = worker_with_mailbox(tmp_path, backends, script)
        assert entered.wait(15)
        assert asker.claim_inbox()[0]["state"] == "completed"
        asker.send("REVISE", task_id=task)
        send(worker, {"type": "command", "cmd": "/peers takeover"})
        result = wait(lambda e: e.get("name") == "peers" and e["type"] == "tool_result")
        assert "Taken over" in result["output"]
        assert [m["state"] for m in asker.claim_inbox()] == ["canceled"]
        release.set()
        wait(lambda e: e.get("content") == "still finishing the first reply")
        wait(lambda e: e.get("type") == "done")
        # A fresh task makes the backend poll the inbox. Its turn must not include the old instructions.
        asker.send("fresh task", to=asker.peers()[0]["peer_id"])
        wait(peer("in", "submitted"))
        assert not [e for e in seen if peer("in", "working")(e)]
        wait(lambda e: e.get("type") == "done")
        assert all("REVISE" not in str(r["messages"][-1]["content"]) for r in script.requests)
    finally:
        release.set()
        script.shutdown()


def test_interrupted_task_keeps_supplements_until_the_requester_resumes(tmp_path, backends):
    entered, release = threading.Event(), threading.Event()

    def reply(user, last, messages):
        if "second detail" in user:
            return "resumed"
        entered.set()
        release.wait(30)
        return "too late"

    script = Script(reply)
    try:
        asker, task, worker, _, wait = worker_with_mailbox(tmp_path, backends, script)
        assert entered.wait(15)
        asker.send("first detail", task_id=task)
        asker.send("second detail", task_id=task)
        send(worker, {"type": "command", "cmd": "/cancel"})
        wait(lambda e: e.get("type") == "done")
        wait(lambda e: e.get("type") == "model_info")
        release.set()
        [back] = asker.claim_inbox()
        assert back["note"] == "stopped" and "2 unread" in back["body"] and "said nothing" in back["body"]
        assert asker.tasks()[0]["state"] == "input-required"
        asker.send("resume now", task_id=task)
        wait(lambda e: e.get("content") == "resumed")
        delivered = str(script.requests[-1]["messages"][-1]["content"])
        assert delivered.index("first detail") < delivered.index("second detail") < delivered.index("resume now")
        assert len(script.requests) == 2
    finally:
        release.set()
        script.shutdown()


@pytest.mark.parametrize("partial", [False, True])
def test_peer_interruption_before_history_append_uses_only_this_turn(tmp_path, backends, partial):
    # Fail before this request reaches the conversation history. It must never recover a previous answer.
    bootstrap = """
from agent.runtime.react import ReActAgent
original = ReActAgent.reply_stream
async def interrupted(self, msg):
    if msg.metadata.get("peer_tasks"):
        if PARTIAL:
            yield {"type": "chunk", "content": "earlier step", "stream_id": "step-a"}
            yield {"type": "chunk", "content": "current fragment", "stream_id": "step-b"}
        raise RuntimeError("fixture interrupted")
    async for event in original(self, msg):
        yield event
ReActAgent.reply_stream = interrupted
runpy.run_module("agent.cli.backend", run_name="__main__")
""".replace("PARTIAL", str(partial))
    script = Script(lambda *args: "earlier conversation")
    try:
        asker = PeerLink(os.environ["ASTRA_PEER_DB"])
        asker.join("personal", "个人对话")
        worker, _, _, wait = start(tmp_path / "worker", script.server_port, "session_worker", bootstrap=bootstrap)
        backends.append(worker)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=30)
        send(worker, {"type": "message", "text": "previous local question"})
        wait(lambda e: e.get("content") == "earlier conversation")
        wait(lambda e: e.get("type") == "done")
        asker.send("test interrupted work", to=asker.peers()[0]["peer_id"])
        back = wait(peer("out", "input-required"))
        assert back["note"] == "stopped" and "earlier" not in back["text"]
        assert ("current fragment" if partial else "said nothing") in back["text"]
        assert "1 unread" in back["text"]  # the conversation never got the request itself
    finally:
        script.shutdown()


@pytest.mark.parametrize("close_when", ["before", "during"])
def test_closed_item_blocks_opening_and_dispatch(tmp_path, backends, close_when):
    worker = PeerLink(os.environ["ASTRA_PEER_DB"])
    items = WorkItems(worker.path)
    item = items.save(title="old item")["item_id"]

    def reply(user, last, messages):
        if last["role"] == "tool":
            return "reported"
        return "peer_send", {"text": "new work", "workspace": "proj", "item_id": item}

    script = Script(reply)
    try:
        thread, _, _, wait = start(tmp_path / "thread", script.server_port, "personal", personal=True)
        backends.append(thread)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=30)
        if close_when == "before":
            items.close(item, "done")
        send(thread, {"type": "message", "text": "start another job"})
        if close_when == "during":
            opening = wait(lambda e: e["type"] == "open_conversation_request")
            items.close(item, "done")
            worker.join("session_worker", "worker")
            send(thread, {"type": "open_conversation_response", "request_id": opening["request_id"],
                          "session": "session_worker", "workspace": str(tmp_path / "proj")})
        result = wait(lambda e: e["type"] in {"open_conversation_request", "tool_result"})
        assert result["type"] == "tool_result"
        assert "work_items" in result["error"] and "save" in result["error"]
        assert not items.get(item)["tasks"] and not worker.has_mail()
    finally:
        script.shutdown()


def test_supplement_during_project_work_is_read_before_the_result_comes_back(tmp_path, backends):
    entered, release = threading.Event(), threading.Event()

    def reply(user, last, messages):
        if "also cover Windows" in user:
            return "Checked Linux and Windows."
        entered.set()
        release.wait(30)
        return "Checked Linux only."

    script = Script(reply)
    try:
        asker, task, _, seen, wait = worker_with_mailbox(tmp_path, backends, script)
        assert entered.wait(15)
        asker.send("also cover Windows", task_id=task)
        release.set()
        report = wait(peer("out", "completed"), timeout=20)
        assert report["task_id"] == task and report["text"] == "Checked Linux and Windows."
        assert [e["text"] for e in seen if e.get("type") == "peer_message" and e["direction"] == "in"] == [
            "check the project", "also cover Windows"]
        assert len(script.requests) == 2
        [result] = asker.claim_inbox()
        assert (result["state"], result["body"]) == ("completed", "Checked Linux and Windows.")
    finally:
        release.set()
        script.shutdown()


def test_twentieth_message_allows_a_real_question_instead_of_an_automatic_result(tmp_path, backends):
    entered, release = threading.Event(), threading.Event()

    def reply(user, last, messages):
        if "last detail" not in user:
            entered.set()
            release.wait(30)
            return "First pass."
        if last["role"] == "tool":
            return "Please confirm before I continue."
        return "peer_task_update", {"task_id": re.search(r"task for you (\S+)", user)[1],
                                    "state": "input-required", "text": "Which version of Windows?"}

    script = Script(reply)
    try:
        asker, task, _, _, wait = worker_with_mailbox(tmp_path, backends, script)
        assert entered.wait(15)
        for n in range(18):
            asker.send(f"detail {n}", task_id=task)
        asker.send("last detail", task_id=task)
        release.set()
        report = wait(lambda e: e.get("type") == "peer_message" and e["direction"] == "out", timeout=20)
        assert (report["state"], report["text"]) == ("input-required", "Which version of Windows?")
        wait(lambda e: e.get("type") == "model_info")
        assert [m["state"] for m in asker.claim_inbox()] == ["input-required"]
        assert not asker.unchecked()
    finally:
        release.set()
        script.shutdown()


SLOW_RUN_RECORD = """
import time
from agent.runtime import peer_link
from agent.runtime.task_store import TaskStore
peer_link.FAILED_START_RETRY_SECONDS = 3.0
original = TaskStore.start_run
failures = [FAILURES]
def start_run(self, request_id, text, **kwargs):
    if "PEER" in text and failures[0]:
        failures[0] -= 1
        time.sleep(1.5)
        if FAILS:
            raise OSError("disk full")
    return original(self, request_id, text, **kwargs)
TaskStore.start_run = start_run
runpy.run_module("agent.cli.backend", run_name="__main__")
"""


# The turn's task is cancelled before it ran at all.
CANCELLED_AT_ONCE = """
import asyncio
original, left = asyncio.create_task, [1]
def create_task(coroutine, *, name=None, **kwargs):
    task = original(coroutine, name=name, **kwargs)
    if name and name.startswith("task-") and left[0]:
        left[0] -= 1
        task.cancel()
    return task
asyncio.create_task = create_task
runpy.run_module("agent.cli.backend", run_name="__main__")
"""


@pytest.mark.parametrize("end, why", [("stop", "the user stopped it"), ("failure", "OSError"), ("at once", "interrupted")])
def test_work_that_ends_before_its_turn_begins_goes_back_and_can_be_resumed(tmp_path, backends, end, why):
    script = Script(lambda user, last, messages: "both are fine")
    fails = end == "failure"
    try:
        asker = PeerLink(os.environ["ASTRA_PEER_DB"])
        asker.join("personal", "个人对话")
        worker, _, seen, wait = start(tmp_path / "worker", script.server_port, "session_worker",
                                      bootstrap=CANCELLED_AT_ONCE if end == "at once" else SLOW_RUN_RECORD
                                      .replace("FAILURES", "1").replace("FAILS", str(fails)))
        backends.append(worker)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=30)
        task = asker.send("check Linux", to=asker.peers()[0]["peer_id"])["task_id"]
        wait(peer("in", "submitted"))
        if end == "stop":
            send(worker, {"type": "command", "cmd": "/cancel"})
        back = wait(peer("out", "input-required"), timeout=15)
        assert back["note"] == "stopped" and "1 unread" in back["text"] and why in back["text"]
        time.sleep(2)
        assert not script.requests and asker.tasks()[0]["state"] == "input-required"
        assert [m["body"] for m in asker.claim_inbox()] == [back["text"]]
        # Nothing before the message sent now was read by anyone there.
        with asker._db(write=True) as db:
            assert db.execute("SELECT COUNT(*) FROM peer_messages WHERE recipient!=? AND delivered_at IS NULL",
                              (asker.peer_id,)).fetchone()[0] == 1
        asker.send("and Windows, carry on", task_id=task)
        wait(peer("out", "completed"), timeout=15)
        read = str(script.requests[-1]["messages"][-1]["content"])
        assert read.index("check Linux") < read.index("and Windows, carry on") and len(script.requests) == 1
    finally:
        script.shutdown()


@pytest.mark.parametrize("end", ["stop", "failure"])
def test_a_reply_that_no_turn_could_take_in_is_read_later(tmp_path, backends, end):
    """What another session answered must not be lost with a turn that never began."""
    fails = end == "failure"
    script = Script(lambda user, last, messages: "the port is 8080" if "reply on your task" in user else "asked"
                    if last["role"] == "tool" else ("peer_send", {"to": "个人对话", "text": "which port?"}))
    try:
        other = PeerLink(os.environ["ASTRA_PEER_DB"])
        other.join("personal", "个人对话")
        worker, _, seen, wait = start(tmp_path / "worker", script.server_port, "session_worker", ASTRA_TOOL_DISCLOSURE="full",
                                      bootstrap=SLOW_RUN_RECORD.replace("FAILURES", "2" if fails else "1").replace("FAILS", str(fails)))
        backends.append(worker)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=30)
        send(worker, {"type": "message", "text": "ask for the port"})
        wait(peer("out", "submitted"))
        wait(lambda e: e.get("type") == "done")
        [asked] = other.claim_inbox()
        other.update(asked["task_id"], "completed", "8080")
        wait(peer("in", "completed"))
        if fails:
            refused = [time.monotonic() for _ in range(2)
                       if wait(lambda e: e.get("type") == "error" and e.get("code") == "task_start_failed", timeout=15)]
            assert refused[1] - refused[0] > 3  # it does not try again straight away
        else:
            send(worker, {"type": "command", "cmd": "/cancel"})
            wait(lambda e: e.get("type") == "error" and "before model execution" in e.get("message", ""), timeout=15)
        wait(lambda e: e.get("content") == "the port is 8080", timeout=20)
    finally:
        script.shutdown()


def test_a_stop_after_a_question_does_not_start_again_until_it_is_answered(tmp_path, backends):
    begun, crossed, asked, release = (threading.Event() for _ in range(4))

    def reply(user, last, messages):
        if "main branch" in user:
            return "Linux and Windows are fine on main"
        if last["role"] == "tool":
            asked.set()
            release.wait(30)
            return "too late"
        begun.set()
        crossed.wait(20)
        return "peer_task_update", {"task_id": re.search(r"task for you (\S+)", user)[1], "state": "input-required",
                                    "text": "which branch?"}

    script = Script(reply)
    try:
        asker, task, worker, seen, wait = worker_with_mailbox(tmp_path, backends, script)
        assert begun.wait(15)
        asker.send("also cover Windows", task_id=task)
        crossed.set()
        assert asked.wait(15)
        send(worker, {"type": "command", "cmd": "/cancel"})
        back = wait(lambda e: peer("out", "input-required")(e) and e.get("note") == "stopped")
        assert "1 unread" in back["text"] and "the user stopped it" in back["text"]
        time.sleep(2.5)
        assert len(script.requests) == 2, "started again by itself"
        assert [m["body"] for m in asker.claim_inbox()] == ["which branch?", back["text"]]
        asker.send("the main branch", task_id=task)
        wait(peer("out", "completed"), timeout=20)
        read = str(script.requests[-1]["messages"][-1]["content"])
        assert read.index("also cover Windows") < read.index("the main branch")
    finally:
        release.set()
        script.shutdown()


def test_the_personal_thread_hears_of_a_stop_before_its_follow_up_restarts_anything(tmp_path, backends):
    """Both sides are real. The follow-up is written while the thread is busy, so the stop is still unread."""
    working, stopped, release = threading.Event(), threading.Event(), threading.Event()

    def reply(user, last, messages):
        said = str(last["content"])
        if "task for you" in user:
            working.set()
            release.wait(30)
            return "too late"
        if last["role"] == "tool":
            return f"HEARD {said}" if "Nothing was sent" in said or "with task" in user else "handed over"
        if "with task" in user:
            stopped.wait(30)
            return "peer_send", {"task_id": user.split("with task ")[1].split()[0], "text": "also cover Windows"}
        return "peer_send", {"to": "worker", "text": "check Linux"}

    script = Script(reply)
    try:
        worker, _, seen_worker, wait_worker = start(tmp_path / "worker", script.server_port, "session_worker")
        backends.append(worker)
        thread, _, seen, wait = start(tmp_path / "thread", script.server_port, "personal", personal=True, ASTRA_TOOL_DISCLOSURE="full")
        backends.append(thread)
        for ready in (wait_worker, wait):
            ready(lambda e: e.get("type") == "peer_tasks", timeout=40)
        send(worker, {"type": "command", "cmd": "/peers name worker"})
        wait_worker(lambda e: e.get("type") == "tool_result" and e.get("name") == "peers", timeout=20)
        send(thread, {"type": "message", "text": "check it"})
        task = wait(peer("out", "submitted"), timeout=20)["task_id"]
        wait(lambda e: e.get("type") == "done")
        assert working.wait(20)
        ref = next(t["version"] for e in seen if e["type"] == "peer_tasks" for t in e["tasks"] if t["task_id"] == task)
        send(thread, {"type": "message", "text": f"go on with task {ref} please"})
        wait(lambda e: e.get("type") == "task_started" and "go on with task" in str(e["task"]), timeout=20)
        send(worker, {"type": "command", "cmd": "/cancel"})
        wait_worker(lambda e: peer("out", "input-required")(e) and e.get("note") == "stopped")
        stopped.set()
        heard = wait(lambda e: e.get("type") == "chunk" and e.get("content", "").startswith("HEARD"), timeout=20)["content"]
        assert "Nothing was sent" in heard and "the user stopped it" in heard
        time.sleep(2)
        assert not [e for e in seen_worker if peer("in", "working")(e)]
        assert not [e for e in seen if peer("in", "input-required")(e)]  # it was told already
    finally:
        stopped.set()
        release.set()
        script.shutdown()


def test_reopening_a_conversation_that_died_goes_on_in_one_step_and_says_what_was_cut_off(tmp_path, backends):
    """That the work was cut off only comes out as the conversation opens again, for the message that continues it."""
    working, held = threading.Event(), threading.Event()

    def reply(user, last, messages):
        if "task for you" in user:
            if "carry on" in user:
                return "all of it is fine"
            working.set()
            held.wait(40)
            return "too late"
        if last["role"] == "tool":
            return f"HEARD {last['content']}"
        if "reply on your task" in user:
            return "read the result"
        if "with task" in user:
            return "peer_send", {"task_id": user.split("with task ")[1].split()[0], "text": "carry on"}
        return "peer_send", {"to": "worker", "text": "check Linux"}

    quick = ("import runpy\nfrom agent.runtime import peer_link\npeer_link.ONLINE_SECONDS = 7.0\n"
             "runpy.run_module('agent.cli.backend', run_name='__main__')")
    script = Script(reply)
    try:
        worker, _, _, wait_worker = start(tmp_path / "worker", script.server_port, "session_worker")
        backends.append(worker)
        thread, _, seen, wait = start(tmp_path / "thread", script.server_port, "personal", personal=True, bootstrap=quick,
                                      ASTRA_TOOL_DISCLOSURE="full")
        backends.append(thread)
        for ready in (wait_worker, wait):
            ready(lambda e: e.get("type") == "peer_tasks", timeout=40)
        send(worker, {"type": "command", "cmd": "/peers name worker"})
        wait_worker(lambda e: e.get("type") == "tool_result" and e.get("name") == "peers", timeout=20)
        send(thread, {"type": "message", "text": "check it"})
        task = wait(peer("out", "submitted"), timeout=20)["task_id"]
        wait(lambda e: e.get("type") == "done")
        assert working.wait(20)
        worker.kill()
        worker.wait(10)
        time.sleep(7.5)
        ref = next(t["version"] for e in seen if e["type"] == "peer_tasks" for t in e["tasks"] if t["task_id"] == task)
        send(thread, {"type": "message", "text": f"go on with task {ref} please"})
        asked = wait(lambda e: e.get("type") == "open_conversation_request", timeout=20)
        assert asked["session"] == "session_worker"
        again, _, _, wait_again = start(tmp_path / "again", script.server_port, "session_worker",
                                        AGENT_SESSION_DIR=str(tmp_path / "worker" / "sessions"))
        backends.append(again)
        send(thread, {"type": "open_conversation_response", "request_id": asked["request_id"],
                      "session": "session_worker", "workspace": str(tmp_path)})
        assert wait_again(peer("in", "working"), timeout=40)["text"] == "carry on"
        heard = wait(lambda e: e.get("type") == "chunk" and "had_stopped" in e.get("content", ""), timeout=20)["content"]
        assert "closed while it was working" in heard
        wait(peer("in", "completed"), timeout=30)
        assert not [e for e in seen if peer("in", "input-required")(e)]
    finally:
        held.set()
        script.shutdown()


@pytest.mark.parametrize("words", ["half done", "cat: build.log: No such file or directory"])
def test_a_message_not_sent_because_of_a_stop_can_be_sent_again_as_it_was(tmp_path, backends, words):
    """What the other session said last is quoted. It must not make the call look like one that can only fail."""
    stopped = threading.Event()

    def reply(user, last, messages):
        said = str(last["content"])
        if "with task" in user:
            if last["role"] == "tool" and "Nothing was sent" not in said:
                return "sent it"
            stopped.wait(30)
            return "peer_send", {"task_id": user.split("with task ")[1].split()[0], "text": "also cover Windows"}
        return ("peer_send", {"to": "worker", "text": "check Linux"}) if last["role"] != "tool" else "handed over"

    script = Script(reply)
    try:
        worker = PeerLink(os.environ["ASTRA_PEER_DB"])
        worker.join("w", "worker")
        thread, _, seen, wait = start(tmp_path / "thread", script.server_port, "personal", personal=True, ASTRA_TOOL_DISCLOSURE="full")
        backends.append(thread)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=40)
        worker.heartbeat("idle")
        send(thread, {"type": "message", "text": "check it"})
        task = wait(peer("out", "submitted"), timeout=20)["task_id"]
        wait(lambda e: e.get("type") == "done")
        worker.claim_inbox()
        ref = next(t["version"] for e in seen if e["type"] == "peer_tasks" for t in e["tasks"] if t["task_id"] == task)
        send(thread, {"type": "message", "text": f"go on with task {ref} please"})
        wait(lambda e: e.get("type") == "task_started" and "go on with task" in str(e["task"]), timeout=20)
        worker.stop_unfinished([task], "the user stopped it.", words)
        worker.heartbeat("idle")
        stopped.set()
        wait(lambda e: e.get("type") == "done", timeout=25)
        assert [m["body"] for m in worker.claim_inbox()] == ["also cover Windows"]
        assert not [e for e in seen if e.get("type") == "error"]
        assert len([e for e in seen if peer("out", "working")(e)]) == 1  # what was not sent is not shown as sent
    finally:
        stopped.set()
        script.shutdown()


_CLAIM_GAP = """
import os,time
from pathlib import Path
from agent.runtime.peer_link import PeerLink
original_claim = PeerLink.claim_inbox
def paused_claim(self,*args,**kwargs):
    batch = original_claim(self,*args,**kwargs)
    gap = Path(os.environ["CLAIM_GAP"])
    if batch and not (gap/"claimed").exists():
        (gap/"claimed").touch()
        limit = time.monotonic()+8
        while not (gap/"resume").exists() and time.monotonic()<limit:
            time.sleep(.02)
    return batch
PeerLink.claim_inbox = paused_claim
runpy.run_module("agent.cli.backend", run_name="__main__")
"""


@pytest.mark.parametrize("cancel", [False, True])
def test_cancel_after_claim_before_start(tmp_path, cancel):
    marker = "CoralBoundaryTask"
    script = Script(lambda *args: "Acknowledged.")
    mailbox = tmp_path / "mail.db"
    caller = PeerLink(mailbox)
    caller.join("asker", "asker")
    proc, _, _, wait = start(
        tmp_path / "worker",
        script.server_port,
        "project_under_test",
        ASTRA_PEER_DB=str(mailbox),
        CLAIM_GAP=str(tmp_path),
        bootstrap=_CLAIM_GAP,
    )
    try:
        wait(lambda e: e["type"] == "startup_banner", timeout=15)
        limit = time.monotonic() + 7
        while not caller.peers() and time.monotonic() < limit:
            time.sleep(0.02)
        task = caller.send(marker, to=caller.peers()[0]["peer_id"])["task_id"]
        limit = time.monotonic() + 7
        while not (tmp_path / "claimed").exists() and time.monotonic() < limit:
            time.sleep(0.02)
        assert (tmp_path / "claimed").exists() and not script.requests
        if cancel:
            caller.update(task, "canceled", "withdrawn")
        (tmp_path / "resume").touch()
        wait(
            lambda e: (
                e.get("type") == "peer_message"
                and e["direction"] == "in"
                and e["state"] == ("canceled" if cancel else "submitted")
            ),
            timeout=14,
        )
        wait(lambda e: e.get("type") == "done", timeout=12)
    finally:
        (tmp_path / "resume").touch()
        _stop_protocol_backend(proc)
        script.shutdown()
        script.server_close()
    latest_users = [next(m["content"] for m in reversed(p["messages"]) if m["role"] == "user") for p in script.requests]
    started = [marker in str(u) and "task for you" in str(u) for u in latest_users]
    assert sum(started) == int(not cancel), (cancel, started)


def test_completed_peer_work_waits_for_the_pending_user_question_and_its_answer(tmp_path, backends):
    def reply(user, last, messages):
        if last["role"] == "tool":
            return "waiting"
        if "reply on your task" in user:
            return "received the finished report"
        if "answered an earlier optional question" in user:
            return "applied the choice"
        if "ask for a format" in user:
            return "ask_user_question", {
                "mode": "timed", "optional": True, "timeout_seconds": 0.01,
                "questions": [{"id": "format", "question": "Choose a format", "header": "Format",
                               "options": [{"label": "PDF"}, {"label": "Text"}], "multi_select": False}],
            }
        return "peer_send", {"to": "worker", "text": "check this report"}

    script = Script(reply)
    try:
        worker = PeerLink(os.environ["ASTRA_PEER_DB"])
        worker.join("w", "worker", workspace=str(tmp_path), conversation="w")
        thread, _, seen, wait = start(tmp_path / "thread", script.server_port, "personal", personal=True,
                                      ASTRA_TOOL_DISCLOSURE="full")
        backends.append(thread)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=30)
        worker.heartbeat("idle")
        send(thread, {"type": "message", "text": "assign report"})
        task = wait(peer("out", "submitted"))["task_id"]
        wait(lambda e: e.get("type") == "task_status" and e["task"]["status"] == "completed")
        assert worker.claim_inbox()
        send(thread, {"type": "message", "text": "ask for a format"})
        request = wait(lambda e: e.get("type") == "user_question_request")
        wait(lambda e: e.get("type") == "user_question_pending")
        wait(lambda e: e.get("type") == "task_status" and e["task"]["status"] == "completed")
        worker.update(task, "completed", "finished report")
        # Wait until the backend has polled the mailbox with the question still outstanding.
        after = time.time()
        deadline = time.monotonic() + 12
        with closing(sqlite3.connect(worker.path)) as db:
            while time.monotonic() < deadline:
                stamp, status, read = db.execute(
                    "SELECT p.heartbeat_at,p.status,m.delivered_at FROM peer_messages m JOIN peers p "
                    "ON p.peer_id=m.recipient WHERE m.task_id=? AND m.state='completed'", (task,)).fetchone()
                if read or stamp >= after:
                    break
                time.sleep(0.05)
            assert read is None and stamp >= after and status == "busy"
        send(thread, {"type": "user_question_response", "request_id": request["request_id"],
                      "answers": [{"id": "format", "selected": ["PDF"]}]})
        resolved = wait(lambda e: e.get("type") == "user_question_resolved")
        assert resolved["request_id"] == request["request_id"] and resolved["state"] == "answered"
        wait(lambda e: e.get("content") == "applied the choice")
        assert wait(peer("in", "completed"))["task_id"] == task
        wait(lambda e: e.get("content") == "received the finished report")
        assert len([e for e in seen if peer("in", "completed")(e)]) == 1
    finally:
        script.shutdown()
        script.server_close()


@pytest.mark.parametrize("when", ["already_open", "during_reopen"])
def test_gui_delivery_reports_a_different_open_reply_version_without_retrying(tmp_path, backends, when):
    from agent.runtime.conversation_branches import branch_scope

    refs = []

    def reply(user, last, messages):
        if "reply on your task" in user:
            refs.append(re.search(r"reply on your task (\S+)", user)[1])
            return "checked"
        if last["role"] == "tool":
            return "asked"
        return "peer_send", {"to": "worker", "text": "make a table"}

    script = Script(reply)
    try:
        worker = PeerLink(os.environ["ASTRA_PEER_DB"])
        path = tmp_path / "sessions/w.json"

        def join(branch):
            worker.join(branch_scope(path, branch), "worker", workspace=str(tmp_path), conversation="w", path=path)

        join("main")
        thread, _, seen, wait = start(tmp_path / "thread", script.server_port, "personal", personal=True,
                                      ASTRA_UI_SURFACE="gui", ASTRA_TOOL_DISCLOSURE="full")
        backends.append(thread)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=30)
        worker.heartbeat("idle")
        send(thread, {"type": "message", "text": "ask for a table"})
        task = wait(peer("out", "submitted"))["task_id"]
        assert worker.claim_inbox()
        worker.update(task, "completed", "table ready")
        wait(lambda e: e.get("content") == "checked")
        worker.leave()
        action = {"type": "delivery_action", "action": "supplement", "request_id": "button", "operation_id": "return",
                  "branch_id": "main", "task_id": task, "version": refs[0], "text": "fix row one"}
        if when == "already_open":
            join("a" * 32)
        send(thread, action)
        if when == "during_reopen":
            opening = wait(lambda e: e.get("type") == "open_conversation_request")
            join("a" * 32)
            send(thread, {"type": "open_conversation_response", "request_id": opening["request_id"],
                          "session": "w", "workspace": str(tmp_path)})
        result = wait(lambda e: e.get("type") in {"open_conversation_request", "delivery_action_result"}, timeout=5)
        assert result["type"] == "delivery_action_result"
        assert "回复版本" in result["error"] and "未发送" in result["error"]
        assert str(tmp_path) not in result["error"] and not worker.has_mail()
        worker.leave()
        join("main")
        send(thread, {**action, "request_id": "again"})
        assert wait(lambda e: e.get("type") == "delivery_action_result" and e["request_id"] == "again")["result"]
        assert [m["body"] for m in worker.claim_inbox()] == ["fix row one"]
        assert len([e for e in seen if e.get("type") == "open_conversation_request"]) == int(when == "during_reopen")
    finally:
        script.shutdown()
        script.server_close()


def test_gui_supplement_to_a_closed_worker_preserves_the_stop_notice(tmp_path, backends):
    busy, release = threading.Event(), threading.Event()

    def reply(user, last, messages):
        if "hold the thread" in user:
            busy.set()
            release.wait(25)
            return "ready"
        if "reply on your task" in user or last["role"] == "tool":
            return "read it"
        return "peer_send", {"to": "worker", "text": "check Linux"}

    script = Script(reply)
    try:
        worker = PeerLink(os.environ["ASTRA_PEER_DB"])
        worker.join("w", "worker", workspace=str(tmp_path), conversation="w")
        thread, _, seen, wait = start(tmp_path / "thread", script.server_port, "personal", personal=True,
                                      ASTRA_UI_SURFACE="gui", ASTRA_TOOL_DISCLOSURE="full")
        backends.append(thread)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=40)
        worker.heartbeat("idle")
        send(thread, {"type": "message", "text": "check it"})
        task = wait(peer("out", "submitted"), timeout=20)["task_id"]
        wait(lambda e: e.get("type") == "done")
        assert worker.claim_inbox()
        ref = next(t["version"] for e in seen if e["type"] == "peer_tasks" for t in e["tasks"] if t["task_id"] == task)
        send(thread, {"type": "message", "text": "hold the thread"})
        assert busy.wait(15)
        worker.stop_unfinished([task], "stopped at /private/failure")
        worker.leave()
        send(thread, {"type": "delivery_action", "action": "supplement", "request_id": "test", "operation_id": "mobile",
                      "branch_id": "main", "task_id": task, "version": ref, "text": "also Windows"})
        result = wait(lambda e: e.get("type") in {"delivery_action_result", "open_conversation_request"}, timeout=10)
        assert result["type"] == "delivery_action_result"
        assert "补充要求尚未发送" in result["error"] and "/private/" not in result["error"]
        release.set()
        assert "stopped at /private/failure" in wait(peer("in", "input-required"), timeout=20)["text"]
        assert not any(e.get("type") == "open_conversation_request" for e in seen)
    finally:
        release.set()
        script.shutdown()


def test_a_button_answer_while_lyra_claims_the_question_reaches_the_same_turn(tmp_path, backends):
    prompts = []

    def reply(user, last, messages):
        if last["role"] == "tool":
            return "asked"
        if "reply on your task" in user:
            prompts.append(user)
            return "read the reply"
        return "peer_send", {"to": "worker", "text": "prepare the report"}

    script = Script(reply)
    try:
        worker = PeerLink(os.environ["ASTRA_PEER_DB"])
        worker.join("w", "worker", workspace=str(tmp_path), conversation="w")
        thread, _, seen, wait = start(tmp_path / "thread", script.server_port, "personal", personal=True,
                                      ASTRA_UI_SURFACE="gui", ASTRA_TOOL_DISCLOSURE="full",
                                      CLAIM_GAP=str(tmp_path), bootstrap=_CLAIM_GAP)
        backends.append(thread)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=30)
        worker.heartbeat("idle")
        send(thread, {"type": "message", "text": "delegate"})
        task = wait(peer("out", "submitted"))["task_id"]
        wait(lambda e: e.get("type") == "done")
        assert worker.claim_inbox()
        worker.update(task, "input-required", "Which format?")
        limit = time.monotonic() + 7
        while not (tmp_path / "claimed").exists() and time.monotonic() < limit:
            time.sleep(0.02)
        assert (tmp_path / "claimed").exists() and not prompts
        ref = next(t["version"] for e in seen if e["type"] == "peer_tasks" for t in e["tasks"] if t["task_id"] == task)
        send(thread, {"type": "delivery_action", "action": "supplement", "request_id": "answer",
                      "operation_id": "from-phone", "branch_id": "main", "task_id": task, "version": ref,
                      "text": "Use a PDF."})
        assert wait(lambda e: e.get("type") == "delivery_action_result", timeout=5)["result"]
        assert [m["body"] for m in worker.claim_inbox()] == ["Use a PDF."]
        (tmp_path / "resume").touch()
        wait(lambda e: e.get("content") == "read the reply", timeout=10)
        [prompt] = prompts
        assert "Which format?" in prompt and "Use a PDF." in prompt
        assert "answer a question" not in prompt and task + "#" not in prompt
        assert not worker.has_mail()
    finally:
        (tmp_path / "resume").touch()
        script.shutdown()
        script.server_close()


@pytest.mark.parametrize("progress", [False, True], ids=["answered", "answered-with-progress"])
def test_lyra_reads_what_the_person_added_and_answered_before_she_can_answer(tmp_path, backends, progress):
    busy, release = threading.Event(), threading.Event()
    prompts = []

    def reply(user, last, messages):
        if last["role"] == "tool":
            return "done"
        if "hold the thread" in user:
            busy.set()
            release.wait(25)
            return "ready"
        if "reply on your task" in user:
            prompts.append(user)
            # Try the actionable reference if any, even if it came from a later status line.
            refs = re.findall(r"reply on your task (\S+)", user)
            return "peer_send", {"task_id": next((r for r in refs if "#" in r), refs[0]), "text": "follow the red template"}
        return "peer_send", {"to": "worker", "text": "make a chart"}

    script = Script(reply)
    try:
        worker = PeerLink(os.environ["ASTRA_PEER_DB"])
        worker.join("w", "worker", workspace=str(tmp_path), conversation="w")
        thread, _, seen, wait = start(tmp_path / "thread", script.server_port, "personal", personal=True,
                                      ASTRA_UI_SURFACE="gui", ASTRA_TOOL_DISCLOSURE="full")
        backends.append(thread)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=40)
        worker.heartbeat("idle")
        send(thread, {"type": "message", "text": "ask for a chart"})
        task = wait(peer("out", "submitted"), timeout=20)["task_id"]
        wait(lambda e: e.get("type") == "done")
        assert worker.claim_inbox()
        send(thread, {"type": "message", "text": "hold the thread"})
        assert busy.wait(15)

        def add(number, text):
            ref = [t["version"] for e in seen if e["type"] == "peer_tasks" for t in e["tasks"] if t["task_id"] == task][-1]
            send(thread, {"type": "delivery_action", "action": "supplement", "request_id": number, "operation_id": number,
                          "branch_id": "main", "task_id": task, "version": ref, "text": text})
            assert wait(lambda e: e.get("type") == "delivery_action_result" and e["request_id"] == number)["result"] is True
            assert [m["body"] for m in worker.claim_inbox()] == [text]

        add("one", "only blue, no red")
        worker.update(task, "input-required", "the template is red, follow it?")
        add("two", "no template, stay with blue")
        if progress:
            worker.update(task, "working", "drawing the chart")
        release.set()
        wait(peer("in", "input-required"), timeout=20)
        wait(lambda e: e.get("content") == "done", timeout=20)
        [prompt] = prompts
        order = [prompt.index(text) for text in ("follow it?", "only blue, no red", "Sent to it after", "no template, stay with blue")]
        assert order == sorted(order)
        assert not worker.has_mail()  # and what it tried to send against that was refused
        assert "answer a question" not in prompt
        if progress:
            assert "drawing the chart" in prompt
            assert prompt.count("only blue, no red") == prompt.count("no template, stay with blue") == 1
    finally:
        release.set()
        script.shutdown()


def test_person_can_finish_delegated_work_in_the_reopened_project(tmp_path, backends):
    def reply(user, last, messages):
        if last["role"] == "tool":
            return "noted"
        task = re.findall(r"task for you (\S+)", json.dumps(messages))[-1]
        if "continue here" in user:
            return "peer_task_update", {"task_id": task, "state": "completed", "text": "resumed result"}
        return "peer_task_update", {"task_id": task, "state": "working", "text": "started"}

    script = Script(reply)
    try:
        asker = PeerLink(os.environ["ASTRA_PEER_DB"])
        asker.join("personal", "Lyra", path=tmp_path / "sessions/personal.json")
        original = tmp_path / "worker"
        worker, _, _, wait = start(original, script.server_port, "project", workdir=tmp_path,
                                    ASTRA_TOOL_DISCLOSURE="full")
        backends.append(worker)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=40)
        [project] = asker.peers()
        task = asker.send("check both platforms", to=project["peer_id"])
        assert task["version"]
        wait(peer("out", "working"), timeout=20)
        wait(lambda e: e.get("type") == "done")
        _stop_protocol_backend(worker)
        assert [r["state"] for r in asker.claim_inbox()] == ["working"]
        reopened, _, _, wait = start(tmp_path / "again", script.server_port, "project", workdir=tmp_path,
                                      AGENT_SESSION_DIR=str(original / "sessions"), ASTRA_TOOL_DISCLOSURE="full")
        backends.append(reopened)
        wait(lambda e: e.get("type") == "peer_tasks" and e.get("tasks"), timeout=40)
        send(reopened, {"type": "message", "text": "continue here"})
        assert wait(peer("out", "completed"), timeout=20)["task_id"] == task["task_id"]
        results = [m for m in asker.claim_inbox() if m["state"] == "completed"]
        assert [m["body"] for m in results] == ["resumed result"]
        assert asker.unchecked()[0]["version"] == results[0]["version"]
    finally:
        script.shutdown()


def test_an_unstarted_review_waits_if_an_interactive_turn_wins_the_race(tmp_path, backends):
    # The inbox read runs on a thread. Stop it after taking the reminder, before admission.
    gate = """
import os, time
from pathlib import Path
from agent.runtime.peer_link import PeerLink
take = PeerLink.take_review
def pause(self):
    review = take(self)
    folder = Path(os.environ["REVIEW_GATE"])
    if review and not (folder/"taken").exists():
        (folder/"taken").touch()
        limit = time.monotonic() + 20
        while not (folder/"resume").exists() and time.monotonic() < limit:
            time.sleep(.02)
    return review
PeerLink.take_review = pause
runpy.run_module("agent.cli.backend", run_name="__main__")
"""
    busy, release = threading.Event(), threading.Event()

    def reply(user, last, messages):
        if "interactive turn" in user:
            busy.set()
            release.wait(20)
            return "first"
        return "reviewed"

    script = Script(reply)
    try:
        home = tmp_path / "thread"
        asker, worker = (PeerLink(os.environ["ASTRA_PEER_DB"]) for _ in range(2))
        asker.join("personal", "Lyra", path=home / "sessions/personal.json")
        worker.join("w", "worker")
        task = asker.send("review this", to="worker")["task_id"]
        worker.claim_inbox()
        worker.update(task, "completed", "report")
        [report] = asker.claim_inbox()
        asker.request_review(task, report["version"], "from-phone")
        asker.leave()
        thread, _, _, wait = start(home, script.server_port, "personal", personal=True, bootstrap=gate,
                                   REVIEW_GATE=str(tmp_path))
        backends.append(thread)
        limit = time.monotonic() + 30
        while not (tmp_path / "taken").exists() and time.monotonic() < limit:
            time.sleep(.02)
        assert (tmp_path / "taken").exists()
        send(thread, {"type": "message", "text": "interactive turn"})
        assert busy.wait(10)
        (tmp_path / "resume").touch()
        # Observe the durable release while the interactive turn still owns the session.
        with closing(sqlite3.connect(os.environ["ASTRA_PEER_DB"])) as db:
            limit = time.monotonic() + 8
            while time.monotonic() < limit:
                if db.execute("SELECT pending FROM peer_operations WHERE operation_id='from-phone'").fetchone() == (1,):
                    break
                time.sleep(.02)
            else:
                pytest.fail("review was never released")
        release.set()
        wait(lambda e: e.get("content") == "reviewed", timeout=20)
        wait(lambda e: e.get("type") == "done")
        assert sum("The person asked you to review" in str(r["messages"][-1]) for r in script.requests) == 1
    finally:
        (tmp_path / "resume").touch()
        release.set()
        script.shutdown()


def test_one_long_supplement_is_shared_by_the_whole_backlog_and_the_next_turn(tmp_path, backends):
    from agent.runtime.token_estimator import estimate_messages_tokens

    script = Script(lambda user, *_: "report received" if "FINAL_REPORT" in user else "back to chat")
    try:
        home = tmp_path / "thread"
        asker, worker = (PeerLink(os.environ["ASTRA_PEER_DB"]) for _ in range(2))
        asker.join("personal", "Lyra", path=home / "sessions/personal.json")
        worker.join("w", "worker")
        sent = asker.send("write the summary", to="worker")
        task = sent["task_id"]
        correction = "Keep this note. " + "图表只用蓝色，保留季度数据。" * 1100
        asker.send(correction, task_id=task, version=sent["version"], operation_id="phone")
        assert worker.claim_inbox()[-1]["body"] == correction
        for i in range(12):
            worker.update(task, "working", f"step-{i:02d}")
        worker.update(task, "completed", "FINAL_REPORT")
        asker.leave()

        thread, _, _, wait = start(home, script.server_port, "personal", personal=True)
        backends.append(thread)
        wait(lambda e: e.get("content") == "report received", timeout=40)
        wait(lambda e: e.get("type") == "done")
        send(thread, {"type": "message", "text": "next turn"})
        wait(lambda e: e.get("content") == "back to chat", timeout=20)
        wait(lambda e: e.get("type") == "done")
        # Inspect both actual conversation requests, independent of any extra summarization calls.
        turns = [r["messages"] for r in script.requests
                 if "reply on your task" in str(r["messages"][-1]["content"]) or "next turn" in str(r["messages"][-1]["content"])]
        for messages in (turns[0], turns[-1]):
            body = json.dumps(messages, ensure_ascii=False)
            assert body.count("Keep this note.") == 1
            assert correction in body
            assert "step-00" in body and "step-11" in body and "FINAL_REPORT" in body
            assert estimate_messages_tokens(messages) < 131072
        assert "reply on your task" in str(turns[0][-1]["content"])
        assert "next turn" in str(turns[-1][-1]["content"])
    finally:
        script.shutdown()


def test_peer_notice_marks_only_a_clipped_live_preview_and_restores_the_report(tmp_path, backends):
    home = tmp_path / "thread"
    asker, worker = (PeerLink(os.environ["ASTRA_PEER_DB"]) for _ in range(2))
    asker.join("personal", "Lyra", path=home / "sessions/personal.json")
    worker.join("w", "worker")
    task = asker.send("review the change", to="worker")["task_id"]
    assert worker.claim_inbox()
    exact = "文" * 4000
    worker.update(task, "working", exact)
    worker.update(task, "completed", exact + "END_OF_REPORT")
    # The sender's original report and its replacement will arrive in the very same turn.
    asker.send("revise the report", task_id=task, version=asker.unchecked()[0]["version"], operation_id="return-1")
    assert worker.claim_inbox()
    worker.update(task, "completed", "replacement report")
    asker.leave()
    script = Script(lambda *_: "noted")
    try:
        thread, _, _, wait = start(home, script.server_port, "personal", personal=True, ASTRA_UI_SURFACE="gui")
        backends.append(thread)
        progress = wait(peer("in", "working"), timeout=40)
        report = wait(peer("in", "completed"), timeout=20)
        assert progress["text"] == report["text"] == exact
        assert not progress.get("truncated") and report.get("truncated") is True
        assert "delivery_id" not in progress
        newer = wait(lambda e: peer("in", "completed")(e) and e["text"] == "replacement report", timeout=20)
        with closing(sqlite3.connect(os.environ["ASTRA_PEER_DB"])) as db:
            ids = [row[0] for row in db.execute("SELECT delivery_id FROM peer_deliveries WHERE task_id=? ORDER BY last_seq",
                                                (task,))]
        assert report["task_id"] == newer["task_id"] == task
        assert [report.get("delivery_id"), newer.get("delivery_id")] == ids and ids[0] != ids[1]
        wait(lambda e: e.get("type") == "done")
        assert "END_OF_REPORT" in str(script.requests[0]["messages"][-1])
        _stop_protocol_backend(backends.pop())
        thread, _, _, wait = start(tmp_path / "again", script.server_port, "personal", personal=True,
                                   ASTRA_UI_SURFACE="gui", AGENT_SESSION_DIR=str(home / "sessions"))
        backends.append(thread)
        history = wait(lambda e: e.get("type") == "history" and e.get("messages"), timeout=40)
        [restored] = [m for m in history["messages"] if "END_OF_REPORT" in str(m["content"])]
        assert restored["role"] == "system" and restored["content"].startswith("PEER ← worker")
        assert exact + "END_OF_REPORT" in restored["content"] and restored["content"].endswith("replacement report")
    finally:
        script.shutdown()
