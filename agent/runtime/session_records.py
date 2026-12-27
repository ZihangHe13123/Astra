"""Coordinate the name-based stores while the caller holds the conversation leases."""

from __future__ import annotations

import json
import os
import unicodedata
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .process_identity import journal_owner_exited
from .session_identity import RETAINED_PREFIX, session_key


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


def _move_claims(claims, old: str, new: str) -> dict[tuple[str, str], str]:
    """Change only typed source fields. A session name in a quoted excerpt is historical text."""
    changed = {}
    for claim in claims:
        if not isinstance(claim, dict) or claim.get("session") != old:
            raise OSError("Wiki claims do not match the conversation being renamed")
        claim["session"] = new
        if claim.get("title") == old:
            claim["title"] = new
        for evidence in claim.get("refs", []):
            ref = evidence.get("ref") if isinstance(evidence, dict) else None
            if not isinstance(ref, str) or not ref.startswith(("tool:", "delivery:")):
                continue
            kind, _, value = ref.partition(":")
            if not value.startswith(old + ":"):
                raise OSError("Wiki evidence belongs to a different conversation")
            evidence["ref"] = updated = f"{kind}:{new}:{value[len(old) + 1:]}"
            changed[claim["id"], ref] = updated
    return changed


def _move_wiki(db: sqlite3.Connection, memory: str, old: str, new: str) -> bool:
    """Keep paid history, but never attribute a retired digest to a replacement chat."""
    retired = new.startswith(RETAINED_PREFIX)
    changed = False
    for table in ("wiki_digests", "wiki_session_work"):
        columns = _columns(db, memory, table)
        if "session_key" not in columns:
            continue
        target = f"{memory}.{table}"
        if db.execute(f"SELECT 1 FROM {target} WHERE session_key=? LIMIT 1", (new,)).fetchone():
            raise FileExistsError(f"Session '{new}' already has wiki history")
        moved = db.execute(f"UPDATE {target} SET session_key=? WHERE session_key=?", (new, old))
        if not moved.rowcount:
            continue
        changed = True
        if table != "wiki_digests":
            continue
        if retired and "status" in columns:
            db.execute(f"UPDATE {target} SET status='source_changed' WHERE session_key=? "
                       "AND status IN ('pending','merge_skipped','skipped_invalid','digest_retry')", (new,))
        if not {"id", "claims"} <= columns:
            continue
        from .wiki.common import compact

        refs = {}
        for row_id, raw in db.execute(f"SELECT id,claims FROM {target} WHERE session_key=? AND claims!='[]'", (new,)):
            try:
                claims = json.loads(raw)
                refs.update(_move_claims(claims, old, new))
            except (ValueError, KeyError, TypeError, OSError):
                if not retired:
                    raise
                continue  # Do not attribute an unverifiable historical reference.
            # Retired claims must stay detached from the ledger key so snapshot
            # and recovery reject them. Only the page citations follow that
            # key, including if a page is forgotten after the name is reused.
            if not retired:
                db.execute(f"UPDATE {target} SET claims=? WHERE id=?", (compact(claims), row_id))
        if not refs or not {"id", "kind", "metadata_json"} <= _columns(db, memory, "memory_records"):
            continue
        # Superseded versions can be restored by undo. Forgotten citations must
        # follow the same reference too, so a rename cannot undo a withdrawal.
        pages = db.execute(f"SELECT id,metadata_json FROM {memory}.memory_records WHERE kind='page' "
                           "AND CASE WHEN json_valid(metadata_json) THEN json_type(metadata_json,'$.citations')='array' END")
        for record_id, raw in pages:
            metadata = json.loads(raw)
            updated = False
            for citation in metadata["citations"]:
                if not isinstance(citation, dict):
                    continue
                claim, ref = citation.get("claim"), citation.get("ref")
                if isinstance(claim, str) and isinstance(ref, str) and (claim, ref) in refs:
                    citation["ref"] = refs[claim, ref]
                    updated = True
            if updated:
                db.execute(f"UPDATE {memory}.memory_records SET metadata_json=? WHERE id=?",
                           (compact(metadata), record_id))
    return changed


