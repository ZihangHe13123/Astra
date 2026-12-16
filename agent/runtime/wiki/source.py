"""Read the idle active head at a byte cursor, without a writer lease or journal repairs."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3

from ..conversation_branches import ConversationBranches
from ..history_receipts import Sources, _stamp, matching_chain, sources
from ..session_store import SessionStore
from .clean import _mapping, clean_session, continuation_entry, parts
from .common import child, compact, local_day
from .history import History, JournalReplay, _base, base_file, timestamp, turns
from .session import Session, project_names
from .store import Cursor, WikiStore


def eligible_key(key: str) -> bool:
    return bool(
        key
        and key not in {".", ".."}
        and "/" not in key
        and "\\" not in key
        and not key.lower().startswith(("hermes:", "session_api_"))
        and not (key.startswith("channel_") and "_group_" in key)
        and not re.match(r"^(?:test|pytest|scheduled|scheduled_job)(?:$|[_:-])", key, re.I)
    )


def _hash_range(handle, start, end):
    handle.seek(start)
    digest = sha256()
    remaining = end - start
    while remaining:
        chunk = handle.read(min(remaining, 256 * 1024))
        if not chunk:
            raise OSError("Session changed during verification")
        digest.update(chunk)
        remaining -= len(chunk)
    return digest.hexdigest()


def _matches_segments(handle, segments, length):
    start = 0
    for end, expected in segments:
        if end < start or end > length or _hash_range(handle, start, end) != expected:
            return False
        start = end
    return start == length


class JournalAdvanced(Exception):
    """The session grew again while its paid prefix was being verified."""


def journal_grew(before: str, after: str) -> bool:
    old, new = json.loads(before), json.loads(after)
    # Manifest, legacy file and snapshot must match. The normal append also rewrites the header.
    journal, current = old[3], new[3]
    return bool(
        old[:3] == new[:3]
        and journal
        and current
        and len(journal) == len(current) == 5
        and journal[:2] == current[:2]
        and journal[1]
        and current[2] > journal[2]
    )


def _resume(store, handle, cursor, signature, length, *, prove_prefix=False):
    if not cursor.row_id or cursor.offset > length:
        return False
    previous = cursor.identity
    old = json.loads(previous["signature"])
    new = json.loads(signature)
    # Receipt signatures include the legacy file, snapshot, journal and header stamps.
    if old[:3] != new[:3] or (old[3] or [])[:2] != (new[3] or [])[:2]:
        return False
    if cursor.offset == 0:
        return True
    if handle is None:
        return False
    if prove_prefix:
        return _matches_segments(handle, previous["segments"], cursor.offset)
    chain = matching_chain(store, previous["signature"], signature)
    if (
        chain
        and chain[0].start == cursor.offset
        and chain[-1].end == length
        and all(_hash_range(handle, s.start, s.end) == s.digest for s in chain)
    ):
        return True
    return _matches_segments(handle, previous["segments"], cursor.offset)


@dataclass
class Candidate:
    store: SessionStore
    session_id: str
    key: str
    title: str
    workspace: str
    root: str
    project: str
    signature: str
    modified: float
    stamp: str


@dataclass
class Batch:
    candidate: Candidate
    cursor: Cursor
    session: Session
    start: int
    end: int
    identity: dict
    checkpoint: dict
    inputs: list
    fingerprints: list[set[str]]
    withdrawn_fingerprints: set[str]
    day: str
    read_stamp: str


class SessionSource:
    def __init__(self, directory: Path, archive: Path, storage: WikiStore):
        self.directory, self.archive, self.storage = directory.resolve(), archive.resolve(), storage

    def _archive(self):
        return sqlite3.connect(self.archive.as_uri() + "?mode=ro", uri=True)

    def _stamp(self, logical, branches, branch):
        head = logical if branch == "main" else branches.root / "heads" / (branch + ".json")
        paths = (
            branches.manifest_path,
            head,
            head.with_suffix(".snapshot.json"),
            head.with_suffix(".jsonl"),
            SessionStore.header_path_for(head),
        )
        stamps = []
        for path in paths:
            try:
                stamps.append(_stamp(child(self.directory, str(path))))
            except (OSError, ValueError, RuntimeError):
                # Identify a broken or escaping link without following it outside the session directory.
                token = None
                prefix = self.directory
                for part in path.relative_to(self.directory).parts:
                    prefix /= part
                    try:
                        info = prefix.lstat()
                    except (OSError, ValueError):
                        break
                    token = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                    if prefix.is_symlink():
                        break
                stamps.append(("invalid", token))
        return compact(stamps), max((x[3] / 1e9 for x in stamps if x and len(x) == 5), default=0), any(stamps)

    def survey(self, now, *, status_only=False):
        candidates, paused = [], {}
        if not self.directory.is_dir() or not self.archive.is_file():
            return candidates, paused
        with closing(self._archive()) as db:
            rows = db.execute(
                "SELECT id,coalesce(nullif(source_session_key,''),id),title,workspace_key,workspace_root "
                "FROM sessions ORDER BY 2,1"
            ).fetchall()
        projects = project_names(rows)
        states = self.storage.observations()
        for sid, key, title, ws, root in rows:
            if not eligible_key(key):
                continue
            logical = self.directory / (key + ".json")
            branches = ConversationBranches(logical)
            state = states.get(key, {})
            branch = state.get("branch", "main")
            stamp, modified, exists = self._stamp(logical, branches, branch)
            if not exists:
                if state and not status_only and stamp != state["stamp"]:
                    self.storage.observe(key, branch, stamp)
                continue
            if stamp == state.get("stamp"):
                if state["error"] and state["retry_at"] > now:
                    paused[state["error"]] = paused.get(state["error"], 0) + 1
                    continue
                if state["complete"] or (not status_only and now - modified < 1800):
                    continue
            if status_only:
                candidates.append(key)
                continue
            try:
                child(self.directory, str(logical))
                child(self.directory, str(branches.manifest_path))
                store = SessionStore(logical)
                if store.branch_id != branch:
                    branch = store.branch_id
                    stamp, modified, exists = self._stamp(logical, branches, branch)
                for path in (store.legacy_path, store.snapshot_path, store.jsonl_path, store.header_path):
                    child(self.directory, str(path))
                appended = bool(
                    state
                    and branch == state["branch"]
                    and stamp != state["stamp"]
                    and journal_grew(state["stamp"], stamp)
                )
                self.storage.observe(key, branch, stamp, appended=appended)
                if not store.exists or now - modified < 1800:
                    continue
                identity = sources(store)
                candidates.append(
                    Candidate(
                        store,
                        sid,
                        key,
                        title or "",
                        ws or "",
                        root or "",
                        projects.get(ws, ""),
                        identity.signature(),
                        modified,
                        stamp,
                    )
                )
            except (OSError, ValueError, RuntimeError) as exc:
                self.storage.observe(key, branch, stamp)
                self.storage.pause_session(key, stamp, type(exc).__name__, now)
        if not status_only:
            candidates.sort(key=lambda c: (c.modified, c.key))
        return candidates, paused

    def candidates(self, now):
        return self.survey(now)[0]

    def unchanged(self, c: Candidate) -> bool:
        logical = c.store.logical_path
        return self._stamp(logical, ConversationBranches(logical), c.store.branch_id)[0] == c.stamp

    @staticmethod
    def base_hash(store):
        digest = sha256()
        path = base_file(store)
        if path is not None:
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(256 * 1024), b""):
                    digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def verify_prefix(batch, segments, base_hash):
        # read() has already hashed both the checkpoint prefix and the newly parsed
        # segment against one stable file observation. Compare those proofs in memory.
        return batch.identity["segments"] == segments and batch.identity["base_hash"] == base_hash

    def can_publish(self, batch):
        c = batch.candidate
        logical = c.store.logical_path
        branches = ConversationBranches(logical)
        current = self._stamp(logical, branches, c.store.branch_id)[0]
        if current == c.stamp:
            return True
        if not journal_grew(c.stamp, current):
            return False
        # The journal grew *after* read(). Its earlier digest alone cannot distinguish
        # appending from overwriting a prefix and then growing on the same inode.
        with c.store.jsonl_path.open("rb") as handle:
            matches = _matches_segments(handle, batch.identity["segments"], batch.end)
        after = self._stamp(logical, branches, c.store.branch_id)[0]
        if current != after and journal_grew(current, after):
            raise JournalAdvanced
        return matches and after == current

    def read(self, c: Candidate, floor: float, now: float, *, staged=None, force_replay=False) -> Batch | None:
        store = c.store
        read_stamp = staged.get("stamp", c.stamp) if staged else c.stamp
        signature = c.signature if read_stamp == c.stamp else Sources(*json.loads(read_stamp)[1:]).signature()
        cursor = self.storage.cursor(c.key, store.branch_id, signature=signature)
        if cursor is None:
            self.storage.complete_existing(c.key, c.stamp)
            return None
        handle = store.jsonl_path.open("rb") if store.jsonl_path.is_file() else None
        try:
            length = store.committed_size(os.fstat(handle.fileno())) if handle else 0
            if staged and read_stamp != c.stamp:
                # Keep the original part boundaries. A later message belongs to the next scan.
                length = min(length, staged["prefix"][-1][0] if staged["prefix"] else 0)
            resume = (
                not force_replay
                and not cursor.retries
                and _resume(store, handle, cursor, signature, length, prove_prefix=bool(staged))
            )
            start = cursor.offset if resume else 0
            replay = JournalReplay(checkpoint=cursor.checkpoint if resume else None)
            base_hash = cursor.identity.get("base_hash")
            if resume and staged:
                base_hash = self.base_hash(store)
            if not resume:
                base_digest = sha256()
                replay.base(_base(store, digest=base_digest))
                base_hash = base_digest.hexdigest()
            segments = list(cursor.identity["segments"]) if resume else []
            end, digest = start, sha256()
            if handle:
                handle.seek(start)
                while end < length:
                    raw = handle.readline(length - end)
                    if not raw.endswith(b"\n"):
                        break
                    pos = end
                    end += len(raw)
                    digest.update(raw)
                    try:
                        event = json.loads(raw)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(event, dict):
                        replay.event(pos, event)
            if end != start:
                segments.append([end, digest.hexdigest()])
        finally:
            if handle is not None:
                handle.close()
        if not self.unchanged(c):
            return None
        all_turns, _ = turns(replay.records)
        retry_fps = set().union(*cursor.retries.values())
        withdrawn_fps = retry_fps.difference(e.fingerprint for t in all_turns for e in t.messages) if retry_fps else set()
        selected = [
            t
            for t in all_turns
            if t.ts is not None
            and floor <= t.ts <= now
            and not (
                isinstance(t.start.msg.get("metadata"), dict)
                and t.start.msg["metadata"].get("source") == "scheduled_job"
            )
            and any(e.fingerprint not in cursor.seen for e in t.messages)
        ]
        retry_seqs = {e.seq for turn in selected for e in turn.messages if e.fingerprint in retry_fps}
        if not retry_seqs and not any(
            t.kind == "owner" and t.start.fingerprint not in cursor.seen_here for t in selected
        ):
            selected = []
        exclude = frozenset(e.seq for t in selected for e in t.messages if e.fingerprint in cursor.seen)
        used = cursor.archive_users
        moments = [t.ts for t in selected if t.ts is not None]
        moments.extend(
            when
            for t in selected
            for item in t.messages
            if item.seq not in exclude and (when := timestamp(item.msg)) is not None
        )
        if selected:
            with closing(self._archive()) as db:
                archived = db.execute(
                    "SELECT id,role,content,timestamp FROM messages WHERE session_id=? "
                    "AND role IN ('user','assistant') AND timestamp BETWEEN ? AND ? ORDER BY timestamp,id",
                    (c.session_id, min(moments) - 3600, max(moments) + 21600),
                )
                history = History([], selected, replay.stats)
                mapping = None
                if retry_seqs:
                    # Rebuild only the skipped messages' original archive links on the
                    # active head. Other new owners still cannot claim an already-used row.
                    rows = list(archived)
                    recovered = _mapping(History([], all_turns, replay.stats), rows, frozenset())
                    retry_links = {seq: rid for seq, rid in recovered.items() if seq in retry_seqs}
                    reserved = used.union(retry_links.values())
                    mapping = _mapping(
                        history,
                        (row for row in rows if row[1] != "user" or row[0] not in reserved),
                        exclude | retry_seqs,
                    )
                    mapping.update(retry_links)
                sc = clean_session(
                    c.key,
                    history,
                    (row for row in archived if row[1] != "user" or row[0] not in used),
                    exclude_seqs=exclude,
                    mapping=mapping,
                )
        else:
            sc = clean_session(c.key, History([], [], replay.stats), ())
        source = (
            "weixin"
            if c.key.startswith("channel_") and "_private_" in c.key
            else "personal"
            if c.key == "personal"
            else "desktop"
        )
        session = Session(c.key, c.title, c.workspace, c.root, c.project, source, "", replay.stats, sc)
        inputs = parts(sc, c.title, source, c.project)
        used.update(int(e.ref[8:]) for e in sc.evidence.values() if e.short.startswith("u") and e.ref)
        checkpoint = replay.checkpoint(continuation_entry)
        checkpoint["archive_users"] = sorted(used)
        by_seq = {e.seq: e.fingerprint for t in selected for e in t.messages if e.seq not in exclude}
        # A part's visible IDs identify its messages. Non-citable rows (e.g. hidden tool results)
        # also advance once, in the last row of the atomic batch.
        fp_parts = [
            {by_seq[seq] for short in part.ids if (seq := int(short[1:].split(".")[0])) in by_seq} for part in inputs
        ]
        if fp_parts:
            fp_parts[-1].update(set(by_seq.values()).difference(*fp_parts))
        else:
            fp_parts.append(set(by_seq.values()))
        day = next((t.ts for t in selected if t.ts is not None), now)
        return Batch(
            c,
            cursor,
            session,
            start,
            end,
            {"signature": signature, "segments": segments, "base_hash": base_hash},
            checkpoint,
            inputs,
            fp_parts,
            withdrawn_fps,
            local_day(day),
            read_stamp,
        )
