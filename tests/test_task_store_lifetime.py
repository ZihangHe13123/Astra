"""Task journal ownership through live WAL writes, checkpoint, and process loss."""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
import multiprocessing
from pathlib import Path
import shutil
import sqlite3
from unittest.mock import patch

import pytest

from turn_fixture import simulate_backend_exit
from agent.runtime.task_store import TaskStore


@pytest.mark.parametrize("interrupted", [False, True])
def test_idle_keeper_allows_checkpoint_and_flushes_last_writes_on_exit(tmp_path, interrupted):
    path = tmp_path / "tasks #1.db"
    wal = path.with_name(path.name + "-wal")
    store = TaskStore(path)
    with pytest.raises(RuntimeError, match="stop fixture") if interrupted else nullcontext():
        with store.keep_open():
            with ThreadPoolExecutor(1) as worker:
                run = worker.submit(store.start_run, "request", "fixture").result()
            assert wal.stat().st_size > 0
            with closing(sqlite3.connect(path, timeout=0)) as reader:
                assert reader.execute("SELECT status FROM task_runs").fetchone() == ("running",)
                assert reader.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
            store.finish_run(run["id"], "completed")
            assert wal.stat().st_size > 0
            if interrupted:
                raise RuntimeError("stop fixture")

    assert not wal.exists() or wal.stat().st_size == 0
    main_file = tmp_path / "main-only.db"
    shutil.copyfile(path, main_file)
    with closing(sqlite3.connect(main_file.as_uri() + "?mode=ro&immutable=1", uri=True)) as copy:
        assert copy.execute("SELECT status FROM task_runs").fetchall() == [("completed",)]
        assert copy.execute("PRAGMA quick_check").fetchone() == ("ok",)


def test_cannot_arm_keeper_without_existing_journal_but_business_errors_still_propagate(tmp_path):
    path = tmp_path / "tasks.db"
    other = tmp_path / "existing.db"
    store = TaskStore(path)
    path.rename(other)
    with store.keep_open():
        assert not path.exists()
        other.rename(path)
        run = store.start_run("req", "fixture")
        with pytest.raises(KeyError, match="Unknown task"):
            store.append_event("missing", "x", "fixture", {})
        task = store.get_task(run["id"])
        assert task is not None and task["status"] == "running"


