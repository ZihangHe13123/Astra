import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from scripts import migrate_legacy_astra_state as migration


@pytest.fixture
def legacy_recall(tmp_path, monkeypatch):
    from agent.runtime.session_recall import SessionRecall

    legacy, astra = tmp_path / "legacy", tmp_path / "astra"
    legacy.mkdir()
    astra.mkdir()
    monkeypatch.setattr(migration, "LEGACY_DIR", legacy)
    monkeypatch.setattr(migration, "ASTRA_DIR", astra)
    source, target = legacy / "sessions.db", astra / "sessions.db"
    with closing(SessionRecall(source)) as archive:
        archive.init_db()
        session = archive.create_session()
        archive.log_message(session, "user", "synthetic legacy conversation")
        archive.close_session(session)
    return source, target


@pytest.mark.parametrize("empty_target", [False, True])
def test_recall_backup_interruption_retries_once_without_publishing_partial_data(legacy_recall, monkeypatch, empty_target):
    from agent.runtime.session_recall import SessionRecall

    source, target = legacy_recall
    if empty_target:
        target.touch()  # an interrupted first migration by an older version
    connect = sqlite3.connect

    class Interrupted(sqlite3.Connection):
        def backup(self, destination):
            def interrupt(status, remaining, total):
                assert 0 < remaining < total
                raise RuntimeError("stopped after one page")
            super().backup(destination, pages=1, progress=interrupt)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda path, **kw: connect(
            path, factory=Interrupted if path == source else sqlite3.Connection, **kw))
        with pytest.raises(RuntimeError, match="stopped after one page"):
            migration.migrate()
    assert target.exists() == empty_target
    assert not list(target.parent.glob(".sessions.db.*.tmp*"))
    assert "copied" in migration.migrate()[-1]
    assert "messages +0" in migration.migrate()[-1]
    for path in (source, target):
        with closing(SessionRecall(path)) as archive:
            archive.init_db()
            assert len(archive.browse()) == 1
        with closing(connect(path)) as db:
            assert db.execute("SELECT content FROM messages").fetchall() == [("synthetic legacy conversation",)]


@pytest.mark.parametrize("pages", [1, 128])
def test_recall_recovers_after_a_hard_exit_during_publication(legacy_recall, pages):
    source, target = legacy_recall
    with closing(sqlite3.connect(source)) as db, db:
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute("CREATE TABLE padding AS SELECT zeroblob(?) AS payload", (160 * page_size,))
    target.touch()
    # Exiting without closing SQLite leaves its actual rollback files in place.
    # A small cache also exercises writes that reached the database before exit.
    interrupted = subprocess.run([sys.executable, "-I", "-c", """
import os, sqlite3, sys
src, dst = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
dst.execute("PRAGMA cache_size=4")
dst.execute("PRAGMA locking_mode=EXCLUSIVE")
def stop(status, remaining, total):
    if remaining and total - remaining == int(sys.argv[3]):
        os._exit(57)
src.backup(dst, pages=1, progress=stop)
""", str(source), str(target), str(pages)], timeout=30)
    assert interrupted.returncode == 57
    assert "copied" in migration.migrate()[-1]
    assert "messages +0" in migration.migrate()[-1]
    for path in (source, target):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT content FROM messages").fetchall() == [("synthetic legacy conversation",)]
            assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_empty_recall_target_keeps_unrecognized_recovery_files(legacy_recall, suffix):
    _, target = legacy_recall
    target.touch()
    sidecar = target.with_name(target.name + suffix)
    sidecar.write_bytes(b"unknown recovery data")
    with pytest.raises(RuntimeError, match="recovery files"):
        migration.migrate()
    assert target.stat().st_size == 0
    assert sidecar.read_bytes() == b"unknown recovery data"


def test_recall_backup_rejects_incomplete_copy_before_publication(legacy_recall, monkeypatch):
    source, target = legacy_recall
    connect = sqlite3.connect

    class ShortCopy(sqlite3.Connection):
        def backup(self, destination):
            super().backup(destination)
            destination.execute("DELETE FROM messages")
            destination.commit()

    monkeypatch.setattr(sqlite3, "connect", lambda path, **kw: connect(
        path, factory=ShortCopy if path == source else sqlite3.Connection, **kw))
    with pytest.raises(RuntimeError, match="row count"):
        migration.migrate()
    assert not target.exists() and not list(target.parent.glob(".sessions.db.*.tmp*"))


