"""The personal thread's work items: one entry per matter, with the live state of the tasks handed out for it."""

import asyncio
import json
import sqlite3

import pytest
from test_peer_link import Clock

from agent.runtime import work_items as ledger
from agent.runtime.peer_link import PeerError, PeerLink, incoming_prompt
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.work_items import register_work_items_tool
from agent.runtime.work_items import WorkItemError, WorkItems


@pytest.fixture
def desk(tmp_path):
    clock = Clock()
    thread, worker = (PeerLink(tmp_path / "peers.db", site="mac", clock=clock) for _ in range(2))
    thread.join("personal", "个人对话")
    worker.join("session_w", "修测试", workspace="/work/w", conversation="session_w")
    return WorkItems(thread.path, clock=clock), thread, worker, clock


def states(items, thread, item_id):
    [item] = [i for i in items.overview(thread.peer_id)["items"] if i["item_id"] == item_id]
    return [(t["state"], t["session_status"]) for t in item["tasks"]]


def test_an_item_follows_its_tasks_without_being_told(desk):
    items, thread, worker, clock = desk
    item_id = items.save(title="修好测试", goal="tests/unit 全部通过")["item_id"]
    task_id = thread.send("修两个测试", to="修测试", item_id=item_id)["task_id"]
    assert states(items, thread, item_id) == [("submitted", "idle")]
    worker.claim_inbox()
    worker.heartbeat("busy")
    assert states(items, thread, item_id) == [("working", "busy")]
    worker.stop_unfinished([task_id], "step limit")
    assert states(items, thread, item_id) == [("stopped", "busy")]
    assert "step limit" in thread.claim_inbox()[0]["body"]
    thread.send("继续", task_id=task_id)
    worker.claim_inbox()
    worker.update(task_id, "completed", "都过了")
    assert states(items, thread, item_id) == [("to-check", "busy")]
    # An unchecked result does not make the matter done.
    with pytest.raises(WorkItemError, match="to-check"):
        items.close(item_id, "done")
    thread.update(task_id, "accepted", "自己跑了一遍")
    worker.leave()
    assert states(items, thread, item_id) == [("accepted", "closed")]
    done = items.close(item_id, "done", "全部通过")
    assert (done["state"], done["progress"], done["tasks"][0]["review"]) == ("done", "全部通过", "自己跑了一遍")
    overview = items.overview(thread.peer_id)
    assert overview["items"] == [] and [i["item_id"] for i in overview["closed"]] == [item_id]


def test_changes_keep_the_rest_and_what_waits_for_the_user_comes_first(desk):
    items, thread, _, clock = desk
    first = items.save(title="产品手册", goal="第二版定稿", deliverables=["handbook-2.pdf"])["item_id"]
    clock.now += 1
    second = items.save(title="演示视频")["item_id"]
    clock.now += 1
    changed = items.save(first, waiting="要不要放价格？")
    assert (changed["goal"], changed["deliverables"], changed["waiting"]) == ("第二版定稿", ["handbook-2.pdf"], "要不要放价格？")
    clock.now += 1
    items.save(second, progress="剪了一半")
    assert [i["item_id"] for i in items.overview(thread.peer_id)["items"]] == [first, second]
    assert items.save(first, waiting="")["waiting"] == ""
    # A closed matter that comes up again is open again.
    items.close(second, "dropped")
    assert items.save(second, progress="又要做了")["state"] == "open"
    assert items.goals([first, second, ""]) == {first: "产品手册. 第二版定稿", second: "演示视频"}


def test_a_task_outside_any_item_is_still_listed_until_it_is_over(desk):
    items, thread, worker, _ = desk
    task_id = thread.send("查一下日志", to="修测试")["task_id"]
    assert [t["task_id"] for t in items.overview(thread.peer_id)["tasks"]] == [task_id]
    assert items.overview("mac:someone")["tasks"] == []
    worker.claim_inbox()
    worker.update(task_id, "completed", "没有异常")
    assert [t["state"] for t in items.overview(thread.peer_id)["tasks"]] == ["to-check"]
    thread.update(task_id, "accepted", "看过了")
    assert items.overview(thread.peer_id)["tasks"] == []


