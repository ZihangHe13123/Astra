"""Astra sessions on one computer find each other and hand each other tasks through one SQLite file."""

import os
import shutil
import sqlite3
import threading

import pytest

from agent.runtime import peer_link
from agent.runtime.conversation_branches import branch_scope, conversation_scopes
from agent.runtime.peer_link import (STOPPED, UNREPORTED, Conversation, LostTasks, PeerError, PeerLink, default_name,
                                     incoming_prompt, turn_stopped)
from agent.runtime.session_store import SessionStore
from agent.runtime.work_items import WorkItems


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def pair(tmp_path):
    return make_pair(tmp_path, personal=False)


@pytest.fixture(params=[False, True], ids=["legacy", "deliveries"])
def handoff(tmp_path, request):
    return make_pair(tmp_path, personal=request.param)


def make_pair(tmp_path, *, personal):
    clock = Clock()
    path = tmp_path / "peers.db"
    ppt = PeerLink(path, site="mac", clock=clock)
    tests = PeerLink(path, site="mac", clock=clock)
    if personal:
        ppt.join("personal", "做PPT", workspace="/work/a", path=tmp_path / "sessions/personal.json")
    else:
        ppt.join("session_a", "做PPT", workspace="/work/a")
    tests.join("session_b", "跑测试", workspace="/work/b")
    return ppt, tests, clock


def test_sessions_see_each_other_by_name_and_identity(pair):
    ppt, tests, _ = pair
    assert ppt.peer_id == "mac:session_a"
    assert [(p["name"], p["peer_id"], p["status"]) for p in ppt.peers()] == [("跑测试", "mac:session_b", "idle")]
    assert [p["name"] for p in tests.peers()] == ["做PPT"]


def test_a_task_round_trip_follows_a2a_states(handoff):
    ppt, tests, _ = handoff
    sent = ppt.send("Run the unit tests in /work/b and tell me what fails.", to="跑测试")
    task_id = sent["task_id"]
    assert task_id.startswith("mac:t-") and sent["state"] == "submitted"
    assert ppt.claim_inbox() == []
    [given] = tests.claim_inbox()
    assert (given["sender_name"], given["state"], given["assignee"]) == ("做PPT", "submitted", "mac:session_b")
    assert tests.claim_inbox() == []  # each message is handed out once
    tests.release([given])  # a turn that could not start leaves its mail unread
    assert [m["seq"] for m in tests.claim_inbox()] == [given["seq"]]
    # Taking the mail is starting on it: the asker sees working, not an untouched task.
    assert [(t["task_id"], t["state"]) for t in ppt.tasks()] == [(task_id, "working")]

    tests.update(task_id, "input-required", "All of them, or only tests/unit?")
    [question] = ppt.claim_inbox()
    assert (question["state"], question["body"]) == ("input-required", "All of them, or only tests/unit?")
    answered = ppt.send("Only tests/unit.", task_id=task_id, version=question.get("version", ""))
    assert answered["state"] == "working"  # an answer puts the task back to work
    [answer] = tests.claim_inbox()
    assert (answer["body"], answer["state"]) == ("Only tests/unit.", "working")

    tests.update(task_id, "completed", "2 failures: test_a, test_b.")
    [result] = ppt.claim_inbox()
    assert (result["state"], result["body"]) == ("completed", "2 failures: test_a, test_b.")
    assert ppt.tasks() == [] and tests.tasks() == []
    # Accepted, it is closed and takes no more messages, so two sessions cannot thank each other forever.
    assert ppt.update(task_id, "accepted", "Ran test_a: it fails as said.", version=result.get("version", ""))["state"] == "accepted"
    assert not tests.has_mail()
    for session in (ppt, tests):
        with pytest.raises(PeerError, match="already completed"):
            session.send("Thanks!", task_id=task_id)


def test_a_result_is_a_claim_until_the_asker_accepts_it_or_sends_it_back(pair):
    ppt, tests, _ = pair
    task_id = ppt.send("Fix the two failing tests.", to="跑测试")["task_id"]
    with pytest.raises(PeerError, match="no result to accept"):
        ppt.update(task_id, "accepted", "looks fine")
    tests.claim_inbox()
    tests.update(task_id, "completed", "Fixed.")
    assert [t["task_id"] for t in ppt.unchecked()] == [task_id]
    # The session that did it cannot approve itself, nor go on with it unasked.
    with pytest.raises(PeerError, match="already completed"):
        tests.update(task_id, "accepted", "I checked it.")
    with pytest.raises(PeerError, match="already completed"):
        tests.send("One more thing.", task_id=task_id)
    with pytest.raises(PeerError, match="already has a result"):
        ppt.update(task_id, "canceled")
    with pytest.raises(PeerError, match="needs text"):
        ppt.update(task_id, "accepted")
    [result] = ppt.claim_inbox()
    prompt = incoming_prompt([result], ppt.peer_id)
    assert "own claim" in prompt and "What you had asked for: Fix the two failing tests." in prompt

    assert ppt.send("test_b still fails.", task_id=task_id)["state"] == "working"
    assert ppt.unchecked() == [] and [t["state"] for t in ppt.tasks()] == ["working"]
    assert [m["body"] for m in tests.claim_inbox()] == ["test_b still fails."]
    tests.update(task_id, "completed", "Both pass now.")
    ppt.update(task_id, "accepted", "Ran both.")
    assert ppt.unchecked() == []


def test_work_that_stopped_goes_back_as_unfinished_and_can_be_continued(pair):
    ppt, tests, _ = pair
    task_id = ppt.send("Refactor the parser.", to="跑测试")["task_id"]
    asked = ppt.send("Tidy the imports.", to="跑测试")["task_id"]
    tests.claim_inbox()
    tests.update(task_id, "working", "Half way.")
    tests.claim_inbox()
    tests.update(asked, "input-required", "Which package?")
    ppt.claim_inbox()
    unread = ppt.send("Another one.", to="跑测试")["task_id"]
    # Said to be working, but its turn is over: it is not being worked on. A question stays a question, and
    # mail not read yet starts a turn of its own.
    [stopped] = tests.stop_unfinished([task_id, asked], "its turn was ended early: step limit", "I changed lexer.py so far.")
    assert (stopped["task_id"], stopped["state"], stopped["note"]) == (task_id, "input-required", STOPPED)
    assert {t["task_id"]: t["state"] for t in ppt.tasks()} == {
        task_id: "input-required", asked: "input-required", unread: "submitted"}
    [heard] = ppt.claim_inbox()
    assert heard["body"].startswith("Not finished: its turn was ended early: step limit") and "lexer.py" in heard["body"]
    prompt = incoming_prompt([heard], ppt.peer_id)
    assert "is not done" in prompt and "own claim" not in prompt
    assert ppt.send("Go on.", task_id=task_id)["state"] == "working"
    assert [[m["body"] for m in tests.claim_inbox()] for _ in range(2)] == [["Another one."], ["Go on."]]
    assert tests.stop_unfinished([task_id], "again") and tests.stop_unfinished([task_id], "again") == []  # said once


