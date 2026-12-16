"""Host operator approval, publication and observation of an opt-in frozen transaction."""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import sys
import time
from collections.abc import Callable
from pathlib import Path

from agent.runtime.instance_lock import InstanceLock
from agent.runtime.tools.policy import ToolPolicy, evaluate_for_dispatch
from .strict_files import MAX_FILES, Snapshot, changes, digest, manifest, relative_name
from .transaction import Transaction, _policy_settings, _private_directory, _read, _sync_directory
from .writeback_fs import (
    Conflict,
    Destination,
    check_ignores,
    destination,
    file_metadata,
    identity,
    matches,
    mount_identity,
    named,
    new_file_gid,
    prepare_file,
    probe_exclusive,
    sync_move,
)

Confirmation = Callable[[str, dict], bool]
UNRESOLVED = {"applying", "writeback_unknown", "writeback_partial", "restoring_originals"}


def admission(source: Path, identities: dict, outputs: list[str]) -> dict:
    if sys.platform not in {"darwin", "linux"}:
        raise ValueError("host writeback requires macOS or Linux exclusive rename support")
    names = [*identities, *outputs]
    if len(names) > MAX_FILES or len({p.casefold() for p in names}) != len(names):
        raise ValueError("writeback inputs and new destinations must be unique and within the file limit")
    parents: dict = {}
    mtimes = {}
    for name in names:
        with destination(source, name, parents, learn=True) as dest:
            entry = named(dest.fd, dest.name)
            if name in identities:
                if entry is None or identity(entry) + [entry.st_ctime_ns] != identities[name]:
                    raise Conflict(f"source file changed during admission: {name}")
                mtimes[name] = entry.st_mtime_ns
            elif entry is not None:
                raise Conflict(f"declared new destination already exists: {name}")
            dest.verify()
    return {"version": 1, "parents": parents, "new_paths": sorted(outputs), "original_mtimes": mtimes}


def _capability(record: dict) -> dict:
    cap = record.get("writeback_capability", {})
    if cap.get("version") != 1 or record["version"] != 2:
        raise ValueError("this task is discard-only; start a new task with --allow-writeback")
    if cap["parents"].get("") != record["source_identity"]:
        raise ValueError("stored source identity is inconsistent")
    return cap


def _policy(record: dict, paths: list[str]):
    live = ToolPolicy.from_env()
    if _policy_settings(live) != record["tool_policy"]:
        raise Conflict("tool policy changed after admission")
    for path in paths:
        for tool in ("sandbox_writeback", "write_file", "apply_patch"):
            decision = evaluate_for_dispatch(live, tool, "write", args={"path": path})
            if decision.kind != "allow":
                raise Conflict(f"source writeback policy refused {path}: {decision.reason}")


def _frozen(txn: Transaction, record: dict) -> tuple[Snapshot, Snapshot, list[dict]]:
    if record.get("cleanup") != "verified":
        raise Conflict("strict execution resources must have verified cleanup before writeback")
    before = _read(txn.root / "baseline.json")
    after = _read(txn.root / "candidate.json")
    bm, cm = manifest(before), manifest(after)
    expected = {
        "id": txn.id,
        "state": "reviewed",
        "baseline_digest": digest(bm),
        "candidate_digest": digest(cm),
        "policy_digest": record["policy_digest"],
        "scope": "regular file paths, bytes and permission bits",
        "changes": changes(before, after),
        "cleanup": "verified",
    }
    if (
        bm != record["baseline_manifest"]
        or expected["baseline_digest"] != record["baseline_digest"]
        or expected["candidate_digest"] != record["candidate_digest"]
        or expected != _read(txn.root / "review.json")
    ):
        raise Conflict("frozen source, candidate or review failed verification")
    return before, after, expected["changes"]