def test_the_list_refuses_what_it_cannot_keep(desk, monkeypatch):
    items, *_ = desk
    monkeypatch.setattr(ledger, "MAX_OPEN_ITEMS", 1)
    with pytest.raises(WorkItemError, match="needs a title"):
        items.save(goal="x")
    item_id = items.save(title="一件事")["item_id"]
    with pytest.raises(WorkItemError, match="Close the ones"):
        items.save(title="又一件")
    with pytest.raises(WorkItemError, match="No work item"):
        items.save("w-missing", progress="x")
    with pytest.raises(WorkItemError, match="Nothing to change"):
        items.save(item_id)
    with pytest.raises(WorkItemError, match="limited to"):
        items.save(item_id, progress="x" * (ledger.MAX_FIELD + 1))
    with pytest.raises(WorkItemError, match="outcome"):
        items.close(item_id, "finished")


def test_the_tool_leaves_out_empty_fields_and_reports_each_change(desk):
    items, thread, *_ = desk
    changes = []

    async def changed():
        changes.append(items.overview(thread.peer_id))

    async def run():
        tools = ToolRegistry()
        register_work_items_tool(tools, items, requester=lambda: thread.peer_id, changed=changed)
        call = tools.get("work_items").fn
        made = json.loads(await call(action="save", title="产品手册", goal="定稿", waiting="选一版"))
        kept = json.loads(await call(action="save", item_id=made["item_id"], title="", goal="", progress="改到第三版", deliverables=[]))
        assert (kept["title"], kept["goal"], kept["progress"], kept["waiting"]) == ("产品手册", "定稿", "改到第三版", "选一版")
        listed = json.loads(await call(action="list"))
        assert [i["item_id"] for i in listed["items"]] == [made["item_id"]] and len(changes) == 2
        with pytest.raises(ValueError, match="outcome"):
            await call(action="close", item_id=made["item_id"])
        with pytest.raises(ValueError, match="action"):
            await call(action="delete")
        assert len(changes) == 2
    asyncio.run(run())


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("outcome", ["accepted", "canceled"])
def test_a_result_at_or_above_the_message_limit_can_be_closed(desk, automatic, outcome):
    items, thread, worker, _ = desk
    item = items.save(title="audit")["item_id"]
    task = thread.send("initial", to=worker.peer_id, item_id=item)["task_id"]
    worker.claim_inbox()
    for i in range(9):
        worker.update(task, "input-required", f"question {i}")
        thread.claim_inbox()
        thread.send(f"answer {i}", task_id=task)
        worker.claim_inbox()
    if automatic:
        thread.send("detail at 20", task_id=task)
        worker.claim_inbox()
        assert worker.finish_unreported([task], "automatic result")[0]["state"] == "completed"
    else:
        worker.update(task, "completed", "twentieth message")
    thread.claim_inbox()
    worker.leave()
    assert states(items, thread, item) == [("to-check", "closed")]
    with sqlite3.connect(thread.path) as db:
        assert db.execute("SELECT messages FROM peer_tasks WHERE task_id=?", (task,)).fetchone()[0] == (21 if automatic else 20)
    errors = []
    for send in (lambda: thread.closed_target(task_id=task), lambda: thread.send("more", task_id=task)):
        with pytest.raises(PeerError, match="reached 20 messages") as refused:
            send()
        errors.append(str(refused.value))
    if outcome == "canceled":
        with pytest.raises(PeerError, match="reason"):
            thread.update(task, "canceled", " ")
    thread.update(task, outcome, "Checked the file." if outcome == "accepted" else "Missing tests.")
    assert not thread.unchecked()
    assert all("accepted" in error and "canceled" in error for error in errors)
    assert states(items, thread, item) == [(outcome, "closed")]
    if outcome == "canceled":
        worker.join("session_w", "修测试")
        assert [m["body"] for m in worker.claim_inbox()] == ["Missing tests."]
        retry = thread.send("retry", to=worker.peer_id, item_id=item)["task_id"]
        assert retry != task
        thread.update(retry, "canceled")
    assert items.close(item, "done" if outcome == "accepted" else "dropped")["state"] != "open"


