import asyncio
from types import SimpleNamespace

import pytest

from agent.runtime.tools.delegate import (
    DelegateConcurrencyGate,
    DelegateMailbox,
    DelegateMailboxStore,
)
from tests.descriptor_probe import collection_paused, descriptors_open_on, requires_descriptor_listing


class FakeManager:
    def __init__(self):
        self.processes = {}

    def get(self, process_id):
        try:
            return self.processes[process_id]
        except KeyError as exc:
            raise ValueError("unknown process") from exc

    @staticmethod
    def status(process):
        return "running" if process.task is not None and not process.task.done() else "completed"


def test_delegate_completion_survives_mailbox_recreation_and_delivers_once(tmp_path):
    async def scenario():
        manager = FakeManager()
        store = DelegateMailboxStore(tmp_path / "tasks.db")
        mailbox = DelegateMailbox(manager, store)

        async def finish():
            return {"worker_status": "completed", "result": "durable evidence"}

        process = SimpleNamespace(
            task_id="owner-1",
            process_id="process-1",
            label="inspect durable state",
            metadata={"session_transcript_path": "transcript.jsonl"},
            task=asyncio.create_task(finish()),
        )
        manager.processes[process.process_id] = process
        mailbox.track(process, session_id="session-1")
        await process.task
        await asyncio.sleep(0)

        restarted = DelegateMailbox(manager, DelegateMailboxStore(tmp_path / "tasks.db"))
        delivered = restarted.drain_for("new-owner", "session-1")
        assert len(delivered) == 1
        assert "durable evidence" in delivered[0]
        assert "transcript.jsonl" in delivered[0]

        restarted_again = DelegateMailbox(manager, DelegateMailboxStore(tmp_path / "tasks.db"))
        assert restarted_again.drain_for("new-owner", "session-1") == []

    asyncio.run(scenario())


@requires_descriptor_listing
def test_mailbox_store_releases_the_database_after_every_operation(tmp_path):
    # A long-lived host keeps one store for days, so each operation must release the database itself.
    path = tmp_path / "tasks.db"
    with collection_paused():
        store = DelegateMailboxStore(path)
        for index in range(3):
            store.upsert("owner-1", {"process_id": f"process-{index}", "session_id": "session-1", "status": "completed"})
        store.mark_delivered("owner-1", "process-0")
        delivered = {row["process_id"]: row["delivered"] for row in store.rows()}
        held_while_stored = descriptors_open_on(path)
        store.delete_owner("owner-1")
        remaining = store.rows()
        held_after_delete = descriptors_open_on(path)

    assert delivered == {"process-0": True, "process-1": False, "process-2": False}
    assert remaining == []
    assert (held_while_stored, held_after_delete) == (0, 0)


def test_shared_mailbox_recovers_only_a_dead_writer_in_the_same_namespace_and_branch(tmp_path, monkeypatch):
    from agent.runtime import process_identity
    from agent.runtime.conversation_branches import branch_scope
    from agent.runtime.task_store import TaskStore
    from agent.runtime.tools.delegate import register_delegate_tools
    from agent.runtime.tools.registry import ToolRegistry

    tasks = TaskStore(tmp_path / "tasks.db")
    store = DelegateMailboxStore(tasks.path)
    path = tmp_path / "shared.json"
    other = tmp_path / "minimal" / path.name
    branch = branch_scope(path, "1" * 32)
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "original")
    for key, source, scope in (("work", path, path.stem), ("other", other, path.stem), ("branch", path, branch)):
        owner = tasks.start_run("owner-" + key, "survey", session_id=scope, session_path=source)
        tasks.finish_run(owner["id"], "completed")
        store.upsert(owner["id"], {"process_id": key, "goal": key, "session_id": scope, "status": "running"})
    before = store.rows()
    mailbox = register_delegate_tools(ToolRegistry(), task_store=tasks)
    assert store.rows() == before

    def deliver(label, scope=path.stem):
        current = tasks.start_run(label, "check", session_id=scope, session_path=path)
        return mailbox.drain_for(current["id"], scope)

    assert deliver("same-process") == []
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "")
    assert deliver("unknown") == [] and store.rows() == before
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "reused")
    [lost] = deliver("new-process")
    assert "Process: work" in lost and "Status: interrupted" in lost
    [receipt] = [r for r in store.rows() if r["delivered"]]
    assert receipt["process_id"] == "work" and receipt["status"] == receipt["payload"]["worker_status"] == "interrupted"
    assert deliver("again") == []
    [separate] = deliver("alternate", branch)
    assert "Process: branch" in separate and "Status: interrupted" in separate
    assert {r["process_id"] for r in store.rows() if not r["delivered"]} == {"other"}


