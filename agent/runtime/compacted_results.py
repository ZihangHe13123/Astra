"""Exact, branch-local rereads of tool results retired by conversation compaction."""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import re
import stat
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .session_store import SessionStore

PREFIX = "tool-results:"
HEAD = "_compacted_tool_results"
SPILL = "_tool_result_spill"
PRIVATE = "_request_local_result"
PAGE_CHARS = 2400
INDEX_ROWS = 12
_SCOPE: ContextVar[tuple[SessionStore, list[dict], dict[str, dict], Path] | None] = ContextVar(
    "compacted_result_reader", default=None)


@contextmanager
def result_scope(store: SessionStore | None, messages: list[dict] | None = None,
                 pending: dict[str, dict] | None = None, directory: Path | None = None):
    token = _SCOPE.set((store, messages, pending, directory)
                       if store and messages is not None and pending is not None and directory is not None else None)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def archive_head(messages: list[dict], branch: str) -> str:
    return next((mark["id"] for m in messages if isinstance(mark := m.get(HEAD), dict)
                 and mark.get("branch") == branch and isinstance(mark.get("id"), str)), "")


def project(message: dict, branch: str) -> None:
    """Render a bounded notice on a provider copy and discard storage-only metadata."""
    message.pop(SPILL, None)
    message.pop(PRIVATE, None)
    mark = message.pop(HEAD, None)
    if (isinstance(mark, dict) and mark.get("branch") == branch and isinstance(mark.get("id"), str)
            and isinstance(body := message.get("content"), str)):
        message["content"] = body + f'\nRead archived tool results with session_search(record_id="{PREFIX}{mark["id"]}").'


def result_metadata(result: dict, tool, directory: Path) -> dict:
    if result.get("request_local_placeholder") or (tool and tool.result_persistence == "request_local"):
        return {PRIVATE: True}
    if tool and not tool.return_direct and result.get("artifact_sha256") and result.get("artifact_path"):
        path = Path(result["artifact_path"])
        if path.parent == directory:
            return {SPILL: {"name": path.name, "sha256": result["artifact_sha256"], "chars": result.get("artifact_chars")}}
    return {}


def _results(messages: list[dict], request_local: Callable[[str], bool]) -> Iterator[dict]:
    calls = {}
    for message in messages:
        role = message.get("role")
        if role != "tool":
            calls = {call.get("id"): call.get("function", call) for call in message.get("tool_calls") or []
                     if isinstance(call, dict) and isinstance(call.get("id"), str)}
            continue
        call_id = message.get("tool_call_id")
        fn = calls.get(call_id) or {}
        name = fn.get("name") if isinstance(fn, dict) else None
        text = message.get("content")
        if not isinstance(name, str) or not name or not isinstance(text, str) or message.get(PRIVATE) or request_local(name):
            continue
        if name == "session_search" and PREFIX in str(fn.get("arguments", "")):
            continue
        digest = hashlib.sha256(text.encode()).hexdigest()
        entry = {"call": call_id, "tool": name, "digest": digest, "text": text, "chars": len(text)}
        if spill := message.get(SPILL):
            entry["spill"] = spill
        yield entry


def preserve(before: list[dict], after: list[dict], request_local: Callable[[str], bool], branch: str) -> dict | None:
    """Attach one index to committed history. A decline or an unchanged result creates no records."""
    from .context_compressor import SUMMARY_PREFIX

    kept = Counter((r["tool"], r["call"], r["digest"]) for r in _results(after, request_local))
    missing = []
    for row in _results(before, request_local):
        key = (row["tool"], row["call"], row["digest"])
        if kept[key]:
            kept[key] -= 1
        else:
            missing.append(row)
    parent = archive_head(before, branch)
    group = {"id": uuid.uuid4().hex, "parent": parent, "rows": missing} if missing else None
    head = group["id"] if group else parent
    if not head or (not group and archive_head(after, branch) == head):
        return group
    anchor = next((i for i, m in enumerate(after) if m.get(HEAD) or
                   isinstance(m.get("content"), str) and m["content"].startswith(SUMMARY_PREFIX)), None)
    if anchor is None:
        anchor = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), min(len(before), len(after)))
        while anchor > 0 and anchor < len(after) and after[anchor].get("role") == "tool":
            anchor -= 1
        after.insert(anchor, {"role": "assistant", "content": "[Compacted tool results]"})
    after[anchor] = {**after[anchor], HEAD: {"branch": branch, "id": head}}
    return group