def test_existing_incompatible_recall_target_is_preserved_and_never_reports_an_empty_merge(legacy_recall):
    source, target = legacy_recall
    with closing(sqlite3.connect(target)) as db, db:
        db.execute("CREATE TABLE local_data (name TEXT)")
        db.execute("INSERT INTO local_data VALUES ('keep')")
    with pytest.raises(RuntimeError, match="sessions.db"):
        migration.migrate()
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT * FROM local_data").fetchall() == [("keep",)]
    with closing(sqlite3.connect(source)) as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (1,)


@pytest.mark.parametrize("empty_target", [False, True])
def test_recall_migration_does_not_overwrite_a_target_populated_during_backup(legacy_recall, monkeypatch, empty_target):
    from agent.runtime.session_recall import SessionRecall

    source, target = legacy_recall
    if empty_target:
        target.touch()
    publish = migration._publish_recall

    def create_first(*args):
        with closing(SessionRecall(target)) as archive:
            archive.init_db()
            archive.log_message(archive.create_session(), "user", "new local conversation")
        publish(*args)

    with monkeypatch.context() as patch:
        patch.setattr(migration, "_publish_recall", create_first)
        with pytest.raises((FileExistsError, RuntimeError)):
            migration.migrate()
    assert not list(target.parent.glob(".sessions.db.*.tmp*"))
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT content FROM messages").fetchall() == [("new local conversation",)]
    assert "messages +1" in migration.migrate()[-1]
    assert "messages +0" in migration.migrate()[-1]
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT content FROM messages ORDER BY id").fetchall() == [
            ("new local conversation",), ("synthetic legacy conversation",)]
    with closing(sqlite3.connect(source)) as db:
        assert db.execute("SELECT content FROM messages").fetchall() == [("synthetic legacy conversation",)]


def test_empty_recall_target_stays_locked_through_publication(legacy_recall, monkeypatch):
    _, target = legacy_recall
    target.touch()
    connect, replace = sqlite3.connect, migration.os.replace
    competing = []

    def compete():
        with closing(connect(target, timeout=0)) as writer:
            try:
                writer.execute("CREATE TABLE local_write(value TEXT)")
            except sqlite3.OperationalError as error:
                assert "locked" in str(error)
                competing.append("blocked")
            else:
                competing.append("committed")

    class ConcurrentBackup(sqlite3.Connection):
        def backup(self, destination):
            if destination.execute("PRAGMA database_list").fetchone()[2] == str(target.resolve()):
                compete()
            super().backup(destination)

    def publish(src, dst):
        if dst == target:
            compete()
        replace(src, dst)

    monkeypatch.setattr(migration.os, "replace", publish)
    monkeypatch.setattr(sqlite3, "connect", lambda path, **kw: connect(path, factory=ConcurrentBackup, **kw))
    migration.migrate()
    assert competing == ["blocked"]
    with closing(connect(target, timeout=0)) as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (1,)
        db.execute("CREATE TABLE local_write(value TEXT)")


def _create_legacy_task_schema(path, *, case_id: str, task_id: str = "") -> None:
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        db.executescript(
            """
            CREATE TABLE cases (
                id TEXT PRIMARY KEY,
                goal TEXT NOT NULL
            );
            CREATE TABLE case_sessions (
                case_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                PRIMARY KEY(case_id, session_id)
            );
            CREATE TABLE task_runs (
                id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL UNIQUE,
                case_id TEXT NOT NULL DEFAULT ''
            );
            """
        )
        db.execute("INSERT INTO cases(id, goal) VALUES (?, ?)", (case_id, f"goal-{case_id}"))
        db.execute(
            "INSERT INTO case_sessions(case_id, session_id) VALUES (?, ?)",
            (case_id, f"session-{case_id}"),
        )
        if task_id:
            db.execute(
                "INSERT INTO task_runs(id, request_id, case_id) VALUES (?, ?, ?)",
                (task_id, f"request-{task_id}", case_id),
            )


