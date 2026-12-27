"""Rebuild a review case from one scoped skill read. Persist references, never quotes."""

from __future__ import annotations

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import shlex
import sqlite3

from .history_receipts import sources
from .message_source import message_source_ref
from .session_identity import session_key
from .session_recall import configured_session_recall_path
from .session_store import SessionStore
from .skill_feedback import task_feedback
from .wiki.clean import _args, credential_argument, redact
from .wiki.history import body, kind
from .wiki.losses import forgotten_refs
from .wiki.pages import _leaks
from .wiki.source import eligible_key


def excerpt(value):
    if not isinstance(value, str) or ".astra" in value.lower() or credential_argument(value):
        return ""
    text = redact(value).strip()[:300]
    return "" if _leaks(text) else text


def operation(step):
    """Only disclose separable arguments. In particular, never quote a write payload."""
    args = step["input"]
    if not isinstance(args, dict):
        return ""
    if step["risk"] == "write":
        return excerpt(args.get("path"))
    if step["name"] in ("execute_shell", "bash"):
        command = args.get("command")
        if not isinstance(command, str) or any(c in command for c in "\n;&|<>`$"):
            return ""
        try:
            words = shlex.split(command)
        except ValueError:
            return ""
        if not words or Path(words[0]).name in {"echo", "printf", "tee", "curl", "wget", "env", "export"}:
            return ""
        if any(w in {"-c", "-e", "--eval", "--data", "--body", "--password"} or "=" in w for w in words):
            return ""
        # Preserve option names and relative file arguments, not free-form operands.
        safe = [Path(words[0]).name]
        for word in words[1:]:
            if word.startswith("-") or ("/" in word and not word.startswith(("/", "~")) and " " not in word):
                safe.append(word)
        return excerpt(" ".join(safe)) if excerpt(command) else ""
    return excerpt(args.get("path"))


def _reads(message, name):
    for call in message.get("tool_calls") or ():
        fn = call.get("function") or call
        if fn.get("name") not in {"skill_view", "call_tool"}:
            continue
        args = _args(fn.get("arguments"))
        if fn.get("name") == "call_tool" and isinstance(args, dict):
            if args.get("name") != "skill_view":
                continue
            args = _args(args.get("arguments"))
        if isinstance(args, dict) and str(args.get("name", "")).strip().lower() == name:
            return True
    return False


def _archive_ref(session, message):
    path = configured_session_recall_path()
    if not path.is_file() or not message.get("timestamp"):
        return ""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("""SELECT m.id FROM messages m JOIN sessions s ON m.session_id=s.id
            WHERE (s.source_session_key=? OR s.id=?) AND m.role='user' AND m.content=?
            AND abs(m.timestamp-?)<=3600 ORDER BY abs(m.timestamp-?) LIMIT 1""",
            (session, session, body(message), message["timestamp"], message["timestamp"])).fetchone()
    return f"archive:{row[0]}" if row else ""


def source_name(task):
    return next((s["input"]["skill_session"] for s in task["steps"]
                 if s["kind"] == "llm" and s["input"].get("skill_session")), task["session_id"])


def local_session(directory, name):
    # Local conversations under one installation share an owner. A separate channel or
    # API namespace must never inherit a desktop conversation's feedback.
    if not eligible_key(name) or name.startswith(("channel_", "session_api_")):
        return None
    path = directory / (name + ".json")
    if path.resolve() != path or path.parent != directory:
        return None
    store = SessionStore(path)
    for part in (store.legacy_path, store.jsonl_path, store.header_path, store.snapshot_path):
        if part.resolve() != part.absolute() or not part.is_relative_to(directory):
            return None
    return store


def session_stamp(book, anchor):
    store = local_session(book.directory, anchor["session"])
    return sources(store).signature() if store else ""


def _feedback(store, ref, name, forgotten):
    """Only the two owner turns immediately following the exact saved answer qualify."""
    if not ref or store.branch_id != ref["branch"] or session_key(store.logical_path) != ref["session_key"]:
        return None
    messages = store.load(readonly=True, allow_partial=False).get("messages", [])
    index = ref["index"]
    if (not 0 <= index < len(messages) or messages[index]["role"] != "assistant"
            or message_source_ref(messages[index], index)["digest"] != ref["digest"] or ref["digest"] in forgotten):
        return None
    feedback = []
    pending_user = False
    for pos in range(index + 1, len(messages)):
        message = messages[pos]
        if _reads(message, name):
            if pending_user:
                feedback.pop()  # This is the prompt for the next use of the skill.
            return feedback, True
        if message.get("role") == "assistant" and not message.get("tool_calls"):
            pending_user = False
        if len(feedback) == 2 and not pending_user:
            return feedback, True
        if message.get("role") != "user" or kind(message) != "owner":
            continue
        if len(feedback) == 2:
            return feedback, True
        identity = message_source_ref(message, pos)
        archive = _archive_ref(store.session_scope, message)
        if archive:
            identity["archive"] = archive
        if forgotten.intersection((identity["digest"], archive, archive.removeprefix("archive:"))):
            return None
        feedback.append((identity, excerpt(body(message))))
        pending_user = True
    return feedback, len(feedback) == 2


