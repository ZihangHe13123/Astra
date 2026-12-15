"""Wait for the backend's final session save before inspecting persisted messages."""

import sqlite3
import time
from contextlib import closing
from pathlib import Path

from agent.runtime.task_store import TERMINAL_TASK_STATUSES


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