def test_legacy_state_merge_is_idempotent_and_current_values_win(tmp_path, monkeypatch):
    legacy = tmp_path / ".agent_system"
    astra = tmp_path / ".astra"
    legacy.mkdir()
    astra.mkdir()
    (legacy / "settings.json").write_text(
        json.dumps({
            "model": "legacy",
            "nested": {"legacy_only": 1, "shared": "legacy"},
        }),
        encoding="utf-8",
    )
    (astra / "settings.json").write_text(
        json.dumps({
            "model": "current",
            "nested": {"shared": "current"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(migration, "LEGACY_DIR", legacy)
    monkeypatch.setattr(migration, "ASTRA_DIR", astra)

    migration.migrate()
    first = json.loads((astra / "settings.json").read_text(encoding="utf-8"))
    migration.migrate()
    second = json.loads((astra / "settings.json").read_text(encoding="utf-8"))

    assert first == second
    assert first == {
        "model": "current",
        "nested": {"legacy_only": 1, "shared": "current"},
    }


def test_existing_task_database_preserves_current_cases_without_importing_legacy_cases(
    tmp_path, monkeypatch
):
    legacy = tmp_path / ".agent_system"
    astra = tmp_path / ".astra"
    legacy.mkdir()
    astra.mkdir()
    _create_legacy_task_schema(legacy / "tasks.db", case_id="legacy-case")
    _create_legacy_task_schema(astra / "tasks.db", case_id="current-case")
    monkeypatch.setattr(migration, "LEGACY_DIR", legacy)
    monkeypatch.setattr(migration, "ASTRA_DIR", astra)

    migration.migrate()

    with sqlite3.connect(astra / "tasks.db") as db:
        case_ids = {row[0] for row in db.execute("SELECT id FROM cases")}
        session_case_ids = {
            row[0] for row in db.execute("SELECT case_id FROM case_sessions")
        }
    assert case_ids == {"current-case"}
    assert session_case_ids == {"current-case"}


def test_first_task_database_migration_keeps_tasks_without_case_tables(tmp_path, monkeypatch):
    legacy = tmp_path / ".agent_system"
    astra = tmp_path / ".astra"
    legacy.mkdir()
    astra.mkdir()
    _create_legacy_task_schema(
        legacy / "tasks.db",
        case_id="legacy-case",
        task_id="legacy-task",
    )
    monkeypatch.setattr(migration, "LEGACY_DIR", legacy)
    monkeypatch.setattr(migration, "ASTRA_DIR", astra)

    migration.migrate()

    with sqlite3.connect(astra / "tasks.db") as db:
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        task_columns = {
            row[1] for row in db.execute("PRAGMA table_info(task_runs)")
        }
        task_rows = set(db.execute("SELECT id, case_id FROM task_runs"))
    assert "cases" not in tables
    assert "case_sessions" not in tables
    assert "case_id" in task_columns
    assert task_rows == {("legacy-task", "legacy-case")}
    assert list(astra.glob(".tasks.db.*.tmp*")) == []


def test_first_task_database_cleanup_failure_is_retryable(tmp_path, monkeypatch):
    legacy = tmp_path / ".agent_system"
    astra = tmp_path / ".astra"
    legacy.mkdir()
    astra.mkdir()
    _create_legacy_task_schema(
        legacy / "tasks.db",
        case_id="legacy-case",
        task_id="legacy-task",
    )
    monkeypatch.setattr(migration, "LEGACY_DIR", legacy)
    monkeypatch.setattr(migration, "ASTRA_DIR", astra)
    table_exists = migration._table_exists

    def fail_before_second_drop(conn, table, schema="main"):
        if table == "cases":
            raise RuntimeError("injected cleanup failure")
        return table_exists(conn, table, schema)

    monkeypatch.setattr(migration, "_table_exists", fail_before_second_drop)

    with pytest.raises(RuntimeError, match="injected cleanup failure"):
        migration.migrate()

    assert not (astra / "tasks.db").exists()
    assert list(astra.glob(".tasks.db.*.tmp*")) == []
    monkeypatch.setattr(migration, "_table_exists", table_exists)

    migration.migrate()

    with sqlite3.connect(astra / "tasks.db") as db:
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        task_ids = {row[0] for row in db.execute("SELECT id FROM task_runs")}
    assert "cases" not in tables
    assert "case_sessions" not in tables
    assert task_ids == {"legacy-task"}
    assert list(astra.glob(".tasks.db.*.tmp*")) == []


@pytest.mark.parametrize("fail_cleanup", [False, True])
def test_copied_database_connections_close_before_publish_or_cleanup(
    tmp_path, monkeypatch, fail_cleanup
):
    legacy = tmp_path / "legacy"
    astra = tmp_path / "astra"
    legacy.mkdir()
    _create_legacy_task_schema(legacy / "tasks.db", case_id="old")
    monkeypatch.setattr(migration, "LEGACY_DIR", legacy)
    monkeypatch.setattr(migration, "ASTRA_DIR", astra)
    connections = []
    connect = sqlite3.connect

    def track_connection(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(migration.sqlite3, "connect", track_connection)
    if fail_cleanup:
        def fail(*args, **kwargs):
            raise RuntimeError("cleanup failed")
        monkeypatch.setattr(migration, "_table_exists", fail)
        with pytest.raises(RuntimeError, match="cleanup failed"):
            migration._merge_database("tasks.db", (), drop_after_copy=("cases",))
    else:
        migration._merge_database("tasks.db", (), drop_after_copy=("cases",))

    assert len(connections) == 2
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")
    assert list(astra.glob(".tasks.db.*.tmp*")) == []