def journal_groups(store: SessionStore, pending: list[dict]) -> Iterator[str]:
    """Reuse an immutable message/replace row when one exists, including sessions saved by older versions."""
    needed: dict[str, dict[str, list[dict]]] = {}
    groups = []
    for group in pending:
        rows = [dict(row) for row in group["rows"]]
        groups.append({**group, "rows": rows})
        for row in rows:
            needed.setdefault(row["call"], {}).setdefault(row["digest"], []).append(row)
    for at, event in store.history_records():
        if not needed:
            break
        for index, msg in enumerate(_event_messages(event)):
            if not isinstance(msg, dict) or msg.get("role") != "tool":
                continue
            by_hash = needed.get(msg.get("tool_call_id", ""))
            if not by_hash or not isinstance(content := msg.get("content"), str):
                continue
            for row in by_hash.pop(hashlib.sha256(content.encode()).hexdigest(), []):
                row.pop("text")
                row["at"], row["index"] = at, index
            if not by_hash:
                needed.pop(msg["tool_call_id"])
    for group in groups:
        # The type is first so readers can skip unrelated journal lines without parsing them.
        yield json.dumps({"type": "tool_archive", **group}, ensure_ascii=False)


def _event_messages(event: dict) -> list:
    if event.get("type") == "message":
        return [event.get("message")]
    if event.get("type") in {"replace", "subagent_checkpoint"}:
        return event.get("messages", [])
    return []


def _spill_page(directory: Path, receipt: dict, offset: int) -> tuple[str, int]:
    name = receipt.get("name", "")
    if not re.fullmatch(r"[\w.-]+-[0-9]+-[0-9a-f]{12}\.txt", name, re.ASCII):
        raise ValueError("Invalid spill receipt.")
    path = directory / name
    if path.is_symlink():
        raise ValueError("The archived spill file changed.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    digest = hashlib.sha256()
    decode = codecs.getincrementaldecoder("utf-8")()
    page, count = [], 0
    with os.fdopen(os.open(path, flags), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("The archived spill file changed.")
        while True:
            chunk = file.read(64 * 1024)
            digest.update(chunk)
            text = decode.decode(chunk, final=not chunk)
            if count < offset + PAGE_CHARS and count + len(text) > offset:
                page.append(text[max(0, offset - count):offset + PAGE_CHARS - count])
            count += len(text)
            if not chunk:
                break
    if digest.hexdigest() != receipt["sha256"]:
        raise ValueError("The archived spill file changed.")
    return "".join(page), count


def read(record_id: str) -> dict[str, Any]:
    scope = _SCOPE.get()
    match = re.fullmatch(r"tool-results:([0-9a-f]{32})(?::(list|[0-9]{1,9})(:preview)?(?::([0-9]{1,12}))?)?", record_id)
    if not scope or not match:
        raise ValueError("Compacted tool result unavailable in this branch.")
    store, messages, pending, directory = scope
    head = archive_head(messages, store.branch_id)
    if not head:
        raise ValueError("Compacted tool result unavailable in this branch.")
    wanted, item, preview, page = match.groups()
    visited = set()
    group = None
    while head and head not in visited:
        group = pending.get(head) or store.tool_archive_group(head)
        if not group or head == wanted:
            break
        visited.add(head)
        head = group.get("parent", "")
    if head != wanted or group is None:
        raise ValueError("Compacted tool result unavailable in this branch.")
    rows = group["rows"]
    offset = int(page or 0)
    base = PREFIX + wanted
    if item in (None, "list"):
        if preview or offset >= len(rows):
            raise ValueError("Index page out of range.")
        stop = min(len(rows), offset + INDEX_ROWS)
        return {"results": [{"tool": row["tool"], "tool_call_id": row["call"], "record_id": f"{base}:{i}",
                             "total_chars": row.get("spill", {}).get("chars") or row["chars"]}
                            for i, row in enumerate(rows[offset:stop], offset)],
                "next_record_id": f"{base}:list:{stop}" if stop < len(rows) else None,
                "earlier_index": PREFIX + group["parent"] if group.get("parent") else None}
    index = int(item)
    if index >= len(rows):
        raise ValueError("Result index out of range.")
    row = rows[index]
    spill = None if preview else row.get("spill")
    if spill:
        try:
            content, total = _spill_page(directory, spill, offset)
        except (OSError, UnicodeError, ValueError):
            return {"tool": row["tool"], "tool_call_id": row["call"], "source": "spill", "status": "unavailable",
                    "journal_record_id": f"{base}:{index}:preview",
                    "detail": "The complete output file is missing or changed.", "next_record_id": None}
    else:
        original = row.get("text")
        if original is None:
            event = store.history_record_at(row["at"])
            chunk = _event_messages(event)
            message = chunk[row["index"]] if 0 <= row["index"] < len(chunk) else None
            if isinstance(message, dict) and message.get("role") == "tool" and message.get("tool_call_id") == row["call"]:
                original = message.get("content")
        if not isinstance(original, str) or hashlib.sha256(original.encode()).hexdigest() != row["digest"]:
            raise ValueError("The original journal result is unavailable.")
        content, total = original[offset:offset + PAGE_CHARS], len(original)
    if offset > total:
        raise ValueError("Result offset out of range.")
    next_offset = offset + len(content)
    return {"tool": row["tool"], "tool_call_id": row["call"], "source": "spill" if spill else "journal",
            "content": content, "offset": offset, "total_chars": total,
            "next_record_id": f"{base}:{index}{preview or ''}:{next_offset}" if next_offset < total else None}