def _claims(txn: Transaction, record: dict, paths: list[str], nonce: str, *, include_bytes: bool = False):
    cap = _capability(record)
    if not paths or len(paths) != len(set(paths)) or len(paths) > MAX_FILES:
        raise ValueError("select individual changed paths, each exactly once")
    _policy(record, paths)
    try:
        before, after, diff = _frozen(txn, record)
    except (KeyError, TypeError, AttributeError) as exc:
        raise Conflict("frozen evidence is malformed") from exc
    indexed = {r["path"]: r for r in diff}
    ops, view = [], []
    for path in sorted(paths):
        relative_name(path, source=True)
        row = indexed.get(path)
        if row is None:
            raise ValueError(f"path has no frozen change: {path}")
        if path not in record["admitted"] and path not in cap["new_paths"]:
            raise Conflict(f"path was not admitted or declared new at start: {path}")
        ops.append({k: row[k] for k in ("path", "operation", "before", "after")})
        presentation = dict(row)
        if row["operation"] == "mode":
            presentation["preview_complete"] = True
        if not presentation["preview_complete"] and include_bytes:
            presentation["full_content_encoding"] = "base64"
            presentation["before_bytes"] = before[path]["data"] if path in before else None
            presentation["after_bytes"] = after[path]["data"] if path in after else None
        view.append(presentation)
    claims = {
        "version": 1,
        "nonce": nonce,
        "id": txn.id,
        "owner": record["owner"],
        "source": record["source"],
        "source_identity": record["source_identity"],
        "scope_digest": digest([cap, record["file_identities"]]),
        "policy_digest": record["policy_digest"],
        "baseline_digest": record["baseline_digest"],
        "candidate_digest": record["candidate_digest"],
        "operations": ops,
        "full_review_paths": [r["path"] for r in view if not r["preview_complete"]],
    }
    return claims, view, after


def _expected(record: dict, row: dict, dest: Destination, storage_mount: tuple[int, ...]):
    if sys.platform == "win32":
        raise ValueError("host writeback requires macOS or Linux exclusive rename support")
    dest.verify()
    path = row["path"]
    if mount_identity(dest.fd) != storage_mount:
        raise ValueError("writeback requires private recovery storage on the destination filesystem")
    if row["before"] is None:
        if named(dest.fd, dest.name) is not None:
            raise Conflict(f"new destination already exists: {path}")
        group = new_file_gid(dest.fd)
        if row.get("staged_gid", group) != group:
            raise Conflict(f"destination group changed: {path}")
    elif not matches(dest.fd, dest.name, row["before"], record["file_identities"][path], check_ctime=True):
        raise Conflict(f"source file identity, bytes or permissions changed: {path}")
    else:
        info = named(dest.fd, dest.name)
        if info is None or info.st_uid != os.geteuid() or getattr(info, "st_flags", 0):
            raise Conflict(f"source has a different owner or special file flags: {path}")
        if sys.platform == "linux":
            handle = os.open(dest.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=dest.fd)
            try:
                if mount_identity(handle) != storage_mount:
                    raise Conflict(f"source file is on a separate mount: {path}")
            finally:
                os.close(handle)


