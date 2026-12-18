"""Reconcile skipped Wiki edits with live evidence. No model calls or session discovery."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
import json
import re
import sqlite3

from ..conversation_branches import ConversationBranches
from ..history_receipts import sources
from ..memory_records import MemoryRecord, holds_at
from ..session_store import SessionStore
from .clean import redact
from .common import child, compact
from .history import JournalReplay, _base, turns
from .model import contains_key
from .pages import Claim, _leaks, page_claims, sorted_claim_ids
from .read import readable_page
from .source import eligible_key
from .store import _claim, pass_state


def digest_id(cid: str) -> int:
    # save_digests reserves forty permanent slots per digest, including after credential removal.
    return (int(cid[1:]) - 1) // 40 + 1


def skipped_ids(op, digest_ids):
    """Older logs may only have cites. Never re-offer prior page citations as new evidence."""
    keys = set()
    for cid in op.get("lost", op.get("cites")) or []:
        if isinstance(cid, str) and re.fullmatch(r"c[1-9]\d{0,17}", cid) and digest_id(cid) in digest_ids:
            keys.add(cid)
    return keys


def forgotten_refs(db):
    """A forgotten page can have several source references and no single source_message_id."""
    return {row[0] for row in db.execute(
        "SELECT source_message_id FROM memory_records WHERE status='forgotten' AND source_message_id!='' "
        "UNION ALL SELECT json_extract(c.value,'$.ref') FROM memory_records r, "
        "json_each(r.metadata_json,'$.citations') c "
        "WHERE r.kind='page' AND r.status='forgotten' AND c.type='object'")}


def normalized(text):
    return " ".join(text.split())


@dataclass
class Loss:
    cid: str
    origin: int
    page: str
    before: str | None
    state: str = "ready"
    claim: Claim | None = None


@dataclass
class Inventory:
    losses: dict[str, Loss] = field(default_factory=dict)
    heads: dict[str, MemoryRecord] = field(default_factory=dict)
    rows: dict[int, dict] = field(default_factory=dict)
    causes: Counter = field(default_factory=Counter)
    passes: Counter = field(default_factory=Counter)
    attempts: int = 0
    recovered_checks: int = 0

    @property
    def counts(self):
        return Counter(item.state for item in self.losses.values())

    def groups(self):
        grouped = defaultdict(list)
        for item in self.losses.values():
            if item.state == "ready" and item.claim:
                grouped[item.page, item.claim.workspace].append(item)
        for batch in grouped.values():
            for i in range(0, len(batch), 40):
                yield batch[i:i + 40]


class SourceChecks:
    """Look up only referenced sessions. Replay only changed heads to detect a prefix undo."""

    def __init__(self, source):
        self.source = source
        self.verified = {}

    def _active(self, key, branch, signature):
        root = self.source.directory
        if not eligible_key(key):
            return "withdrawn"
        path = child(root, key + ".json")
        child(root, str(ConversationBranches(path).manifest_path))
        store = SessionStore(path)
        if store.branch_id != branch:
            return "withdrawn"
        for file in (store.legacy_path, store.snapshot_path, store.jsonl_path, store.header_path):
            child(root, str(file))
        if not store.exists:
            return "source_missing"
        live = sources(store).signature()
        if signature and signature == live:
            return None
        cache_key = key, branch, live
        if cache_key not in self.verified:
            replay = JournalReplay()
            replay.base(_base(store))
            reset = 0
            for position, event in store.history_records():
                # Existing Wiki history retains reset conversations for analysis. Recovery is
                # stricter: do not reintroduce previously unpublished material after a clear.
                if event.get("type") == "replace" and event.get("messages") == []:
                    reset = replay.sequence
                replay.event(position, event)
            if sources(store).signature() != live:
                return "source_changed"
            self.verified[cache_key] = {e.seq: e.fingerprint for t in turns(replay.records)[0]
                                        for e in t.messages if e.seq > reset}
        return self.verified[cache_key]

    def check(self, claim: Claim, row: dict, db) -> str:
        key = row["session_key"]
        if not claim.refs or claim.session != key:
            return "source_missing"
        session = db.execute("SELECT id,workspace_key FROM sessions WHERE source_session_key=? "
                             "OR (coalesce(source_session_key,'')='' AND id=?)", (key, key)).fetchone()
        if not session:
            return "source_missing"
        if (session[1] or "") != claim.workspace:
            return "cross_project"
        try:
            active = self._active(key, row["branch"], json.loads(row["file_identity"]).get("signature"))
        except (OSError, ValueError, RuntimeError, KeyError):
            return "source_missing"
        if isinstance(active, str):
            return active
        fingerprints = set(json.loads(row["fingerprints"]))
        for ref in claim.refs:
            if not ref.ref or not ref.ts:
                return "source_missing"
            short = re.fullmatch(r"([uat])(\d+)(?:\.\d+)?", ref.short)
            if not short or (active is not None and active.get(int(short[2])) not in fingerprints):
                return "withdrawn"
            if match := re.fullmatch(r"archive:(\d{1,18})", ref.ref):
                role = {"a": "assistant", "u": "user"}.get(short[1])
                archived = db.execute("SELECT content FROM messages WHERE id=? AND session_id=? AND role=?",
                                      (int(match[1]), session[0], role)).fetchone()
                if not archived or not archived[0]:
                    return "source_missing"
                # Archive ids can be reused when a user restores a different archive. Check the
                # original redacted excerpt locally. Neither excerpt nor archive body enters the packet.
                if ref.excerpt and normalized(ref.excerpt).casefold() not in normalized(redact(archived[0])).casefold():
                    return "source_changed"
            elif not ref.ref.startswith(("tool:" + key + ":", "delivery:" + key + ":")):
                return "source_missing"
        return ""

    def validate(self, entries: list[Loss], rows: dict[int, dict]):
        if not entries:
            return
        try:
            with closing(self.source._archive()) as db:
                db.execute("BEGIN")
                for item in entries:
                    if item.claim:
                        reason = self.check(item.claim, rows[digest_id(item.cid)], db)
                        if reason:
                            item.state = reason
        except (OSError, sqlite3.Error):
            for item in entries:
                item.state = "source_missing"


def _lineage(head, before, records):
    seen = set()
    while head and head.record_id not in seen:
        if head.record_id == before:
            return True
        seen.add(head.record_id)
        head = records.get(head.supersedes_id)
    return False


def _scan(store, db, now, keys, *, only=None):
    report = Inventory()
    candidates = defaultdict(list)
    hashes = {}
    recovery = {r["pass_id"] for r in db.execute("SELECT DISTINCT pass_id FROM wiki_recovery_items WHERE pass_id IS NOT NULL")}
    parents = dict(db.execute(
        "SELECT c.pass_id,c.parent FROM wiki_merge_coverage c JOIN wiki_passes p ON p.id=c.pass_id "
        "WHERE c.parent IS NOT NULL AND p.status!='undone'"))
    for row in db.execute("SELECT id,digest_ids,operations,status FROM wiki_passes ORDER BY id"):
        ops = json.loads(row["operations"])
        state = row["status"]
        report.passes[pass_state(ops) if state == "done" else state] += 1
        for op in ops:
            if op.get("after") and op.get("written_hash"):
                hashes[op["after"]] = op["written_hash"]
            check = op.get("version_check", {})
            report.recovered_checks += int(check.get("result") == "confirmed" and "skipped" not in op)
            if "skipped" not in op or state == "failed" or row["id"] in recovery:
                continue
            report.causes[op.get("cause", op["skipped"])] += op.get("count", 1)
            ids = skipped_ids(op, set(json.loads(row["digest_ids"])))
            report.attempts += len(ids)
            for cid in sorted_claim_ids(ids):
                if only is None or cid in only:
                    candidates[cid].append((row["id"], op))
    if not candidates:
        return report
    records, used, historical, forgotten, unavailable = {}, set(), set(), set(), set()
    for row in db.execute("SELECT * FROM memory_records WHERE kind='page' ORDER BY created_at,id"):
        record = store.repo._from_row(row)
        meta = record.metadata
        if not readable_page(meta):
            continue
        pid = meta["page"]["id"]
        records[record.record_id] = record
        refs = page_claims(meta["page"]) | {c["claim"] for c in meta["citations"]}
        if record.status == "forgotten":
            forgotten.update(refs)
            unavailable.add(pid)
        elif record.status == "active" and holds_at(record.valid_until, now):
            used.update(refs)
            report.heads[pid] = record
        else:
            historical.update(refs)
    withdrawn_refs = forgotten_refs(db)
    dispositions = {r["claim_id"]: r["state"] for r in db.execute(
        "SELECT claim_id,state FROM wiki_recovery_items WHERE state IN ('recovered','duplicate','obsolete',"
        "'ignored','rolled_back') ORDER BY run_id")}
    needed = {digest_id(cid) for cid in candidates.keys() | used if re.fullmatch(r"c[1-9]\d{0,17}", cid)}
    claims = {}
    for row in db.execute("SELECT id,session_key,branch,file_identity,fingerprints,claims,pass_id,status FROM wiki_digests "
                          "WHERE id IN (SELECT value FROM json_each(?))", (compact(sorted(needed)),)):
        report.rows[row["id"]] = dict(row)
        for raw in json.loads(row["claims"]):
            if (raw["id"] in candidates or raw["id"] in used) and digest_id(raw["id"]) == row["id"]:
                try:
                    claims[raw["id"]] = _claim(raw)
                except (TypeError, KeyError):
                    # A partial historical record is not authority to reconstruct missing evidence.
                    continue
    exact = {(claims[c].workspace, claims[c].subject, claims[c].kind, normalized(claims[c].text))
             for c in used if c in claims}
    lines = set()
    for pid, record in report.heads.items():
        for section in ("current", "history"):
            for line in record.metadata["page"][section]:
                scopes = {claims[c].workspace for c in line["cites"] if c in claims}
                if len(scopes) == 1:
                    lines.add((pid, next(iter(scopes)), normalized(line["text"])))
    for cid, origins in candidates.items():
        # Prefer a verifiable living destination. Never move evidence from a forgotten page.
        choices = [(n, op) for n, op in origins if op.get("page") in report.heads]
        matching = [(n, op) for n, op in choices if cid in claims and
                    report.heads[op["page"]].metadata.get("workspace_key") == claims[cid].workspace]
        origin, op = (matching or choices or origins)[0]
        page = op.get("page", "")
        item = report.losses[cid] = Loss(cid, origin, page, op.get("before"), claim=claims.get(cid))
        claim, row, head = item.claim, report.rows.get(digest_id(cid)), report.heads.get(page)
        if cid in used:
            item.state = "recovered" if dispositions.get(cid) == "recovered" else "covered"
        elif cid in forgotten or any(o.get("page") in unavailable for _, o in origins):
            item.state = "forgotten"
        elif cid in dispositions:
            item.state = {"recovered": "expired", "rolled_back": "withdrawn"}.get(dispositions[cid], str(dispositions[cid]))
        elif cid in historical:
            item.state = "expired"
        elif not row or not claim:
            item.state = "source_missing"
        elif (row["status"] not in ("merged", "pending") or row["pass_id"] != parents.get(origin, origin)
              or claim.kind == "howto"):
            item.state = "withdrawn"
        elif any(r.ref in withdrawn_refs or (r.ref or "").removeprefix("archive:") in withdrawn_refs for r in claim.refs):
            item.state = "forgotten"
        elif not head:
            item.state = "page_deleted" if page else "no_target"
        elif not _lineage(head, item.before, records):
            item.state = "stale_snapshot"
        elif head.metadata["scope"] == "project" and head.metadata["workspace_key"] != claim.workspace:
            item.state = "cross_project"
        elif hashes.get(head.record_id) and hashes[head.record_id] != sha256(head.content.encode()).hexdigest():
            item.state = "concurrent_change"
        elif _leaks(claim.wire()) or contains_key((claim.wire(), head.metadata["page"]), keys):
            item.state = "sensitive"
        elif ((claim.workspace, claim.subject, claim.kind, normalized(claim.text)) in exact
              or (page, claim.workspace, normalized(claim.text)) in lines):
            item.state = "duplicate"
    return report


def inventory(store, now, *, keys=(), source_checks=None, only=None, connection=None):
    if connection is None:
        with store.repo.core_transaction(write=False) as db:
            report = _scan(store, db, now, keys, only=only)
    else:
        report = _scan(store, connection, now, keys, only=only)
    if source_checks:
        source_checks.validate([item for item in report.losses.values() if item.state == "ready"], report.rows)
    return report
