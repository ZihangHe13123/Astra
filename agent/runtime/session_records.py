"""Coordinate the name-based stores while the caller holds the conversation leases."""

from __future__ import annotations

import json
import os
import unicodedata
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .session_identity import session_key


def stored_session_path(path: Path) -> Path:
    """Prefer a journal's on-disk spelling on a case-insensitive volume.

    Database keys and subagent journal prefixes are case sensitive. Never
    collapse two files on a volume that actually supports both names.
    """
    for suffix in (".jsonl", ".snapshot.json", ".json"):
        file = path.with_suffix(suffix)
        try:
            identity = file.stat()
        except FileNotFoundError:
            continue
        folded = unicodedata.normalize("NFC", file.name).casefold()
        matches = []
        with os.scandir(path.parent) as entries:
            for entry in entries:
                if entry.name == file.name:
                    return path
                # Windows directory enumeration can omit the file ID. Stat the actual
                # candidate so a spelling match alone never identifies a conversation.
                if (unicodedata.normalize("NFC", entry.name).casefold() == folded
                        and os.path.samestat(identity, os.stat(entry.path, follow_symlinks=False))):
                    matches.append(entry.name[:-len(suffix)])
        if len(matches) == 1:
            return path.with_name(matches[0] + ".json")
        raise OSError("Cannot identify the saved spelling of the session name.")
    return path


def _columns(db: sqlite3.Connection, schema: str, table: str) -> set[str]:
    # All schema aliases and table names below are local constants.
    return {row[1] for row in db.execute(f"PRAGMA {schema}.table_info({table})")} if schema else set()


def _rename_or_delete(db: sqlite3.Connection, table: str, where: str, args: tuple, new: str) -> None:
    if new:
        db.execute(f"UPDATE {table} SET session_id=? WHERE {where}", (new, *args))
    else:
        db.execute(f"DELETE FROM {table} WHERE {where}", args)


def _scope_records(db: sqlite3.Connection, schema: str, table: str, scopes: tuple[str, ...], new: str) -> None:
    if "session_id" not in _columns(db, schema, table):
        return
    qualified = f"{schema}.{table}"
    if new and db.execute(f"SELECT 1 FROM {qualified} WHERE session_id=?", (new,)).fetchone():
        raise FileExistsError(f"Session '{new}' already has saved state")
    _rename_or_delete(db, qualified, "session_id IN (SELECT value FROM json_each(?))", (json.dumps(scopes),), new)


def _rename_evidence(db: sqlite3.Connection, memory: str, archive: str, old: str, new: str,
                     before: dict[int, str]) -> None:
    from .session_recall import turn_receipts

    # The session key is part of a writing turn's receipt. Only carry over
    # already valid proofs for the same archive, row, time, and message body.
    after = turn_receipts(db, before.keys(), scope=new)
    proofs = bool(_columns(db, archive, "wiki_input_proofs"))
    coverage = bool(_columns(db, memory, "wiki_input_receipts"))
    records = _columns(db, memory, "memory_records")
    if {"source_session_id", "source_message_id", "metadata_json"} <= records:
        db.execute(f"UPDATE {memory}.memory_records SET source_session_id=? "
                   "WHERE source_session_id=? AND source_message_id IN ("
                   f"SELECT 'archive:'||m.id FROM {archive}.messages m JOIN {archive}.sessions s ON s.id=m.session_id "
                   "WHERE s.source_session_key=? AND m.role='user')", (new, old, new))
    for mid, receipt in after.items():
        if proofs:
            updated = db.execute(
                f"UPDATE {archive}.wiki_input_proofs SET source_key=?,receipt=? "
                "WHERE message_id=? AND source_key=? AND receipt=?", (new, receipt, mid, old, before[mid]))
            if updated.rowcount and coverage:
                db.execute(f"UPDATE {memory}.wiki_input_receipts SET receipt=? WHERE receipt=?", (receipt, before[mid]))
        if {"source_session_id", "source_message_id", "metadata_json"} <= records:
            db.execute(f"UPDATE {memory}.memory_records SET source_session_id=?, "
                       "metadata_json=json_set(metadata_json,'$.turn_receipt',?) "
                       "WHERE source_session_id=? AND source_message_id=? AND "
                       "CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json,'$.turn_receipt') END=?",
                       (new, receipt, old, f"turn-archive:{mid}", before[mid]))


def _archive(db: sqlite3.Connection, schema: str, memory: str, old: str, new: str) -> None:
    columns = _columns(db, schema, "sessions")
    if "source_session_key" not in columns:
        return  # Legacy rows without an application identity cannot be attributed by title.
    if new:
        if db.execute(f"SELECT 1 FROM {schema}.sessions WHERE source_session_key=?", (new,)).fetchone():
            raise FileExistsError(f"Session '{new}' already has an archive")
        from .session_recall import turn_receipts
        ids = [r[0] for r in db.execute(
            f"SELECT m.id FROM {schema}.messages m JOIN {schema}.sessions s ON s.id=m.session_id "
            "WHERE s.source_session_key=? AND m.role='user'", (old,))]
        before = turn_receipts(db, ids, scope=old)
        db.execute(f"UPDATE {schema}.sessions SET source_session_key=?, "
                   "title=CASE WHEN title=? THEN ? ELSE title END WHERE source_session_key=?", (new, old, new, old))
        if ids:
            _rename_evidence(db, memory, schema, old, new, before)
    else:
        # Delete through messages, so FTS, CJK and input-proof triggers run too.
        db.execute(f"DELETE FROM {schema}.messages WHERE session_id IN "
                   f"(SELECT id FROM {schema}.sessions WHERE source_session_key=?)", (old,))
        db.execute(f"DELETE FROM {schema}.sessions WHERE source_session_key=?", (old,))


