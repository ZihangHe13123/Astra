"""Atomic digest, page, citation and undo operations on the local memory repository."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
import re

from ..memory_records import MemoryRecord, MemoryRecordRepository
from . import input_coverage
from .clean import Evidence
from .common import compact, local_day
from .evidence import evidence_day
from .model import contains_key
from .pages import Claim, SECTIONS, Wiki, claim_evidence, page_claims, removed_citations, render, sorted_claim_ids
from .read import current_page_in, current_pages


def iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


@dataclass
class Cursor:
    row_id: int
    offset: int
    identity: dict
    checkpoint: dict
    seen: set[str]
    archive_users: set[int]
    seen_here: set[str]
    retries: dict[int, set[str]]
    retry_guards: dict[int, dict] = field(default_factory=dict)
    expired_retries: set[int] = field(default_factory=set)


@dataclass
class Snapshot:
    wiki: Wiki
    heads: dict[str, MemoryRecord]
    new: list[Claim]
    dropped: set[str] = field(default_factory=set)
    forgotten: set[str] = field(default_factory=set)
    protected_titles: set[tuple[str, str, str]] = field(default_factory=set)
    reopening_evidence: dict[str, set[str]] = field(default_factory=dict)

    def exclude_new(self, excluded):
        """A filtered claim cannot make an otherwise withdrawn topic visible."""
        if not excluded:
            return
        self.new = [claim for claim in self.new if claim.id not in excluded]
        remaining = {claim.id for claim in self.new}
        for pid, cited in self.reopening_evidence.items():
            if remaining.isdisjoint(cited):
                self.wiki.pages.pop(pid, None)
                self.heads.pop(pid, None)

    def exclude_credentials(self, keys):
        unsafe = {cid for cid, claim in self.wiki.claims.items() if contains_key(claim.wire(), keys)}
        self.dropped = {claim.id for claim in self.new if claim.id in unsafe}
        self.exclude_new(unsafe)
        for cid in unsafe:
            del self.wiki.claims[cid]
        # A historical page can contain a newly configured key. Leave its stored
        # version intact and omit it and its citations from this model projection.
        for pid, page in list(self.wiki.pages.items()):
            if contains_key(page, keys) or unsafe.intersection(page_claims(page["versions"][-1])):
                del self.wiki.pages[pid]
                self.heads.pop(pid, None)
        self.wiki.projects = {
            name: workspace
            for name, workspace in self.wiki.projects.items()
            if not contains_key((name, workspace), keys)
        }


def valid_source(item: Evidence, session: str) -> bool:
    """Check identity and grade using only the short ID, source ID and session."""
    ref = item.ref
    if not session or not isinstance(session, str) or not isinstance(ref, str) or not isinstance(item.short, str):
        return False
    if re.fullmatch(r"archive:[1-9][0-9]{0,17}", ref):
        return bool(re.fullmatch(r"[ua][0-9]+", item.short)) and item.grade == (
            "verified" if item.short.startswith("u") else "assistant"
        )
    if not re.fullmatch(r"t[0-9]+(?:\.[0-9]+)?", item.short):
        return False
    for kind, grades in (("tool", ("verified", "external")), ("delivery", ("external",))):
        prefix = f"{kind}:{session}:"
        if ref.startswith(prefix):
            return item.grade in grades and bool(ref[len(prefix):].strip())
    return False


def _claim(raw) -> Claim | None:
    """Rebuild derived values in memory for staged parts, old digests and recovery."""
    try:
        refs = [Evidence(**{"ts": None, **item}) for item in raw["refs"]]
        if not all(valid_source(item, raw["session"]) and isinstance(item.excerpt, str) for item in refs):
            return None
        selected = claim_evidence(refs)
        if selected is None:
            return None
        return Claim(**{**raw, "refs": refs, "grade": selected.grade, "date": evidence_day(selected.ts)})
    except (KeyError, TypeError):
        # A partial historical record cannot establish provenance.
        return None


def digest_id(cid: str) -> int:
    # save_digests reserves forty permanent slots per digest, including after credential removal.
    if not isinstance(cid, str) or not re.fullmatch(r"c[1-9][0-9]{0,17}", cid):
        return 0
    return (int(cid[1:]) - 1) // 40 + 1


def _withdrawn_refs(db) -> tuple[set[str], set[str]]:
    """Separate forgotten memories from evidence once cited by a forgotten page."""
    memories = {row[0].removeprefix("turn-") if row[0].startswith("turn-archive:") else row[0] for row in db.execute(
        "SELECT source_message_id FROM memory_records WHERE status='forgotten' AND source_message_id!=''")}
    pages = {row[0] for row in db.execute(
        "SELECT json_extract(c.value,'$.ref') FROM memory_records r, "
        "json_each(r.metadata_json,'$.citations') c "
        "WHERE r.kind='page' AND r.status='forgotten' AND c.type='object'")}
    return memories, pages


def forgotten_refs(db):
    memories, pages = _withdrawn_refs(db)
    return memories | pages


def _keeps_citation(record: MemoryRecord, claim: Claim) -> bool:
    """Only the surviving page can carry forward the exact sources it already cites."""
    citations = [(item.get("ref"), item.get("grade")) for item in record.metadata.get("citations", [])
                 if isinstance(item, dict) and item.get("claim") == claim.id]
    return citations == [(ref.ref, ref.grade) for ref in claim.refs]


def _withdrawn_ref(ref: str | None, forgotten: set[str]) -> bool:
    return ref in forgotten or (ref or "").removeprefix("archive:") in forgotten


def has_forgotten_source(claim: Claim, forgotten: set[str]) -> bool:
    # The claim text is shared by all refs. Dropping just one could republish forgotten material.
    return any(_withdrawn_ref(r.ref, forgotten) for r in claim.refs)


def _topic_evidence(title: str, claims: list[Claim], workspace: str | None) -> set[str]:
    # A name may be embedded in Chinese prose, but "AI" inside "daily" is not a mention.
    left = r"(?<![a-z0-9_])" if re.match(r"[a-z0-9_]", title[0]) else ""
    right = r"(?![a-z0-9_])" if re.match(r"[a-z0-9_]", title[-1]) else ""
    named = re.compile(left + re.escape(title) + right)
    return {claim.id for claim in claims if (workspace is None or claim.workspace == workspace)
            and (named.search(claim.subject.casefold()) or named.search(claim.text.casefold()))}


def page_conflict(db, before: MemoryRecord) -> str:
    row = db.execute("SELECT status,content,metadata_json FROM memory_records WHERE kind='page' AND id=?",
                     (before.record_id,)).fetchone()
    if not row or row["status"] in ("forgotten", "expired"):
        return "page_deleted"
    if row["status"] != "active" or row["content"] != before.content:
        return "concurrent_change"
    if json.loads(row["metadata_json"]) != before.metadata:
        return "stale_snapshot"
    return ""


def pass_state(operations):
    failures = [op for op in operations if "skipped" in op]
    if not failures:
        return "done"
    if len(failures) < len(operations):
        return "partial"
    return "recoverable" if any(op.get("lost", op.get("cites")) for op in failures) else "rejected"


def _citations(page, claims):
    ids = dict.fromkeys(cid for section in SECTIONS for line in page[section] for cid in line.get("cites", []))
    citations = []
    for number, cid in enumerate(ids, 1):
        claim = claims[cid]
        for ref in claim.refs:
            item = {
                "number": number,
                "claim": cid,
                "ref": ref.ref,
                "grade": ref.grade,
                "date": evidence_day(ref.ts),
            }
            if ref.ref and ref.ref.startswith("archive:"):
                item["archive_message_id"] = int(ref.ref.removeprefix("archive:"))
            else:
                item["excerpt"] = ref.excerpt[:200]
            citations.append(item)
    return citations


class WikiStore:
    def __init__(self, repo: MemoryRecordRepository):
        self.repo = repo

    def cursor(self, key: str, branch: str, *, signature: str | None = None) -> Cursor | None:
        with self.repo.core_transaction(write=False) as db:
            last = db.execute(
                "SELECT id,end_offset,file_identity,checkpoint FROM wiki_digests "
                "WHERE session_key=? AND branch=? ORDER BY id DESC LIMIT 1",
                (key, branch),
            ).fetchone()
            identity = json.loads(last["file_identity"]) if last else {}
            retries, guards = {}, {}
            for rid, raw, guard in db.execute(
                "SELECT id,fingerprints,json_extract(file_identity,'$.retry_guard') FROM wiki_digests "
                "WHERE session_key=? AND branch=? AND status='digest_retry'", (key, branch),
            ):
                retries[rid] = set(json.loads(raw))
                if guard:
                    guards[rid] = json.loads(guard)
            if signature is not None and identity.get("signature") == signature and not retries:
                return None
            seen, seen_here = set(), set()
            for saved_branch, raw in db.execute(
                "SELECT branch,fingerprints FROM wiki_digests WHERE session_key=? AND status!='retried' "
                "AND NOT(branch=? AND status='digest_retry')",
                (key, branch),
            ):
                fingerprints = json.loads(raw)
                seen.update(fingerprints)
                if saved_branch == branch:
                    seen_here.update(fingerprints)
            users = {
                row[0]
                for row in db.execute(
                    "SELECT j.value FROM wiki_digests d, json_each(d.checkpoint, '$.archive_users') j "
                    "WHERE d.id IN (SELECT max(id) FROM wiki_digests WHERE session_key=? GROUP BY branch)",
                    (key,),
                )
            }
            return Cursor(
                last["id"] if last else 0,
                last["end_offset"] if last else 0,
                identity,
                json.loads(last["checkpoint"]) if last else {},
                seen,
                users,
                seen_here,
                retries,
                guards,
            )

    def observations(self):
        with self.repo.core_transaction(write=False) as db:
            return {
                r["session_key"]: dict(r)
                for r in db.execute("SELECT session_key,branch,stamp,complete,error,retry_at FROM wiki_session_work")
            }

    def observe(self, key, branch, stamp, *, appended=False):
        with self.repo.core_transaction() as db:
            db.execute(
                "INSERT INTO wiki_session_work(session_key,branch,stamp) VALUES(?,?,?) "
                "ON CONFLICT(session_key) DO UPDATE SET branch=excluded.branch,stamp=excluded.stamp,"
                "complete=0,error='',retry_at=0,"
                "staged=CASE WHEN ? AND staged!='' THEN json_set(staged, '$.stamp', "
                "coalesce(json_extract(staged,'$.stamp'),stamp)) ELSE '' END,"
                "staged_at=CASE WHEN ? THEN staged_at ELSE 0 END "
                "WHERE stamp!=excluded.stamp OR branch!=excluded.branch",
                (key, branch, stamp, appended, appended),
            )

    def pause_session(self, key, stamp, error, now, code=""):
        with self.repo.core_transaction() as db:
            db.execute(
                "UPDATE wiki_session_work SET error=?, retry_at=? WHERE session_key=? AND stamp=?",
                (error, now + 86400, key, stamp),
            )
            self._note_error(db, "digest", now, error, code, session=True)

    def defer_quota(self, key, stamp, now):
        tomorrow = datetime.fromtimestamp(now).date() + timedelta(days=1)
        midnight = datetime.combine(tomorrow, time.min).timestamp()
        with self.repo.core_transaction() as db:
            db.execute(
                "UPDATE wiki_session_work SET error='digest_daily_limit', retry_at=? WHERE session_key=? AND stamp=?",
                (midnight, key, stamp),
            )

    def staged(self, key, stamp):
        with self.repo.core_transaction(write=False) as db:
            row = db.execute(
                "SELECT staged FROM wiki_session_work WHERE session_key=? AND stamp=?", (key, stamp)
            ).fetchone()
            return json.loads(row[0]) if row and row[0] else {}

    def save_stage(self, key, stamp, stage, still_allowed):
        with self.repo.core_transaction() as db:
            still_allowed()
            db.execute(
                "UPDATE wiki_session_work SET staged=?,staged_at=? WHERE session_key=? AND stamp=?",
                (compact(stage), stage["created"], key, stamp),
            )

    def discard_staged(self, key=None, *, older_than=None, current_controls=None):
        conditions = ["staged!=''"]
        args = []
        if key is not None:
            conditions.append("session_key=?")
            args.append(key)
        if older_than is not None:
            conditions.append("staged_at<?")
            args.append(older_than)
        with self.repo.core_transaction() as db:
            if current_controls is not None:
                # A later command may already have re-enabled work while this one waited for SQLite.
                controls = current_controls()
                if controls:
                    conditions.append("coalesce(json_extract(staged,'$.controls'),'') NOT IN (?,?)")
                    args.extend(controls)
                else:  # A command can race a later re-enable and manual request.
                    db.execute("DELETE FROM memory_meta WHERE key='wiki_requested'")
            db.execute(
                "UPDATE wiki_session_work SET staged='',staged_at=0,error='',retry_at=0 WHERE "
                + " AND ".join(conditions),
                args,
            )

    def validate_staged_authorization(self, access):
        with self.repo.core_transaction() as db:
            db.execute(
                "UPDATE wiki_session_work SET staged=json_set(staged,'$.authorization',?,'$.controls',?) "
                "WHERE staged!='' AND json_extract(staged,'$.authorization')=? AND json_extract(staged,'$.controls')=?",
                (access.authorization, access.controls, access.previous_authorization, access.previous_controls),
            )
            db.execute(
                "UPDATE wiki_session_work SET staged='',staged_at=0,error='',retry_at=0 WHERE staged!='' AND "
                "(json_extract(staged,'$.authorization') IS NOT ? OR json_extract(staged,'$.controls') IS NOT ?)",
                (access.authorization, access.controls),
            )

    @staticmethod
    def _complete(db, key, stamp, *, complete=True):
        db.execute(
            "UPDATE wiki_session_work SET complete=?,staged='',staged_at=0,error='',retry_at=0 "
            "WHERE session_key=? AND stamp=?",
            (complete, key, stamp),
        )

    def complete_existing(self, key, stamp):
        with self.repo.core_transaction() as db:
            self._complete(db, key, stamp)

    def save_digests(
        self,
        *,
        key,
        branch,
        cursor,
        start,
        end,
        identity,
        checkpoint,
        batches,
        model,
        stamp,
        observed,
        still_allowed,
        complete=True,
        dropped_credentials=0,
        withdrawn_fingerprints=frozenset(),
        input_receipts=None,
        retry_guard=None,
    ):
        """All input parts share a read boundary. Only the last row carries the new replay checkpoint."""
        with self.repo.core_transaction() as db:
            latest = db.execute(
                "SELECT max(id) FROM wiki_digests WHERE session_key=? AND branch=?", (key, branch)
            ).fetchone()[0]
            if (latest or 0) != cursor.row_id:
                return False
            forgotten = forgotten_refs(db)
            if forgotten:
                batches = [
                    ([c for c in claims if not has_forgotten_source(c, forgotten)], fps, day, status)
                    for claims, fps, day, status in batches
                ]
            for index, (claims, fingerprints, day, disposition) in enumerate(batches):
                day = min((c.date for c in claims if c.kind != "howto"), default=day)
                origin = identity
                if disposition == "skipped_invalid" and retry_guard:
                    origin = {**identity, "retry_guard": retry_guard}
                status = disposition or ("pending" if claims else "empty")
                if claims and all(c.kind == "howto" for c in claims):
                    status = "merged"
                row = db.execute(
                    "INSERT INTO wiki_digests(session_key,branch,start_offset,end_offset,file_identity,"
                    "fingerprints,checkpoint,claims,model,created_at,day,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        key,
                        branch,
                        start,
                        end,
                        compact(origin),
                        compact(sorted(fingerprints)),
                        compact(checkpoint) if index == len(batches) - 1 else "{}",
                        "[]",
                        model,
                        iso(stamp),
                        day,
                        status,
                    ),
                )
                # Disjoint slots preserve a claim's short citation across passes and restarts.
                if len(claims) > 40:
                    raise ValueError("Too many claims in one digest")
                assert row.lastrowid is not None
                digest_id = row.lastrowid
                items = [replace(c, id=f"c{(digest_id - 1) * 40 + n}").wire() for n, c in enumerate(claims, 1)]
                db.execute("UPDATE wiki_digests SET claims=? WHERE id=?", (compact(items), digest_id))
            still_allowed()
            if cursor.retries:
                covered = cursor.seen.union(withdrawn_fingerprints, *(fps for _, fps, _, _ in batches))
                db.executemany(
                    "UPDATE wiki_digests SET status=? WHERE id=? AND status='digest_retry'",
                    [("source_changed" if rid in cursor.expired_retries else "retried", rid)
                     for rid, fps in cursor.retries.items() if fps <= covered],
                )
            # Only published claims can earn a citation receipt after the in-transaction filter.
            if callable(input_receipts):
                input_receipts = input_receipts(batches)
            input_coverage.record(db, input_receipts, stamp)
            self._count_dropped(db, "digest", dropped_credentials)
            self._complete(db, key, observed, complete=complete)
        return True

    @staticmethod
    def _unassigned(db):
        # Keep pending digests visible to independent readers (including howto). Once a
        # pass owns a digest, only its coverage record can schedule the remaining IDs.
        return db.execute("SELECT id,day,claims FROM wiki_digests "
                          "WHERE status='pending' AND pass_id IS NULL ORDER BY day,id")

    def pending(self):
        with self.repo.core_transaction(write=False) as db:
            return [dict(r) for r in self._unassigned(db)]

    def _sync_merge_model(self, db, model):
        """Return the pinned retry blocks, including the single block stored by older writers."""
        retry = self._meta(db, "wiki_merge_retry", {})
        if retry and retry["model"] != model:
            db.execute("UPDATE wiki_digests SET status='pending' WHERE status='merge_skipped'")
            db.execute("DELETE FROM memory_meta WHERE key='wiki_merge_retry'")
            return []
        legacy = retry.get("ids", [])
        return retry.get("blocks", [legacy] if legacy else [])

    def _remove_merge_retry(self, db, model, ids):
        blocks = self._sync_merge_model(db, model)
        if ids in blocks:
            blocks.remove(ids)
            self._set(db, "wiki_merge_retry", {"model": model, "blocks": blocks})

    def requeue_digest(self, model):
        with self.repo.core_transaction() as db:
            db.execute(
                "UPDATE wiki_session_work SET complete=0,error='',retry_at=0 WHERE (session_key,branch) IN "
                "(SELECT session_key,branch FROM wiki_digests WHERE status='skipped_invalid' AND model!=?)",
                (model,),
            )
            db.execute(
                "UPDATE wiki_digests SET status='digest_retry' WHERE status='skipped_invalid' AND model!=?", (model,)
            )

    def requeue_merge(self, model):
        with self.repo.core_transaction() as db:
            self._sync_merge_model(db, model)

    def pending_for_merge(self, model=None):
        with self.repo.core_transaction() as db:
            blocks = self._sync_merge_model(db, model) if model is not None else []
            retry = {digest_id: tuple(block) for block in blocks for digest_id in block}
            db.execute(
                "UPDATE wiki_digests SET status='merged' WHERE status='pending' AND pass_id IS NULL AND NOT EXISTS ("
                "SELECT 1 FROM json_each(claims) WHERE json_extract(value,'$.kind')!='howto')"
            )
            rows = [
                {**dict(r), "retry": retry.get(r["id"], ())}
                for r in self._unassigned(db)
            ]
            # Keep each retry block together at the position of its earliest digest.
            if retry:
                order = {row["id"]: index for index, row in enumerate(rows)}

                def position(row):
                    first = row["retry"][0] if row["retry"] else row["id"]
                    return order.get(first, order[row["id"]])

                rows.sort(key=position)
            return rows

    def snapshot(self, digests, *, only_page=None) -> Snapshot:
        requested = [
            raw["id"] for row in digests for raw in json.loads(row["claims"])
            if raw.get("kind") != "howto" and digest_id(raw.get("id")) == row["id"]
        ]
        claims = {}
        forgotten = set()
        retained_only = set()
        heads = {}
        projects = {}
        with self.repo.core_transaction(write=False) as db:
            for row in db.execute(
                "SELECT * FROM memory_records WHERE kind='page' AND status='active' "
                "AND (? IS NULL OR json_extract(metadata_json,'$.page.id')=?) ORDER BY created_at,id",
                (only_page, only_page),
            ):
                record = self.repo._from_row(row)
                page = record.metadata["page"]
                heads[page["id"]] = record
            refs = set(requested) | {cid for r in heads.values() for cid in page_claims(r.metadata["page"])}
            source_ids = sorted({digest_id(cid) for cid in refs} - {0})
            withdrawn, forgotten_pages = _withdrawn_refs(db)
            for row in db.execute(
                "SELECT id,session_key,claims,status FROM wiki_digests "
                "WHERE (status IN ('pending','merged') OR (status='undone' AND EXISTS "
                "(SELECT 1 FROM wiki_passes WHERE id=wiki_digests.pass_id AND status='undone'))) "
                "AND id IN (SELECT value FROM json_each(?))", (compact(source_ids),)
            ):
                for raw in json.loads(row["claims"]):
                    cid = raw.get("id")
                    if (cid not in refs or digest_id(cid) != row["id"] or raw.get("session") != row["session_key"]
                            or raw.get("kind") == "howto"):
                        continue
                    if claim := _claim(raw):
                        if has_forgotten_source(claim, withdrawn):
                            forgotten.add(cid)
                            continue
                        if has_forgotten_source(claim, forgotten_pages):
                            forgotten.add(cid)
                            retained_only.add(cid)
                        if row["status"] == "undone":
                            # Undo skips pages changed by a later pass. Their
                            # old citations are still needed to edit them.
                            retained_only.add(cid)
                        claims[cid] = claim
            next_page = int(self._meta(db, "wiki_next_page", 1))
        new = [claims[cid] for cid in requested if cid in claims and cid not in retained_only]
        # Keep the database heads intact for optimistic concurrency checks. Only the
        # projected bodies below can be sent to the merge model or carried into an update.
        visible = {c.id for c in new}
        projected = {}
        reopening_evidence = {}
        protected_titles = set()
        for pid, record in list(heads.items()):
            page = record.metadata["page"]
            cited = page_claims(page)
            workspace = record.metadata.get("workspace_key")
            # A still-live page affected by a withdrawal must not be replaced
            # with a namesake if the model fails to select the original.
            if cited & (retained_only | forgotten):
                protected_titles.add((page["scope"], workspace or "", page["title"].strip().casefold()))
            removed = cited & (forgotten - retained_only)
            # The title can itself disclose the withdrawn fact. It may reappear
            # only when independent evidence already names it in this scope.
            title = page["title"].strip().casefold()
            if removed and only_page is None and title and cited - removed <= claims.keys():
                supporting = _topic_evidence(title, new, workspace if page["scope"] == "project" else None)
                if not supporting:
                    del heads[pid]
                    continue
                reopening_evidence[pid] = supporting
                # A forgotten memory may affect an entire sentence, its summary and
                # questions without citations. Keep the title and version so fresh
                # evidence can revise this page without resurrecting those statements.
                page = {**page, "summary": "Evidence withdrawn. Rebuild from the remaining and new claims."}
                for section in SECTIONS:
                    page[section] = [line for line in page[section] if line.get("cites")
                                     and removed.isdisjoint(line["cites"])]
                cited = page_claims(page)
            if not cited <= claims.keys() or any(
                not _keeps_citation(record, claims[c]) for c in cited & retained_only
            ) or (page["scope"] == "project" and any(
                claims[c].workspace != workspace for c in cited
            )):
                del heads[pid]
                continue
            projected[pid] = {"active": True, "versions": [page]}
            visible.update(cited)
            if page["scope"] == "project":
                projects[page["project"]] = record.metadata["workspace_key"]
        claims = {cid: c for cid, c in claims.items() if cid in visible}
        names = {key: name for name, key in projects.items()}
        for c in sorted(claims.values(), key=lambda c: (c.workspace, c.project, c.id)):
            if not c.workspace:
                continue
            if c.workspace not in names:
                name, n = c.project, 1
                while name in projects:
                    n += 1
                    name = f"{c.project}#{n}"
                projects[name] = c.workspace
                names[c.workspace] = name
            c.project = names[c.workspace]
        wiki = Wiki(claims, projects, single_line_headings=True)
        wiki.next_page = next_page
        wiki.pages = projected
        return Snapshot(wiki, heads, new, forgotten=forgotten, protected_titles=protected_titles,
                        reopening_evidence=reopening_evidence)

    @staticmethod
    def _meta(db, key, default):
        row = db.execute("SELECT value FROM memory_meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def _set(db, key, value):
        db.execute(
            "INSERT INTO memory_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, compact(value)),
        )

    @staticmethod
    def _index_citations(db, record):
        ids = {r["archive_message_id"] for r in record.metadata["citations"] if "archive_message_id" in r}
        db.executemany(
            "INSERT INTO wiki_citations(page_id,archive_message_id) VALUES(?,?)",
            [(record.record_id, i) for i in sorted(ids)],
        )

    def _count_dropped(self, db, stage, count):
        if count:
            key = "wiki_dropped_credential_claims:" + stage
            self._set(db, key, self._meta(db, key, 0) + count)

    def _remove_unsafe_claims(self, db, snapshot, digests):
        if snapshot.dropped:
            for row in digests:
                claims = [c for c in json.loads(row["claims"]) if c["id"] not in snapshot.dropped]
                db.execute("UPDATE wiki_digests SET claims=? WHERE id=?", (compact(claims), row["id"]))
            self._count_dropped(db, "merge", len(snapshot.dropped))

    def consume_filtered(self, snapshot, digests, model, still_allowed):
        with self.repo.core_transaction() as db:
            ids = [d["id"] for d in digests]
            changed = db.execute(
                "UPDATE wiki_digests SET status='merged' WHERE status='pending' AND pass_id IS NULL AND id IN (SELECT value FROM json_each(?))",
                (compact(ids),),
            )
            if changed.rowcount != len(digests):
                raise ValueError("Digest selection changed")
            self._remove_unsafe_claims(db, snapshot, digests)
            if digests[0].get("retry"):
                self._remove_merge_retry(db, model, ids)
            still_allowed()

    def check_heads(self, snapshot, pages):
        with self.repo.core_transaction(write=False) as db:
            return {p: page_conflict(db, snapshot.heads[p]) for p in pages}

    def apply_pass(self, snapshot, digests, operations, *, model, started, finished, still_allowed,
                   repaired=frozenset(), diagnostics=None, recovery=None, dropped_operations=0, rejected=(), coverage=None):
        ids = [d["id"] for d in digests]
        heads = dict(snapshot.heads)
        log = []
        blocked = set()
        with self.repo.core_transaction() as db:
            if recovery is not None:
                recovery.validate_in(db)
            elif coverage and coverage.parent:
                coverage.validate_in(db)
            else:
                count = db.execute(
                    "SELECT count(*) FROM wiki_digests WHERE status='pending' AND pass_id IS NULL AND id IN (SELECT value FROM json_each(?))",
                    (compact(ids),),
                ).fetchone()[0]
                if not ids or count != len(ids):
                    raise ValueError("Digest selection changed")
            pid = db.execute(
                "INSERT INTO wiki_passes(started_at,finished_at,model,digest_ids,operations,status) "
                "VALUES(?,?,?,?,?,'done')",
                (iso(started), iso(finished), model, compact(ids), "[]"),
            ).lastrowid
            assert pid is not None
            edits = snapshot.wiki.apply(operations, snapshot.new, local_day(finished), pid)
            next_page = self._meta(db, "wiki_next_page", 1)
            forgotten, forgotten_pages = _withdrawn_refs(db)
            for index, edit in enumerate(edits):
                repair_mark = {"repaired": True} if index in repaired else {}
                if diagnostics and index in diagnostics:
                    repair_mark["version_check"] = diagnostics[index]
                if "skipped" in edit:
                    before = heads.get(edit.get("page"))
                    if before and (conflict := page_conflict(db, before)):
                        edit["cause"] = conflict
                    log.append(
                        {
                            **edit,
                            **repair_mark,
                            "title": before.metadata["title"] if before else edit.get("title", ""),
                            "before": before.record_id if before else None,
                            "after": None,
                        }
                    )
                    continue
                page, action = edit["page"], edit["op"]
                logical = page["id"]
                before = heads.get(logical)
                entry = {
                    "op": action,
                    "page": logical,
                    "title": page["title"],
                    "before": before.record_id if before else None,
                    "after": None,
                    **repair_mark,
                }
                log.append(entry)
                if action == "create":
                    conflict = "" if before is None and int(logical[1:]) >= next_page else "stale_snapshot"
                    workspace = snapshot.wiki.projects[page["project"]] if page["scope"] == "project" else ""
                    if (page["scope"], workspace, page["title"].strip().casefold()) in snapshot.protected_titles:
                        conflict = "duplicate_title"
                else:
                    conflict = page_conflict(db, before) if before else "page_deleted"
                if not conflict and action != "retire" and any(
                    has_forgotten_source(claim, forgotten) or (
                        has_forgotten_source(claim, forgotten_pages)
                        and (before is None or not _keeps_citation(before, claim))
                    ) for claim in (snapshot.wiki.claims[cid] for cid in page_claims(page))
                ):
                    conflict = "forgotten"
                if logical in blocked or conflict:
                    entry["skipped"] = "expected_content"
                    entry["cause"] = conflict or "concurrent_change"
                    entry["cites"] = sorted_claim_ids(page_claims(page))
                    blocked.add(logical)
                    continue
                if before is not None:
                    if action == "update":
                        entry.update(removed_citations(before.metadata["page"], page))
                    db.execute("DELETE FROM wiki_citations WHERE page_id=?", (before.record_id,))
                    entry["prior_until"] = before.valid_until
                    entry["prior_pass"] = before.metadata.get("pass_id")
                if action == "retire":
                    assert before is not None
                    db.execute(
                        "UPDATE memory_records SET status='expired',valid_until=?,metadata_json=? WHERE id=?",
                        (iso(finished), compact({**before.metadata, "pass_id": pid}), before.record_id),
                    )
                    entry["written_hash"] = sha256(before.content.encode()).hexdigest()
                    entry["reason"] = edit["reason"]
                    heads.pop(logical)
                    continue
                workspace = snapshot.wiki.projects[page["project"]] if page["scope"] == "project" else ""
                meta = {
                    "origin": "wiki",
                    "title": page["title"],
                    "summary": page["summary"],
                    "page_type": page["kind"],
                    "scope": page["scope"],
                    "workspace_key": workspace,
                    "citations": _citations(page, snapshot.wiki.claims),
                    "pass_id": pid,
                    "page": page,
                }
                content = render(page, snapshot.wiki.claims)
                if before is None:
                    after = self.repo.add(kind="page", content=content, metadata=meta, _db=db)
                    next_page = int(logical[1:]) + 1
                else:
                    after = self.repo.supersede(
                        before.record_id,
                        content=content,
                        metadata=meta,
                        expected_content=before.content,
                        include_pages=True,
                        _db=db,
                    )
                heads[logical] = after
                entry["after"] = after.record_id
                entry["written_hash"] = sha256(after.content.encode()).hexdigest()
                self._index_citations(db, after)
            if dropped_operations:
                log.append({"op": "invalid", "skipped": "credential", "count": dropped_operations,
                            "cites": sorted_claim_ids(rejected),
                            "before": None, "after": None})
            used = {cid for record in heads.values() for cid in page_claims(record.metadata["page"])}
            if any("cites" in item for item in log):
                lost = {claim.id for claim in snapshot.new} - used
                for item in log:
                    if "cites" in item:
                        item["lost"] = [cid for cid in item["cites"] if cid in lost]
            remaining = coverage.record(db, pid, snapshot.new, used, log) if coverage else {}
            state = "partial" if remaining else pass_state(log)
            db.execute("UPDATE wiki_passes SET operations=?,status=? WHERE id=?", (compact(log), state, pid))
            if recovery is not None:
                recovery.finish_in(db, pid, log)
            else:
                # A supplement's input rows contain just the missing IDs, never overwrite the full digest.
                if not (coverage and coverage.parent):
                    self._remove_unsafe_claims(db, snapshot, digests)
                self._set(db, "wiki_next_page", next_page)
                if state in {"done", "partial"}:
                    self._set(db, "wiki_last_success", local_day(finished))
                # A supplement owns its writes, but never takes ownership of the original digests.
                origin = (coverage and coverage.parent) or pid
                for row in digests:
                    pending = any(claim["id"] in remaining for claim in json.loads(row["claims"]))
                    db.execute("UPDATE wiki_digests SET status=?,pass_id=? WHERE id=?",
                               ("pending" if pending else "merged", origin, row["id"]))
                if digests[0].get("retry"):
                    self._remove_merge_retry(db, model, ids)
            still_allowed()
        return pid, log

    def failed_pass(
        self, digests, model, started, finished, kind, code, *, invalid=False,
        backoff=True, http=None, request="", still_allowed=None,
    ):
        ids = [d["id"] for d in digests]
        with self.repo.core_transaction() as db:
            db.execute(
                "INSERT INTO wiki_passes(started_at,finished_at,model,digest_ids,operations,status,error_type,error_code) "
                "VALUES(?,?,?,?,?,'failed',?,?)",
                (iso(started), iso(finished), model, compact(ids), "[]", kind, code),
            )
            if invalid:
                blocks = self._sync_merge_model(db, model)
                if ids in blocks:
                    db.execute(
                        "UPDATE wiki_digests SET status='merge_skipped' WHERE status='pending' AND pass_id IS NULL "
                        "AND id IN (SELECT value FROM json_each(?))",
                        (compact(ids),),
                    )
                    blocks.remove(ids)
                else:
                    blocks.append(ids)
                self._set(db, "wiki_merge_retry", {"model": model, "blocks": blocks})
            self._record_failure(db, finished, kind, code, stage="merge", backoff=backoff, http=http, request=request)
            if still_allowed:
                still_allowed()

    def undo(self, pass_id: int, stamp: float):
        with self.repo.core_transaction() as db:
            if db.execute("SELECT 1 FROM wiki_recovery_items WHERE source_pass=? AND state='recovered'",
                          (pass_id,)).fetchone():
                raise ValueError("请先撤销该批关联的 Wiki 恢复。")
            if db.execute("SELECT 1 FROM wiki_merge_coverage c JOIN wiki_passes p ON p.id=c.pass_id "
                          "WHERE c.parent=? AND p.status!='undone'", (pass_id,)).fetchone():
                raise ValueError("请先撤销该批关联的 Wiki 补跑。")
            recovery = db.execute("SELECT 1 FROM wiki_recovery_items WHERE pass_id=?", (pass_id,)).fetchone()
            skipped = self.undo_in(db, pass_id, stamp)
            if recovery and skipped:
                raise ValueError("恢复后页面有变化，不能安全撤销。")
            return skipped

    def undo_in(self, db, pass_id: int, stamp: float):
        skipped = []
        with self.repo._write_connection(db):
            row = db.execute("SELECT operations,status FROM wiki_passes WHERE id=?", (pass_id,)).fetchone()
            if not row or row["status"] not in ("done", "partial", "recoverable", "rejected"):
                raise ValueError("This wiki pass is not available for undo.")
            withdrawn, _ = _withdrawn_refs(db)
            for edit in reversed(json.loads(row["operations"])):
                if "skipped" in edit:
                    continue
                logical = edit["page"]
                if logical in skipped:
                    continue
                action = edit["op"]
                target = edit["before"] if action == "retire" else edit["after"]
                current = db.execute("SELECT * FROM memory_records WHERE id=? AND kind='page'", (target,)).fetchone()
                previous = (
                    db.execute("SELECT * FROM memory_records WHERE id=? AND kind='page'", (edit["before"],)).fetchone()
                    if action == "update"
                    else None
                )
                if (
                    not current
                    or current["status"] != ("expired" if action == "retire" else "active")
                    or json.loads(current["metadata_json"]).get("pass_id") != pass_id
                    or sha256(current["content"].encode()).hexdigest() != edit["written_hash"]
                    or (action == "update" and (not previous or previous["status"] != "superseded"))
                ):
                    skipped.append(logical)
                    continue
                prior = None
                if action != "create":
                    restored = current if action == "retire" else previous
                    assert restored is not None
                    prior = self.repo._from_row(restored)
                    # Undoing a merge does not undo an independent memory deletion.
                    # Keep the current page intact when the old version is no longer safe to restore.
                    if any(_withdrawn_ref(c.get("ref"), withdrawn) for c in prior.metadata.get("citations", [])):
                        skipped.append(logical)
                        continue
                if action != "retire":
                    db.execute("DELETE FROM wiki_citations WHERE page_id=?", (target,))
                    db.execute(
                        "UPDATE memory_records SET status='expired',valid_until=? WHERE id=?", (iso(stamp), target)
                    )
                if prior is not None:
                    meta = {**prior.metadata, "pass_id": edit["prior_pass"]}
                    db.execute(
                        "UPDATE memory_records SET status='active',valid_until=?,metadata_json=? WHERE id=?",
                        (edit["prior_until"], compact(meta), prior.record_id),
                    )
                    self._index_citations(db, prior)
            db.execute("UPDATE wiki_digests SET status='undone' WHERE pass_id=?", (pass_id,))
            db.execute("UPDATE wiki_recovery_items SET state='rolled_back',reason='undo' WHERE pass_id=?",
                       (pass_id,))
            db.execute("UPDATE wiki_passes SET status='undone' WHERE id=?", (pass_id,))
        return skipped

    def pages(self):
        return current_pages(self.repo)

    def forget_page(self, page_id: str, stamp: float, *, workspace_key: str | None = None) -> MemoryRecord | None:
        with self.repo.core_transaction() as db:
            record = current_page_in(db, page_id, workspace_key=workspace_key)
            if record is None:
                return None
            db.execute(
                "UPDATE memory_records SET status='forgotten',valid_until=? WHERE id=?",
                (iso(stamp), record.record_id),
            )
            db.execute("DELETE FROM wiki_citations WHERE page_id=?", (record.record_id,))
            return record

    def history(self, limit=10):
        with self.repo.core_transaction(write=False) as db:
            history = []
            for r in db.execute(
                "SELECT p.*,c.parent,c.total,c.ignored,c.remaining,c.state FROM wiki_passes p "
                "LEFT JOIN wiki_merge_coverage c ON p.id=c.pass_id ORDER BY p.id DESC LIMIT ?", (limit,)
            ):
                ops = json.loads(r["operations"])
                state = pass_state(ops) if r["status"] == "done" else r["status"]
                history.append({**dict(r), "operations": ops, "status": state})
            return history

    def supplements(self, *, pending_only=False):
        with self.repo.core_transaction(write=False) as db:
            return [dict(row) for row in db.execute(
                "SELECT c.* FROM wiki_merge_coverage c JOIN wiki_passes p ON c.pass_id=p.id "
                "WHERE p.status!='undone' AND c.state NOT IN ('done','followed') "
                "AND (?=0 OR c.state='pending') ORDER BY c.pass_id", (int(pending_only),))]

    def summary(self, today):
        with self.repo.core_transaction(write=False) as db:
            totals = {
                name: db.execute(sql).fetchone()[0]
                for name, sql in {
                    "pages": "SELECT count(*) FROM memory_records WHERE kind='page' AND status='active'",
                    "pending": "SELECT count(*) FROM wiki_digests WHERE status='pending' AND pass_id IS NULL",
                    "merge_skipped": "SELECT count(*) FROM wiki_digests WHERE status='merge_skipped'",
                    "digest_last": "SELECT max(created_at) FROM wiki_digests",
                    "merge_last": "SELECT max(finished_at) FROM wiki_passes",
                }.items()
            }
            for stage in ("digest", "merge"):
                totals[stage + "_last"] = max(totals[stage + "_last"] or "", self._meta(db, "wiki_last_" + stage, ""))
            totals["last_error"] = self._meta(db, "wiki_last_error", {})
            totals["recent_errors"] = self._meta(db, "wiki_recent_errors", {})
            totals["budget"] = self._meta(db, "wiki_budget:" + today, {})
            legacy = self._meta(db, "wiki_backoff", {})
            totals["backoffs"] = {
                stage: self._meta(db, "wiki_backoff:" + stage, legacy) for stage in ("digest", "merge")
            }
            totals["backoff"] = max(totals["backoffs"].values(), key=lambda item: item.get("until", 0))
            totals["deferred"] = {
                stage: self._meta(db, "wiki_deferred:" + stage, 0) for stage in ("digest", "merge")
            }
            dropped = {
                stage: self._meta(db, "wiki_dropped_credential_claims:" + stage, 0) for stage in ("digest", "merge")
            }
            totals["dropped_by_stage"] = dropped
            totals["dropped_credential_claims"] = sum(dropped.values())
            totals["last_success"] = self._meta(db, "wiki_last_success", "")
        return totals

    def note_deferred(self, stage, count):
        key = "wiki_deferred:" + stage
        with self.repo.core_transaction() as db:
            if self._meta(db, key, 0) != count:
                self._set(db, key, count)

    def available(self, stage, day, limit):
        with self.repo.core_transaction(write=False) as db:
            return limit - self._meta(db, "wiki_budget:" + day, {}).get(stage, {}).get("requests", 0)

    def reserve(self, stage, day, limit, stamp, *, held=0, recovery_id=None, supplement=None):
        key = "wiki_budget:" + day
        with self.repo.core_transaction() as db:
            budget = self._meta(db, key, {})
            usage = budget.setdefault(stage, {"requests": 0, "costs": {}, "unknown": 0})
            if recovery_id is not None:
                run = db.execute("SELECT * FROM wiki_recovery_runs WHERE id=? AND state='running'",
                                 (recovery_id,)).fetchone()
                if stage != "merge" or not run:
                    return False
                if day == run["day"]:
                    limit = run["ceiling"]
            if usage["requests"] + held >= limit:
                return False
            if supplement is not None:
                changed = db.execute("UPDATE wiki_merge_coverage SET state='sending' "
                                     "WHERE pass_id=? AND state='pending'", (supplement,))
                if not changed.rowcount:
                    return False
            usage["requests"] += 1
            if recovery_id is not None:
                db.execute("UPDATE wiki_recovery_runs SET requests=requests+1 WHERE id=?", (recovery_id,))
            self._set(db, key, budget)
        return True

    def unreserve(self, stage, day, *, recovery_id=None, supplement=None):
        key = "wiki_budget:" + day
        with self.repo.core_transaction() as db:
            budget = self._meta(db, key, {})
            budget[stage]["requests"] -= 1
            if recovery_id is not None:
                db.execute("UPDATE wiki_recovery_runs SET requests=requests-1 WHERE id=?", (recovery_id,))
            if supplement is not None:
                db.execute("UPDATE wiki_merge_coverage SET state='pending' "
                           "WHERE pass_id=? AND state='sending'", (supplement,))
            self._set(db, key, budget)

    def account(self, stage, day, cost, currency, unknown, *, started):
        key = "wiki_budget:" + day
        with self.repo.core_transaction() as db:
            budget = self._meta(db, key, {})
            usage = budget[stage]
            if cost is not None:
                costs = usage["costs"]
                costs[currency] = costs.get(currency, 0.0) + cost
            elif not unknown:
                usage["unpriced"] = usage.get("unpriced", 0) + 1
            usage["unknown"] += int(unknown)
            # A cancelled reservation is not a dispatch. Publish this timestamp only on settlement.
            self._set(db, "wiki_last_" + stage, iso(started))
            self._set(db, key, budget)

    def _note_error(self, db, stage, stamp, error, code, *, session=False):
        # Preserve the pre-existing two-field summary for other clients. Keep just the
        # latest failure per stage. No message, request body or session name is needed.
        self._set(db, "wiki_last_error", {"error": error, "code": code})
        recent = self._meta(db, "wiki_recent_errors", {})
        recent[stage or "scan"] = {"error": error, "at": iso(stamp), "session": session}
        self._set(db, "wiki_recent_errors", recent)

    def _record_failure(self, db, stamp, error, code, *, stage, backoff, http=None, request=""):
        self._note_error(db, stage, stamp, error, code)
        if backoff:
            key = "wiki_backoff:" + stage if stage else "wiki_backoff"
            prior = self._meta(db, key, self._meta(db, "wiki_backoff", {}))
            streak = min(3, prior.get("streak", 0) + 1)
            self._set(
                db,
                key,
                {
                    "streak": streak,
                    "http": http,
                    "request": request,
                    "until": stamp + (600, 3600, 21600)[streak - 1],
                    "error": error,
                    "code": code,
                },
            )

    def fail(self, stamp, error, code="", *, stage=None, backoff=True, http=None, request=""):
        with self.repo.core_transaction() as db:
            self._record_failure(db, stamp, error, code, stage=stage, backoff=backoff, http=http, request=request)

    def success(self, stage, recovered_at=None):
        with self.repo.core_transaction() as db:
            recent = self._meta(db, "wiki_recent_errors", {})
            failure = recent.get(stage)
            if failure and recovered_at is not None and not failure.get("recovered_at"):
                # A response for a different session cannot recover a quarantined one.
                if not failure.get("session") or not db.execute(
                    "SELECT 1 FROM wiki_session_work WHERE error=? LIMIT 1", (failure["error"],)
                ).fetchone():
                    failure["recovered_at"] = iso(recovered_at)
                    self._set(db, "wiki_recent_errors", recent)
            # An old global cooldown has no stage information. Carry its remaining
            # deadline to the other stage only, then use separate records thereafter.
            legacy = self._meta(db, "wiki_backoff", {})
            if legacy:
                other = "merge" if stage == "digest" else "digest"
                db.execute(
                    "INSERT OR IGNORE INTO memory_meta(key,value) VALUES(?,?)",
                    ("wiki_backoff:" + other, compact(legacy)),
                )
                db.execute("DELETE FROM memory_meta WHERE key='wiki_backoff'")
            db.execute("DELETE FROM memory_meta WHERE key=?", ("wiki_backoff:" + stage,))

    def clear_request(self, request):
        # A manual request issued during this scan belongs to the next run.
        with self.repo.core_transaction() as db:
            db.execute("DELETE FROM memory_meta WHERE key='wiki_requested' AND value=?", (request,))
