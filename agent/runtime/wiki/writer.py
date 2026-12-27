"""Idle, consent-bound writer. One process owns both stages until the run finishes."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from itertools import groupby
from pathlib import Path
import json
import logging
import sqlite3
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from ..instance_lock import InstanceAlreadyRunning, InstanceLock
from ..memory_records import MemoryRecordRepository
from ..review_routes import InvalidReviewOutput, ReviewRoute, review_http_client, send_bounded
from ..usage import budget_exceeded, installed_usage_ledger
from .common import compact, local_day
from .input_coverage import published_inputs
from .coverage import Coverage, Supplement
from .model import (
    RETRYABLE_REFUSALS,
    Attempt,
    Retries,
    attempt_cost,
    contains_key,
    error_fields,
    request_packet,
    response_attempt,
    transport_failure,
)
from .pages import (
    MAX_WRITES, PAGE_CHARS, MergeTooLarge, _leaks, address, digest, merge_tokens, rejected_cites, stage1_stats, version_error,
)
from .preferences import AuthorizedRoute, Paused, WikiPreferences
from .prompts import DIGEST_PROMPT, MERGE_PROMPT, MERGE_REPAIR_PROMPT, VERSION_REPAIR_PROMPT
from .source import Batch, JournalAdvanced, SessionSource, journal_grew, journal_renamed
from .store import WikiStore, _claim

LIMIT = {"digest": 80, "merge": 40}
RESPONSE_BYTES = 256 * 1024


SCAN_SECONDS = 600
STAGING_TTL = 7 * 86400


class SourceChanged(Exception):
    """The idle snapshot no longer matches the file being committed."""


class ModelFailure(Exception):
    def __init__(self, kind, code="", *, route_failure=False, invalid=False, deferred=False, http=None):
        self.kind, self.code = kind, code
        self.route_failure, self.invalid, self.http = route_failure, invalid, http
        self.deferred = deferred
        self.quota_limited = False
        super().__init__(kind)

    @classmethod
    def from_attempt(cls, result, keys):
        fields = error_fields(result.error, keys)
        content = result.status in {"truncated", "invalid_output"}
        deferred = result.http in {400, 413, 422}
        kind = result.status if result.status == "invalid_response" else fields.get("error_type", result.status)
        return cls(
            str(kind),
            str(fields.get("error_code", result.http or "")),
            route_failure=not (content or deferred),
            invalid=content,
            deferred=deferred,
            http=result.http,
        )


class CredentialInInput(ModelFailure):
    def __init__(self):
        super().__init__("credential_in_input")


@dataclass
class StageRun:
    """Only successful replies in this scan can classify an ambiguous HTTP failure."""

    access: AuthorizedRoute
    peer: ReviewRoute
    request: str
    succeeded: bool = False
    answered: bool = False
    interrupted: bool = False
    deferred: int = 0
    consecutive_deferred: int = 0
    recovery_id: int | None = None
    recovery_check: Callable[[bool], None] | None = None
    supplemental: bool = False

    def check_request(self, *, sending: bool = False) -> None:
        self.access.still_allowed()
        if self.recovery_check is not None:
            self.recovery_check(sending)

    def defer(self):
        self.deferred += 1
        self.consecutive_deferred += 1

    @property
    def stopped_on_deferred(self):
        return self.consecutive_deferred >= 2

    @property
    def can_classify_deferred(self):
        return self.succeeded and not self.stopped_on_deferred

    def accept_reply(self):
        self.succeeded = True
        self.consecutive_deferred = 0

    def credentials(self):
        own = self.access.route.secret()
        values = (own, self.peer.secret())
        return own, tuple(dict.fromkeys(key for key in values if len(key) >= 8))


@dataclass
class WikiReply:
    items: list
    dropped: int
    keys: tuple[str, ...] = field(repr=False)
    rejected: set[str] = field(default_factory=set)


def _digest_claims(session, part, reply):
    claims = digest(session, part, reply.items, {}, stage1_stats())
    # Code attaches provenance and excerpts after validating model text.
    clean = [claim for claim in claims if not contains_key(claim.wire(), reply.keys)]
    return clean, reply.dropped + len(claims) - len(clean)


@dataclass
class DigestReservation:
    # The instance lock makes this the only budget allocator. Unsent slots stay out of billing
    # and are automatically released on return or process death.
    remaining: int


@dataclass
class DigestWork:
    batch: Batch
    stage: dict
    deferred: dict[int, ModelFailure] = field(default_factory=dict)


@dataclass
class MergeFailure:
    block: list[dict]
    started: float
    finished: float
    error: ModelFailure


async def _io(function, *args, **kwargs):
    """Settle the worker before releasing the instance lock, including on cancellation."""
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    cancelled = None
    while True:
        try:
            result = await asyncio.shield(worker)
            break
        except asyncio.CancelledError as exc:
            if worker.cancelled():
                raise
            cancelled = exc
        except Exception:
            if cancelled is not None:
                raise cancelled from None
            raise
    if cancelled is not None:
        raise cancelled
    return result


def digest_blocks(rows):
    """Keep each session digest intact and preserve the exact IDs of a previously attempted block."""
    for retry, chunk in groupby(rows, key=lambda row: row.get("retry")):
        if retry:
            # Rows come back in database order. The retry identity uses the original request order.
            yield sorted(chunk, key=lambda row: retry.index(row["id"]))
            continue
        groups = {}
        for row in chunk:
            claims = [c for c in json.loads(row["claims"]) if c["kind"] != "howto"]
            if claims:
                first = claims[0]  # A digest belongs to a single session.
                key = first.get("workspace"), first.get("project")
                groups.setdefault(key, []).append((row, len(claims)))
        block, size, projects = [], 0, set()
        for key, group in groups.items():
            for row, count in group:
                if block and (size + count > 80 or (key not in projects and len(projects) >= MAX_WRITES)):
                    yield block
                    block, size, projects = [], 0, set()
                block.append(row)
                size += count
                projects.add(key)
        if block:
            yield block


class WikiScheduler:
    def __init__(
        self,
        repo: Path | MemoryRecordRepository,
        archive,
        directory,
        *,
        notify: Callable = lambda event: None,
        preferences=None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock=time.time,
        sleep=asyncio.sleep,
    ):
        path = repo.path if isinstance(repo, MemoryRecordRepository) else repo
        self.storage = WikiStore(MemoryRecordRepository(path))
        self.source = SessionSource(directory, archive, self.storage)
        self.preferences = preferences or WikiPreferences(clock=clock)
        self.notify, self.transport, self.clock, self.sleep = notify, transport, clock, sleep
        self.last_busy = clock()
        self.next_check = 0.0
        self.next_after = 0.0
        self.busy = False
        self._busy_generation = 0
        self.task: asyncio.Task | None = None
        self._was_off = False
        self.pause = ""

    def request(self):
        self.storage.repo.set_meta("wiki_requested", uuid4().hex)
        self.next_check = 0

    def tick(self, *, busy: bool):
        if busy and not self.busy:
            self._busy_generation += 1
        self.busy = busy
        now = self.clock()
        if busy:
            self.last_busy = now
            return
        if (self.task is not None and not self.task.done()) or now < self.next_check:
            return
        self.next_check = now + 15
        self.task = asyncio.get_running_loop().create_task(self.run_idle(), name="memory-wiki")

    async def close(self):
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    def _packet(self, run, system, text):
        route = run.access.route
        key, keys = run.credentials()
        overrides = {"reasoning_effort": "high"} if urlsplit(route.base_url).hostname == "api.deepseek.com" else {}
        headers, body = request_packet(route, system, text, key, overrides=overrides)
        if contains_key(text, keys) or contains_key(body, keys):
            raise CredentialInInput
        return keys, headers, body

    def _settle_attempt(self, stage, run, started, field, outcome: Attempt | tuple[int, bytes]) -> Attempt:
        """One accounting point per dispatch, before retries, staging or post-response checks."""
        access = run.access
        route = access.route
        day = local_day(started)
        result = outcome if isinstance(outcome, Attempt) else response_attempt(
            route, *outcome, field, require_model_message=True
        )
        # A timed-out or unreadable reply may still have been billed. Conversely,
        # a connection failure or a rate limit costs zero even without token prices.
        unknown = result.billing_unknown or result.status == "invalid_response" or result.http == 408
        cost = attempt_cost(route, result.status, result.http, result.usage, unknown)
        has_tokens = bool(result.usage.get("input_tokens") or result.usage.get("output_tokens"))
        self.storage.account(stage, day, cost, access.currency, cost is None and not has_tokens, started=started)
        ledger = installed_usage_ledger()
        if ledger:
            try:
                ledger.record(
                    provider=route.connection, model=access.key, at=started,
                    source="wiki", session="wiki-" + stage, charge=(access.currency, cost),
                    detail="supplement" if run.supplemental else "",
                    usage={"prompt_tokens": result.usage.get("input_tokens", 0),
                           "completion_tokens": result.usage.get("output_tokens", 0),
                           "prompt_cache_hit_tokens": result.usage.get("cached_tokens", 0)},
                )
            except Exception as exc:
                # A reporting failure must never re-issue an already paid request.
                logging.getLogger(__name__).warning("Wiki %s usage ledger unavailable: %s", stage, type(exc).__name__)
        return result

    async def _ask(self, stage, run, system, text, field, reservation=None, *, single=False, supplement=None,
                   claims=(), batch: Batch | None = None):
        access = run.access
        route = access.route
        retry = Retries()
        previous_failure = None

        def reserve(day, started, held):
            # _io waits for the worker on cancellation, then re-raises
            # instead of returning its result. Keep the commit decision.
            nonlocal reserved
            reserved = self.storage.reserve(stage, day, LIMIT[stage], started, held=held,
                                            recovery_id=run.recovery_id, supplement=supplement)

        def before_send():
            run.check_request(sending=True)
            if batch is not None:
                # Parts use the same immutable journal prefix. Verify the archive and
                # scope for each send, and rehash any growing journal once at commit.
                try:
                    if not self.source.matches_archive(batch):
                        raise SourceChanged
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                    raise SourceChanged from exc

        async def trace(event, info):
            nonlocal dispatched
            if event.endswith("send_request_headers.started"):
                # The transport has not yet sent the headers at this hook.
                dispatched = False
                await _io(before_send)
                dispatched = True

        await _io(run.check_request)
        client = await _io(review_http_client, route, transport=self.transport, timeout=300)
        async with client:
            while True:
                await _io(run.check_request)
                if run.recovery_check is not None and await _io(budget_exceeded):
                    raise Paused("usage_budget")
                keys, headers, body = await _io(self._packet, run, system, text)
                started = self.clock()
                day = local_day(started)
                held = reservation.remaining if reservation else 0
                reserved = dispatched = False
                try:
                    await _io(reserve, day, started, held)
                    if not reserved:
                        if previous_failure is not None and previous_failure.route_failure:
                            previous_failure.quota_limited = True
                            raise previous_failure
                        raise Paused(stage + "_daily_limit")
                    await _io(before_send)
                    dispatched = True
                    outcome = await send_bounded(
                        client, route.url(), headers, body, limit=RESPONSE_BYTES, trace=trace, read_other_statuses=True
                    )
                except (Paused, SourceChanged, JournalAdvanced, asyncio.CancelledError):
                    if dispatched:
                        await _io(self._settle_attempt, stage, run, started, field, Attempt("transport_error"))
                    elif reserved:
                        await _io(self.storage.unreserve, stage, day, recovery_id=run.recovery_id,
                                  supplement=supplement)
                    raise
                except httpx.RequestError as exc:
                    outcome = transport_failure(exc)
                except InvalidReviewOutput as exc:
                    # The bounded reader could not supply an envelope to verify.
                    outcome = Attempt("invalid_response", error={"code": str(exc)})
                result = await _io(self._settle_attempt, stage, run, started, field, outcome)
                run.answered |= result.has_model_message
                if stage == "digest" and result.items is not None:
                    # A completed digest may be staged after only the merge grant changed.
                    # Every further send and final publication still require both stages.
                    await _io(lambda: access.check_settings(self.preferences.settings()))
                else:
                    await _io(run.check_request)
                if result.items is not None:
                    clean, rejected = [], set()
                    for item in result.items:
                        if not contains_key(item, keys):
                            clean.append(item)
                        elif claims:
                            # Keep only IDs from this request. A filtered edit is not an omission.
                            rejected.update(rejected_cites(item, claims))
                    run.accept_reply()
                    return WikiReply(clean, len(result.items) - len(clean), keys, rejected)
                previous_failure = ModelFailure.from_attempt(result, keys)
                wait = None if single else retry.next_delay(result)
                if wait is None:
                    raise previous_failure
                if wait:
                    await self.sleep(wait)

    def _resume_stage(self, candidate, access, floor):
        cached = self.storage.staged(candidate.key, candidate.stamp)
        if cached:
            stamp = cached.get("stamp", candidate.stamp)
            if (
                cached["created"] < self.clock() - STAGING_TTL
                or cached["authorization"] != access.authorization
                or cached["controls"] != access.controls
                or (stamp != candidate.stamp and not journal_grew(stamp, candidate.stamp)
                    and not (cached.get("renamed_from") and journal_renamed(stamp, candidate.stamp)))
            ):
                self.storage.discard_staged(candidate.key)
                cached = {}
        if cached:
            batch = self.source.read(candidate, floor, self.clock(), staged=cached)
        else:
            batch = self.source.read(candidate, floor, self.clock())
        if batch is None:
            return None
        if cached and not self.source.verify_prefix(batch, cached.get("prefix"), cached.get("base_hash")):
            self.storage.discard_staged(candidate.key)
            batch = self.source.read(candidate, floor, self.clock(), force_replay=True)
            if batch is None:
                return None
            cached = {}

        def batch_id(file_identity, *, owner: str | None = None):
            texts = [part.text for part in batch.inputs]
            evidence_fields = [vars(v) for v in batch.session.clean.evidence.values()]
            if owner is not None:
                # An empty owner normalizes just the generated name fields.
                # For older stages reconstruct the exact old hash, keeping a
                # custom title, every block boundary and the original evidence.
                if candidate.title == candidate.key:
                    texts = [f"Session: {owner}\n" + text.partition("\n")[2] for text in texts]
                evidence_fields = [item.copy() for item in evidence_fields]
                for item in evidence_fields:
                    ref = item.get("ref")
                    if isinstance(ref, str) and ref.startswith((f"tool:{candidate.key}:", f"delivery:{candidate.key}:")):
                        kind, _, value = ref.partition(":")
                        item["ref"] = f"{kind}:{owner}{value[len(candidate.key):]}"
            fields = [
                file_identity,
                batch.cursor.row_id,
                texts,
                evidence_fields,
            ]
            return sha256(compact(fields).encode()).hexdigest()

        identity = batch_id(batch.identity)
        evidence = batch.evidence
        if cached and cached.get("evidence", evidence) != evidence:
            self.storage.discard_staged(candidate.key)
            cached = {}
        if cached:
            if "evidence" not in cached:
                # Keep paid parts from earlier versions, without retroactively
                # attesting their input against the archive currently installed.
                cached["unverified"] = list(cached["parts"])
                cached["evidence"] = evidence
            previous_id = cached.get("identity")
            if previous_id == identity:
                return batch, cached
            if previous := cached.get("renamed_from"):
                normalized = batch_id(batch.identity, owner="")
                if (cached.get("rename_identity") == normalized or
                        ("rename_identity" not in cached and previous_id == batch_id(batch.identity, owner=previous))):
                    cached.update(identity=identity, renamed_from=candidate.key, rename_identity=normalized)
                    return batch, cached
            # The first writer captured an older cursor's missing base hash *after*
            # calculating the batch id. Its bytes have now passed verify_prefix.
            if (
                batch.cursor.row_id
                and batch.cursor.identity.get("base_hash") is None
                and previous_id == batch_id({**batch.identity, "base_hash": None})
            ):
                cached["identity"] = identity
                return batch, cached
            self.storage.discard_staged(candidate.key)
        return batch, {
            "stamp": batch.read_stamp,
            "identity": identity,
            "rename_identity": batch_id(batch.identity, owner=""),
            "evidence": evidence,
            "users": sorted(batch.receipts),
            "prefix": batch.identity["segments"],
            "base_hash": batch.identity["base_hash"],
            "authorization": access.authorization,
            "controls": access.controls,
            "created": self.clock(),
            "parts": {},
            "invalid": [],
        }

    def _stage_part(self, candidate, stage, access):
        # Cursors written by P2's first version do not carry a base snapshot hash.
        # Capture it only when actually staging, keeping the normal receipted append fast.
        if stage["base_hash"] is None:
            stage["base_hash"] = self.source.base_hash(candidate.store)
        self.storage.save_stage(
            candidate.key, candidate.stamp, stage, lambda: access.check_settings(self.preferences.settings())
        )

    async def _digest_session(self, candidate, run, floor, deferred):
        access = run.access
        resumed = await _io(self._resume_stage, candidate, access, floor)
        if resumed is None:
            return
        batch, stage = resumed
        work = DigestWork(batch, stage)
        saved = stage["parts"]
        missing = len(batch.inputs) - len(saved)
        if missing > await _io(self.storage.available, "digest", local_day(self.clock()), LIMIT["digest"]):
            raise Paused("digest_daily_limit")
        reservation = DigestReservation(missing)
        for index, part in enumerate(batch.inputs):
            slot = str(index)
            if slot in saved:
                continue
            reservation.remaining -= 1
            disposition = ""
            claims = []
            dropped = 0
            try:
                answer = await self._ask("digest", run, DIGEST_PROMPT, part.text, "claims", reservation, batch=batch)
                claims, dropped = await _io(_digest_claims, batch.session, part, answer)
            except ModelFailure as exc:
                if isinstance(exc, CredentialInInput):
                    disposition = "skipped_credential"
                elif exc.deferred:
                    if not work.deferred:
                        deferred.append(work)
                    work.deferred[index] = exc
                    run.defer()
                    if run.stopped_on_deferred:
                        raise
                    continue
                elif exc.invalid and index in stage["invalid"]:
                    disposition = "skipped_invalid"
                elif exc.invalid:
                    stage["invalid"].append(index)
                    await _io(self._stage_part, candidate, stage, access)
                    raise
                else:
                    raise
            saved[slot] = {
                "claims": [claim.wire() for claim in claims],
                "status": disposition,
                "dropped_credentials": dropped,
            }
            # Save completed paid work separately; only the final transaction publishes digests.
            if len(batch.inputs) > 1:
                await _io(self._stage_part, candidate, stage, access)

        if not work.deferred:
            await self._publish_digest(work, run)

    async def _publish_digest(self, work, run):
        batch, stage = work.batch, work.stage
        saved = stage["parts"]
        access, candidate = run.access, batch.candidate

        def validate_commit():
            access.still_allowed()
            if not self.source.can_publish(batch):
                raise SourceChanged

        def publish():
            batches = []
            dropped = 0
            _, current_keys = run.credentials()
            for index, fps in enumerate(batch.fingerprints):
                entry = saved.get(str(index), {"claims": [], "status": ""})
                # A resumed paid block can predate a change to the other stage's key.
                claims = []
                dropped += entry.get("dropped_credentials", 0)
                for raw in entry["claims"]:
                    if contains_key(raw, current_keys):
                        dropped += 1
                    elif (claim := _claim(raw)) and claim.date:
                        claims.append(claim)
                batches.append((claims, fps, batch.day, entry["status"]))
            self.storage.save_digests(
                key=candidate.key,
                branch=candidate.store.branch_id,
                cursor=batch.cursor,
                start=batch.start,
                end=batch.end,
                identity=batch.identity,
                checkpoint=batch.checkpoint,
                batches=batches,
                input_receipts=lambda published: published_inputs(batch, published, stage.get("unverified", ())),
                retry_guard={"users": sorted(batch.receipts), "evidence": batch.evidence},
                dropped_credentials=dropped,
                withdrawn_fingerprints=batch.withdrawn_fingerprints,
                model=access.key,
                stamp=self.clock(),
                observed=candidate.stamp,
                complete=batch.read_stamp == candidate.stamp,
                still_allowed=validate_commit,
            )

        try:
            await _io(publish)
        except (Paused, JournalAdvanced):
            if len(batch.inputs) == 1:
                await _io(self._stage_part, candidate, stage, access)
            raise

    async def _record_digest_deferrals(self, work, run):
        candidate = work.batch.candidate
        stage = work.stage
        await _io(run.access.still_allowed)
        for index in work.deferred:
            if index in stage["invalid"]:
                stage["parts"][str(index)] = {"claims": [], "status": "skipped_invalid"}
            else:
                stage["invalid"].append(index)
        complete = len(stage["parts"]) == len(work.batch.inputs)
        if not complete or len(work.batch.inputs) > 1:
            await _io(self._stage_part, candidate, stage, run.access)
        if complete:
            await self._publish_digest(work, run)
        else:
            failure = next(iter(work.deferred.values()))
            await _io(self.storage.pause_session, candidate.key, candidate.stamp, failure.kind, self.clock(), failure.code)

    async def _digests(self, run, floor, busy_generation):
        access = run.access
        deferred: list[DigestWork] = []
        terminal = None
        for candidate in await _io(self.source.candidates, self.clock()):
            if self.busy or self._busy_generation != busy_generation:
                run.interrupted = True
                break
            await _io(access.still_allowed)
            try:
                await self._digest_session(candidate, run, floor, deferred)
            except JournalAdvanced:
                continue  # Keep the paid parts for the next stable observation.
            except SourceChanged:
                await _io(self.storage.discard_staged, candidate.key)
            except Paused as exc:
                if str(exc) != "digest_daily_limit":
                    raise
                self.pause = str(exc)
                await _io(self.storage.defer_quota, candidate.key, candidate.stamp, self.clock())
            except ModelFailure as exc:
                if exc.route_failure or exc.deferred:
                    terminal = exc
                    break
                await _io(self.storage.pause_session, candidate.key, candidate.stamp, exc.kind, self.clock(), exc.code)
            except Exception as exc:
                await _io(self.storage.pause_session, candidate.key, candidate.stamp, type(exc).__name__, self.clock())
        if run.can_classify_deferred:
            for work in deferred:
                try:
                    await self._record_digest_deferrals(work, run)
                except JournalAdvanced:
                    continue
                except SourceChanged:
                    await _io(self.storage.discard_staged, work.batch.candidate.key)
        if terminal is not None:
            raise terminal
        if deferred and not run.succeeded and not run.interrupted:
            raise next(iter(deferred[-1].deferred.values()))

    async def _confirm_versions(self, run, snapshot, operations):
        """One short request can confirm addresses only. Never trust a replacement body."""
        checks, targets = {}, {}
        for index, op in enumerate(operations[:MAX_WRITES]):
            if not isinstance(op, dict) or op.get("op") not in ("update", "retire"):
                continue
            page = op.get("page")
            if not isinstance(page, str) or page not in snapshot.heads:
                continue
            if snapshot.wiki.presented is not None and page not in snapshot.wiki.presented:
                continue
            # Confirm the address shown to the model, which may have withdrawn
            # material removed. check_heads still validates the full stored record.
            prior = snapshot.wiki.pages[page]["versions"][-1]
            error = version_error(op, prior)
            if not error:
                continue
            info = checks[index] = {**error, "attempts": 0}
            if _leaks(op):
                info["result"] = "sensitive"
            elif "target" in op and op["target"] != address(prior)["target"]:
                info["result"] = "stale_snapshot"
            elif sum(isinstance(o, dict) and o.get("page") == page for o in operations) > 1:
                info["result"] = "duplicate_page"
            else:
                targets[index] = {"op": op["op"], **address(prior)}
        if not targets:
            return checks
        conflicts = await _io(self.storage.check_heads, snapshot, [t["page"] for t in targets.values()])
        for index, target in list(targets.items()):
            if cause := conflicts[target["page"]]:
                checks[index]["result"] = cause
                del targets[index]
            elif (operations[index].get("target") == target["target"]
                  and operations[index].get("version") == str(target["version"])):
                # Only the JSON type differs. The transactional head check still guards the write.
                operations[index] = {**operations[index], "version": target["version"]}
                checks[index]["result"] = "confirmed"
                del targets[index]
        if not targets:
            return checks
        text = compact({"operations": list(targets.values())})
        try:
            repair = await self._ask("merge", run, VERSION_REPAIR_PROMPT, text, "operations", single=True)
        except (ModelFailure, Paused) as exc:
            if isinstance(exc, Paused) and str(exc) != "merge_daily_limit":
                raise
            for index in targets:
                checks[index].update(result="quota" if isinstance(exc, Paused) else "model_error",
                                     attempts=int(isinstance(exc, ModelFailure)))
            return checks
        for position, (index, target) in enumerate(targets.items()):
            confirmed = (not repair.dropped and len(repair.items) == len(targets)
                         and repair.items[position] == target and type(repair.items[position]["version"]) is int)
            checks[index].update(attempts=1, result="confirmed" if confirmed else "invalid_confirmation")
            if confirmed:
                operations[index] = {**operations[index], **target}
        return checks

    async def _repair_overlong_operations(self, run, prompt, operations, edits):
        rejected = [(i, edit) for i, edit in enumerate(edits) if edit.get("skipped") == "length"]
        if not rejected:
            return frozenset()

        lines = []
        for i, edit in rejected:
            op = operations[i]
            if op["op"] == "update":
                label = f"update {op['page']} version {op['version']}"
            else:
                label = f"create {json.dumps(op['title'], ensure_ascii=False)}"
            lines.append(
                f"- operation {i + 1}: {label}, the page renders to {edit['chars']:,} characters, "
                f"over the {PAGE_CHARS:,}-character limit."
            )
        previous = json.dumps({"operations": [operations[i] for i, _ in rejected]}, ensure_ascii=False)
        # Replace the two template sections independently so inserted text
        # cannot contain a placeholder that is still to be substituted.
        instructions, newline, answer = MERGE_REPAIR_PROMPT.rpartition("\n")
        suffix = instructions.replace("<<LINES>>", "\n".join(lines)) + newline + answer.replace("<<PREVIOUS>>", previous)
        if merge_tokens(prompt + suffix) > run.access.input_limit:
            return frozenset()
        try:
            repair = await self._ask("merge", run, MERGE_PROMPT, prompt + suffix, "operations")
        except ModelFailure:
            return frozenset()
        if repair.dropped or len(repair.items) != len(rejected):
            return frozenset()
        for (i, _), replacement in zip(rejected, repair.items, strict=True):
            old = operations[i]
            if not isinstance(replacement, dict) or replacement.get("op") != old["op"]:
                return frozenset()
            if old["op"] == "update" and (
                replacement.get("page") != old["page"]
                or type(replacement.get("version")) is not int
                or replacement["version"] != old["version"]
            ):
                return frozenset()
        for (i, _), replacement in zip(rejected, repair.items, strict=True):
            operations[i] = replacement
        return frozenset(i for i, _ in rejected)

    async def _commit_merge(self, run, snapshot, block, today, number, started, prompt, reply, changed, coverage):
        access = run.access
        quota_limited = False
        writes = coverage.writes(reply.items, snapshot)
        diagnostics = await self._confirm_versions(run, snapshot, writes)
        preview = await _io(snapshot.wiki.preview, writes, snapshot.new, today, number)
        try:
            repaired = await self._repair_overlong_operations(run, prompt, writes, preview)
        except Paused as exc:
            # A correction must never consume a valid sibling's result. A wholly
            # rejected overlength block keeps its existing pending retry behavior.
            if str(exc) != "merge_daily_limit" or (not coverage.parent and all("skipped" in edit for edit in preview)):
                raise
            repaired = frozenset()
            quota_limited = True
        _, log = await _io(
            self.storage.apply_pass,
            snapshot,
            block,
            writes,
            model=access.key,
            started=started,
            finished=self.clock(),
            still_allowed=access.still_allowed,
            repaired=repaired,
            diagnostics=diagnostics,
            dropped_operations=reply.dropped,
            rejected=reply.rejected,
            coverage=coverage,
        )
        for item in log:
            if "skipped" not in item:
                previous = changed.get(item["page"])
                action = {"create": "新", "update": "改", "retire": "停"}[item["op"]]
                if previous and previous[1] == "新" and action == "改":
                    action = "新"
                changed[item["page"]] = (item["title"], action)
        return quota_limited

    async def _supplement(self, run, row, today, changed):
        batch = Supplement(self, row)
        if run.access.previous_authorization != batch.authorization:
            await _io(batch.set_state, "authorization_changed")
            return
        # Bind sends, address confirmations, repairs and the final transaction to the same sources.
        guarded = replace(run, recovery_check=batch.validate, supplemental=True)
        try:
            _, keys = await _io(run.credentials)
            snapshot = await _io(batch.prepare, keys)
            number = (await _io(self.storage.history, 1))[0]["id"] + 1
            prompt = await _io(snapshot.wiki.prompt, today, number, snapshot.new,
                               requested=batch.requested, input_limit=run.access.input_limit)
            started = self.clock()
            reply = await self._ask("merge", guarded, MERGE_PROMPT, prompt, "operations",
                                    single=True, supplement=batch.parent, claims={c.id for c in snapshot.new})
            run.answered = True
            run.accept_reply()
            await self._commit_merge(guarded, snapshot, batch.block, today, number, started, prompt, reply, changed, batch)
        except MergeTooLarge:
            await _io(batch.set_state, "merge_input_limit")
        except Paused as exc:
            if str(exc) in {"merge_daily_limit", "usage_budget"}:
                raise
            await _io(batch.set_state, str(exc))
        except ModelFailure as exc:
            # An explicit refusal can wait for the regular merge cooldown. Never
            # requeue an ambiguous transport failure or an unusable model answer.
            await _io(batch.set_state, "pending" if exc.http in RETRYABLE_REFUSALS else "model_error")
            if exc.route_failure:
                raise

    async def _merge(self, run, manual, today, busy_generation):
        access = run.access
        if self.busy or self._busy_generation != busy_generation:
            run.interrupted = True
            return
        if not manual and self.clock() - self.last_busy < 600:
            return
        pending = await _io(self.storage.pending_for_merge, access.key)
        supplements = await _io(self.storage.supplements, pending_only=True)
        if pending and (
            not manual
            and not any(row["retry"] for row in pending)
            and len(pending) < 5
            and (await _io(self.storage.summary, today))["last_success"] == today
        ):
            pending = []
        if not pending and not supplements:
            return
        changed = {}
        deferred: list[MergeFailure] = []
        terminal = None
        quota_limited = False
        try:
            blocks = await _io(lambda: deque(digest_blocks(pending)))
            while blocks:
                block = blocks.popleft()
                if self.busy or self._busy_generation != busy_generation:
                    run.interrupted = True
                    break
                await _io(access.still_allowed)
                if await _io(self.storage.available, "merge", local_day(self.clock()), LIMIT["merge"]) <= 0:
                    quota_limited = True
                    break
                _, keys = await _io(run.credentials)
                snapshot = await _io(self.storage.snapshot, block)
                await _io(snapshot.exclude_credentials, keys)
                if not snapshot.new:
                    await _io(self.storage.consume_filtered, snapshot, block, access.key, access.still_allowed)
                    continue
                started = self.clock()
                history = await _io(self.storage.history, 1)
                number = history[0]["id"] + 1 if history else 1
                try:
                    prompt = await _io(snapshot.wiki.prompt, today, number, snapshot.new,
                                       input_limit=access.input_limit)
                    reply = await self._ask("merge", run, MERGE_PROMPT, prompt, "operations",
                                            claims={c.id for c in snapshot.new})
                except MergeTooLarge:
                    if len(block) > 1 and not block[0].get("retry"):
                        middle = len(block) // 2
                        blocks.appendleft(block[middle:])
                        blocks.appendleft(block[:middle])
                    else:
                        self.pause = "merge_input_limit"
                    continue
                except ModelFailure as exc:
                    failure = MergeFailure(block, started, self.clock(), exc)
                    if exc.deferred:
                        deferred.append(failure)
                        run.defer()
                        if not run.stopped_on_deferred:
                            continue
                    terminal = failure
                    break
                quota_limited |= await self._commit_merge(
                    run, snapshot, block, today, number, started, prompt, reply, changed,
                    Coverage(access.previous_authorization))
            if run.can_classify_deferred:
                for failure in deferred:
                    await self._record_merge_failure(run, failure, backoff=False)
            if terminal is not None:
                exc = terminal.error
                if exc.deferred or exc.kind == "invalid_response":
                    raise exc
                await self._record_merge_failure(run, terminal, backoff=True)
                # The pass, its retry disposition and its backoff committed together.
                raise Paused("merge_daily_limit" if exc.quota_limited else "backoff") from exc
            if deferred and not run.succeeded and not run.interrupted:
                raise deferred[-1].error
            if quota_limited:
                raise Paused("merge_daily_limit")
            # Only work queued before this scan is eligible. Fresh digests keep priority.
            for row in supplements:
                if self.busy or self._busy_generation != busy_generation:
                    run.interrupted = True
                    break
                if await _io(self.storage.available, "merge", local_day(self.clock()), LIMIT["merge"]) <= 0:
                    raise Paused("merge_daily_limit")
                await _io(access.still_allowed)
                await self._supplement(run, row, today, changed)
        finally:
            self._notify_pages(changed)

    async def _record_merge_failure(self, run, failure, *, backoff):
        exc = failure.error
        await _io(
            self.storage.failed_pass,
            failure.block,
            run.access.key,
            failure.started,
            failure.finished,
            exc.kind,
            exc.code,
            invalid=exc.invalid or exc.deferred,
            backoff=backoff,
            http=exc.http,
            request=run.request,
            still_allowed=run.access.still_allowed,
        )

    def _notify_pages(self, changed):
        if changed:
            count = len(changed)
            summary = "、".join(f"{title}（{action}）" for title, action in list(changed.values())[:3])
            if count > 3:
                summary += f"等 {count} 页"
            self.notify({"type": "memory_notice", "event": "wiki", "count": count, "summary": summary})

    async def _run_stage(self, stage, run, manual, floor, busy_generation):
        """Account for this stage's health without suspending the other authorized stage."""
        try:
            if stage == "digest":
                if await _io(self.storage.available, stage, local_day(self.clock()), LIMIT[stage]) <= 0:
                    self.pause = "digest_daily_limit"
                    return
                await self._digests(run, floor, busy_generation)
            else:
                await self._merge(run, manual, local_day(self.clock()), busy_generation)
        except ModelFailure as exc:
            await _io(
                self.storage.fail, self.clock(), exc.kind, exc.code, stage=stage, http=exc.http, request=run.request
            )
            self.pause = stage + "_daily_limit" if exc.quota_limited else "backoff"
        except Paused as exc:
            if str(exc) not in {"backoff", "merge_daily_limit"}:
                raise
            self.pause = str(exc)
        except Exception as exc:
            await _io(
                self.storage.fail,
                self.clock(),
                type(exc).__name__,
                stage=stage,
                backoff=stage == "merge",
                request=run.request,
            )
            self.pause = "backoff" if stage == "merge" else type(exc).__name__
        else:
            if run.answered:
                await _io(self.storage.success, stage, self.clock() if run.succeeded else None)
        finally:
            await _io(self.storage.note_deferred, stage, run.deferred)

    async def run_idle(self):
        busy_generation = self._busy_generation
        if self.busy:
            return
        if not await _io(self.preferences.enabled):
            if not self._was_off:
                await _io(self.storage.discard_staged, current_controls=self.preferences.control_ids)
            self._was_off = True
            return
        self._was_off = False
        now = self.clock()
        if now < self.next_after and not await _io(self.storage.repo.meta, "wiki_requested"):
            return
        lock = InstanceLock(self.storage.repo.path.parent / ".wiki.lock")
        request = ""
        keep_request = False
        try:
            await _io(lock.acquire)
            request = await _io(self.storage.repo.meta, "wiki_requested")
            if now < self.next_after and not request:
                return
            self.next_after = now + SCAN_SECONDS
            from .recovery import latest, run_queued

            job = await _io(latest, self.storage)
            if job.get("state") == "queued":
                keep_request = True
                await run_queued(self, job, busy_generation)
                return
            if job.get("state") == "running":
                # We own the installation lock. Any previous writer vanished without a receipt.
                from .recovery import _state

                await _io(_state, self.storage, job["id"], "paused", "interrupted")
            today = local_day(now)
            summary = await _io(self.storage.summary, today)
            if not request and all(state.get("until", 0) > now for state in summary["backoffs"].values()):
                self.pause = "backoff"
                return
            await _io(self.storage.discard_staged, older_than=now - STAGING_TTL)
            routes = await _io(self.preferences.routes)
            await _io(self.storage.validate_staged_authorization, routes["digest"])
            await _io(self.storage.requeue_digest, routes["digest"].key)
            floor = await _io(self.preferences.start_time) - 14 * 86400
            self.pause = ""
            for stage, peer in (("digest", "merge"), ("merge", "digest")):
                if self.busy or self._busy_generation != busy_generation:
                    keep_request = True
                    self.pause = "busy"
                    break
                cooldown = summary["backoffs"][stage]
                if cooldown.get("until", 0) > self.clock() and (not request or cooldown.get("request") == request):
                    self.pause = "backoff"
                    continue
                run = StageRun(routes[stage], routes[peer].route, request)
                await self._run_stage(stage, run, bool(request), floor, busy_generation)
                if run.interrupted:
                    self.pause = "busy"
                    keep_request = True
                    break
        except asyncio.CancelledError:
            keep_request = True
            raise
        except InstanceAlreadyRunning:
            return
        except Paused as exc:
            self.pause = str(exc)
            if self.pause in {
                "mode_off",
                "consent_needed",
                "consent_revoked",
                "model_changed",
                "destination_changed",
                "no_model",
                "model_unavailable",
                "model_unsupported",
            }:
                await _io(self.storage.discard_staged, current_controls=self.preferences.control_ids)
        except Exception as exc:
            await _io(self.storage.fail, self.clock(), type(exc).__name__, backoff=False)
            self.pause = type(exc).__name__
        finally:
            try:
                if request and not keep_request:
                    await _io(self.storage.clear_request, request)
            finally:
                await _io(lock.release)