def _tasks(db: sqlite3.Connection, schema: str, path: Path, mode: str,
           scopes: tuple[str, ...], destination: Path | None) -> None:
    from .session_store import SessionStore
    from agent.ui.session_ownership import session_may_be_in_use

    columns = _columns(db, schema, "task_runs")
    if "session_id" not in columns:
        return
    runs = f"{schema}.task_runs"
    new = destination.stem if destination else ""
    if new and db.execute(f"SELECT 1 FROM {runs} WHERE session_id=?", (new,)).fetchone():
        raise FileExistsError(f"Session '{new}' already has task history")

    # Minimal and Work historically shared a task namespace. For older rows
    # use an exact checkpoint identity when available, never guess between two
    # conversations called e.g. 'shared'.
    other = (path.parent / "minimal" if mode == "work" else path.parent.parent) / path.name
    ambiguous = SessionStore(other).exists or session_may_be_in_use(other)
    owner = session_key(path)
    target = session_key(destination)
    keys = json.dumps(scopes)
    identity = "session_path_key" if "session_path_key" in columns else "''"
    db.execute("CREATE TEMP TABLE selected_runs (id TEXT PRIMARY KEY)")
    rows = db.execute(f"SELECT id,session_id,{identity},checkpoint_json FROM {runs} "
                      "WHERE session_id IN (SELECT value FROM json_each(?))", (keys,))
    for run, scope, recorded, payload in rows:
        checkpoint = {}
        # A task from an older installation can outlive its journal.
        # Respect its recorded origin even if only one namesake exists now.
        if payload and (new or not recorded):
            try:
                value = json.loads(payload)
                if isinstance(value, dict):
                    checkpoint = value
            except ValueError:
                pass
        refs = ((checkpoint.get("saved_prefix"), "session"), (checkpoint.get("reply_ref"), "session_key"))
        if not recorded:
            recorded = next((ref[k] for ref, k in refs if isinstance(ref, dict) and ref.get(k)), "")
        if recorded and recorded != owner:
            continue
        if not recorded and ambiguous and scope == path.stem:
            raise OSError("A legacy task may belong to a same-named Minimal or Work session. No change was made.")
        db.execute("INSERT INTO selected_runs VALUES (?)", (run,))
        if new:
            changed = False
            for ref, k in refs:
                if isinstance(ref, dict) and ref.get(k) == owner:
                    ref[k] = target
                    changed = True
            if changed:
                db.execute(f"UPDATE {runs} SET checkpoint_json=? WHERE id=?", (json.dumps(checkpoint), run))

    for table in ("agent_teams", "delegate_notifications"):
        if "owner_task_id" in _columns(db, schema, table):
            _rename_or_delete(db, f"{schema}.{table}", "owner_task_id IN (SELECT id FROM selected_runs) "
                              "AND session_id IN (SELECT value FROM json_each(?))", (keys,), new)
    selected = "id IN (SELECT id FROM selected_runs)"
    if new and "session_path_key" in columns:
        db.execute(f"UPDATE {runs} SET session_path_key=? WHERE {selected}", (target,))
    if not new and "parent_id" in columns:
        db.execute(f"UPDATE {runs} SET parent_id=NULL WHERE parent_id IN (SELECT id FROM selected_runs)")
    # Task events and steps are owned by their run with ON DELETE CASCADE.
    _rename_or_delete(db, runs, selected, (), new)


@contextmanager
def session_records(path: Path, *, mode: str = "work", destination: Path | None = None,
                    branch_scopes: tuple[str, ...] = ()) -> Iterator[None]:
    """Hold changes to existing databases until the file operation succeeds."""
    from .memory import default_memory_path
    from .session_recall import configured_session_recall_path
    from .task_store import task_db_path

    if mode not in {"work", "minimal"}:
        yield
        return
    scopes = tuple(dict.fromkeys((path.stem, *branch_scopes)))
    new = destination.stem if destination else ""
    try:
        with closing(sqlite3.connect(":memory:", uri=True, timeout=10)) as db:
            aliases: dict[Path, str] = {}

            def attach(file: Path) -> str:
                if not file.is_file():
                    return ""
                real = file.resolve()
                if real not in aliases:
                    alias = f"records{len(aliases)}"
                    db.execute(f"ATTACH DATABASE ? AS {alias}", (real.as_uri() + "?mode=rw",))
                    aliases[real] = alias
                return aliases[real]

            db.execute("PRAGMA foreign_keys=ON")
            # turn_receipts uses the ordinary archive table names. Give the
            # application archive first resolution even for shared database paths.
            archive = attach(configured_session_recall_path()) if mode == "work" else ""
            tasks = attach(task_db_path())
            memory = attach(default_memory_path()) if mode == "work" else ""
            with db:
                db.execute("BEGIN IMMEDIATE")
                if mode == "work":
                    _scope_records(db, memory, "working_memories", scopes, new)
                    _scope_records(db, tasks, "session_goals", scopes, new)
                    _archive(db, archive, memory, path.stem, new)
                _tasks(db, tasks, path, mode, scopes, destination)
                yield
    except sqlite3.Error as exc:
        raise OSError(f"Session records could not be updated ({type(exc).__name__}).") from exc