def _rename_wiki_proofs(db: sqlite3.Connection, memory: str, archive: str, old: str, new: str,
                        before: dict[int, str], after: dict[int, str]) -> None:
    """Carry over paid parts and retry eligibility only for the same verified inputs."""
    if not {"workspace_key", "workspace_root"} <= _columns(db, archive, "sessions"):
        return
    session = db.execute(
        f"SELECT id, coalesce(workspace_key,''), coalesce(workspace_root,'') "
        f"FROM {archive}.sessions WHERE source_session_key=?", (new,),
    ).fetchone()
    if not session:
        return
    sid, workspace, root = session

    def rebind(guard, branch):
        from .wiki.common import input_identity

        if not isinstance(guard, dict):
            return False
        # Older stages did not list the input IDs. Reuse only if the whole
        # archive group matches the proof. Never infer a subset by title or time.
        ids = guard.get("users", list(before))
        if not isinstance(ids, list) or not all(type(i) is int and i in before and i in after for i in ids):
            return False
        if guard.get("evidence") != input_identity(sid, workspace, root, branch, {i: before[i] for i in ids}):
            return False
        guard["evidence"] = input_identity(sid, workspace, root, branch, {i: after[i] for i in ids})
        return True

    if {"branch", "session_key", "staged"} <= _columns(db, memory, "wiki_session_work"):
        row = db.execute(f"SELECT branch,staged FROM {memory}.wiki_session_work "
                         "WHERE session_key=? AND staged!='' AND json_valid(staged)", (new,)).fetchone()
        if row and rebind(stage := json.loads(row[1]), row[0]):
            stage.setdefault("renamed_from", old)
            for part in stage.get("parts", {}).values():
                _move_claims(part.get("claims", []), old, new)
            db.execute(f"UPDATE {memory}.wiki_session_work SET staged=? WHERE session_key=?", (json.dumps(stage), new))
    digests = _columns(db, memory, "wiki_digests")
    if {"id", "session_key", "checkpoint"} <= digests:
        owners = db.execute(
            f"SELECT id,json_extract(checkpoint,'$.owner_mid'),json_extract(checkpoint,'$.owner_receipt') "
            f"FROM {memory}.wiki_digests WHERE session_key=? AND checkpoint!='{{}}' AND json_valid(checkpoint)",
            (new,),
        ).fetchall()
        for row_id, mid, receipt in owners:
            if type(mid) is int and mid in before and mid in after and before[mid] == receipt:
                db.execute(f"UPDATE {memory}.wiki_digests "
                           "SET checkpoint=json_set(checkpoint,'$.owner_receipt',?,'$.owner_moved',1) "
                           "WHERE id=?", (after[mid], row_id))
    if {"id", "branch", "session_key", "status", "file_identity"} <= digests:
        retries = db.execute(
            f"SELECT id,branch,json_extract(file_identity,'$.retry_guard') FROM {memory}.wiki_digests "
            "WHERE session_key=? AND status IN ('skipped_invalid','digest_retry') "
            "AND CASE WHEN json_valid(file_identity) THEN json_type(file_identity,'$.retry_guard')='object' END",
            (new,),
        ).fetchall()
        for row_id, branch, raw in retries:
            if rebind(guard := json.loads(raw), branch):
                db.execute(f"UPDATE {memory}.wiki_digests "
                           "SET file_identity=json_set(file_identity,'$.retry_guard.evidence',?) WHERE id=?",
                           (guard["evidence"], row_id))


def _rename_evidence(db: sqlite3.Connection, memory: str, archive: str, old: str, new: str,
                     before: dict[int, str]) -> None:
    from .session_recall import turn_receipts

    # The session key is part of a writing turn's receipt. Only carry over
    # already valid proofs for the same archive, row, time, and message body.
    after = turn_receipts(db, before.keys(), scope=new)
    if not new.startswith(RETAINED_PREFIX):
        _rename_wiki_proofs(db, memory, archive, old, new, before, after)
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
    if not new:
        _move_wiki(db, memory, old, RETAINED_PREFIX + uuid.uuid4().hex)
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
        moved = db.execute(f"UPDATE {schema}.sessions SET source_session_key=?, "
                           "title=CASE WHEN title=? THEN ? ELSE title END WHERE source_session_key=?", (new, old, new, old))
        # Both the paid digest cursor and the scheduler's observation are
        # keyed by the archive source, including scans with no user turns.
        if moved.rowcount:
            _move_wiki(db, memory, old, new)
        if ids:
            _rename_evidence(db, memory, schema, old, new, before)
    else:
        # Delete through messages, so FTS, CJK and input-proof triggers run too.
        db.execute(f"DELETE FROM {schema}.messages WHERE session_id IN "
                   f"(SELECT id FROM {schema}.sessions WHERE source_session_key=?)", (old,))
        db.execute(f"DELETE FROM {schema}.sessions WHERE source_session_key=?", (old,))


def task_checkpoint_owner(payload: str | None) -> tuple[dict, str]:
    """Older tasks recorded the originating session path only in their checkpoint."""
    try:
        checkpoint = json.loads(payload) if payload else {}
    except ValueError:
        checkpoint = {}
    if not isinstance(checkpoint, dict):
        return {}, ""
    for field, key in (("saved_prefix", "session"), ("reply_ref", "session_key")):
        ref = checkpoint.get(field)
        if isinstance(ref, dict) and ref.get(key):
            return checkpoint, ref[key]
    return checkpoint, ""