def _preflight(txn: Transaction, record: dict, ops: list[dict]):
    if sys.platform == "win32":
        raise ValueError("host writeback requires macOS or Linux exclusive rename support")
    source = Path(record["source"])
    handle = os.open(txn.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        storage_mount = mount_identity(handle)
        for row in ops:
            with destination(source, row["path"], record["writeback_capability"]["parents"]) as dest:
                _expected(record, row, dest, storage_mount)
    finally:
        os.close(handle)
    check_ignores(source, [row["path"] for row in ops], txn.root)


def plan(txn: Transaction, paths: list[str], *, full: bool = False) -> dict:
    with txn.lock():
        record = txn.read_state()
        _capability(record)
        if record["state"] != "reviewed" or record.get("writeback") is not None:
            raise ValueError("plan requires an unapplied, frozen review")
        claims, view, _ = _claims(txn, record, paths, secrets.token_hex(16), include_bytes=full)
        _preflight(txn, record, claims["operations"])
        if claims["full_review_paths"] and not full:
            if record.pop("writeback_plan", None) is not None:
                txn.save(record)
            return {
                **_view(claims, None, view),
                "state": "full_review_required",
                "next": "Repeat plan with --full to inspect exact frozen bytes and obtain an approval digest.",
            }
        token = digest(claims)
        record["writeback_plan"] = {"claims": claims, "approval_digest": token}
        txn.save(record)
        return _view(claims, token, view)


def _view(claims, token, rows):
    return {
        "id": claims["id"],
        "source": claims["source"],
        "approval_digest": token,
        "baseline_digest": claims["baseline_digest"],
        "candidate_digest": claims["candidate_digest"],
        "full_review_paths": claims["full_review_paths"],
        "changes": rows,
    }


def _verified_plan(txn: Transaction, record: dict, token: str, *, include_bytes: bool = False):
    _capability(record)
    saved = record.get("writeback_plan", {})
    if record["state"] != "reviewed" or record.get("writeback") is not None or saved.get("approval_digest") != token:
        raise ValueError("approval plan is missing, superseded or already consumed")
    try:
        original = saved["claims"]
        claims, view, after = _claims(
            txn, record, [r["path"] for r in original["operations"]], original["nonce"], include_bytes=include_bytes
        )
        if claims != original or digest(claims) != token:
            raise Conflict("approval does not match the frozen candidate and source scope")
        _preflight(txn, record, claims["operations"])
    except (ValueError, OSError) as exc:
        record.pop("writeback_plan")
        record["revoked_approval"] = {"digest": token, "reason": str(exc)[:1000]}
        txn.save(record)
        raise
    return claims, view, after


def _source_lock(txn: Transaction, record: dict):
    return InstanceLock(txn.root.parent / ("source-" + digest(record["source_identity"]) + ".lock"))


def _slots(txn: Transaction, journal: dict) -> Path:
    token = journal["approval_digest"]
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token):
        raise Conflict("invalid writeback journal digest")
    return txn.root / ("writeback-" + token)


def _prepared_digest(journal: dict) -> str:
    staged = [[e["path"], e["original_id"], e.get("staged_id"), e.get("staged_gid")] for e in journal["entries"]]
    bound = [journal["approval_digest"], journal["storage_identity"], staged]
    if journal["version"] == 2:
        bound.extend([
            journal["authority"],
            journal["approved_at"],
            [[e.get("original_metadata"), e.get("staged_metadata")] for e in journal["entries"]],
        ])
    return digest(bound)


def _checked_journal(record: dict) -> dict:
    """Rebind the durable intent to the approved operations before recovery uses any path."""
    try:
        journal = record["writeback"]
        saved = record["writeback_plan"]
        claims = saved["claims"]
        entries = journal["entries"]
        ops = [{k: e[k] for k in ("path", "operation", "before", "after")} for e in entries]
        bound = (
            journal["version"] in (1, 2)
            and journal["authority"] == "host operator confirmation"
            and type(journal["prepared"]) is bool
            and entries
            and digest(claims) == saved["approval_digest"] == journal["approval_digest"]
            and all(
                claims[k] == record[k]
                for k in (
                    "id",
                    "owner",
                    "source",
                    "source_identity",
                    "baseline_digest",
                    "candidate_digest",
                    "policy_digest",
                )
            )
            and claims["scope_digest"] == digest([_capability(record), record["file_identities"]])
            and ops == claims["operations"]
        )
        if not bound:
            raise ValueError
        if journal["prepared"] and _prepared_digest(journal) != journal["prepared_digest"]:
            raise ValueError
        if not journal["prepared"] and "prepared_digest" in journal:
            raise ValueError
        if ("receipt" in journal or "receipt_digest" in journal) != (record["state"] == "applied"):
            raise ValueError
        for i, e in enumerate(entries):
            relative_name(e["path"], source=True)
            if (
                e["original_slot"] != f"original-{i:03d}"
                or e["candidate_slot"] != f"candidate-{i:03d}"
                or e["original_id"] != record["file_identities"].get(e["path"])
                or (not journal["prepared"] and e["step"] != "pending")
            ):
                raise ValueError
            if journal["prepared"] and e["after"] is not None:
                if len(e["staged_id"]) != 2 or not all(type(n) is int for n in e["staged_id"]):
                    raise ValueError
            if journal["prepared"] and journal["version"] == 2:
                for side, field in (("before", "original_metadata"), ("after", "staged_metadata")):
                    if e[side] is not None and not re.fullmatch("[0-9a-f]{64}", e[field]):
                        raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise Conflict("writeback journal failed its approval binding; recovery evidence retained") from exc
    return journal