def test_keeper_preserves_timeout_rollback_and_idempotent_retry(tmp_path):
    path = tmp_path / "tasks.db"
    store = TaskStore(path, busy_timeout_ms=50)
    with store.keep_open(), closing(sqlite3.connect(path)) as inspector:
        run_id = store.start_run("request", "fixture")["id"]
        inspector.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError) as busy:
            store.append_event(run_id, "once", "fixture", {})
        assert busy.value.sqlite_errorcode & 0xff == sqlite3.SQLITE_BUSY
        inspector.rollback()
        seq, = inspector.execute("SELECT last_event_seq FROM task_runs").fetchone()
        inspector.execute("""CREATE TRIGGER stop_sequence BEFORE UPDATE OF last_event_seq ON task_runs
                             BEGIN SELECT RAISE(ABORT, 'stop after insert'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="stop after insert"):
            store.append_event(run_id, "once", "fixture", {})
        assert inspector.execute("SELECT COUNT(*) FROM task_events WHERE event_key='once'").fetchone() == (0,)
        assert inspector.execute("SELECT last_event_seq FROM task_runs").fetchone() == (seq,)
        inspector.execute("DROP TRIGGER stop_sequence")
        assert store.append_event(run_id, "once", "fixture", {}) == seq + 1
        assert store.append_event(run_id, "once", "fixture", {}) == seq + 1


def _contender(path, run_id, channel):
    with channel:
        store = TaskStore(path)
        with store.keep_open():
            channel.send("ready")
            assert channel.recv() == "claim"
            claim = store.claim_tool(run_id, "write_file", {"path": "fixture"}, "write", invocation_id="call")
            channel.send((claim.action, claim.step_id))
            command = channel.recv()
            if command == "interrupt_write":
                # The claim is committed. Stop a later independent write before its COMMIT.
                with store._connection() as db:
                    db.execute("UPDATE task_runs SET input_text='uncommitted' WHERE id=?", (run_id,))
                    channel.send("write pending")
                    channel.recv()
            else:
                assert command == "close"


def test_two_processes_claim_once_and_recover_after_last_keeper_dies(tmp_path):
    path = tmp_path / "tasks.db"
    run_id = TaskStore(path).start_run("request", "fixture", session_id="scope")["id"]
    ctx = multiprocessing.get_context("spawn")
    workers = []
    try:
        for _ in range(2):
            parent, child = ctx.Pipe()
            process = ctx.Process(target=_contender, args=(path, run_id, child))
            process.start()
            child.close()
            workers.append((process, parent))
            # keep_open deliberately falls back on a busy database. Finish the
            # zero-timeout WAL attachment before the next worker initializes.
            assert parent.poll(15) and parent.recv() == "ready"
        # Both workers are still live and compete for the same invocation.
        for _, parent in workers:
            parent.send("claim")
        claims = []
        for _, parent in workers:
            assert parent.poll(15)
            claims.append(parent.recv())
        assert sorted(action for action, _ in claims) == ["execute", "uncertain"]
        assert claims[0][1] == claims[1][1]
        winner = next(i for i, (action, _) in enumerate(claims) if action == "execute")
        other, channel = workers[1 - winner]
        channel.send("close")
        other.join(10)
        assert other.exitcode == 0
        last, channel = workers[winner]
        channel.send("interrupt_write")
        assert channel.poll(15) and channel.recv() == "write pending"
        assert Path(str(path) + "-wal").stat().st_size > 0
        last.kill()
        last.join(10)
        assert last.exitcode not in (0, None)
    finally:
        for process, parent in workers:
            if process.is_alive():
                process.kill()
            process.join(10)
            parent.close()

    simulate_backend_exit(path)
    recovered = TaskStore(path)
    with recovered.keep_open():
        assert recovered.recover_interrupted(session_id="scope") == 1
        task = recovered.get_task(run_id)
        assert task is not None
        assert task["input_text"] == "fixture"
        assert task["status"] == "interrupted"
        assert [(s["id"], s["status"]) for s in task["steps"]] == [(claims[0][1], "unknown")]
        retry = recovered.claim_tool(run_id, "write_file", {"path": "fixture"}, "write", invocation_id="call")
        assert (retry.action, retry.step_id) == ("uncertain", claims[0][1])


@contextmanager
def _sqlite_default(level, *, observe_claim=False):
    open_connection = sqlite3.connect

    def connect(*args, **kwargs):
        db = open_connection(*args, **kwargs)
        db.execute(f"PRAGMA synchronous={level}")
        if observe_claim:
            # Capture the effective mode inside the transaction that actually grants execution.
            db.execute("""CREATE TEMP TRIGGER observe_claim AFTER INSERT ON main.steps WHEN NEW.kind='tool' BEGIN
                              INSERT INTO claim_sync SELECT NEW.id, synchronous FROM pragma_synchronous;
                          END""")
        return db

    with patch.object(sqlite3, "connect", connect):
        yield


def _claim_from_writer(path, run_id, level):
    with _sqlite_default(level, observe_claim=True):
        return TaskStore(path).claim_tool(run_id, "write_file", {}, "write", invocation_id="call")


@pytest.mark.parametrize(("keeper_level", "writer_level", "expected"), [
    ("NORMAL", "NORMAL", 2), ("FULL", "FULL", 2),
    ("FULL", "NORMAL", 2), ("NORMAL", "FULL", 2),
    ("FULL", "EXTRA", 3), ("FULL", "OFF", 2),
])
def test_tool_claim_syncs_on_its_writer_with_an_independent_keeper(tmp_path, keeper_level, writer_level, expected):
    path = tmp_path / "tasks.db"
    store = TaskStore(path)
    run_id = store.start_run("request", "fixture", session_id="scope")["id"]
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE claim_sync(step_id TEXT, level INTEGER)")
    with _sqlite_default(keeper_level), store.keep_open():
        with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as worker:
            claim = worker.submit(_claim_from_writer, path, run_id, writer_level).result(timeout=15)
        assert claim.action == "execute"
        assert Path(str(path) + "-wal").stat().st_size > 0
        with closing(sqlite3.connect(path)) as reader:
            assert reader.execute("SELECT step_id, level FROM claim_sync").fetchall() == [(claim.step_id, expected)]

    simulate_backend_exit(path)
    assert store.recover_interrupted(session_id="scope") == 1
    retry = store.claim_tool(run_id, "write_file", {}, "write", invocation_id="call")
    assert (retry.action, retry.step_id) == ("uncertain", claim.step_id)


def test_claim_propagates_durability_setup_failure_and_closes_connection(tmp_path):
    path = tmp_path / "tasks.db"
    store = TaskStore(path)
    run_id = store.start_run("request", "fixture")["id"]

    def deny_sync_change(action, name, argument, _database, _trigger):
        if action == sqlite3.SQLITE_PRAGMA and name == "synchronous" and argument is not None:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    opened = []
    open_connection = sqlite3.connect

    def connect(*args, **kwargs):
        db = open_connection(*args, **kwargs)
        db.execute("PRAGMA synchronous=NORMAL")
        db.set_authorizer(deny_sync_change)
        opened.append(db)
        return db

    with patch.object(sqlite3, "connect", connect):
        with pytest.raises(sqlite3.DatabaseError) as denied:
            store.claim_tool(run_id, "write_file", {}, "write", invocation_id="call")
    assert denied.value.sqlite_errorcode == sqlite3.SQLITE_AUTH
    assert opened
    for db in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")
    assert store.tool_step_names(run_id) == []