def test_requester_can_withdraw_unfinished_work_at_the_limit(desk):
    items, thread, worker, _ = desk
    task = thread.send("start", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    for _ in range(19):
        worker.update(task, "working")
    with pytest.raises(PeerError, match="reached 20 messages"):
        worker.update(task, "working", "one more progress report")
    with pytest.raises(PeerError, match="no result"):
        thread.update(task, "accepted", "nothing to check")
    thread.update(task, "canceled", "Stop.")
    assert worker.claim_inbox()[0]["state"] == "canceled"
    assert items.overview(thread.peer_id)["tasks"] == []


@pytest.mark.parametrize("case", ["question", "interrupted", "never-started"])
def test_a_question_or_interruption_is_not_a_result(desk, case):
    items, thread, worker, _ = desk
    item = items.save(title="check")["item_id"]
    task = thread.send("work", to=worker.peer_id, item_id=item)["task_id"]
    if case == "never-started":
        worker.leave()
        thread.reclaim([task])
    else:
        worker.claim_inbox()
        if case == "question":
            worker.update(task, "input-required", "Which project?")
        else:
            worker.stop_unfinished([task], "cancelled")
    thread.claim_inbox()
    with pytest.raises(PeerError, match="no result to accept") as refused:
        thread.update(task, "accepted", "I read it.")
    assert "answer" in str(refused.value) and "continue" in str(refused.value) and "cancel" in str(refused.value)
    with pytest.raises(WorkItemError):
        items.close(item, "done")
    if case == "interrupted":
        worker.update(task, "completed", "Confirmed the tests had passed before the stop.")
        thread.update(task, "accepted", "read the test results")
        assert items.close(item, "done")["state"] == "done"


@pytest.mark.parametrize("outcome", ["done", "dropped"])
def test_a_closed_item_requires_save_before_new_work(desk, outcome):
    items, thread, worker, _ = desk
    item = items.save(title="closed item")["item_id"]
    items.close(item, outcome)
    with pytest.raises(ValueError, match="work_items.*save"):
        thread.send("should not start", to=worker.peer_id, item_id=item)
    assert not worker.has_mail() and not thread.tasks()
    items.save(item, progress="more to do")
    thread.send("new work", to=worker.peer_id, item_id=f" {item} ")
    assert states(items, thread, item) == [("submitted", "idle")]


@pytest.mark.parametrize("report", ["completed", "failed", "rejected", "input-required"])
def test_assignee_can_report_the_outcome_after_the_requesters_twentieth_message(desk, report):
    items, asker, worker, _ = desk
    item = items.save(title="platforms")["item_id"]
    task = asker.send("check", to=worker.peer_id, item_id=item)["task_id"]
    worker.claim_inbox()
    for _ in range(18):
        worker.update(task, "working")
    asker.claim_inbox()
    asker.send("also check Windows", task_id=task)
    assert [m["body"] for m in worker.claim_inbox()] == ["also check Windows"]
    with pytest.raises(PeerError, match="reached 20 messages"):
        worker.update(task, "working")
    for link in (asker, worker):
        with pytest.raises(PeerError, match="reached 20 messages"):
            link.send("no more messages", task_id=task)
    worker.update(task, report, "please confirm" if report == "input-required" else "final report")
    assert worker.finish_unreported([task], "ordinary closing words") == []
    heard = asker.claim_inbox()
    assert [m["state"] for m in heard] == [report]
    if report == "input-required":
        prompt = incoming_prompt(heard, asker.peer_id)
        assert "canceled" in prompt and "new task" in prompt and "answer a question with peer_send" not in prompt
        assert not asker.unchecked()
        with pytest.raises(PeerError, match="canceled.*new task"):
            asker.send("answer", task_id=task)
        asker.update(task, "canceled", "new task needed")
        assert asker.send("continue with my answer", to=worker.peer_id, item_id=item)["task_id"] != task
    elif report == "completed":
        assert asker.update(task, "accepted", "verified")["state"] == "accepted"


def test_a_task_says_which_outside_agent_does_it(desk):
    items, thread, _, clock = desk
    item_id = items.save(title="修好测试")["item_id"]
    agent = PeerLink(thread.path, site="mac", clock=clock)
    agent.agent = "cc"
    agent.join("agent_1", "外部")
    for name in ("修测试", "外部"):
        thread.send("修测试", to=name, item_id=item_id)
    assert {t["with"]: t["agent"] for t in items.get(item_id)["tasks"]} == {"修测试": "", "外部": "cc"}


def test_each_personal_thread_keeps_its_own_items(tmp_path):
    path, first, second = tmp_path / "peers.db", tmp_path / "sessions/personal.json", tmp_path / "other/personal.json"
    for file in (first, second):
        file.parent.mkdir()
    here, there = PeerLink(path), PeerLink(path)
    # The list as it was before an item said whose it is.
    with sqlite3.connect(path) as db:
        db.executescript(ledger.SCHEMA.replace(",\n    owner TEXT NOT NULL DEFAULT 'personal'", ""))
        db.execute("INSERT INTO work_items(item_id, title, state, created_at, updated_at) VALUES ('w-old', '旧事项', 'open', 1, 1)")
    here.join("personal", "个人对话", path=first)
    there.join("personal", "个人对话", path=second)
    mine, theirs = WorkItems(path, thread=first), WorkItems(path, thread=second)
    new = theirs.save(title="另一处的事项", waiting="选一个")["item_id"]
    assert [i["item_id"] for i in mine.overview(here.peer_id)["items"]] == ["w-old"]
    assert [i["item_id"] for i in theirs.overview(there.peer_id)["items"]] == [new]
    for change in (lambda: mine.get(new), lambda: mine.save(new, progress="改"), lambda: mine.close(new, "done"),
                   lambda: mine.task_destination(new), lambda: theirs.save("w-old", waiting="")):
        with pytest.raises(WorkItemError, match="No work item"):
            change()
    theirs.close(new, "dropped")
    assert not mine.overview(here.peer_id)["closed"] and mine.close("w-old", "done")["state"] == "done"


def test_a_task_goes_only_to_an_item_of_the_thread_that_gives_it(tmp_path):
    path, first, second = tmp_path / "peers.db", tmp_path / "sessions/personal.json", tmp_path / "other/personal.json"
    here, there, worker = (PeerLink(path) for _ in range(3))
    here.join("personal", "个人对话", path=first)
    there.join("personal", "个人对话", path=second)
    worker.join("work", "work")
    mine, theirs = WorkItems(path, thread=first), WorkItems(path, thread=second)
    item = mine.save(title="我的事项", goal="我的目标")["item_id"]
    # The mailbox itself refuses, whoever forgot to ask first.
    with pytest.raises(WorkItemError, match="No work item"):
        there.send("挂到别人的事项下", to="work", item_id=item)
    assert not worker.has_mail() and theirs.goals([item]) == {} and mine.goals([item])
    own = here.send("自己的活", to="work", item_id=item)["task_id"]
    # A link made before the mailbox looked: the item goes on without it, and its thread still sees the task.
    stray = there.send("旧的活", to="work")["task_id"]
    with sqlite3.connect(path) as db:
        db.execute("UPDATE peer_tasks SET item_id=? WHERE task_id=?", (item, stray))
    assert [t["task_id"] for t in mine.get(item)["tasks"]] == [own] and not mine.overview(here.peer_id)["tasks"]
    assert [t["task_id"] for t in theirs.overview(there.peer_id)["tasks"]] == [stray]
    here.update(own, "canceled", "不做了", version=here.tasks()[0]["version"])
    assert mine.close(item, "done")["state"] == "done"


def ended(items, clock, count):
    """That many items, each closed a day after the one before it. Returns their ids, the last one closed first."""
    ids = []
    for number in range(count):
        ids.insert(0, items.save(title=f"第 {number + 1} 件", deliverables=[f"/work/{number + 1}.md"])["item_id"])
        items.close(ids[0], "done")
        clock.now += 86_400
    return ids


def test_what_ended_longer_ago_is_counted_and_can_be_read(desk, monkeypatch):
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Shanghai")
    items, thread, _, clock = desk
    ids = ended(items, clock, ledger.RECENT_CLOSED)
    assert items.overview(thread.peer_id)["earlier"] == 0
    ids = ended(items, clock, 3) + ids
    overview = items.overview(thread.peer_id)
    assert [i["item_id"] for i in overview["closed"]] == ids[:ledger.RECENT_CLOSED] and overview["earlier"] == 3
    days = [i["closed_on"] for i in overview["closed"]]
    assert days == sorted(set(days), reverse=True), "each says the day it ended"
    whole = items.closed(limit=50)
    assert ([i["item_id"] for i in whole["closed"]], whole["earlier"]) == (ids, 0)
    # One taken up again is open, not among them, and says no day it ended.
    assert "closed_on" not in items.save(ids[-1], progress="又提起来了")
    overview = items.overview(thread.peer_id)
    assert overview["earlier"] == 2 and [i["item_id"] for i in overview["items"]] == [ids[-1]]


def test_items_ended_at_one_moment_are_neither_skipped_nor_repeated(desk):
    items, _, _, clock = desk
    ids = {items.save(title=f"第 {number} 件")["item_id"] for number in range(7)}
    for item_id in ids:
        items.close(item_id, "dropped")
    seen, page = [], items.closed(limit=3)
    while True:
        seen += [i["item_id"] for i in page["closed"]][1 if seen else 0:]
        if not page["earlier"]:
            break
        page = items.closed(seen[-1], limit=3)
    assert len(seen) == 7 and set(seen) == ids


def test_the_tool_says_how_to_go_further_back(desk):
    items, thread, _, clock = desk
    ids = ended(items, clock, 25)
    current = items.save(title="还在做")["item_id"]

    async def changed():
        raise AssertionError("listing changes nothing")

    async def run():
        tools = ToolRegistry()
        register_work_items_tool(tools, items, requester=lambda: thread.peer_id, changed=changed)
        call = tools.get("work_items").fn
        page = json.loads(await call(action="list"))
        assert [i["item_id"] for i in page["items"]] == [current]
        seen = [i["item_id"] for i in page["closed"]]
        while "note" in page:
            assert seen[-1] in page["note"] and str(25 - len(seen)) in page["note"]
            page = json.loads(await call(action="list", item_id=seen[-1]))
            assert page["closed"][0]["item_id"] == seen[-1]
            seen += [i["item_id"] for i in page["closed"][1:]]
        assert seen == ids
        # An open item's id is no place in the past: the list is what it always was.
        assert [i["item_id"] for i in json.loads(await call(action="list", item_id=current))["items"]] == [current]
        with pytest.raises(ValueError, match="No work item"):
            await call(action="list", item_id="w-nothing")
    asyncio.run(run())


def test_a_reader_only_reads(desk):
    items, _, _, clock = desk
    ended(items, clock, 2)
    reader = WorkItems(items.path, clock=clock, read_only=True)
    assert len(reader.closed()["closed"]) == 2
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        reader.save(title="新事项")