@contextlib.contextmanager
def _slots_fd(txn: Transaction, journal: dict):
    if sys.platform == "win32":
        raise ValueError("host writeback requires macOS or Linux exclusive rename support")
    root = _slots(txn, journal)
    _private_directory(root)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if identity(os.fstat(fd)) != journal["storage_identity"]:
            raise Conflict("private recovery directory identity changed")
        yield fd
    finally:
        os.close(fd)


def _mark(txn, record, entry, step):
    entry["step"] = step
    txn.save(record)


def _original_matches(txn, record, entry, directory, name):
    info = named(directory, name)
    return (
        info is not None
        and info.st_mtime_ns == record["writeback_capability"]["original_mtimes"][entry["path"]]
        and matches(
            directory, name, entry["before"], entry["original_id"], metadata=entry.get("original_metadata"), private=txn.root
        )
    )


def _candidate_matches(txn, entry, directory, name):
    return matches(
        directory, name, entry["after"], entry["staged_id"], metadata=entry.get("staged_metadata"), private=txn.root
    )


def _verify_reserved(txn, record, entry, fd, dest):
    slot = entry["original_slot"]
    try:
        unchanged = _original_matches(txn, record, entry, fd, slot)
    except (OSError, ValueError):
        unchanged = False
    if not unchanged:
        # Return the exact entry taken by our rename, including a racing editor's version.
        # If the editor already created another destination, preserve both copies.
        _mark(txn, record, entry, "returning_raced_original")
        dest.verify()
        sync_move(fd, slot, dest.fd, dest.name)
        raise Conflict(f"source changed during reservation: {entry['path']}")


def _publish_entry(txn, record, entry, fd):
    source = Path(record["source"])
    path = entry["path"]
    with destination(source, path, record["writeback_capability"]["parents"]) as dest:
        storage_mount = mount_identity(fd)
        _expected(record, entry, dest, storage_mount)
        if entry["after"] is not None and not _candidate_matches(txn, entry, fd, entry["candidate_slot"]):
            raise Conflict(f"private candidate changed before publication: {path}")
        if entry["before"] is not None:
            _mark(txn, record, entry, "reserving")
            _policy(record, [path])
            check_ignores(source, [path], txn.root)
            dest.verify()
            sync_move(dest.fd, dest.name, fd, entry["original_slot"])
            dest.verify()
            _verify_reserved(txn, record, entry, fd, dest)
        if entry["after"] is not None:
            _mark(txn, record, entry, "publishing")
            dest.verify()
            if entry["before"] is not None:
                _verify_reserved(txn, record, entry, fd, dest)
            try:
                if not _candidate_matches(txn, entry, fd, entry["candidate_slot"]):
                    raise Conflict(f"private candidate changed before publication: {path}")
                if entry["before"] is None:
                    _expected(record, entry, dest, storage_mount)
                _policy(record, [path])
                check_ignores(source, [path], txn.root)
                dest.verify()
            except (ValueError, OSError):
                if entry["before"] is not None:
                    _mark(txn, record, entry, "returning_original")
                    dest.verify()
                    sync_move(fd, entry["original_slot"], dest.fd, dest.name)
                raise
            sync_move(fd, entry["candidate_slot"], dest.fd, dest.name)
        dest.verify()
        _mark(txn, record, entry, "published")