@pytest.mark.parametrize("ended, said", [
    ({"cancelled": True, "by_user": True, "error": "cancelled"}, "the user stopped it"),
    ({"cancelled": True}, "interrupted"),
    ({"out_of_time": True, "error": "budget"}, "time allowed"),
    ({"error": "HTTP 500"}, "HTTP 500"),
    ({"stop_reason": "step limit"}, "step limit"),
    ({}, ""),
])
def test_a_turn_says_why_it_ended_before_its_work(ended, said):
    reason = turn_stopped(**{"cancelled": False, "by_user": False, "out_of_time": False, "error": "", "stop_reason": "", **ended})
    assert said in reason and bool(reason) == bool(said)


def test_tasks_of_a_session_that_is_gone_come_back_but_not_after_a_sleep(pair):
    ppt, tests, clock = pair
    running = Clock()
    lost = LostTasks(ppt, clock=running)
    begun = ppt.send("Check the build.", to="跑测试")["task_id"]
    tests.claim_inbox()
    waiting = ppt.send("Then the docs.", to="跑测试")["task_id"]
    assert lost.reclaim() == []
    # The computer slept: every heartbeat is old, and the other session's is new again a moment later.
    clock.now += 7_200
    assert lost.reclaim() == []
    running.now += 5
    tests.heartbeat("busy")
    assert lost.reclaim() == []
    running.now += peer_link.LOST_SECONDS
    assert lost.reclaim() == []

    tests.leave()
    assert lost.reclaim() == []
    running.now += peer_link.LOST_SECONDS
    assert {item["task_id"] for item in lost.reclaim()} == {begun, waiting}
    assert lost.reclaim() == []
    heard = {m["task_id"]: m for m in ppt.claim_inbox()}
    assert {m["note"] for m in heard.values()} == {STOPPED} and {m["sender_name"] for m in heard.values()} == {"跑测试"}
    assert "before it started" in heard[waiting]["body"] and "while it was working" in heard[begun]["body"]


def test_a_new_process_for_a_session_says_what_the_old_one_left_undone(pair, monkeypatch):
    ppt, tests, clock = pair
    begun = ppt.send("Check the build.", to="跑测试")["task_id"]
    tests.claim_inbox()
    unread = ppt.send("Then the docs.", to="跑测试")["task_id"]
    next_pid = os.getpid() + 1
    monkeypatch.setattr(peer_link.os, "getpid", lambda: next_pid)
    again = PeerLink(ppt.path, site="mac", clock=clock)
    again.join("session_b", "跑测试")
    assert [(m["task_id"], m["note"]) for m in ppt.claim_inbox()] == [(begun, STOPPED)]
    assert [m["task_id"] for m in again.claim_inbox()] == [unread]  # never started, so it starts now


def test_a_closed_session_is_found_by_its_task_name_or_conversation(pair):
    ppt, tests, clock = pair
    task_id = ppt.send("Check the build.", to="跑测试")["task_id"]
    assert ppt.closed_target(task_id=task_id) is None and ppt.closed_target(to="跑测试") is None
    tests.model = "deepseek::flash"
    tests.join("branch_1_x", "跑测试", workspace="/work/b", conversation="session_b")  # on another reply version
    tests.leave()
    named = ppt.closed_target(to="mac:branch_1_x")
    assert named and (named["session"], named["model"], named["workspace"]) == ("session_b", "deepseek::flash", "/work/b")
    clock.now += peer_link.ONLINE_SECONDS + 1
    assert ppt.closed_target(task_id=task_id)["session"] == "session_b"  # an older entry: its own scope
    assert ppt.closed_target(to="跑测试")["session"] == "session_b"
    tests.join("session_c", "跑测试")
    tests.leave()
    with pytest.raises(PeerError, match="More than one closed session"):
        ppt.closed_target(to="跑测试")
    assert ppt.closed_target(to="nobody") is None
    assert {p["peer_id"] for p in ppt.closed_peers()} == {"mac:session_b", "mac:branch_1_x", "mac:session_c"}
    # Nothing is stored for a session that is not there to read it.
    with pytest.raises(PeerError, match="not open, so nothing was sent"):
        ppt.send("And the docs.", task_id=task_id)


def test_legacy_directory_can_identify_an_open_sibling_by_its_saved_conversation(pair):
    manager, worker, _ = pair
    worker.join("session_b", "worker", conversation="session_b")
    task = manager.send("Check the build", to=worker.peer_id)["task_id"]
    worker.leave()
    worker.join("branch_1_x", "worker", conversation="session_b")
    with pytest.raises(PeerError, match="different reply version"):
        manager.closed_target(task_id=task)
    assert not worker.has_mail()


def test_a_mailbox_from_before_acceptance_keeps_working(tmp_path):
    path = tmp_path / "peers.db"
    with sqlite3.connect(path) as db:
        db.executescript(peer_link.SCHEMA)
        db.execute("INSERT INTO peer_tasks VALUES ('mac:t-1', 'mac:a', 'A', 'mac:b', 'B', 'old', 'completed', 2, 1, 1)")
        # A session still running the earlier version writes without the new columns.
        db.execute("INSERT INTO peers VALUES ('mac:b', 'B', '/b', 1, 'idle', 1, 1)")
    link = PeerLink(path, site="mac")
    PeerLink(path, site="mac")  # opening it again changes nothing
    link.join("a", "A")
    assert link.unchecked() == []  # nobody waits for an old result to be checked
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO peer_messages(message_id, task_id, sender, sender_name, recipient, state, body, created_at) "
                   "VALUES ('m', 'mac:t-1', 'mac:b', 'B', 'mac:a', NULL, 'late', 2)")
    assert [m["note"] for m in link.claim_inbox()] == [""]


def test_only_the_assignee_reports_and_only_the_requester_withdraws(pair):
    ppt, tests, _ = pair
    task_id = ppt.send("Check the build.", to="跑测试")["task_id"]
    with pytest.raises(PeerError, match="assignee"):
        ppt.update(task_id, "completed", "done")
    with pytest.raises(PeerError, match="requester"):
        tests.update(task_id, "canceled")
    with pytest.raises(PeerError, match="needs text"):
        tests.update(task_id, "failed")
    ppt.update(task_id, "canceled", "Not needed any more.")
    assert tests.claim_inbox()[-1]["state"] == "canceled"
    with pytest.raises(PeerError, match="No task"):
        PeerLink(ppt.path, site="mac").send("hi", task_id=task_id)


def test_tasks_and_new_tasks_are_bounded(pair, monkeypatch):
    ppt, tests, clock = pair
    monkeypatch.setattr(peer_link, "MAX_TASK_MESSAGES", 3)
    monkeypatch.setattr(peer_link, "MAX_NEW_TASKS_PER_HOUR", 2)
    task_id = ppt.send("one", to="跑测试")["task_id"]
    tests.update(task_id, "working")
    ppt.send("two", task_id=task_id)
    with pytest.raises(PeerError, match="reached 3 messages"):
        tests.update(task_id, "working", "more progress")
    with pytest.raises(PeerError, match="reached 3 messages"):
        ppt.send("three", task_id=task_id)
    with pytest.raises(PeerError, match="reached 3 messages"):
        tests.send("more details", task_id=task_id)
    ppt.send("another", to="跑测试")
    with pytest.raises(PeerError, match="opened 2 tasks"):
        ppt.send("and another", to="跑测试")
    clock.now += 3601
    tests.heartbeat("idle")
    assert ppt.send("next hour", to="跑测试")["state"] == "submitted"