_INACTIVE_RUNS = {"completed", "done_verified", "failed", "cancelled", "interrupted"}


def _retain_runs(db: sqlite3.Connection, schema: str, ids: list[str], old: str, retained: str) -> None:
    """Keep the journal and its receipts together, outside every reusable conversation name."""
    if not ids:
        return
    runs = json.dumps(ids)
    selection = "owner_task_id IN (SELECT value FROM json_each(?))"
    if {"owner_task_id", "delivered"} <= _columns(db, schema, "delegate_notifications"):
        if db.execute(f"SELECT 1 FROM {schema}.delegate_notifications WHERE {selection} AND delivered=0 LIMIT 1",
                      (runs,)).fetchone():
            raise OSError("A previous task has a pending background report. No change was made.")
    members = _columns(db, schema, "team_agents")
    if {"owner_task_id", "id"} <= _columns(db, schema, "agent_teams") and {"team_id", "status"} <= members:
        stamp = "a.owner_process" if "owner_process" in members else "''"
        owners = db.execute(f"SELECT DISTINCT {stamp} FROM {schema}.agent_teams t "
                            f"JOIN {schema}.team_agents a ON a.team_id=t.id "
                            f"WHERE t.{selection} AND a.status IN ('starting','running','idle','waiting')", (runs,))
        if any(not journal_owner_exited(owner) for (owner,) in owners):
            raise OSError("A previous team may still be running. No change was made.")
    for table in ("agent_teams", "delegate_notifications"):
        if {"owner_task_id", "session_id"} <= _columns(db, schema, table):
            db.execute(f"UPDATE {schema}.{table} SET session_id=? WHERE {selection} AND session_id=?",
                       (retained, runs, old))
    db.execute(f"UPDATE {schema}.task_runs SET session_id=? WHERE id IN (SELECT value FROM json_each(?))",
               (retained, runs))


def _prepare_destination(db: sqlite3.Connection, tasks: str, memory: str, archive: str,
                         destination: Path, notices: list[str]) -> None:
    """Both name leases are held and the destination's complete file inventory is absent."""
    name = destination.stem
    target = session_key(destination)
    minimal = session_key(destination.parent / "minimal" / destination.name)
    archived = False
    if "source_session_key" in _columns(db, archive, "sessions"):
        row = db.execute(f"SELECT id FROM {archive}.sessions WHERE source_session_key=?", (name,)).fetchone()
        if row:
            # Never change an API archive's visibility or take an independently
            # reserved empty identity just because there is no work journal.
            if name.startswith("session_api_") or not db.execute(
                f"SELECT 1 FROM {archive}.messages WHERE session_id=? LIMIT 1", row,
            ).fetchone():
                raise FileExistsError(f"Session '{name}' already has an archive")
            archived = True
    ids = []
    columns = _columns(db, tasks, "task_runs")
    if "session_id" in columns:
        identity = "session_path_key" if "session_path_key" in columns else "''"
        process = "owner_process" if "owner_process" in columns else "''"
        for run, status, recorded, owner, checkpoint in db.execute(
            f"SELECT id,status,{identity},{process},CASE WHEN {identity}='' THEN checkpoint_json END "
            f"FROM {tasks}.task_runs WHERE session_id=?", (name,),
        ):
            key = recorded or task_checkpoint_owner(checkpoint)[1]
            if key == minimal:
                continue
            if ((key and key != target) or status not in _INACTIVE_RUNS
                    or (not key and owner and not journal_owner_exited(owner))):
                raise FileExistsError(f"Session '{name}' already has task history")
            ids.append(run)
    retained = RETAINED_PREFIX + uuid.uuid4().hex
    if not archived and _move_wiki(db, memory, name, retained):
        notices.append("旧名下的 Wiki 进度已单独保留。")
    if not (archived or ids):
        return  # The ordinary destination checks still protect independent goals and working state.
    if "status" in _columns(db, tasks, "session_goals") and db.execute(
        f"SELECT 1 FROM {tasks}.session_goals WHERE session_id=? AND status IN ('active','paused')", (name,),
    ).fetchone():
        raise FileExistsError(f"Session '{name}' already has an active goal")
    _retain_runs(db, tasks, ids, name, retained)
    _scope_records(db, memory, "working_memories", (name,), retained)
    _scope_records(db, tasks, "session_goals", (name,), retained)
    if archived:
        _archive(db, archive, memory, name, retained)
    notices.append("旧名下的历史已单独保留，未并入此会话。" + ("原归档仍可通过全局搜索查找。" if archived else ""))