@pytest.mark.parametrize("field,key", [("saved_prefix", "session"), ("reply_ref", "session_key")])
def test_old_delegate_reports_respect_the_checkpoint_path_across_same_named_sessions(tmp_path, field, key):
    from agent.runtime.session_identity import session_key
    from agent.runtime.task_store import TaskStore
    from agent.runtime.tools.delegate import register_delegate_tools
    from agent.runtime.tools.registry import ToolRegistry

    tasks = TaskStore(tmp_path / "tasks.db")
    store = DelegateMailboxStore(tasks.path)
    first = tmp_path / "first" / "shared.json"
    other = tmp_path / "other" / first.name
    owner = tasks.start_run("owner", "survey", session_id=first.stem)
    tasks.checkpoint(owner["id"], {field: {key: session_key(first)}})
    tasks.finish_run(owner["id"], "completed")
    store.upsert(owner["id"], {"process_id": "old", "session_id": first.stem, "status": "completed",
                               "payload": {"result": "original-only"}})
    assert store.has_pending_report(first.stem, str(first))
    assert not store.has_pending_report(other.stem, str(other))
    for path in (other, first):
        mailbox = register_delegate_tools(ToolRegistry(), task_store=tasks)
        current = tasks.start_run(str(path), "check", session_id=path.stem, session_path=path)
        reports = mailbox.drain_for(current["id"], path.stem)
        if path == other:
            assert not reports and not store.rows()[0]["delivered"]
        else:
            assert len(reports) == 1 and "original-only" in reports[0] and store.rows()[0]["delivered"]
    assert not store.has_pending_report(first.stem, str(first))


def test_delegate_concurrency_gate_preserves_capacity_for_another_owner():
    async def scenario():
        gate = DelegateConcurrencyGate(global_limit=3, owner_limit=2)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2
        entered = []
        release = asyncio.Event()

        async def run(owner, label):
            await gate.acquire(owner, deadline)
            entered.append(label)
            await release.wait()
            gate.release(owner)

        first = asyncio.create_task(run("owner-a", "a1"))
        second = asyncio.create_task(run("owner-a", "a2"))
        blocked = asyncio.create_task(run("owner-a", "a3"))
        await asyncio.sleep(0.02)
        other = asyncio.create_task(run("owner-b", "b1"))
        await asyncio.sleep(0.02)

        assert set(entered) == {"a1", "a2", "b1"}
        assert not blocked.done()
        release.set()
        await asyncio.gather(first, second, blocked, other)
        assert entered[-1] == "a3"

    asyncio.run(scenario())


@pytest.mark.parametrize("handoff", ["resume", "unblock", "verify"])
@pytest.mark.parametrize("legacy", [False, True])
def test_reassigning_a_run_keeps_the_writer_of_its_unfinished_notice(tmp_path, monkeypatch, handoff, legacy):
    import sqlite3

    from agent.runtime import process_identity
    from agent.runtime.task_store import TaskStore
    from agent.runtime.tools.delegate import register_delegate_tools
    from agent.runtime.tools.registry import ToolRegistry

    path = tmp_path / "handoff.json"
    options = {"session_id": path.stem, "session_path": path}
    tasks = TaskStore(tmp_path / "tasks.db")
    store = DelegateMailboxStore(tasks.path)
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "before")
    owner = tasks.start_run("owner", "original", **options)["id"]
    store.upsert(owner, {"process_id": "worker", "session_id": path.stem, "status": "running"})
    if legacy:
        with sqlite3.connect(tasks.path) as db:
            db.execute("UPDATE delegate_notifications SET payload_json='{}'")
    monkeypatch.setattr(process_identity, "_live_start_token", lambda pid: "after")
    if handoff == "resume":
        assert tasks.recover_interrupted() == 1
        tasks.prepare_resume(owner)
    elif handoff == "unblock":
        tasks.block_run(owner, "waiting")
        tasks.unblock_run(owner)
    else:
        tasks.finish_run(owner, "completed")
        tasks.verify_completion(owner, passed=False)
    assert not tasks.recover_interrupted()
    assert store.has_pending_report(path.stem, str(path))
    mailbox = register_delegate_tools(ToolRegistry(), task_store=tasks)
    [receipt] = mailbox.drain_for(owner, path.stem)
    assert "Status: interrupted" in receipt and "Process: worker" in receipt
    assert not store.has_pending_report(path.stem, str(path))
    tasks.finish_run(owner, "completed")
    current = tasks.start_run("later", "unrelated", **options)
    assert not mailbox.drain_for(current["id"], path.stem)


def test_unidentified_legacy_running_notice_is_not_acknowledged_as_interrupted(tmp_path):
    import sqlite3

    from agent.runtime.task_store import TaskStore
    from agent.runtime.tools.delegate import register_delegate_tools
    from agent.runtime.tools.registry import ToolRegistry

    tasks = TaskStore(tmp_path / "tasks.db")
    owner = tasks.start_run("owner", "assign", session_id="shared")["id"]
    store = DelegateMailboxStore(tasks.path)
    store.upsert(owner, {"process_id": "legacy", "session_id": "shared", "status": "running"})
    with sqlite3.connect(tasks.path) as db:
        db.execute("UPDATE task_runs SET owner_process='' WHERE id=?", (owner,))
        db.execute("UPDATE delegate_notifications SET payload_json='{}'")
    before = store.rows()
    current = tasks.start_run("next", "check", session_id="shared")["id"]
    mailbox = register_delegate_tools(ToolRegistry(), task_store=tasks)
    assert mailbox.drain_for(current, "shared") == []
    assert store.rows() == before