def test_only_open_sessions_are_reachable_and_a_reopened_one_keeps_its_name_and_mail(pair):
    ppt, tests, clock = pair
    tests.rename("测试员")
    task_id = ppt.send("Anything new?", to="测试员")["task_id"]
    ppt.rename("做汇报")
    tests.rename("跑回归")
    assert [ppt.tasks()[0]["with"], tests.tasks()[0]["with"]] == ["跑回归", "做汇报"], "an open task follows a new name"
    tests.rename("测试员")
    tests.leave()
    assert ppt.peers() == []
    with pytest.raises(PeerError, match="No open Astra session"):
        ppt.send("hello?", to="测试员")
    # Mail waits for the session, which keeps the name it was given, not the suggested one.
    reopened = PeerLink(ppt.path, site="mac", clock=clock)
    reopened.join("session_b", "a new suggestion")
    assert reopened.name == "测试员"
    assert [m["task_id"] for m in reopened.claim_inbox()] == [task_id]
    clock.now += peer_link.ONLINE_SECONDS + 1
    assert ppt.peers() == []  # no heartbeat, not open


def test_names_stay_unique_and_readable():
    assert default_name("[2026-09-25 09:00] 帮我把 Day 3 的 worksheet 做成 PPT", "session_x") == "帮我把 Day 3 的 worksh"
    assert default_name("", "session_20000101_000000_12345") == "Astra 12345"


def test_duplicate_names_get_a_suffix(tmp_path):
    clock = Clock()
    first = PeerLink(tmp_path / "p.db", site="mac", clock=clock)
    second = PeerLink(tmp_path / "p.db", site="mac", clock=clock)
    first.join("s1", "做PPT")
    second.join("s2", "做PPT")
    assert (first.name, second.name) == ("做PPT", "做PPT 2")
    with pytest.raises(PeerError, match="already called"):
        second.rename("做ppt")


def test_an_unreported_new_task_takes_the_turns_answer(pair):
    ppt, tests, _ = pair
    quiet = ppt.send("What is 2+2?", to="跑测试")["task_id"]
    started = ppt.send("Refactor the parser.", to="跑测试")["task_id"]
    tests.claim_inbox()
    finished = tests.finish_unreported([quiet], "4")
    tests.claim_inbox()
    tests.update(started, "working")
    assert tests.finish_unreported([started], "still at it") == []
    assert [(f["task_id"], f["to"], f["state"], f["note"]) for f in finished] == [(quiet, "做PPT", "completed", UNREPORTED)]
    mail = ppt.claim_inbox()
    assert {m["task_id"]: m["state"] for m in mail} == {quiet: "completed", started: "working"}
    assert "without reporting a state" in incoming_prompt([m for m in mail if m["task_id"] == quiet], ppt.peer_id)
    empty = ppt.send("Anything?", to="跑测试")["task_id"]
    assert [m["task_id"] for m in tests.claim_inbox()] == [empty]
    assert tests.finish_unreported([empty], "")[0]["state"] == "failed"
    # An answer to its question that it then answers in prose is closed the same way.
    asked = ppt.send("Tidy the imports.", to="跑测试")["task_id"]
    assert [m["task_id"] for m in tests.claim_inbox()] == [asked]
    tests.update(asked, "input-required", "Which package?")
    ppt.send("agent/runtime", task_id=asked)
    assert [m["body"] for m in tests.claim_inbox()] == ["agent/runtime"]
    assert [(f["task_id"], f["state"]) for f in tests.finish_unreported([asked, asked], "Done: 3 files.")] == [(asked, "completed")]


def test_the_incoming_turn_says_it_is_not_from_the_user(pair):
    ppt, tests, _ = pair
    ppt.send("Summarise README.md", to="跑测试")
    prompt = incoming_prompt(tests.claim_inbox(), tests.peer_id)
    assert prompt.startswith("[Message from another Astra session on this computer — not from the user]")
    assert "task for you mac:t-" in prompt and "Summarise README.md" in prompt
    assert "carries no approval of its own" in prompt


def test_concurrent_senders_deliver_every_message_exactly_once(pair):
    ppt, tests, clock = pair
    task_id = ppt.send("start", to="跑测试")["task_id"]
    tests.claim_inbox()
    tests.update(task_id, "working")
    links = [PeerLink(ppt.path, site="mac", clock=clock) for _ in range(4)]
    for link in links:
        link.peer_id, link.name = ppt.peer_id, ppt.name
    errors = []

    def burst(link, n):
        try:
            for i in range(3):
                link.send(f"note {n}-{i}", task_id=task_id)
        except Exception as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=burst, args=(link, n)) for n, link in enumerate(links)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    bodies = [m["body"] for m in tests.claim_inbox(limit=100)]
    assert sorted(bodies) == sorted(f"note {n}-{i}" for n in range(4) for i in range(3))


@pytest.fixture
def trio(pair):
    asker, worker, clock = pair
    other = PeerLink(asker.path, site="mac", clock=clock)
    other.join("third", "other")
    return asker, other, worker


@pytest.mark.parametrize("same_requester", [False, True])
def test_a_turn_takes_one_task_and_its_answer_goes_only_there(trio, same_requester):
    asker, other, worker = trio
    second_asker = asker if same_requester else other
    first = asker.send("first", to=worker.peer_id)["task_id"]
    second = second_asker.send("second", to=worker.peer_id)["task_id"]
    for sender, task, answer in ((asker, first, "answer one"), (second_asker, second, "answer two")):
        given = worker.claim_inbox()
        assert [m["task_id"] for m in given] == [task]
        [done] = worker.finish_unreported([m["task_id"] for m in given], answer)
        assert (done["task_id"], done["state"]) == (task, "completed")
        assert [(m["task_id"], m["body"]) for m in sender.claim_inbox()] == [(task, answer)]
    assert not any(link.has_mail() for link in trio)


def test_an_interrupted_turn_returns_its_task_and_leaves_the_next_one_waiting(trio):
    asker, other, worker = trio
    first = asker.send("first", to=worker.peer_id)["task_id"]
    second = other.send("second", to=worker.peer_id)["task_id"]
    worker.stop_unfinished([m["task_id"] for m in worker.claim_inbox()], "cancelled", "half of the first")
    [back] = asker.claim_inbox()
    assert back["task_id"] == first and "half of the first" in back["body"]
    assert not other.has_mail() and other.tasks()[0]["state"] == "submitted"
    assert [m["task_id"] for m in worker.claim_inbox()] == [second]