def _entry_observation(txn, record, entry, fd):
    with destination(Path(record["source"]), entry["path"], record["writeback_capability"]["parents"]) as dest:
        target = named(dest.fd, dest.name)
        original = named(fd, entry["original_slot"])
        prepared = named(fd, entry["candidate_slot"])
        before, after = entry["before"], entry["after"]
        backup_ok = before is not None and original is not None and _original_matches(
            txn, record, entry, fd, entry["original_slot"]
        )
        stage_ok = after is None or (prepared is not None and _candidate_matches(txn, entry, fd, entry["candidate_slot"]))
        if original is not None and not backup_ok:
            outcome = "changed_recovery_copy"
        elif after is None and backup_ok and target is None:
            outcome = "applied"
        elif (
            after is not None
            and prepared is None
            and (before is None or backup_ok)
            and _candidate_matches(txn, entry, dest.fd, dest.name)
        ):
            outcome = "applied"
        elif backup_ok and after is not None and target is None and stage_ok:
            outcome = "reserved"
        elif (
            stage_ok
            and original is None
            and (
                (before is None and target is None)
                or (before is not None and _original_matches(txn, record, entry, dest.fd, dest.name))
            )
        ):
            outcome = "untouched"
        else:
            outcome = "diverged"
        if outcome in {"applied", "untouched"}:
            # A controller may have died between rename and directory fsync.
            os.fsync(dest.fd)
            os.fsync(fd)
        dest.verify()
        return outcome


def _observe(txn: Transaction, record: dict) -> dict:
    if record["state"] == "applied":
        return checked_receipt(txn, record)
    journal = _checked_journal(record)
    observations = {}
    if journal["prepared"]:
        try:
            with _slots_fd(txn, journal) as fd:
                for entry in journal["entries"]:
                    try:
                        outcome = _entry_observation(txn, record, entry, fd)
                    except (OSError, ValueError):
                        outcome = "unverified"
                    observations[entry["path"]] = outcome
        except (OSError, ValueError):
            observations = {entry["path"]: "unverified" for entry in journal["entries"]}
    else:
        # The prepared intent must be durable before the first source syscall.
        observations = {entry["path"]: "not_started" for entry in journal["entries"]}
    states = set(observations.values())
    if states == {"applied"}:
        state = "applied"
    elif states in ({"untouched"}, {"not_started"}):
        state = "writeback_not_applied"
    elif states == {"untouched", "applied"}:
        state = "writeback_partial"
    else:
        state = "writeback_unknown"
    record["state"] = state
    journal["observations"] = observations
    result = _report(txn, record, journal, state, observations)
    if state == "applied":
        journal["receipt"] = {**result, "verified_at": time.time()}
        journal["receipt_digest"] = digest(journal["receipt"])
        result = journal["receipt"]
    txn.save(record)
    return result


def _report(txn, record, journal, state, observations):
    return {
        "id": txn.id,
        "state": state,
        "approval_digest": journal["approval_digest"],
        "candidate_digest": record["candidate_digest"],
        "observations": observations,
        "baseline_digest": record["baseline_digest"],
        "policy_digest": record["policy_digest"],
        "approved_at": journal["approved_at"],
        "operations": [{k: e[k] for k in ("path", "operation", "before", "after")} for e in journal["entries"]],
        "original_slots": {e["path"]: e["original_slot"] for e in journal["entries"] if e["before"] is not None},
        "recovery_directory": str(_slots(txn, journal)),
    }


