"""Read the idle active head at a byte cursor, without a writer lease or journal repairs."""

from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from functools import cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3

from ..context_compressor import ContextCompressor
from ..conversation_branches import ConversationBranches
from ..history_receipts import Sources, _stamp, matching_chain, sources
from ..session_recall import turn_receipts
from ..session_identity import RETAINED_PREFIX
from ..session_store import SessionStore
from . import input_coverage
from .clean import _mapping, clean_session, continuation_entry, parts
from .common import ARCHIVE_SKEW, child, compact, input_identity, local_day
from .history import (
    History,
    JournalReplay,
    Turn,
    _base,
    _identity,
    base_file,
    body,
    kind,
    msg_key,
    private_notice,
    timestamp,
    turns,
)
from .session import Session, project_names
from .store import Cursor, WikiStore


def eligible_key(key: str) -> bool:
    return bool(
        key
        and key not in {".", ".."}
        and "/" not in key
        and "\\" not in key
        and not key.lower().startswith(("hermes:", "session_api_", RETAINED_PREFIX))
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


def _same_journal_grew(journal, current) -> bool:
    return bool(
        journal
        and current
        and len(journal) == len(current) == 5
        and journal[:2] == current[:2]
        and journal[1]
        and current[2] > journal[2]
    )


def journal_grew(before: str, after: str) -> bool:
    old, new = json.loads(before), json.loads(after)
    # Manifest, legacy file and snapshot must match. The normal append also rewrites the header.
    return old[:3] == new[:3] and _same_journal_grew(old[3], new[3])


def journal_renamed(before: str, after: str) -> bool:
    # A same-volume rename can change ctime. A simultaneous append can also
    # grow the same journal and rewrite its header. The writer verifies the
    # staged byte prefix and the archive before keeping any paid part.
    old, new = json.loads(before), json.loads(after)
    if len(old) != 5 or len(new) != 5 or old[0] != new[0]:
        return False

    def same(a, b):
        return a == b or (isinstance(a, list) and isinstance(b, list)
                          and len(a) == len(b) == 5 and a[1] and a[:4] == b[:4])

    if not same(old[1], new[1]) or not same(old[2], new[2]):
        return False
    return (same(old[3], new[3]) and same(old[4], new[4])) or _same_journal_grew(old[3], new[3])


def _resume(store, handle, cursor, signature, length, *, prove_prefix=False):
    if not cursor.row_id or cursor.offset > length:
        return False
    previous = cursor.identity
    old = json.loads(previous["signature"])
    new = json.loads(signature)
    # Receipt signatures include the legacy file, snapshot, journal and header stamps.
    if (old[3] or [])[:2] != (new[3] or [])[:2]:
        return False
    if old[:3] != new[:3]:
        # Moving the same snapshot changes ctime. Before carrying a held
        # notification across it, prove both the snapshot and the journal bytes.
        if (not cursor.checkpoint.get("owner_moved") or not journal_renamed(previous["signature"], signature)
                or previous.get("base_hash") != SessionSource.base_hash(store)):
            return False
        prove_prefix = True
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


def _read_events(handle, replay, start, length, digest, *, snapshot=None):
    """Read only committed events. A snapshot is evidence only at an exact event boundary."""
    handle.seek(start)
    end = start
    matched = snapshot is not None and replay.final == snapshot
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
            if snapshot is not None and not matched and len(replay.final) == len(snapshot):
                matched = replay.final == snapshot
    return end, matched


def _checkpoint_identities(store, handle, cursor):
    """Recover occurrence identities, never sequence numbers, from the exact checkpoint head."""
    state = cursor.checkpoint
    digest = sha256()
    messages = _base(store, digest=digest)[: state.get("journal_seed")]
    if digest.hexdigest() != cursor.identity.get("base_hash"):
        return {}
    position = handle.tell()
    try:
        if not _matches_segments(handle, cursor.identity["segments"], cursor.offset):
            return {}
        handle.seek(0)
        lines = iter(lambda: handle.readline(cursor.offset - handle.tell()), b"")
        _, valid = store._replay_lines(lines, {}, messages, track_lifecycle=False)
    finally:
        handle.seek(position)
    pairs = state["current"]
    if not valid or compact([msg_key(m) for m in messages]) != compact([k for _, k in pairs]):
        return {}
    return {seq: _identity(m) for (seq, _), m in zip(pairs, messages)}


def _journal_across_snapshot(handle, cursor: Cursor, signature: str, length, snapshot):
    """Reconstruct the old checkpoint before applying a refreshed, possibly compacted head.

    Seeding a replay with the new snapshot would renumber old messages and then
    apply the compaction a second time. Trust the journal only when both the
    old checkpoint and the new snapshot can be reproduced from those bytes.
    """
    if not handle or not cursor.offset or cursor.offset > length:
        return None
    old = json.loads(cursor.identity["signature"])
    new = json.loads(signature)
    if old[:2] != new[:2] or old[2] == new[2] or not old[3] or old[3][:2] != (new[3] or [])[:2]:
        return None
    if not _matches_segments(handle, cursor.identity["segments"], cursor.offset):
        return None
    replay, digest = JournalReplay(), sha256()
    end, _ = _read_events(handle, replay, 0, cursor.offset, digest)
    prior = cursor.checkpoint
    if end != cursor.offset:
        return None
    seed = 0
    if replay.sequence != prior.get("sequence") and prior.get("tail") and not prior.get("pending_completions"):
        # A legacy session can have messages only in its original snapshot.
        # The old open-call checkpoint must prove the whole proposed prefix,
        # including its tool arguments and disclosure class, before using it.
        seed = len(prior.get("current", []))
        replay = JournalReplay()
        replay.base(snapshot[:seed])
    if replay.sequence != prior.get("sequence") or replay.counts != prior.get("counts"):
        return None
    observed = [[e.seq, key] for e, key in zip(replay.current, replay.keys)]
    if compact(observed) != compact(prior.get("current")):
        return None
    if prior.get("tail") and replay.checkpoint(continuation_entry)["tail"] != prior["tail"]:
        return None
    end, matched = _read_events(handle, replay, end, length, digest, snapshot=snapshot)
    return (replay, end, digest, seed) if matched else None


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


def _input_identity(candidate: Candidate, receipts: dict[int, str]) -> str:
    return input_identity(candidate.session_id, candidate.workspace, candidate.root, candidate.store.branch_id, receipts)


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
    receipts: dict[int, str]
    expected: dict[str, tuple[int, bool]]

    @property
    def evidence(self):
        return _input_identity(self.candidate, self.receipts)


def _compacted_completions(db, candidate, replay, selected, reserved):
    """Prove a removed notification independently of the owner's archive row."""
    for turn in selected:
        start = turn.start
        if start.seq not in replay.compacted or start.msg.get("provenance") != "background_completion":
            continue
        text, ts = body(start.msg), turn.ts
        if not text or ts is None or private_notice(start.msg):
            continue
        rows = db.execute(
            "SELECT id,timestamp FROM messages WHERE session_id=? AND role='user' AND content=? "
            "AND timestamp BETWEEN ? AND ? LIMIT 2",
            (candidate.session_id, text, ts - ARCHIVE_SKEW, ts + ARCHIVE_SKEW),
        ).fetchall()
        if len(rows) != 1 or rows[0][0] in reserved:
            continue
        mid, stamp = rows[0]
        if not any(
            e is not start
            and e.msg.get("role") == "user"
            and (at := timestamp(e.msg)) is not None
            and abs(at - stamp) <= ARCHIVE_SKEW
            and body(e.msg) == text
            for e in replay.records
        ):
            yield start.seq, mid


def _surviving_step(turn, replay, active):
    """Only a still-present result of this exact task can stand in for its compacted opening."""
    steps = turn.messages[1:]
    end = replay.compacted[turn.start.seq]
    if not steps or steps[0].seq > end or steps[0].seq not in active:
        return None
    position = active[steps[0].seq]
    for i, step in enumerate(steps, position):
        if active.get(step.seq) != i:
            return None
        raw = replay.final[i]
        if raw != step.msg and not (
            step.msg.get("tool_calls") and ContextCompressor._truncate_tool_args([deepcopy(step.msg)]) == [raw]
        ):
            return None
    return position


def _select_turns(
    candidate: Candidate,
    replay: JournalReplay,
    cursor: Cursor,
    selected: list[Turn],
    mapping: dict,
    retry_seqs: set[int],
    receipts: dict[int, str],
    *,
    continuous: bool,
) -> tuple[list[Turn], dict]:
    """Retain proven continuations. A notification alone must never trigger an outbound request."""
    prior = cursor.checkpoint if continuous else {}
    scope = sha256(
        compact([candidate.session_id, candidate.workspace, candidate.root, candidate.store.branch_id]).encode()
    ).hexdigest()
    owner_mid = prior.get("owner_mid", 0)
    same = (
        prior.get("owner_scope") == scope
        and isinstance(owner_mid, int)
        and owner_mid in receipts
        and prior.get("owner_receipt") == receipts[owner_mid]
    )
    active = {e.seq: i for i, e in enumerate(replay.current)}
    previous = prior.get("owner_seq") if same else None
    if previous not in active and previous not in replay.compacted:
        previous = None
    owner = previous if not prior.get("pending_only") else None
    survivors = {
        t.start.seq: pos
        for t in selected
        if t.start.seq in replay.compacted
        and t.start.msg.get("provenance") == "background_completion"
        and mapping.get(t.start.seq) in receipts
        and (pos := _surviving_step(t, replay, active)) is not None
    }

    def still_linked(opening, notice):
        position = active.get(notice, survivors.get(notice))
        if opening is None or position is None:
            return False
        if opening in active:
            return active[opening] < position
        return notice <= replay.compacted.get(opening, 0)

    held = {seq for seq in prior.get("pending_completions", ()) if still_linked(previous, seq)}
    cutoff = prior.get("sequence", 0)
    if prior:
        # Reading the full prefix does not put unrelated skipped turns back in scope.
        selected = [
            t
            for t in selected
            if t.start.seq > cutoff
            or t.start.seq in held
            or (t.kind == "owner" and t.messages[-1].seq > cutoff)
            or any(e.seq in retry_seqs for e in t.messages)
        ]
    # Even an undated, excluded or unproved owner breaks the previous task's
    # association. Identify the boundaries before filtering unproved suffixes.
    openings = {
        e.seq
        for e in replay.records
        if e.seq > cutoff
        and not e.undone
        and e.msg.get("role") == "user"
        and not e.compaction_summary
        and kind(e.msg) == "owner"
    }
    valid = []
    for turn in selected:
        start = turn.start
        late = turn.kind == "owner" and start.fingerprint in cursor.seen_here
        if (start.needs_owner_proof and start.seq not in mapping and start.fingerprint not in cursor.seen) or (
            late and start.seq != owner and not any(e.seq in retry_seqs for e in turn.messages)
        ):
            for entry in turn.messages:
                entry.generated = True  # Never carry an unverified open tail into the next scan.
            continue
        valid.append(turn)
    new = [
        t.start
        for t in valid
        if t.kind == "owner"
        and t.start.seq in openings
        and t.start.seq not in retry_seqs
        and t.start.fingerprint not in cursor.seen
    ]
    anchored = {e.seq for e in new if (e.seq in active or e.seq in replay.compacted) and mapping.get(e.seq) in receipts}
    # Determine ownership in observation order, before compaction moved or
    # removed any opening. A compacted notice requires its own surviving results.
    permitted = set(held)
    current = owner
    for entry in replay.records:
        if entry.seq <= cutoff:
            continue
        if entry.seq in openings:
            current = entry.seq if entry.seq in anchored else None
        elif entry.msg.get("provenance") == "background_completion" and still_linked(current, entry.seq):
            permitted.add(entry.seq)
    if current not in active:
        current = None
    linked = []
    for turn in valid:
        start = turn.start
        if start.msg.get("provenance") == "background_completion":
            # Reuse by msg_key alone can hide a change of disclosure class during replace.
            present = start.seq in active and start.msg == replay.final[active[start.seq]]
            if (
                (not present and start.seq not in survivors)
                or private_notice(start.msg)
                or (start.seq not in retry_seqs and start.seq not in permitted)
            ):
                held.discard(start.seq)
                continue
        linked.append(turn)
    state = {}
    if not anchored and owner is not None:
        held.update(
            t.start.seq
            for t in linked
            if t.start.msg.get("provenance") == "background_completion" and t.start.seq not in retry_seqs
        )
    if not new:
        # The opening may have been processed before a tool finished. Only its unseen
        # steps are emitted (exclude_seqs), using the sanitized continuation checkpoint.
        linked = [t for t in linked if t.kind == "owner" or any(e.seq in retry_seqs for e in t.messages)]
    if held and not anchored:
        # Only the previous owner's notices can be deferred. If an unverified
        # user intervened, that proof may release those notices and nothing else.
        state["pending_completions"] = sorted(held)
        if current is None:
            current = previous
            state["pending_only"] = True
        linked = [t for t in linked if t.start.seq not in held]
    if current is not None:
        if current in anchored:
            owner_mid = mapping[current]
        state.update(owner_scope=scope, owner_seq=current, owner_mid=owner_mid, owner_receipt=receipts[owner_mid])
    return linked, state


class SessionSource:
    def __init__(self, directory: Path, archive: Path, storage: WikiStore):
        self.directory, self.archive, self.storage = directory.resolve(), archive.resolve(), storage

    def _archive(self):
        return sqlite3.connect(self.archive.as_uri() + "?mode=ro", uri=True)

    def _retry_inputs(self, candidate: Candidate, cursor: Cursor) -> tuple[dict[int, str], set[str]]:
        """Changing the digest model cannot renew permission for an old continuation."""
        if not cursor.retry_guards:
            return {}, set()
        ids = {mid for guard in cursor.retry_guards.values() for mid in guard["users"]}
        with closing(self._archive()) as db:
            proofs = turn_receipts(db, ids, scope=candidate.key)
        allowed, withdrawn = {}, set()
        for rid, guard in cursor.retry_guards.items():
            group = {mid: proofs[mid] for mid in guard["users"] if mid in proofs}
            if _input_identity(candidate, group) == guard["evidence"]:
                allowed.update(group)
            else:
                # Retain these fingerprints on the original row. They must not be
                # folded into a new, independently retryable part.
                cursor.expired_retries.add(rid)
                withdrawn.update(cursor.retries[rid])
        return allowed, withdrawn

    def _stamp(self, logical, branches, branch, *, strict=False):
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
                if strict:
                    raise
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
                if state["complete"] or (not status_only and now - modified < input_coverage.IDLE_SECONDS):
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
                if (not appended and state and branch == state["branch"] and stamp != state["stamp"]
                        and journal_renamed(state["stamp"], stamp)):
                    appended = bool(self.storage.staged(key, state["stamp"]).get("renamed_from"))
                self.storage.observe(key, branch, stamp, appended=appended)
                if not store.exists or now - modified < input_coverage.IDLE_SECONDS:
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

    def matches_archive(self, batch: Batch) -> bool:
        """A journal path can survive a workspace move or replacement of the archive."""
        c = batch.candidate
        manifest = ConversationBranches(c.store.logical_path).manifest_path
        current = _stamp(child(self.directory, str(manifest)))
        if compact(current) != compact(json.loads(c.stamp)[0]):
            return False
        with closing(self._archive()) as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT coalesce(nullif(source_session_key,''),id),coalesce(workspace_key,''),"
                "coalesce(workspace_root,'') FROM sessions WHERE id=?",
                (c.session_id,),
            ).fetchone()
            return row == (c.key, c.workspace, c.root) and (
                turn_receipts(db, batch.receipts, scope=c.key) == batch.receipts
            )

    def can_publish(self, batch):
        if not self.matches_archive(batch):
            return False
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
            # Proof of continuity is independent of where parsing starts.
            # A retry needs old text, but it cannot consume the newer task's evidence.
            continuous = not force_replay and _resume(
                store, handle, cursor, signature, length, prove_prefix=bool(staged or cursor.retries)
            )
            resume = continuous and not cursor.retries and not cursor.checkpoint.get("pending_completions")
            start = cursor.offset if resume else 0
            restore = cache(lambda: _checkpoint_identities(store, handle, cursor)) if resume and handle else None
            replay = JournalReplay(checkpoint=cursor.checkpoint if resume else None, restore=restore)
            base_hash = cursor.identity.get("base_hash")
            seed = cursor.checkpoint.get("journal_seed") if continuous else None
            restored = None
            if resume and staged:
                base_hash = self.base_hash(store)
            if not resume:
                base_digest = sha256()
                base = _base(store, digest=base_digest)
                base_hash = base_digest.hexdigest()
                if not continuous and not force_replay:
                    restored = _journal_across_snapshot(handle, cursor, signature, length, base)
                if not restored:
                    replay.base(base if seed is None else base[:seed])
            segments = list(cursor.identity["segments"]) if resume else []
            end, digest = start, sha256()
            if restored:
                replay, end, digest, seed = restored
                continuous = True
            elif handle:
                end, _ = _read_events(handle, replay, start, length, digest)
            if end != start:
                segments.append([end, digest.hexdigest()])
        finally:
            if handle is not None:
                handle.close()
        if not self.unchanged(c):
            return None
        all_turns, _ = turns(replay.records)
        original_proofs, expired = self._retry_inputs(c, cursor)
        cursor.seen.update(expired)
        cursor.seen_here.update(expired)
        retry_fps = set().union(*cursor.retries.values()) - expired
        withdrawn_fps = (
            retry_fps.difference(e.fingerprint for t in all_turns for e in t.messages) if retry_fps else set()
        )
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
        exclude = frozenset(e.seq for t in selected for e in t.messages if e.fingerprint in cursor.seen)
        used = cursor.archive_users
        mapping = {}
        moments = [t.ts for t in selected if t.ts is not None]
        moments.extend(
            when
            for t in selected
            for item in t.messages
            if item.seq not in exclude and (when := timestamp(item.msg)) is not None
        )
        receipts: dict[int, str] = {}
        previous_owner = cursor.checkpoint.get("owner_mid") if continuous else None
        with closing(self._archive()) as db:
            db.execute("BEGIN")
            # A full replay for retry/held work also contains old notices. Do
            # not let them absorb newly archived rows with the same text.
            cutoff = cursor.checkpoint.get("sequence", 0) if continuous else 0
            expected, through = input_coverage.candidates(
                db, c, cursor, now, (e for e in replay.records if e.seq > cutoff), complete=read_stamp == c.stamp
            )
            if selected or previous_owner:
                archived = db.execute(
                    "SELECT id,role,content,timestamp FROM messages WHERE session_id=? "
                    "AND role IN ('user','assistant') AND timestamp BETWEEN ? AND ? ORDER BY timestamp,id",
                    (c.session_id, min(moments, default=now) - ARCHIVE_SKEW, max(moments, default=now) + 21600),
                )
                history = History([], selected, replay.stats)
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
                else:
                    mapping = _mapping(
                        history, (row for row in archived if row[1] != "user" or row[0] not in used), exclude
                    )
                if replay.compacted:
                    mapping.update(_compacted_completions(db, c, replay, selected, used.union(mapping.values())))
                ids = set(mapping.values())
                if previous_owner:
                    ids.add(previous_owner)
                receipts = turn_receipts(db, ids, scope=c.key)
        # Recheck these proofs at dispatch and publication even if a retried
        # fragment only contains a tool result and no text from its owner.
        receipts.update(original_proofs)
        selected, state = _select_turns(
            c, replay, cursor, selected, mapping, retry_seqs, receipts, continuous=continuous
        )
        sc = clean_session(c.key, History([], selected, replay.stats), (), exclude_seqs=exclude, mapping=mapping)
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
        checkpoint.update(state)
        if seed is not None:
            # Full replays for held notices must start with the same initial
            # message count. The rest of the snapshot is already in the journal.
            checkpoint["journal_seed"] = seed
        if through is not None:
            checkpoint["input_through"] = through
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
            receipts,
            expected,
        )
