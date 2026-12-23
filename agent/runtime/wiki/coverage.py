"""Account for a daily merge using the claims actually sent and the pages actually committed."""

from __future__ import annotations

from dataclasses import dataclass, field
import json

from .common import compact
from .losses import Loss, SourceChecks
from .pages import is_merge_note, sorted_claim_ids
from .preferences import Paused
from .store import forgotten_refs, has_forgotten_source, page_conflict


@dataclass
class Coverage:
    authorization: str
    parent: int | None = None
    skips: dict[str, str] = field(default_factory=dict)
    reads: dict[str, str] = field(default_factory=dict)
    unavailable: dict[str, str] = field(default_factory=dict)

    def writes(self, items, snapshot):
        """Separate non-writing notes before indexing operations for the 8-write cap and repairs."""
        writes = []
        claims = {c.id for c in snapshot.new}
        for op in items:
            if not is_merge_note(op):
                writes.append(op)
                continue
            ids = op.get("claims")
            if not isinstance(ids, list) or not ids or not all(isinstance(c, str) and c in claims for c in ids):
                continue
            if op["op"] == "skip":
                reason = op.get("reason")
                if reason in ("duplicate", "obsolete", "low_value"):
                    self.skips.update(dict.fromkeys(ids, reason))
            else:
                pid = op.get("page")
                if isinstance(pid, str) and pid in snapshot.wiki.catalog and pid not in snapshot.wiki.presented:
                    self.reads.update(dict.fromkeys(ids, pid))
        return writes

    def record(self, db, pid, new, used, log):
        """Every unaccounted ID gets one chance to be merged, never the full digest again."""
        missing = {c.id for c in new} - used
        unbound = set()
        for op in log:
            if op.get("skipped") == "unread":
                # The rejected body is untrusted. The target is useful for selecting the next prompt.
                if not op["cites"]:
                    unbound.add(op["page"])
                self.reads.update(dict.fromkeys(op["cites"], op["page"]))
                op["lost"] = []  # The historical recovery path must not also replay these IDs.
            elif "skipped" in op:
                missing.difference_update(op.get("cites", ()))
        # A retire has no citations. Only use it as a hint if there is a single target.
        hint = next(iter(unbound)) if len(unbound) == 1 else ""
        ignored = {k: v for k, v in self.skips.items() if k in missing and k not in self.reads}
        remaining = {k: self.reads.get(k, hint) for k in sorted_claim_ids(missing - ignored.keys())}
        state = ("incomplete" if self.parent else "pending") if remaining else "done"
        if self.unavailable:
            remaining.update(dict.fromkeys(self.unavailable, ""))
            state = next(iter(self.unavailable.values()))
        db.execute(
            "INSERT INTO wiki_merge_coverage(pass_id,parent,total,ignored,remaining,state,authorization) "
            "VALUES(?,?,?,?,?,?,?)",
            (pid, self.parent, len(new), compact(ignored), compact(remaining), state, self.authorization),
        )
        if self.parent:
            db.execute("UPDATE wiki_merge_coverage SET state='followed' WHERE pass_id=?", (self.parent,))
        return remaining


def describe(row):
    remaining = json.loads(row["remaining"])
    skipped = len(json.loads(row["ignored"]))
    reads = sum(bool(page) for page in remaining.values())
    parts = []
    if row["parent"]:
        parts.append(f"补跑 #{row['parent']}")
    if skipped:
        parts.append(f"主动跳过 {skipped}/{row['total']}（{skipped / row['total']:.0%}）")
    if remaining and row.get("status") != "undone":
        state = {"pending": "待补跑", "followed": "已补跑", "sending": "补跑结果未确认", "incomplete": "未完成"}.get(
            row["state"], "未完成 " + row["state"]
        )
        parts.append(f"{state}（补读 {reads}，漏提 {len(remaining) - reads}）")
    return " · ".join(parts)


class Supplement(Coverage):
    """One filtered merge of the remaining IDs, using the original digest and source proofs."""

    def __init__(self, writer, row):
        super().__init__(row["authorization"], row["pass_id"])
        self.store = writer.storage
        self.checks = SourceChecks(writer.source)
        self.remaining = json.loads(row["remaining"])
        self.requested: set[str] = set()

    def prepare(self, keys):
        with self.store.repo.core_transaction(write=False) as db:
            self.rows = self._digests(db)
        self.block = []
        for row in self.rows.values():
            selected = [c for c in json.loads(row["claims"]) if c["id"] in self.remaining]
            if selected:
                self.block.append({**row, "claims": compact(selected)})
        snapshot = self.store.snapshot(self.block)
        snapshot.exclude_credentials(keys)
        self.snapshot = snapshot
        # Exclude withdrawn sources individually. No content or source excerpts go in coverage.
        with self.store.repo.core_transaction(write=False) as db:
            self.unavailable = self._blocked(db)
        for cid in self.remaining.keys() - {c.id for c in snapshot.new}:
            self.unavailable[cid] = "forgotten" if cid in snapshot.forgotten else "source_changed"
        snapshot.new = [c for c in snapshot.new if c.id not in self.unavailable]
        if not snapshot.new:
            raise Paused(next(iter(self.unavailable.values()), "source_changed"))
        self.requested = {self.remaining[c.id] for c in snapshot.new if self.remaining[c.id]}
        return snapshot

    def _digests(self, db):
        return {
            r["id"]: dict(r)
            for r in db.execute("SELECT * FROM wiki_digests WHERE pass_id=? AND status='pending'", (self.parent,))
        }

    def _blocked(self, db):
        assert self.parent is not None
        entries = [Loss(c.id, self.parent, self.remaining[c.id], None, claim=c) for c in self.snapshot.new]
        self.checks.validate(entries, self.rows)
        forgotten = forgotten_refs(db)
        conflicts = {}
        for pid in {e.page for e in entries if e.page}:
            head = self.snapshot.heads.get(pid)
            conflicts[pid] = page_conflict(db, head) if head else "page_deleted"
        for item in entries:
            assert item.claim is not None
            if has_forgotten_source(item.claim, forgotten):
                item.state = "forgotten"
            elif reason := conflicts.get(item.page):
                item.state = reason
        return {e.cid: e.state for e in entries if e.state != "ready"}

    def validate(self, sending=False):
        if sending:
            with self.store.repo.core_transaction(write=False) as db:
                self.validate_in(db)

    def validate_in(self, db):
        if self.rows != self._digests(db):
            raise Paused("source_changed")
        if blocked := self._blocked(db):
            raise Paused(next(iter(blocked.values())))

    def set_state(self, state):
        with self.store.repo.core_transaction() as db:
            db.execute(
                "UPDATE wiki_merge_coverage SET state=? WHERE pass_id=? AND state IN ('pending','sending')",
                (state, self.parent),
            )