@pytest.mark.parametrize("reply_first", [True, False])
def test_replies_and_a_new_task_are_read_in_separate_turns_oldest_first(trio, reply_first):
    asker, other, worker = trio
    asked = [worker.send(text, to=to.peer_id)["task_id"] for text, to in (("a?", asker), ("b?", other))]
    asker.claim_inbox()
    other.claim_inbox()
    if not reply_first:
        new = asker.send("new work", to=worker.peer_id)["task_id"]
    asker.update(asked[0], "completed", "a!")
    other.update(asked[1], "completed", "b!")
    if reply_first:
        new = asker.send("new work", to=worker.peer_id)["task_id"]
    turns = [[m["task_id"] for m in worker.claim_inbox()] for _ in range(2)]
    assert turns == ([asked, [new]] if reply_first else [[new], asked])
    assert not worker.has_mail()


def test_a_supplement_waits_behind_another_task_and_neither_is_lost_or_repeated(trio):
    asker, other, worker = trio
    first = asker.send("first", to=worker.peer_id)["task_id"]
    given = worker.claim_inbox()
    second = other.send("second", to=worker.peer_id)["task_id"]
    asker.send("also this", task_id=first)
    asker.send("and that", task_id=first)
    assert worker.finish_unreported([first], "without the supplements") == []
    given = worker.claim_inbox()
    assert [m["body"] for m in given] == ["second"]
    worker.release(given)  # the turn could not start
    assert [m["body"] for m in worker.claim_inbox()] == ["second"]
    assert worker.finish_unreported([second], "two")[0]["state"] == "completed"
    assert [m["body"] for m in worker.claim_inbox()] == ["also this", "and that"]
    assert worker.finish_unreported([first], "all of it")[0]["state"] == "completed"
    assert [m["body"] for m in asker.claim_inbox()] == ["all of it"] and [m["body"] for m in other.claim_inbox()] == ["two"]
    assert not worker.has_mail()


def test_a_withdrawal_comes_with_its_own_task(trio):
    asker, other, worker = trio
    first = asker.send("first", to=worker.peer_id)["task_id"]
    second = other.send("second", to=worker.peer_id)["task_id"]
    asker.update(first, "canceled", "not needed")
    assert [m["task_id"] for m in worker.claim_inbox()] == [second]
    assert [(m["task_id"], m["body"]) for m in worker.claim_inbox()] == [(first, "not needed")]
    assert not worker.has_mail()