def _tasks(db: sqlite3.Connection, schema: str, path: Path, mode: str, scopes: tuple[str, ...],
           destination: Path | None, notices: list[str]) -> bool:
    from .session_store import SessionStore
    from agent.ui.session_ownership import session_may_be_in_use

    columns = _columns(db, schema, "task_runs")
    if "session_id" not in columns:
        return True
    runs = f"{schema}.task_runs"
    new = destination.stem if destination else ""
    # Minimal and Work historically shared a task namespace. For older rows
    # use an exact checkpoint identity when available, never guess between two
    # conversations called e.g. 'shared'.
    other = (path.parent / "minimal" if mode == "work" else path.parent.parent) / path.name
    ambiguous = SessionStore(other).exists or session_may_be_in_use(other)
    owner = session_key(path)
    counterpart = session_key(other)
    target = session_key(destination)
    foreign = False
    unbound: list[tuple[str, str]] = []
    keys = json.dumps(scopes)
    identity = "session_path_key" if "session_path_key" in columns else "''"
    db.execute("CREATE TEMP TABLE selected_runs (id TEXT PRIMARY KEY)")
    rows = db.execute(f"SELECT id,session_id,{identity},checkpoint_json,status FROM {runs} "
                      "WHERE session_id IN (SELECT value FROM json_each(?))", (keys,))
    for run, scope, recorded, payload, status in rows:
        # A task from an older installation can outlive its journal.
        # Respect its recorded origin even if only one namesake exists now.
        checkpoint, legacy_owner = task_checkpoint_owner(payload if new or not recorded else None)
        recorded = recorded or legacy_owner
        if recorded and recorded != owner:
            if scope == path.stem:
                ambiguous = True
            if mode == "work" and scope == path.stem and recorded != counterpart:
                foreign = True
            continue
        if not recorded and scope == path.stem:
            # A later row can still establish that another directory used
            # this name, even if the other file has since disappeared.
            unbound.append((run, status))
            continue
        db.execute("INSERT INTO selected_runs VALUES (?)", (run,))
        if new:
            changed = False
            refs = ((checkpoint.get("saved_prefix"), "session"), (checkpoint.get("reply_ref"), "session_key"))
            for ref, k in refs:
                if isinstance(ref, dict) and ref.get(k) == owner:
                    ref[k] = target
                    changed = True
            if changed:
                db.execute(f"UPDATE {runs} SET checkpoint_json=? WHERE id=?", (json.dumps(checkpoint), run))

    if unbound and ambiguous:
        if any(status not in _INACTIVE_RUNS for _, status in unbound):
            raise OSError("A legacy task may belong to another same-named session. No change was made.")
        _retain_runs(db, schema, [run for run, _ in unbound], path.stem, RETAINED_PREFIX + uuid.uuid4().hex)
        notices.append("旧任务无法区分同名会话，已单独保留。")
    elif unbound:
        db.executemany("INSERT INTO selected_runs VALUES (?)", [(run,) for run, _ in unbound])
    # A previous backend may have left a report for the next turn. Protect it even
    # before that session is opened, including deletion by the separate desktop host.
    if {"owner_task_id", "session_id", "delivered"} <= _columns(db, schema, "delegate_notifications"):
        if db.execute(f"SELECT 1 FROM {schema}.delegate_notifications n JOIN {runs} r ON r.id=n.owner_task_id "
                      "WHERE r.id IN (SELECT id FROM selected_runs) AND r.session_id=n.session_id "
                      "AND n.delivered=0 LIMIT 1").fetchone():
            raise OSError("This session has a pending background report. Return to it and ask for the result first.")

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
    if foreign:
        notices.append("另一个目录有同名会话的任务，已保留仅按名称记录的归档和工作状态。")
    return not foreign


@contextmanager
def session_records(path: Path, *, mode: str = "work", destination: Path | None = None,
                    branch_scopes: tuple[str, ...] = ()) -> Iterator[list[str]]:
    """Hold changes to existing databases until the file operation succeeds."""
    from .memory import default_memory_path
    from .session_recall import configured_session_recall_path
    from .task_store import task_db_path

    notices: list[str] = []
    if mode not in {"work", "minimal"}:
        yield notices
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
                if mode == "work" and destination:
                    _prepare_destination(db, tasks, memory, archive, destination, notices)
                owns_state = _tasks(db, tasks, path, mode, scopes, destination, notices)
                if mode == "work":
                    # A branch scope includes the path identity, even when
                    # the main conversation shares its bare name with another directory.
                    owned = scopes if owns_state else branch_scopes
                    if owned:
                        _scope_records(db, memory, "working_memories", owned, new)
                        _scope_records(db, tasks, "session_goals", owned, new)
                    if owns_state:
                        _archive(db, archive, memory, path.stem, new)
                yield notices
    except sqlite3.Error as exc:
        raise OSError(f"Session records could not be updated ({type(exc).__name__}).") from exc
