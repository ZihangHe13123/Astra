"""Lyra's read-only Today page, over real job, mailbox and work-item stores."""
import json
import sqlite3
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from agent.runtime.jobs.store import JobStore, NO_UPDATE
from agent.runtime.peer_link import PeerLink
from agent.runtime.work_items import WorkItems
from agent.ui.queries import query


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setenv("ASTRA_HOME", str(root))
    monkeypatch.setenv("ASTRA_PEER_DB", str(root / "test-peers.db"))
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Shanghai")
    return root


def page(**params):
    value = query({"method": "today", "params": params})
    assert isinstance(value, dict)
    return value


def detail(task, **params):
    value = query({"method": "today_task", "params": {"task_id": task, **params}})
    assert isinstance(value, dict)
    return value


def test_empty_day_and_invalid_inputs_are_read_only(home):
    assert page()["rows"] == []
    assert not home.exists()
    for args in ({"period": "never"}, {"before": [0]}, {"before": ["nan", "x"]}):
        with pytest.raises(ValueError):
            page(**args)
    with pytest.raises(ValueError):
        detail("missing")
    assert not home.exists()


def test_runs_are_distinct_without_transcripts_and_reading_never_delivers(home):
    store = JobStore(home)
    now = time.time()
    job = store.add(name="新闻", prompt="private prompt", original_request="每天", workdir=home.parent,
                    calendar={"time": "08:00", "tz": "Asia/Shanghai"}, notify="on_change", targets=["weixin"], now=now)
    ids = []
    for state in ("completed", "quiet", "unknown", "running"):
        store.request_run(job["id"])
        run = store.claim_due(now=now)
        assert run is not None
        ids.append(run["id"])
        if state == "running":
            store.start(run["id"])
        elif state == "unknown":
            store.finish(run["id"], state, detail="interrupted")
        else:
            store.finish(run["id"], "completed", output=NO_UPDATE if state == "quiet" else "new result", quiet=state == "quiet")
            store.deliver_pending()
    store.mark_push(ids[0], "weixin", "failed", detail="offline")
    result = page()
    assert "private prompt" not in json.dumps(result)
    by_id = {row["id"]: row for row in result["rows"]}
    assert len(by_id) == len(result["rows"]) == 4
    assert by_id[ids[0]]["delivery"] == "failed" and by_id[ids[0]]["summary"] == "new result"
    assert by_id[ids[1]]["quiet"]
    assert by_id[ids[2]]["state"] == "unknown" and by_id[ids[2]]["delivery"] == "pending"
    assert by_id[ids[3]]["state"] == "running"
    assert store.deliver_pending() == 1
    assert all(row["read_at"] is None for row in store.inbox())