def test_stop_only_returns_this_turn_and_keeps_other_requesters_answers_private(pair):
    asker, worker, clock = pair
    other = PeerLink(asker.path, site="mac", clock=clock)
    other.join("third", "other")
    pending = asker.send("still working", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    first = asker.send("first", to=worker.peer_id)["task_id"]
    second = other.send("second", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    worker.claim_inbox()
    # One turn holds one task; should two ever reach this, neither requester gets words that may be the other's.
    worker.stop_unfinished([first, second], "cancelled", "mixed answer")
    for sender, task in ((asker, first), (other, second)):
        [back] = sender.claim_inbox()
        assert back["task_id"] == task and back["note"] == STOPPED
        assert "cancelled" in back["body"] and "mixed answer" not in back["body"]
    assert (pending, "working") in [(t["task_id"], t["state"]) for t in worker.tasks()]


@pytest.mark.parametrize("lost", ["replacement", "reclaimed", "stop"])
def test_unread_supplement_waits_across_reopen_but_new_task_still_runs(handoff, monkeypatch, lost):
    asker, worker, clock = handoff
    sent = asker.send("already started", to=worker.peer_id)
    task = sent["task_id"]
    worker.claim_inbox()
    first = asker.send("supplement 1", task_id=task, version=sent.get("version", ""))
    asker.send("supplement 2", task_id=task, version=first.get("version", ""))
    new = asker.send("not started", to=worker.peer_id)["task_id"]
    if lost == "reclaimed":
        worker.leave()
        asker.reclaim([task, new])
    elif lost == "stop":
        worker.stop_unfinished([task], "cancelled")
    replacement = PeerLink(asker.path, site="mac", clock=clock)
    pid = os.getpid() + 1
    monkeypatch.setattr(peer_link.os, "getpid", lambda: pid)
    replacement.join("session_b", "跑测试", workspace="/work/b")
    reports = [m for m in asker.claim_inbox() if m["task_id"] == task]
    assert len(reports) == 1 and reports[0]["note"] == STOPPED and "2 unread" in reports[0]["body"]
    assert [m["task_id"] for m in replacement.claim_inbox()] == [new]
    assert not replacement.has_mail() and not replacement.claim_inbox()
    asker.send("continue", task_id=task, version=reports[0].get("version", ""))
    assert [m["body"] for m in replacement.claim_inbox()] == ["supplement 1", "supplement 2", "continue"]


def test_a_question_does_not_hold_crossing_supplements(pair):
    asker, worker, _ = pair
    task = asker.send("test", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    asker.send("detail", task_id=task)
    worker.update(task, "input-required", "which project?")
    assert worker.has_mail() and [m["body"] for m in worker.claim_inbox()] == ["detail"]


@pytest.mark.parametrize("close", ["takeover", "withdraw", "completed", "failed", "rejected"])
def test_releasing_a_claim_does_not_revive_closed_instructions(pair, close):
    asker, worker, _ = pair
    task = asker.send("do work", to=worker.peer_id)["task_id"]
    claimed = worker.claim_inbox()
    if close == "takeover":
        worker.take_over()
    elif close == "withdraw":
        asker.update(task, "canceled", "stop here")
    else:
        worker.update(task, close, "report")
    worker.release(claimed)
    if close == "withdraw":
        assert worker.has_mail()
        notices = worker.claim_inbox()
        assert [m["body"] for m in notices] == ["stop here"]
        assert "task for you" not in incoming_prompt(notices, worker.peer_id)
    else:
        assert [m["state"] for m in asker.claim_inbox()] == ["canceled" if close == "takeover" else close]
    assert not worker.has_mail() and worker.claim_inbox() == []


def test_stopping_a_reclaimed_first_delivery_still_reports_the_stop(pair):
    asker, worker, _ = pair
    task = asker.send("first time", to=worker.peer_id)["task_id"]
    worker.leave()
    asker.reclaim([task])
    assert "before it started" in asker.claim_inbox()[0]["body"]
    worker.join("session_b", "跑测试")
    assert [m["body"] for m in worker.claim_inbox()] == ["first time"]
    worker.stop_unfinished([task], "stopped on first try")
    assert "stopped on first try" in asker.claim_inbox()[0]["body"]


def test_first_delivery_released_before_work_is_not_held_by_reclaim(pair):
    asker, worker, _ = pair
    task = asker.send("first time", to=worker.peer_id)["task_id"]
    worker.release(worker.claim_inbox())
    worker.leave()
    asker.reclaim([task])
    worker.join("session_b", "跑测试")
    assert [m["body"] for m in worker.claim_inbox()] == ["first time"]


def test_review_denial_does_not_close_newer_unread_instructions(pair):
    asker, worker, _ = pair
    task = asker.send("check this", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    asker.send("also check that", task_id=task)
    assert worker.finish_unreported([task], "old reply", denial="denied") == []
    assert not asker.has_mail()
    assert [m["body"] for m in worker.claim_inbox()] == ["also check that"]
    assert worker.finish_unreported([task], "finished")[0]["state"] == "completed"
    assert [m["body"] for m in asker.claim_inbox()] == ["finished"]


def test_finish_waits_for_unread_rework_even_while_finishing_other_tasks(pair):
    asker, worker, _ = pair
    redo = asker.send("first", to=worker.peer_id)["task_id"]
    other = asker.send("second", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    worker.update(redo, "completed", "draft")
    asker.claim_inbox()
    asker.send("redo the second half", task_id=redo)
    assert worker.finish_unreported([redo], "closing words") == []
    assert [m["task_id"] for m in worker.claim_inbox()] == [other]
    worker.finish_unreported([other], "closing words")
    assert [m["task_id"] for m in asker.claim_inbox()] == [other]
    assert [m["body"] for m in worker.claim_inbox()] == ["redo the second half"]
    assert worker.finish_unreported([redo], "corrected")[0]["text"] == "corrected"


def test_completed_refuses_unread_supplements_until_all_have_been_read(handoff):
    asker, worker, _ = handoff
    sent = asker.send("check Linux", to=worker.peer_id)
    task = sent["task_id"]
    worker.claim_inbox()
    for detail in ("also cover Windows", "also cover macOS"):
        sent = asker.send(detail, task_id=task, version=sent.get("version", ""))
    with pytest.raises(PeerError, match="2 unread"):
        worker.update(task, "completed", "Linux only")
    assert not asker.has_mail() and not asker.unchecked()
    assert worker.claim_inbox(limit=1)[0]["body"] == "also cover Windows"
    assert worker.finish_unreported([task], "two platforms") == []
    with pytest.raises(PeerError, match="1 unread"):
        worker.update(task, "completed", "still missing macOS")
    assert worker.claim_inbox()[0]["body"] == "also cover macOS"
    worker.update(task, "completed", "all three")
    assert [m["body"] for m in asker.claim_inbox()] == ["all three"]


@pytest.mark.parametrize("report", ["working", "completed"])
def test_resuming_in_project_releases_held_supplements_before_completion(handoff, report):
    asker, worker, _ = handoff
    sent = asker.send("check Linux", to=worker.peer_id)
    task = sent["task_id"]
    worker.claim_inbox()
    sent = asker.send("also cover Windows", task_id=task, version=sent.get("version", ""))
    asker.send("also cover macOS", task_id=task, version=sent.get("version", ""))
    worker.stop_unfinished([task], "interrupted")
    asker.claim_inbox()
    assert not worker.has_mail()
    if report == "completed":
        with pytest.raises(PeerError, match="2 unread"):
            worker.update(task, report, "Linux only")
        assert not asker.has_mail()
    else:
        worker.update(task, report, "resuming here")
        assert [m["state"] for m in asker.claim_inbox()] == ["working"]
    assert worker.has_mail() and not asker.unchecked()
    assert [m["body"] for m in worker.claim_inbox()] == ["also cover Windows", "also cover macOS"]
    assert not worker.has_mail()
    worker.finish_unreported([task], "all three")
    assert [m["body"] for m in asker.claim_inbox()] == ["all three"]


def test_reading_a_crossing_supplement_does_not_answer_an_open_question(pair):
    asker, worker, _ = pair
    task = asker.send("check the build", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    asker.send("also check Windows", task_id=task)
    worker.update(task, "input-required", "which project?")
    assert worker.claim_inbox()[0]["body"] == "also check Windows"
    assert worker.finish_unreported([task], "still waiting for the project name") == []
    assert [m["state"] for m in asker.claim_inbox()] == ["input-required"]


def test_mail_no_turn_took_in_goes_back_with_the_stop_and_waits_for_the_requester(pair):
    asker, worker, _ = pair
    mine = worker.send("tell me the port", to=asker.peer_id)["task_id"]
    asker.claim_inbox()
    asker.update(mine, "completed", "8080")
    task = asker.send("check Linux", to=worker.peer_id)["task_id"]
    # A reply to this session is nobody's work: put back by a stop, it is still due.
    assert worker.stop_unfinished([], "the user stopped it.", unread=[m["seq"] for m in worker.claim_inbox()]) == []
    assert [m["body"] for m in worker.claim_inbox()] == ["8080"]
    claimed = [m["seq"] for m in worker.claim_inbox()]
    [back] = worker.stop_unfinished([task], "the user stopped it.", unread=claimed)
    assert back["note"] == STOPPED and "1 unread message held" in back["text"]
    assert not worker.has_mail()  # the held request is not due
    asker.claim_inbox()
    asker.send("carry on", task_id=task)
    assert [m["body"] for m in worker.claim_inbox()] == ["check Linux", "carry on"]
    assert worker.finish_unreported([task], "Linux is fine")[0]["state"] == "completed"


def test_a_stop_after_a_question_holds_crossing_supplements_and_says_so(pair):
    asker, worker, _ = pair
    task = asker.send("check the build", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    worker.update(task, "input-required", "which project?")
    assert worker.stop_unfinished([task], "the user stopped it.") == []  # the question already says it waits
    asker.claim_inbox()
    asker.send("the first one", task_id=task)
    worker.claim_inbox()
    asker.send("also check Windows", task_id=task)
    worker.update(task, "input-required", "which branch?")
    [back] = worker.stop_unfinished([task], "the user stopped it.", "private closing words")
    assert (back["state"], back["note"]) == ("input-required", STOPPED)
    assert "1 unread" in back["text"] and "question" in back["text"] and "private" not in back["text"]
    assert not worker.has_mail()
    assert [m["body"] for m in asker.claim_inbox()][0] == "which branch?"
    asker.send("main", task_id=task)
    assert [m["body"] for m in worker.claim_inbox()] == ["also check Windows", "main"]


def test_a_follow_up_that_crosses_a_stop_is_not_taken_for_a_restart(pair):
    asker, worker, _ = pair
    task = asker.send("check Linux", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    worker.stop_unfinished([task], "the user stopped it.")
    told = asker.send("also cover Windows", task_id=task)
    assert told["sent"] is False and "the user stopped it" in told["next"]
    # Told once, in that answer: nothing started, and no second notice follows.
    assert not worker.has_mail() and not asker.has_mail()
    assert asker.tasks()[0]["state"] == "input-required"
    assert asker.send("also cover Windows", task_id=task)["state"] == "working"
    assert [m["body"] for m in worker.claim_inbox()] == ["also cover Windows"]


def test_reopening_a_conversation_goes_on_and_tells_how_the_work_had_ended(handoff, monkeypatch):
    asker, worker, clock = handoff
    sent = asker.send("check Linux", to=worker.peer_id)
    task = sent["task_id"]
    worker.claim_inbox()
    worker.leave()
    assert not asker.hear_stop(task, sent.get("version", ""))  # it is not known yet that the work ended
    pid = os.getpid() + 1
    again = PeerLink(asker.path, site="mac", clock=clock)
    with monkeypatch.context() as other_process:
        other_process.setattr(peer_link.os, "getpid", lambda: pid)
        again.join("session_b", "跑测试", workspace="/work/b")
    sent = asker.send("carry on", task_id=task, reopened=True, version=sent.get("version", ""))
    assert sent["state"] == "working" and "closed while it was working" in sent["had_stopped"]
    assert not asker.has_mail() and [m["body"] for m in again.claim_inbox()] == ["carry on"]
    # A stop that was already waiting to be read is told before any conversation is opened for it.
    again.stop_unfinished([task], "the user stopped it.")
    assert "the user stopped it" in asker.hear_stop(task, sent.get("version", ""))["next"]
    assert not asker.hear_stop(task, sent.get("version", ""))


def test_a_message_that_crosses_a_question_and_a_stop_is_told_both(pair):
    asker, worker, _ = pair
    task = asker.send("check the build", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    asker.send("also check Windows", task_id=task)
    worker.update(task, "input-required", "which branch?")
    worker.stop_unfinished([task], "the user stopped it.")
    told = asker.send("and macOS", task_id=task)["next"]
    assert told.index("which branch?") < told.index("the user stopped it")
    assert not asker.has_mail()
    asker.send("main, and macOS too", task_id=task)
    assert [m["body"] for m in worker.claim_inbox()] == ["also check Windows", "main, and macOS too"]


def test_a_stop_at_the_message_limit_does_not_invite_another_message(pair, monkeypatch):
    asker, worker, _ = pair
    monkeypatch.setattr(peer_link, "MAX_TASK_MESSAGES", 2)
    task = asker.send("check Linux", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    worker.stop_unfinished([task], "the user stopped it.")
    with pytest.raises(PeerError, match="reached 2 messages"):
        asker.send("go on", task_id=task)
    assert "the user stopped it" in asker.claim_inbox()[0]["body"]  # still told, with what can be done then


def test_a_result_after_an_unread_stop_can_still_be_sent_back(pair):
    asker, worker, _ = pair
    task = asker.send("check Linux", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    worker.stop_unfinished([task], "the user stopped it.")
    worker.update(task, "completed", "the user carried on here")
    assert asker.send("Windows is missing", task_id=task)["state"] == "working"
    assert [m["note"] for m in asker.claim_inbox()] == [""]  # the stop is history


def test_a_requester_from_before_held_mail_can_still_resume_the_work(pair):
    asker, worker, _ = pair
    task = asker.send("check Linux", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    asker.send("also cover Windows", task_id=task)
    worker.stop_unfinished([task], "interrupted")
    asker.claim_inbox()
    with asker._db(write=True) as db:  # what an earlier version writes to continue: it knows no held column
        row = db.execute("SELECT * FROM peer_tasks WHERE task_id=?", (task,)).fetchone()
        asker._post(db, row, worker.peer_id, "working", "carry on")
    assert [m["body"] for m in worker.claim_inbox()] == ["also cover Windows", "carry on"]
    assert worker.finish_unreported([task], "both")[0]["state"] == "completed"


def test_stop_committed_between_check_and_send(pair, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    asker, worker, _ = pair
    task = asker.send("first request", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    looked, proceed = threading.Event(), threading.Event()
    check_stop = asker.hear_stop

    def gate(*args):
        result = check_stop(*args)
        looked.set()
        assert proceed.wait(4)
        return result

    monkeypatch.setattr(asker, "hear_stop", gate)
    with ThreadPoolExecutor(1) as pool:
        sent = pool.submit(asker.send, "supplement", task_id=task)
        try:
            assert looked.wait(4)
            assert worker.stop_unfinished([task], "user stopped it")
        finally:
            proceed.set()
        result = sent.result(timeout=4)
    state = asker.tasks()[0]["state"]
    letters = [m["body"] for m in worker.claim_inbox()]
    assert (result.get("sent"), state, letters) == (False, "input-required", []), result


def test_what_is_known_of_an_outside_agent_survives_joining_again(pair):
    ppt, _, clock = pair
    worker = PeerLink(ppt.path, site="mac", clock=clock)
    worker.agent, worker.model = "cc", "opus"
    worker.join("agent_1", "修测试")
    worker.save_agent(session="s-1", process="42 darwin:1:2")
    worker.leave()
    # Also when the process that joins does not know about the agent.
    for link in (worker, PeerLink(ppt.path, site="mac", clock=clock)):
        link.join("agent_1", "ignored", workspace="/work/c")
        [known] = link.agents()
        assert (known["agent"], known["agent_session"], known["agent_process"]) == ("cc", "s-1", "42 darwin:1:2")
        assert (known["name"], known["workspace"]) == ("修测试", "/work/c")
    assert {p["name"]: p["agent"] for p in ppt.peers()} == {"修测试": "cc", "跑测试": ""}
    with pytest.raises(PeerError, match="not from here"):
        ppt.send("work", to="修测试", refuse_agent=lambda agent: f"{agent}: not from here")
    assert ppt.send("work", to="跑测试", refuse_agent=lambda agent: "no")["state"] == "submitted"
    link.save_agent(process="")
    assert [(a["agent_session"], a["agent_process"]) for a in link.agents()] == [("s-1", "")]
    link.leave()
    assert ppt.closed_target(to="修测试")["agent"] == "cc"
    clock.now += 60
    assert {p["name"]: p["agent"] for p in ppt.closed_peers()} == {"修测试": "cc", "跑测试": ""}


def test_a_mailbox_from_before_outside_agents_gets_their_columns(tmp_path):
    path = tmp_path / "peers.db"
    with sqlite3.connect(path) as db:
        db.executescript(peer_link.SCHEMA)  # the first version's tables
        db.execute("INSERT INTO peers VALUES ('mac:old', '旧对话', '/work/o', 1, 'closed', 1, 0)")
    db.close()
    link = PeerLink(path, site="mac")
    assert [(p["name"], p["agent"]) for p in link.closed_peers()] == [("旧对话", "")] and link.agents() == []
    link.join("old", "x")
    link.save_agent(session="s", process="1 t")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT agent, agent_session, agent_process FROM peers").fetchall() == [("", "s", "1 t")]
    db.close()


def test_leaving_unless_mail_is_due_leaves_nothing_behind(pair):
    ppt, tests, _ = pair
    ppt.send("Run the tests.", to="跑测试")
    assert tests.leave(unless_mail=True) is False and [p["name"] for p in ppt.peers()] == ["跑测试"]
    tests.claim_inbox()
    assert tests.leave(unless_mail=True) is True and ppt.peers() == []


def test_mail_of_one_task_can_be_claimed_before_older_mail_of_another(trio):
    first, second, worker = trio[:3]
    a = first.send("Task A", to=worker.name)["task_id"]
    worker.claim_inbox()
    b = second.send("Task B", to=worker.name)["task_id"]
    first.send("More on A", task_id=a)
    assert [m["body"] for m in worker.claim_inbox(task_id=a)] == ["More on A"]
    assert worker.instructions(a) == ["Task A", "More on A"] and worker.instructions(b) == []
    assert [m["body"] for m in worker.claim_inbox()] == ["Task B"]


def test_mail_left_unread_when_claimed_is_still_due_until_marked(pair):
    ppt, tests, _ = pair
    task_id = ppt.send("Run the tests.", to="跑测试")["task_id"]
    given = tests.claim_inbox(leave_unread=True)
    assert [t["state"] for t in ppt.tasks()] == ["working"] and tests.has_mail() and tests.instructions(task_id) == []
    assert tests.claim_inbox(leave_unread=True)[0]["seq"] == given[0]["seq"]
    tests.mark_read(given)
    assert not tests.has_mail() and tests.instructions(task_id) == ["Run the tests."]


def test_a_computer_renamed_by_its_network_keeps_its_sessions(tmp_path, monkeypatch):
    path = tmp_path / "peers.db"
    monkeypatch.setattr("socket.gethostname", lambda: "Desk.example.net")
    asker, worker = PeerLink(path), PeerLink(path)
    asker.join("personal", "个人对话")
    worker.join("work", "work")
    task = asker.send("do it", to="work")["task_id"]
    monkeypatch.setattr("socket.gethostname", lambda: "dhcp-17.campus")
    again = PeerLink(path)
    assert again.join("work", "work") == worker.peer_id == "desk:work" and again.has_mail()
    # A mailbox from before the name was kept goes on under the one last used in it.
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE mailbox")
    later = PeerLink(path)
    later.join("personal", "个人对话")
    assert later.update(task, "canceled", "not needed")["state"] == "canceled"


def saved(folder, text="hello"):
    """A conversation in a session folder, as a session saves it."""
    path = folder / "personal.json"
    SessionStore(path).save({"messages": [{"role": "user", "content": text}]})
    return path


def reported(asker, worker, text="do it"):
    task = asker.send(text, to=worker.name)["task_id"]
    worker.claim_inbox()
    worker.update(task, "completed", "done")
    return task


def test_the_same_conversation_name_in_two_session_folders_is_two_peers(tmp_path):
    path, first, second = tmp_path / "state/peers.db", saved(tmp_path / "sessions"), saved(tmp_path / "other")
    here, there, worker = (PeerLink(path) for _ in range(3))
    here.join("personal", "个人对话", path=first)
    here.leave()
    there.join("personal", "个人对话", path=second)
    worker.join("work", "work")
    assert here.site + ":personal" != there.peer_id
    task = reported(there, worker)
    here.join("personal", "个人对话", path=first)
    assert here.peer_id == f"{here.site}:personal" and not here.has_mail() and not here.tasks(first)
    with pytest.raises(PeerError):
        here.update(task, "accepted", "looks right")
    assert there.has_mail() and there.update(task, "accepted", "checked", version=there.unchecked()[0]["version"])["state"] == "accepted"
    # Reopened, each is who it was.
    ids = here.peer_id, there.peer_id
    assert (PeerLink(path).join("personal", "", path=first), PeerLink(path).join("personal", "", path=second)) == ids


@pytest.mark.parametrize("begun", [True, False])
def test_a_session_folder_out_of_reach_gives_its_conversation_to_nobody(tmp_path, begun):
    path, first = tmp_path / "peers.db", saved(tmp_path / "sessions")
    here, worker = PeerLink(path), PeerLink(path)
    mine = here.join("personal", "个人对话", path=first)
    worker.join("work", "work")
    task = reported(here, worker)
    here.leave()
    first.parent.rename(tmp_path / "unplugged")
    if begun:
        second = saved(tmp_path / "other")
    else:  # one from before conversations were journals
        second = tmp_path / "other/personal.json"
        second.parent.mkdir()
        second.write_text('{"messages": [{"role": "user", "content": "hello"}]}')
    there = PeerLink(path)
    assert there.join("personal", "个人对话", path=second) != mine and not there.has_mail()
    with pytest.raises(PeerError):
        there.update(task, "accepted", "not mine")
    (tmp_path / "unplugged").rename(first.parent)
    assert here.join("personal", "个人对话", path=first) == mine
    assert [m["task_id"] for m in here.claim_inbox()] == [task] and here.update(task, "accepted", "checked", version=here.unchecked()[0]["version"])


def test_a_conversation_closed_before_its_first_heartbeat_is_known_when_it_is_moved(tmp_path):
    path, first = tmp_path / "peers.db", tmp_path / "sessions/personal.json"
    link, worker = PeerLink(path), PeerLink(path)
    mine = link.join("personal", "个人对话", path=first)
    worker.join("work", "work")
    saved(first.parent)
    task = reported(link, worker)
    link.leave()
    first.parent.rename(tmp_path / "moved")
    again = PeerLink(path)
    assert again.join("personal", "个人对话", path=tmp_path / "moved/personal.json") == mine
    assert [m["task_id"] for m in again.claim_inbox()] == [task]


def test_a_conversation_takes_its_tasks_along_when_it_is_moved(tmp_path):
    path, first, version = tmp_path / "state/peers.db", tmp_path / "sessions/personal.json", "b" * 32
    link, worker = PeerLink(path), PeerLink(path)
    # It joins before it has begun, and is moved without having been opened again.
    mine = link.join("personal", "个人对话", path=first)
    worker.join("work", "work")
    saved(first.parent)
    link.heartbeat("idle")
    task = reported(link, worker)
    link.join(branch_scope(first, version), "个人对话", path=first)
    other = link.peer_id
    asked = reported(link, worker, "from another reply version")
    link.leave()

    def reopened(folder, at=path):
        """The main version's id there, after a check that both versions have their results."""
        for scope, of in ((branch_scope(folder / "personal.json", version), asked), ("personal", task)):
            link = PeerLink(at)
            link.join(scope, "个人对话", path=folder / "personal.json")
            assert link.has_mail() and [t["task_id"] for t in link.unchecked()] == [of]
            assert (link.peer_id == other) == (of == asked)
        return link.peer_id

    first.parent.rename(tmp_path / "moved")
    assert reopened(tmp_path / "moved") == mine
    # A copy is one of its own while the original is there, and so is what begins where it was.
    shutil.copytree(tmp_path / "moved", tmp_path / "copy")
    for folder in (tmp_path / "copy", first.parent):
        for scope in ("personal", branch_scope(folder / "personal.json", version)):
            another = PeerLink(path)
            assert another.join(scope, "个人对话", path=folder / "personal.json") not in {mine, other}
            assert not another.has_mail() and not another.unchecked()
    assert reopened(tmp_path / "moved") == mine
    # Moved with the mailbox, it needs nothing to be known by.
    (tmp_path / "all").mkdir()
    for name in ("state", "moved"):
        (tmp_path / name).rename(tmp_path / "all" / name)
    assert reopened(tmp_path / "all/moved", tmp_path / "all/state/peers.db") == mine


def as_an_earlier_build_kept_it(path):
    with sqlite3.connect(path) as db:
        db.executescript("CREATE TABLE earlier(folder TEXT NOT NULL, name TEXT NOT NULL, main TEXT UNIQUE NOT NULL, "
                         "PRIMARY KEY(folder, name)); INSERT INTO earlier SELECT folder, name, main FROM conversations; "
                         "DROP TABLE conversations; ALTER TABLE earlier RENAME TO conversations")


def test_a_mailbox_of_an_earlier_build_keeps_whose_everything_is(tmp_path):
    """Before a conversation was known by its first run, the table held where it is and its main version's id."""
    path, first, second, version = tmp_path / "peers.db", saved(tmp_path / "sessions"), saved(tmp_path / "other"), "b" * 32
    worker, results = PeerLink(path), {}
    worker.join("work", "work")
    for folder in (first, second):
        for scope in ("personal", branch_scope(folder, version)):
            link = PeerLink(path)
            link.join(scope, "个人对话", path=folder)
            results[link.peer_id] = folder, scope, reported(link, worker)
            link.leave()
    assert len(results) == 4
    as_an_earlier_build_kept_it(path)
    PeerLink(path)
    second.parent.rename(tmp_path / "moved")  # it is known by its first run from the upgrade on
    for peer_id, (folder, scope, task) in results.items():
        at = tmp_path / "moved/personal.json" if folder == second else folder
        link = PeerLink(path)
        assert link.join(scope if scope == "personal" else branch_scope(at, version), "", path=at) == peer_id
        assert [m["task_id"] for m in link.claim_inbox()] == [task]
        assert link.update(task, "accepted", "checked", version=link.unchecked()[0]["version"])["state"] == "accepted"
        link.leave()
    fresh = PeerLink(path)
    assert fresh.join("new", "new", path=tmp_path / "sessions/new.json") == f"{fresh.site}:new"


def test_a_conversation_an_earlier_build_adds_after_the_upgrade_sees_only_its_own(tmp_path):
    """That build was still open, and names neither the first run nor what its other versions' ids start with."""
    path, first, second, version = tmp_path / "peers.db", saved(tmp_path / "sessions"), saved(tmp_path / "other"), "b" * 32
    PeerLink(path)
    as_an_earlier_build_kept_it(path)
    here, worker = PeerLink(path), PeerLink(path)
    here.join("personal", "个人对话", path=first)
    worker.join("work", "work")
    item = WorkItems(path, thread=first).save(title="只属于这里", goal="g")["item_id"]
    task = here.send("do it", to="work", item_id=item)["task_id"]
    worker.claim_inbox()
    worker.update(task, "completed", "done")
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO conversations(folder, name, main) VALUES ('other', 'personal', ?)",
                   (conversation_scopes(second)[1] + "main",))
    theirs = WorkItems(path, thread=second)
    for scope in ("personal", branch_scope(second, version)):
        for _ in range(2):
            with sqlite3.connect(path) as db:
                db.row_factory = sqlite3.Row
                assert here.peer_id not in Conversation.find(db, second)  # also before it is opened here
            there = PeerLink(path)
            assert there.join(scope, "个人对话", path=second).startswith(f"{there.site}:{conversation_scopes(second)[1]}")
            assert not there.has_mail() and not there.unchecked()
            assert not [t for t in there.tasks(second) if t.get("personal")]
            view = theirs.overview(there.peer_id)
            assert not view["items"] and not view["tasks"]
            with pytest.raises(PeerError):
                there.update(task, "accepted", "not theirs")
            there.leave()
    assert here.has_mail() and here.update(task, "accepted", "checked", version=here.unchecked()[0]["version"])["state"] == "accepted"


def test_a_session_open_in_an_older_version_keeps_its_name_of_this_computer_until_it_has_closed(tmp_path):
    path, thread = tmp_path / "peers.db", saved(tmp_path / "sessions")
    # As a version from before the mailbox kept a name goes on: under the name the computer had when it was started.
    asker, worker = PeerLink(path, site="home-mac"), PeerLink(path, site="home-mac")
    asker.join("personal", "Lyra")
    worker.join("work", "work")
    task = asker.send("before", to="work")["task_id"]
    worker.claim_inbox()
    visitor = PeerLink(path, site="mac-dhcp")
    visitor.join("visitor", "visitor")
    visitor.leave()
    with sqlite3.connect(path) as db:
        db.executescript("DROP TABLE mailbox; DROP TABLE conversations")
        # The computer has just woken: they have not been heard from for hours.
        db.execute("UPDATE peers SET heartbeat_at=heartbeat_at-30000 WHERE status!='closed'")
    newer = PeerLink(path)
    assert newer.join("newer", "newer", path=thread.with_name("newer.json")) == "mac-dhcp:newer"
    for link in (asker, worker):
        link.heartbeat("idle")
    assert worker.update(task, "completed", "done")["state"] == "completed"
    later = asker.send("after", to="newer")["task_id"]
    newer.claim_inbox()
    newer.update(later, "completed", "done")
    assert {m["task_id"] for m in asker.claim_inbox()} == {task, later}
    asker.update(later, "accepted", "checked")
    for link in (asker, worker):
        link.leave()
    again = PeerLink(path)
    assert again.join("personal", "个人对话", path=thread) == "mac-dhcp:personal" and again.name == "Lyra"
    assert [t["task_id"] for t in again.unchecked()] == [task]
    assert {p["peer_id"] for p in again.closed_peers()} == {"mac-dhcp:work", "mac-dhcp:visitor"}
    assert again.update(task, "accepted", "checked")["state"] == "accepted"


def test_a_session_that_crashed_under_an_older_name_of_this_computer_is_brought_along(tmp_path):
    """Its process number says nothing once the computer was started again: another process may have it."""
    path = tmp_path / "peers.db"
    asker, worker = PeerLink(path, site="home-mac"), PeerLink(path)
    asker.join("personal", "Lyra")
    worker.join("work", "work")
    task = reported(asker, worker)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE mailbox SET site='kept'")
        db.execute("UPDATE peers SET heartbeat_at=heartbeat_at-90000 WHERE peer_id='home-mac:personal'")
    again = PeerLink(path)
    assert again.join("personal", "", path=saved(tmp_path / "sessions")) == "kept:personal"
    assert [m["task_id"] for m in again.claim_inbox()] == [task]


def test_a_mailbox_with_several_names_of_this_computer_goes_on_as_one(tmp_path, monkeypatch):
    path = tmp_path / "peers.db"
    results = []
    for when, name in enumerate(("home-mac", "mac-dhcp"), 1):
        asker, worker = (PeerLink(path, site=name, clock=lambda when=when: float(when)) for _ in range(2))
        asker.join("personal", f"Lyra {when}", conversation="personal")
        worker.join(f"work{when}", f"work{when}")
        results.append(reported(asker, worker))
        if when == 2:
            asker.claim_inbox()
        for link in (asker, worker):
            link.leave()
    # The last one opened need not be the one with something to settle.
    PeerLink(path, site="third-name", clock=lambda: 3.0).join("project", "project")
    with sqlite3.connect(path) as db:  # as it was before the name was kept
        db.executescript("DROP TABLE mailbox; DROP TABLE conversations")
    monkeypatch.setattr("socket.gethostname", lambda: "Renamed.local")
    link = PeerLink(path)
    assert link.join("personal", "个人对话", conversation="personal", path=saved(tmp_path / "sessions")) == "third-name:personal"
    assert link.name == "Lyra 2" and {p["peer_id"] for p in link.closed_peers()} >= {"third-name:work1", "third-name:work2"}
    assert {t["task_id"] for t in link.unchecked()} == set(results)
    assert [m["task_id"] for m in link.claim_inbox()] == results[:1] and not link.claim_inbox()  # what was read stays read
    for task in results:
        assert link.update(task, "accepted", "checked")["state"] == "accepted"
    assert not PeerLink(path).has_mail()
