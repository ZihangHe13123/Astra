"""Background runs as conversations of their own: the desktop's list, and one run's whole process.

Read-only, like the other views in this folder.
"""

from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path
from typing import Any

from agent.runtime.jobs.transcripts import GROUP_NAMES, about, group_of, job_folder, session_file
from agent.runtime.session_store import SessionStore
from agent.ui.activity import _clip, _connect

_SAVED = ("session.jsonl", "session.snapshot.json", "session.json")


def _saved(runs: Path) -> set[str]:
    try:
        with os.scandir(runs) as entries:
            return {entry.name for entry in entries
                    if entry.is_dir(follow_symlinks=False) and any((Path(entry.path) / name).is_file() for name in _SAVED)}
    except OSError:
        return set()


def _bytes(folder: Path) -> int:
    total = 0
    for path in folder.rglob("*"):
        try:
            total += path.lstat().st_size if not path.is_dir() else 0
        except OSError:
            continue
    return total


def _rows(home: Path, where: str = "", values: tuple = ()) -> list[Any]:
    db = _connect(Path(home) / "jobs" / "jobs.sqlite3")
    if db is None:
        return []
    with closing(db):
        return db.execute("SELECT runs.*, jobs.name AS job_name, jobs.state AS job_state FROM runs JOIN jobs "
                          f"ON jobs.id=runs.job_id WHERE runs.state NOT IN ('claimed','running') {where} "
                          "ORDER BY runs.created_at DESC, runs.id", values).fetchall()


def _run(home: Path, row: Any, spec: dict) -> dict[str, Any]:
    title = spec["name"] if spec.get("kind") == "followup" and not spec.get("assistance") else ""
    if spec.get("assistance"):
        title = str(about(home, row["id"]).get("title") or "")
    return {"id": row["id"], "time": row["created_at"], "state": row["state"], "quiet": "quiet" in row.keys() and bool(row["quiet"]),
            "title": _clip(title, 80), "summary": "" if spec.get("assistance") else _clip(row["output"] or row["detail"], 120)}


def background_runs(home: Path, *, sizes: bool = False) -> dict[str, Any]:
    """Every finished run whose process is saved, newest first, under the job it belongs to."""
    runs = Path(home) / "jobs" / "runs"
    saved = _saved(runs)
    groups: dict[str, dict[str, Any]] = {}
    for row in _rows(home) if saved else []:
        if row["id"] not in saved:
            continue
        spec = json.loads(row["spec"])
        key = group_of(row["job_id"], spec)
        group = groups.setdefault(key, {"id": key, "name": GROUP_NAMES.get(key, row["job_name"]), "runs": [],
                                        "removed": key not in GROUP_NAMES and row["job_state"] == "removed",
                                        **({"bytes": 0} if sizes else {})})
        if sizes:
            group["bytes"] += _bytes(runs / row["id"])
        group["runs"].append(_run(home, row, spec))
    return {"groups": list(groups.values())}


def run_details(home: Path, run_id: str) -> dict[str, Any]:
    """The run a saved process belongs to; also refuses one that is gone, or not finished."""
    path = session_file(home, run_id)
    rows = _rows(home, "AND runs.id=?", (run_id,))
    if not rows or not SessionStore(path).exists:
        raise ValueError("这次运行的过程已删除或没有保存。")
    row, spec = rows[0], json.loads(rows[0]["spec"])
    group = group_of(row["job_id"], spec)
    return {**_run(home, row, spec), "group": group, "name": GROUP_NAMES.get(group, row["job_name"]), "folder": job_folder(spec)}


def run_tools(store: SessionStore, shown: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The run's tool results, each placed after the message shown before it, as an opened conversation has them."""
    from agent.cli.history import history_tool_results

    messages = store.load(readonly=True).get("messages", [])
    places = {id(messages[int(message["id"].rsplit(":", 1)[1])]): message["id"] for message in shown
              if message["content"].strip() or message.get("reasoning_content")}
    return history_tool_results(messages, [], limit=max(1, len(messages)), shown=places, include_batches=True)