def new_reads(book, run, since, *, task=None):
    task = task or book.tasks.get_task(run)
    if not task or task["created_at"] < since:
        return []
    facts = task_feedback(book.tasks, book.skills, run, book.workspace, task=task)
    return [{"run": run, "read": r["step_id"], "name": r["name"], "version": r["version"],
             "session": source_name(task)}
            for r in facts.get("reads", []) if r["file"] == "SKILL.md" and r["version"]
            and r["event"] == "read" and not r["partial"]]


def evidence(book, anchor, *, previous=None, allow_changed=False, seen=()):
    """A previous proof restricts display/revalidation to the evidence originally sent."""
    task = book.tasks.get_task(anchor["run"])
    if not task or not book.skills.can_read(book.workspace):
        return None
    name = anchor["name"]
    facts = task_feedback(book.tasks, book.skills, anchor["run"], book.workspace, task=task)
    read = next((r for r in facts.get("reads", []) if r["step_id"] == anchor["read"]
                 and r["name"] == name and r["version"] == anchor["version"]), None)
    if not read:
        return None
    session = anchor["session"]
    if source_name(task) != session:
        return None
    store = local_session(book.directory, session)
    if not store or not store.exists:
        return None
    with book.memory.record_store.core_transaction(write=False) as db:
        forgotten = forgotten_refs(db)
    later = _feedback(store, facts["reply_ref"], name, forgotten)
    if later is None:
        return None
    feedback, closed = later
    if previous:
        feedback = [(ref, quote) for ref, quote in feedback if ref in previous["feedback"]]
    elif seen:
        feedback = [(ref, quote) for ref, quote in feedback if ref["digest"] not in seen]
    rows = {s["id"]: s for s in task["steps"]}
    opening = rows[read["step_id"]]["output"]
    if forgotten.intersection((anchor["read"], f"tool:{session}:{opening.get('id')}")):
        return None
    calls = []
    failures = set()
    alternatives = {}
    for step in facts["steps"]:
        if step["started_at"] < read["at"]:
            continue
        original = rows[step["step_id"]]
        out = original.get("output") or {}
        call_id = out.get("id") if isinstance(out, dict) else None
        if forgotten.intersection((step["step_id"], f"tool:{session}:{call_id}")):
            return None
        item = {"id": step["id"], "tool": step["tool"], "outcome": step["outcome"]}
        arg = operation(original)
        if arg:
            item["argument"] = arg
        if "exit_code" in step:
            item["exit_code"] = step["exit_code"]
        if step["outcome"] in {"failed", "timed_out"}:
            failures.add(step["id"])
            alternatives[step["tool"]] = 0
            if original["attempt"] == step["attempt"] and isinstance(out, dict):
                error = excerpt(out.get("error") or original["error"] or out.get("output"))
                if error and arg and original["risk"] != "write":
                    item["error"] = error
        elif step["tool"] in alternatives and step["outcome"] == "completed":
            alternatives[step["tool"]] += 1
            if alternatives[step["tool"]] > 3:
                continue
        calls.append(item)
    if len(calls) > 24:
        # Keep the failure and its nearby alternatives even after a long successful prefix.
        first = next((i for i, c in enumerate(calls) if c["id"] in failures), len(calls))
        start = min(first, len(calls) - 24)
        calls = calls[start:start + 24]
    feedback_ids = [identity for identity, _ in feedback]
    proof = {"reply": facts["reply_ref"], "steps": [s["id"] for s in calls], "feedback": feedback_ids,
             "digest": sha256(json.dumps(calls, sort_keys=True).encode()).hexdigest()}
    if previous and proof != previous:
        return None
    current = book.skills.view(name, workspace=book.workspace)
    if not allow_changed and sha256(current.encode()).hexdigest() != anchor["version"]:
        return None
    quotes = [text for _, text in feedback if text]
    signals = failures | {f["digest"] for f, text in feedback if text}
    packet = {"name": name, "version": read["version"], "calls": calls, "feedback": quotes,
              "steering": sum(s["count"] for s in facts["steering"] if s["at"] >= read["at"])}
    return proof, packet, sorted(signals), closed, read["at"]
