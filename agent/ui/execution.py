"""Read a bounded, display-only timeline for the attempts already selected by the mailbox."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import BinaryIO

from agent.runtime.external_progress import CATEGORIES, MAX_CALLS, PHASE, filename

RECENT = 20
_MAX_LINE = 2048
_MAX_BYTES = 8 * 1024 * 1024


def _step(event: dict) -> tuple[int | str, dict] | None:
    # Records are local files, not trusted UI data. Reconstruct the public fields here, including on desktop.
    key, status, category, at = (event.get(k) for k in ("call", "status", "category", "at"))
    if (not isinstance(status, str) or status not in PHASE
            or not isinstance(at, (float, int)) or isinstance(at, bool) or not 0 < at < 253402300799):
        return None
    if event.get("type") == "command":
        item = event.get("item_id")
        if not isinstance(item, str) or not re.fullmatch(r"item_[0-9]{1,20}", item):
            return None
        step = {"category": "command", "status": status, "at": at}
        code = event.get("exit_code")
        if type(code) is int and -(2**31) <= code < 2**31 and status == "returned":
            step["exit_code"] = code
        return item, step
    if (event.get("type") != "step" or type(key) is not int or not 0 < key <= MAX_CALLS
            or not isinstance(category, str) or category not in CATEGORIES):
        return None
    info = {"category": category, "status": status, "at": at}
    child = event.get("child")
    if type(child) is int and 0 < child <= MAX_CALLS:
        info["child"] = child
    name = event.get("file")
    if name and filename(name) == name:
        info["file"] = name
    return key, info


def _read(stream: BinaryIO, live: bool) -> dict | None:
    calls: dict[int | str, dict] = {}
    while stream.tell() < _MAX_BYTES:
        raw = stream.readline(_MAX_LINE)
        if not raw or raw.startswith(b'{"type": "result"'):
            break
        if not raw.endswith(b"\n"):
            if len(raw) == _MAX_LINE:
                return None
            break  # writer is still in the middle of this line
        event = json.loads(raw)
        if not isinstance(event, dict):
            continue
        pair = _step(event)
        if not pair:
            continue
        key, info = pair
        prior = calls.get(key)
        if not prior and len(calls) >= MAX_CALLS:
            return None
        if prior:
            if PHASE[prior["status"]] >= PHASE[info["status"]]:
                continue
            if info["category"] == "tool":
                info["category"] = prior["category"]
            for field in ("file", "child"):
                if field not in info and field in prior:
                    info[field] = prior[field]
        calls[key] = info
    else:
        return None
    if not calls:
        return None
    ordered = sorted(calls.values(), key=lambda step: step["at"])
    pending = [s for s in ordered if PHASE[s["status"]] < 2]
    if live:
        # A child's own tool and the call that launched the child are not two parallel workers.
        busy = {s["child"] for s in pending if "child" in s and s["category"] != "agent"}
        pending = [s for s in pending if s["category"] != "agent" or s.get("child") not in busy]
    else:
        for step in pending:
            if step["status"] != "launched":
                step["status"] = "unknown"
        pending.clear()
    return {"last_at": ordered[-1]["at"], "running": len(pending),
            "returned": sum(s["status"] in ("returned", "failed") for s in ordered),
            "denied": sum(s["status"] == "denied" for s in ordered),
            **({"current": pending[-1]} if pending else {}), "steps": ordered[-RECENT:]}


def _open(path: str, flags: int) -> int:
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("Not a regular record")
    return fd


def add_progress(home: Path, assignee: str, attempts: list[tuple[str, dict]]) -> None:
    """Only this agent's numbered records. A copied, incomplete or unreadable file cannot change the report."""
    if not attempts:
        return
    session = assignee.partition(":")[2]
    if not re.fullmatch(r"(?:antigravity|codex|cc)_[0-9a-f]{12}", session):
        return
    folder = home / "external-agents" / session
    wanted = {key: run for key, run in attempts if run["agent"] == session.partition("_")[0]}
    try:
        if folder.parent.is_symlink() or folder.is_symlink():
            return
        files = [p for p in folder.iterdir() if re.fullmatch(r"[0-9]{3,12}\.stdout", p.name)]
    except OSError:
        return
    for path in files:
        if not wanted:
            break
        try:
            if path.is_symlink():
                continue
            with open(path, "rb", opener=_open) as stream:
                header = json.loads(stream.readline(256))
                if not isinstance(header, dict) or header.get("type") != "attempt":
                    continue
                key = header.get("id")
                if not isinstance(key, str):
                    continue
                run = wanted.pop(key, None)
                if run is not None and (value := _read(stream, run["status"] == "running")):
                    run["progress"] = value
        except (OSError, ValueError, TypeError, RecursionError):
            continue
    remaining = RECENT
    for _, run in reversed(attempts):
        if progress := run.get("progress"):
            steps = progress["steps"]
            progress["steps"] = steps[-remaining:] if remaining else []
            remaining -= len(progress["steps"])