@pytest.mark.parametrize("read_only", [True, False])
def test_codex_access_is_visible_without_exposing_private_session_or_consuming_the_report(home, read_only):
    path = home / "test-peers.db"
    manager, worker = PeerLink(path), PeerLink(path)
    manager.join("personal", "Lyra")
    worker.agent, worker.agent_read_only = "codex", read_only
    worker.join("codex_test", "codex", workspace=str(home / "copy"))
    worker.save_agent(session="private-thread")
    task = manager.send("Review", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    worker.update(task, "completed", "Done")
    worker.leave()
    items = WorkItems(path).overview(manager.peer_id)
    for row in (items["tasks"][0], page()["rows"][0], detail(task)):
        assert row["agent"] == "codex" and row["read_only"] is read_only
        assert "private-thread" not in json.dumps(row)
    assert manager.has_mail()


def test_reports_keep_their_own_identity_across_rework_and_acceptance(home):
    yesterday = datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(days=1)
    now = yesterday.timestamp()
    path = home / "test-peers.db"
    manager, worker, other = (PeerLink(path, clock=lambda: now) for _ in range(3))
    manager.join("personal", "个人对话")
    worker.agent = "cc"
    worker.join("cc_copy", "cc", workspace="/Users/fixture/private")
    other.join("other", "另一个项目")
    items = WorkItems(path)
    item = items.save(title="课件", goal="保留引用", waiting="选主题")["item_id"]
    task = manager.send("做一份讲义", to="cc", item_id=item)["task_id"]
    worker.claim_inbox()
    worker.update(task, "completed", "报告一")
    now = time.time()
    worker.heartbeat("idle")
    first = page()["rows"][0]
    assert first["state"] == "to-check" and first["id"] == task
    one = first["delivery_id"]
    assert manager.has_mail()
    assert manager.claim_inbox()[0]["message_id"] == one
    manager.send("补引用", task_id=task)
    worker.claim_inbox()
    assert not detail(task)["report"] and not detail(task)["delivery_id"]
    assert detail(task, delivery_id=one)["state"] == "returned"
    worker.update(task, "completed", "报告二 /Users/fixture/private/report.pdf token=do-not-show")
    manager.claim_inbox()
    manager.update(task, "accepted", "核对了引用")
    items.close(item, "done")
    foreign = other.send("foreign project", to="cc")["task_id"]
    with pytest.raises(ValueError):
        detail(foreign)
    assert [row["id"] for row in page()["rows"]] == [task]
    latest = detail(task)
    assert latest["delivery_id"] != one and latest["state"] == "accepted"
    assert latest["workspace"] == "/Users/fixture/private" and latest["review"] == "核对了引用"
    assert "do-not-show" not in str(latest)
    previous = page(period="yesterday")["rows"][0]
    assert previous["delivery_id"] == one and previous["state"] == "returned"
    assert detail(task, delivery_id=one)["report"] == "报告一"
    assert not detail(task, delivery_id=one)["review"]
    with pytest.raises(ValueError):
        detail(task, delivery_id="invented")


def test_quiet_checks_hidden_material_and_source_errors(home):
    store = JobStore(home)
    now = time.time()
    job = store.add(name="notice", prompt="x", original_request="x", kind="reminder", workdir=home.parent, next_at=now + 5, now=now)
    store.request_run(job["id"])
    run = store.claim_due(now=now)
    assert run is not None
    store.finish(run["id"], "completed", output="private notes")
    with sqlite3.connect(home / "jobs/jobs.sqlite3") as db:
        db.execute("UPDATE runs SET spec=?", (json.dumps({"kind": "followup", "assistance": True, "name": "secret"}),))
    assert page()["rows"] == []
    with sqlite3.connect(home / "jobs/jobs.sqlite3") as db:
        db.execute("INSERT INTO personal_receipts(run_id,written) VALUES (?,?)", (run["id"], now))
    (home / "test-peers.db").write_bytes(b"unreadable store")
    result = page()
    assert result["errors"] == ["tasks"] and result["rows"][0]["id"] == run["id"]
    assert "private notes" not in str(result) and "secret" not in str(result)
    assert result["rows"][0]["unread"]
    with sqlite3.connect(home / "jobs/jobs.sqlite3") as db:
        assert db.execute("SELECT read_at FROM personal_receipts").fetchone()[0] is None


def test_cursor_across_stores_time_zone_and_day_change(home):
    local = datetime.now(ZoneInfo("Asia/Shanghai")).replace(hour=0, minute=0, second=0, microsecond=0)
    at = local.timestamp()
    store = JobStore(home)
    plan = store.add(name="读报", prompt="x", original_request="x", workdir=home.parent, now=at,
                     calendar={"time": "08:00", "tz": "Asia/Shanghai"}, notify="on_change", targets=[])
    runs = []
    for offset in [-15 * 86400, -1, *([0] * 53)]:
        store.request_run(plan["id"])
        run = store.claim_due(now=at)
        assert run is not None
        store.finish(run["id"], "completed", output=str(offset), now=at + offset)
        runs.append(run["id"])
    path = home / "test-peers.db"
    manager, worker = (PeerLink(path, clock=lambda: at) for _ in range(2))
    manager.join("personal", "个人对话")
    worker.join("project", "project")
    closed = manager.send("已验收", to="project")["task_id"]
    worker.claim_inbox()
    worker.update(closed, "completed", "报告")
    manager.claim_inbox()
    manager.update(closed, "accepted", "核对过")
    live = manager.send("处理中", to="project")["task_id"]
    first = page()
    assert first["rows"][0]["id"] == live
    assert first["rows"][1]["id"] == closed and first["rows"][1]["stamp"].endswith("00:00")
    assert first["next"]
    second = page(before=first["next"])
    assert not second["next"]
    assert [r["id"] for r in (first["rows"] + second["rows"])] == [live, closed, *sorted(runs[2:], reverse=True)]
    assert [r["id"] for r in page(period="yesterday")["rows"]] == [runs[1]]
    assert [r["id"] for r in page(period="earlier")["rows"]] == [runs[0]]
    assert page(before=[*first["next"][:2], "2000-01-01"]) == first


def test_task_scope_progress_and_interruption(home):
    from agent.cli.sessions import session_path
    from agent.runtime.conversation_branches import branch_scope
    path = home / "test-peers.db"
    manager, worker = PeerLink(path), PeerLink(path)
    branch = "b" * 32
    manager.join(branch_scope(session_path("personal"), branch), "分支")
    worker_branch = "c" * 32
    worker.join(branch_scope(session_path("project"), worker_branch), "project", status="busy", conversation="project")
    task = manager.send("整理材料", to="project")["task_id"]
    worker.claim_inbox()
    worker.update(task, "working", "第一章完成")
    # The main version sees it too, as work that goes on in the other one.
    assert page()["rows"][0]["other_version"] and detail(task)["other_version"]
    assert page(branch=branch)["rows"][0]["state"] == "working" and "other_version" not in detail(task, branch=branch)
    progress = detail(task, branch=branch)
    assert progress["report"] == "第一章完成" and progress["session_status"] == "busy"
    assert (progress["session"], progress["session_branch"]) == ("project", worker_branch)
    assert not progress["delivery_id"]
    worker.leave()
    assert page(branch=branch)["rows"][0]["session_status"] == "closed"
    assert manager.reclaim([task])
    assert page(branch=branch)["rows"][0]["state"] == "stopped"
    assert detail(task, branch=branch)["state"] == "stopped"


def test_work_given_out_in_another_reply_version_stays_in_view(home):
    from agent.cli.sessions import session_path
    from agent.runtime.conversation_branches import branch_scope
    path = home / "test-peers.db"
    before, worker, other = (PeerLink(path) for _ in range(3))
    # Whose a task is follows from the ids. A name is whatever the thread was first called.
    before.join("personal", "你好", conversation="personal", path=session_path("personal"))
    worker.join("project", "project", conversation="project")
    other.join("other", "个人对话", conversation="other")
    thread = session_path("personal")
    items = WorkItems(path, thread=thread)
    item = items.save(title="课件")["item_id"]
    checked, waiting, loose = (before.send(text, to="project", item_id=of)["task_id"]
                               for text, of in (("讲义", item), ("习题", item), ("查日志", "")))
    foreign = [other.send("别人的活", to="project")["task_id"]]
    for task in (checked, waiting, loose):
        worker.claim_inbox()
        worker.update(task, "completed", "报告")
    before.update(checked, "accepted", "看过", version=detail(checked)["version"])
    before.leave()
    # The person had a reply written again: the thread goes on under a peer id of its own.
    branch = "b" * 32
    now = PeerLink(path)
    now.join(branch_scope(session_path("personal"), branch), "个人对话", conversation="personal", path=session_path("personal"))

    rows = {row["id"]: row for row in page(branch=branch)["rows"]}
    assert set(rows) == {checked, waiting, loose}
    assert detail(waiting, branch=branch)["report"] == detail(checked, branch=branch)["report"] == "报告"
    # A personal thread kept in another folder or on another computer is someone else's, though it goes by the same names.
    saved = home / "other sessions/personal.json"
    elsewhere, main, away = PeerLink(path), PeerLink(path), PeerLink(path, site="another-computer")
    elsewhere.join(branch_scope(saved, branch), "个人对话", conversation="personal", path=saved)
    main.join("personal", "个人对话", conversation="personal", path=saved)
    away.join("personal", "个人对话", conversation="personal")
    theirs = WorkItems(path, thread=saved)
    kept = theirs.save(title="别处的事项", waiting="别处的提醒")["item_id"]
    foreign += [link.send("别处的活", to="project", item_id=of)["task_id"]
                for link, of in ((elsewhere, ""), (main, ""), (main, kept), (away, ""))]
    assert {row["id"] for row in page(branch=branch)["rows"]} == {row["id"] for row in page()["rows"]} == {checked, waiting, loose}
    assert [i["item_id"] for i in items.overview(now.peer_id)["items"]] == [item]
    assert [i["item_id"] for i in theirs.overview(main.peer_id)["items"]] == [kept]
    for task in foreign:
        with pytest.raises(ValueError):
            detail(task, branch=branch)
    with sqlite3.connect(path) as db:  # an old link to an item of the other thread tells nothing about it
        db.execute("UPDATE peer_tasks SET item_id=? WHERE task_id=?", (kept, loose))
    assert (detail(loose, branch=branch)["item"], detail(loose, branch=branch)["goal"]) == ("", "")
    assert loose in {task["task_id"] for task in items.overview(now.peer_id)["tasks"]}
    assert {task["task_id"]: task.get("personal", False) for task in worker.tasks(thread) if task["state"] == "submitted"} == dict.fromkeys(foreign, False)
    given = now.send("新的活", to="project")["task_id"]
    assert [task["task_id"] for task in worker.tasks(thread) if task.get("personal")] == [given]
    now.update(given, "canceled", "不做了", version=detail(given, branch=branch)["version"])
    # What is still open says that it waits in the other version; a settled result has nothing to wait for.
    assert [bool(rows[task].get("other_version")) for task in (checked, waiting, loose)] == [False, True, True]
    assert detail(waiting, branch=branch)["other_version"] and "other_version" not in detail(waiting)
    # The list beside the conversation, which the counts come from, names the same open tasks.
    overview = items.overview(now.peer_id)
    listed = overview["tasks"] + overview["items"][0]["tasks"]
    assert {task["task_id"]: bool(task.get("other_version")) for task in listed} == {checked: False, waiting: True, loose: True}
    assert not any(row.get("other_version") for row in page()["rows"])


def test_ended_items_are_read_in_another_process_without_making_or_changing_anything(home):
    def ask(limit):
        value = query({"method": "closed_items", "params": {"limit": limit}})
        assert isinstance(value, dict)
        return value

    assert ask(5) == {"closed": [], "earlier": 0} and not home.exists()
    link = PeerLink(home / "test-peers.db")
    from agent.cli.sessions import session_path
    items = WorkItems(link.path, thread=session_path("personal"))
    ids = [items.save(title=f"第 {number} 件", deliverables=["/work/报告.md"])["item_id"] for number in range(3)]
    for item_id in ids:
        items.close(item_id, "done", "写好了")
    items.save(title="还在做")
    page = ask(2)
    assert page["earlier"] == 1 and len(page["closed"]) == 2
    assert [i["item_id"] for i in ask(10)["closed"]] == ids[::-1]
    assert page["closed"][0]["deliverables"] == ["/work/报告.md"] and page["closed"][0]["progress"] == "写好了"
    ended = datetime.fromtimestamp(page["closed"][0]["updated_at"], ZoneInfo("Asia/Shanghai"))
    assert page["closed"][0]["closed_on"] == f"{ended:%Y-%m-%d}"
    for limit in (None, 0, -1, True, "5", 10_000):
        with pytest.raises(ValueError):
            ask(limit)
