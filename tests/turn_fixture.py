"""Backend turn persistence and restart fixtures."""

import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

from agent.runtime.process_identity import journal_owner
from agent.runtime.task_store import TERMINAL_TASK_STATUSES


def simulate_backend_exit(path: Path) -> None:
    """Give in-process crash fixtures the owner stamp of a process that actually exited."""
    prior = subprocess.check_output(
        [sys.executable, "-c", "from agent.runtime.process_identity import journal_owner; print(journal_owner())"],
        cwd=Path(__file__).resolve().parents[1], text=True, timeout=15,
    ).rstrip("\r\n")
    with closing(sqlite3.connect(path)) as db, db:
        for table in ("task_runs", "team_agents"):
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (table,)).fetchone():
                db.execute(f"UPDATE {table} SET owner_process=? WHERE owner_process=?", (prior, journal_owner()))


def wait_for_completed_task(seen, wait_for, task_id):
    """The backend sends done before its final save and task_status afterwards."""
    def matches(event):
        return event.get("type") == "task_status" and event["task"]["id"] == task_id

    # An earlier wait (e.g. for a late approval rejection) may already have consumed this status.
    event = next((event for event in seen if matches(event)), None) or wait_for(matches)
    assert event["task"]["status"] == "completed", (task_id, event["task"]["status"])


def wait_for_stored_turn(task_db: Path, source: str, session_id: str, text: str, *, timeout: float = 15) -> None:
    """Terminal and channel fixtures see the reply but have no task event stream."""
    deadline = time.monotonic() + timeout
    with closing(sqlite3.connect(f"{task_db.as_uri()}?mode=ro", uri=True)) as db:
        while True:
            row = db.execute(
                "SELECT status FROM task_runs WHERE source = ? AND session_id = ? AND input_text = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (source, session_id, text),
            ).fetchone()
            status = row[0] if row else None
            if status in TERMINAL_TASK_STATUSES:
                assert status == "completed", f"{source} turn {text!r} ended with {status}"
                return
            assert time.monotonic() < deadline, f"{source} turn {text!r} did not finish, last status={status}"
            time.sleep(0.02)