def checked_receipt(txn: Transaction, record: dict) -> dict:
    journal = _checked_journal(record)
    try:
        observations = {entry["path"]: "applied" for entry in journal["entries"]}
        receipt = journal["receipt"]
        expected = _report(txn, record, journal, "applied", observations)
        if (
            record["state"] != "applied"
            or not journal["prepared"]
            or observations != journal["observations"]
            or type(receipt["verified_at"]) not in (float, int)
            or receipt != {**expected, "verified_at": receipt["verified_at"]}
            or digest(receipt) != journal["receipt_digest"]
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise Conflict("historical writeback receipt does not match the approved journal") from exc
    return receipt


def _existing_receipt(txn: Transaction, record: dict, token: str):
    if record["state"] != "applied":
        return None
    receipt = checked_receipt(txn, record)
    if token != receipt["approval_digest"]:
        raise ValueError("this task was applied with a different approval")
    return receipt


def apply(txn: Transaction, token: str, confirm: Confirmation) -> dict:
    with txn.lock():
        record = txn.read_state()
        if receipt := _existing_receipt(txn, record, token):
            return receipt
        claims, view, _ = _verified_plan(txn, record, token, include_bytes=True)
    if not confirm("apply", _view(claims, token, view)):
        with txn.lock():
            record = txn.read_state()
            if record.get("writeback_plan", {}).get("approval_digest") == token and record["state"] == "reviewed":
                record.pop("writeback_plan")
                txn.save(record)
        raise PermissionError("operator declined; approval revoked")
    with txn.lock():
        record = txn.read_state()
        if receipt := _existing_receipt(txn, record, token):
            return receipt
        with _source_lock(txn, record):
            claims, _, after = _verified_plan(txn, record, token)
            entries = [
                {
                    **op,
                    "step": "pending",
                    "original_id": record["file_identities"].get(op["path"]),
                    "original_slot": f"original-{i:03d}",
                    "candidate_slot": f"candidate-{i:03d}",
                }
                for i, op in enumerate(claims["operations"])
            ]
            journal = {
                "version": 2,
                "approval_digest": token,
                "authority": "host operator confirmation",
                "approved_at": time.time(),
                "entries": entries,
                "prepared": False,
            }
            record.update(state="applying", writeback=journal)
            txn.save(record)
            try:
                root = _slots(txn, journal)
                root.mkdir(mode=0o700)
                _sync_directory(txn.root)
                journal["storage_identity"] = identity(root.lstat())
                txn.save(record)
                with _slots_fd(txn, journal) as fd:
                    probe_exclusive(fd)
                    storage_mount = mount_identity(fd)
                    for entry in entries:
                        with destination(
                            Path(record["source"]), entry["path"], record["writeback_capability"]["parents"]
                        ) as dest:
                            _expected(record, entry, dest, storage_mount)
                            if entry["before"] is not None:
                                entry["original_metadata"] = file_metadata(
                                    dest.fd, dest.name, entry["original_id"], txn.root, check_ctime=True
                                )
                            if entry["after"] is not None:
                                entry["staged_id"] = prepare_file(
                                    fd, entry["candidate_slot"], after[entry["path"]], dest, entry["original_id"]
                                )
                                entry["staged_gid"] = os.stat(
                                    entry["candidate_slot"], dir_fd=fd, follow_symlinks=False
                                ).st_gid
                                entry["staged_metadata"] = file_metadata(
                                    fd, entry["candidate_slot"], entry["staged_id"], txn.root
                                )
                                if not _candidate_matches(txn, entry, fd, entry["candidate_slot"]):
                                    raise ValueError("prepared file failed independent verification")
                    os.fsync(fd)
                    journal.update(prepared=True, prepared_digest=_prepared_digest(journal))
                    txn.save(record)
                    _preflight(txn, record, entries)
                    for entry in entries:
                        _publish_entry(txn, record, entry, fd)
                report = _observe(txn, record)
            except BaseException as exc:
                journal["last_error"] = str(exc)[:1000]
                observed = _observe(txn, record)
                exc.add_note(
                    f"Transaction {txn.id}: {observed['state']}. Run 'astra sandbox reconcile {txn.id}'. "
                    f"Recovery files: {observed['recovery_directory']}"
                )
                raise
            if report["state"] != "applied":
                raise Conflict(f"writeback needs reconciliation: {report['state']}")
            return report


def reconcile(txn: Transaction) -> dict:
    with txn.lock():
        record = txn.read_state()
        if not record.get("writeback"):
            raise ValueError("this transaction has no writeback intent")
        if record["state"] == "discarded":
            raise ValueError("this transaction was discarded after reconciliation")
        if record["writeback"].get("releasing_unpublished"):
            raise ValueError("discard is in progress; repeat discard to finish releasing private files")
        if record["state"] == "applied":
            return checked_receipt(txn, record)
        with _source_lock(txn, record):
            return _observe(txn, record)


def release_unpublished(txn: Transaction, record: dict):
    """Discard only our private staged files after a conclusive no-publication observation."""
    if sys.platform == "win32":
        raise ValueError("host writeback requires macOS or Linux exclusive rename support")
    journal = _checked_journal(record)
    with _source_lock(txn, record):
        if not journal.get("releasing_unpublished"):
            if _observe(txn, record)["state"] != "writeback_not_applied":
                raise Conflict("writeback evidence changed; inspect reconciliation before discard")
        root = _slots(txn, journal)
        if not root.exists():
            journal["releasing_unpublished"] = True
            txn.save(record)
            return
        _private_directory(root)
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if "storage_identity" in journal and identity(os.fstat(directory)) != journal["storage_identity"]:
                raise Conflict("recovery directory was replaced")
            candidates = {e["candidate_slot"] for e in journal["entries"] if e["after"] is not None}
            if not journal["prepared"]:
                candidates.update(("probe-a", "probe-b", "probe-c"))
            names = set(os.listdir(directory))
            if names - candidates:
                raise Conflict("private storage contains recovery evidence; nothing removed")
            if journal["version"] == 2 and names and "storage_identity" not in journal:
                raise Conflict("private storage ownership was not recorded; evidence retained")
            if journal["prepared"]:
                for entry in journal["entries"]:
                    name = entry["candidate_slot"]
                    if name in names and not _candidate_matches(txn, entry, directory, name):
                        raise Conflict("remaining staged file changed during discard; recovery evidence retained")
            journal["releasing_unpublished"] = True
            txn.save(record)
            for name in sorted(names):
                os.unlink(name, dir_fd=directory)
            os.fsync(directory)
        finally:
            os.close(directory)
        root.rmdir()
        _sync_directory(txn.root)


def restore_missing(txn: Transaction, token: str, confirm: Confirmation) -> dict:
    observed = reconcile(txn)
    paths = [p for p, s in observed["observations"].items() if s == "reserved"]
    if token != observed["approval_digest"] or not paths:
        raise ValueError("no matching reserved originals with empty destinations")
    if not confirm("restore", {**observed, "restore_only": paths}):
        raise PermissionError("original-file restoration declined")
    with txn.lock():
        record = txn.read_state()
        with _source_lock(txn, record):
            current = _observe(txn, record)
            if current["observations"] != observed["observations"] or current["approval_digest"] != token:
                raise Conflict("recovery observations changed before confirmation")
            _policy(record, paths)
            check_ignores(Path(record["source"]), paths, txn.root)
            journal = record["writeback"]
            record["state"] = "restoring_originals"
            txn.save(record)
            try:
                with _slots_fd(txn, journal) as fd:
                    for entry in journal["entries"]:
                        if entry["path"] not in paths:
                            continue
                        with destination(
                            Path(record["source"]), entry["path"], record["writeback_capability"]["parents"]
                        ) as dest:
                            _mark(txn, record, entry, "restoring_original")
                            if not _original_matches(txn, record, entry, fd, entry["original_slot"]):
                                raise Conflict("saved original changed")
                            _policy(record, [entry["path"]])
                            check_ignores(Path(record["source"]), [entry["path"]], txn.root)
                            dest.verify()
                            sync_move(fd, entry["original_slot"], dest.fd, dest.name)
                            dest.verify()
            finally:
                final = _observe(txn, record)
            return final
