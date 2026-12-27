"""The saved conversation of a background run: written, deleted, or copied into an ordinary one.

A run that works with a model keeps its session in its own run folder (``jobs/runs/<run>/session.*``).
It is read-only from then on. Nothing deletes it by itself: the person deletes one run's record or a
job's, and the results in ``jobs.sqlite3`` stay.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

from agent.runtime.session_store import SessionStore

from .store import JobStore

# Runs that belong to no job of the person's own share these two groups.
RESEARCH_GROUP = "assistance"
FOLLOWUP_GROUP = "followup"
GROUP_NAMES = {RESEARCH_GROUP: "主动调研", FOLLOWUP_GROUP: "跟进检查"}
ABOUT = "about.json"
# A message copied from a run was sent by the host. Memory, the wiki, skill learning and branches all
# know this mark as text the person did not write.
COPIED = "background_run"
_KEPT = ("role", "content", "reasoning_content", "tool_calls", "tool_call_id", "name", "timestamp",
         "relative_date", "provenance", "display_command", "_outside_content")


def checked_run_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("Invalid run.")
    return value


def session_file(home: Path, run_id: str) -> Path:
    return Path(home) / "jobs" / "runs" / checked_run_id(run_id) / "session.json"


def group_of(job_id: str, spec: dict) -> str:
    if spec.get("kind") != "followup":
        return job_id
    return RESEARCH_GROUP if spec.get("assistance") else FOLLOWUP_GROUP


def run_label(at: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(at))


def about(home: Path, run_id: str) -> dict:
    """What a run was about, where its job's name does not say it."""
    try:
        value = json.loads(session_file(home, run_id).with_name(ABOUT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _answered(messages: list[dict]) -> list[dict]:
    """Drop calls a cut-off run never got results for; a provider refuses to replay them."""
    results = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    kept = []
    for message in messages:
        if calls := message.get("tool_calls"):
            done = [call for call in calls if call.get("id") in results]
            if not done and not message.get("content"):
                continue
            message = {k: v for k, v in message.items() if k != "tool_calls"} | ({"tool_calls": done} if done else {})
        kept.append(message)
    return kept


def save(store: JobStore, run_id: str, messages: list[dict], *, title: str, system_prompt: str = "",
         usage: dict | None = None) -> None:
    """Keep the conversation of a run whose model work happens outside an ordinary session."""
    if not messages:
        return
    path = store.run_dir(run_id) / "session.json"
    path.with_name(ABOUT).write_text(json.dumps({"title": title}, ensure_ascii=False), encoding="utf-8")
    usage = usage or {}
    SessionStore(path).save({
        "messages": _answered(messages), "system_prompt": system_prompt,
        "total_prompt_tokens": usage.get("prompt_tokens", 0),
        "total_completion_tokens": usage.get("completion_tokens", 0),
        "total_cache_hit_tokens": usage.get("cache_hit_tokens", 0),
    })


def _finished(store: JobStore, run_id: str) -> dict:
    run = store.run(checked_run_id(run_id))
    if run["state"] in {"claimed", "running"}:
        raise ValueError("这次运行还没结束。")
    return run


def job_folder(spec: dict[str, Any]) -> str:
    """The person's folder a job runs in. A follow-up runs in a private empty one of its own."""
    return "" if spec.get("kind") == "followup" else str(spec.get("workdir") or "")


def continue_run(store: JobStore, run_id: str) -> dict[str, str]:
    """Copy a run into a new ordinary conversation. The run's own record is not touched."""
    from agent.cli import sessions

    run = _finished(store, run_id)
    source = SessionStore(session_file(store.home, run_id))
    if not source.exists:
        raise ValueError("这次运行的过程已删除或没有保存。")
    spec = run["spec"]
    title = about(store.home, run_id).get("title") or spec["name"]
    when = run_label(run["created_at"])
    messages: list[dict[str, Any]] = []
    for original in _answered(source.load(readonly=True, allow_partial=False).get("messages", [])):
        message = {key: original[key] for key in _KEPT if key in original}
        if message.get("role") == "user" and not message.get("provenance"):
            message["provenance"] = COPIED
            if not any(m["role"] == "user" for m in messages):
                shown = message.get("display_command") or message["content"]
                message["display_command"] = f"这段对话接着后台任务「{title}」（{when}）的过程。它当时收到的是：\n\n{shown}"
                message["content"] = (
                    f"[Copied from the background run “{title}”, {when}. Its request, tool results and answer follow. "
                    "The person did not type this request, and its limits, such as read-only work or a fixed answer "
                    f"format, do not apply to this conversation.]\n\n{message['content']}")
        messages.append(message)
    if not messages:
        raise ValueError("这次运行没有可以接着聊的内容。")
    folder = job_folder(spec)
    # Preserve missing paths too. The normal session opener asks before moving
    # a conversation, whereas an unbound session adopts the current workspace.
    base = sessions.create_session_name(f"接着聊 {title[:30]} {when}")
    name, number = base, 2
    while (target := SessionStore(sessions.writable_session_path(name))).exists:
        name, number = f"{base}_{number}", number + 1
    target.save({"messages": messages, "workspace": folder})
    return {"session": name, "workspace": folder, "title": f"接着聊：{title[:30]}"}


def delete(store: JobStore, *, run_id: str = "", group: str = "") -> dict[str, int]:
    """Delete the saved record of one run, or of every finished run in a group. Results stay."""
    from agent.ui.history_index import discard_history_index

    if run_id:
        _finished(store, run_id)
        ids = [run_id]
    else:
        with store.connect() as db:
            ids = [row["id"] for row in db.execute("SELECT id,job_id,spec FROM runs WHERE state NOT IN ('claimed','running')")
                   if group_of(row["job_id"], json.loads(row["spec"])) == group]
    deleted = 0
    for identity in ids:
        session = SessionStore(session_file(store.home, identity))
        if not session.exists:
            continue
        lock = store.run_lock(identity)
        lock.acquire()
        try:
            discard_history_index(session)
            shutil.rmtree(session.logical_path.parent)
        finally:
            lock.release()
        deleted += 1
    return {"deleted": deleted}
