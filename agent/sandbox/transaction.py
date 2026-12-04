"""Owner-scoped strict tasks, with optional host-only approval of a frozen candidate."""

from __future__ import annotations

import asyncio
import ctypes
import errno
import json
import os
import re
import shutil
import stat
import sys
import time
import uuid
from functools import cache
from pathlib import Path

from agent.launcher.common import write_json
from agent.launcher.installation import user_home
from agent.runtime.instance_lock import InstanceAlreadyRunning, InstanceLock
from agent.runtime.tool_execution import ExecutionFailure, ExecutionResult
from agent.runtime.tools.policy import ToolPolicy
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.sandbox.strict_docker import POLICY, EngineError, StrictDocker, call_input, engine_id, local_image
from agent.sandbox.strict_files import MAX_FILES, capture_selected, changes, digest, manifest, within_directory

TOOLS = {
    "read_file": ("read", "Read UTF-8 text from the task copy.", ("path",)),
    "search_files": ("read", "Find a literal string in the task copy.", ("pattern",)),
    "write_file": ("write", "Write one UTF-8 file in the task copy.", ("path", "content")),
    "edit_file": ("write", "Replace one unique text match in the task copy.", ("path", "old", "new")),
    "execute_python": ("execute", "Run foreground Python in the task workspace.", ("code",)),
    "execute_shell": ("execute", "Run foreground POSIX shell in the task workspace.", ("command",)),
}
MAX_TASK_CALLS = 128
INTERRUPTIBLE = {"preparing", "executing", "freezing", "discarding"}


def _storage(source: Path) -> Path:
    configured = os.environ.get("ASTRA_HOME")
    base = Path(configured).expanduser() if configured else user_home()
    # Keep the control directory itself as a named entry for no-follow validation.
    root = base.resolve() / "sandbox-transactions"
    if within_directory(base, source) or (not root.is_symlink() and within_directory(root, source)):
        root = user_home().resolve() / "sandbox-transactions"
    if within_directory(root, source) or within_directory(source, root):
        raise ValueError("strict control storage and source workspace must be separate directories")
    _check_control_path(root)
    return root


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@cache
def _darwin_acl():
    libc = ctypes.CDLL(None, use_errno=True)
    ptr = ctypes.c_void_p
    libc.acl_get_file.argtypes = [ctypes.c_char_p, ctypes.c_int]
    libc.acl_get_file.restype = ptr
    libc.acl_get_entry.argtypes = [ptr, ctypes.c_int, ctypes.POINTER(ptr)]
    libc.acl_get_tag_type.argtypes = [ptr, ctypes.POINTER(ctypes.c_int)]
    libc.acl_get_permset.argtypes = [ptr, ctypes.POINTER(ptr)]
    libc.acl_get_perm_np.argtypes = [ptr, ctypes.c_int]
    libc.acl_free.argtypes = [ptr]
    return libc


def _check_acl(path: Path, *, private: bool) -> None:
    # Linux access ACLs are bounded by the group-class mode bits. Darwin's
    # extended ACLs can grant access independently of the mode, including 0700.
    if sys.platform != "darwin":
        return
    libc = _darwin_acl()
    acl = libc.acl_get_file(os.fsencode(path), 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        if ctypes.get_errno() == errno.ENOENT:
            return
        raise PermissionError("cannot verify strict control directory ACL")
    try:
        entry, perms, tag = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_int()
        which = 0  # ACL_FIRST_ENTRY
        while libc.acl_get_entry(acl, which, ctypes.byref(entry)) == 0:
            which = -1  # ACL_NEXT_ENTRY
            if libc.acl_get_tag_type(entry, ctypes.byref(tag)) != 0:
                raise PermissionError("cannot verify strict control directory ACL entry")
            if tag.value != 1:  # ACL_EXTENDED_ALLOW
                continue
            if libc.acl_get_permset(entry, ctypes.byref(perms)) != 0:
                raise PermissionError("cannot verify strict control directory ACL permissions")
            # add file/subdirectory, delete/delete-child, write attributes/xattrs/security, take ownership.
            mutable = (2, 4, 5, 6, 8, 10, 12, 13)
            if private or any(libc.acl_get_perm_np(perms, 1 << bit) != 0 for bit in mutable):
                raise PermissionError("strict control directory has unsupported ACL grants")
        if ctypes.get_errno() != errno.EINVAL:
            raise PermissionError("cannot enumerate strict control directory ACL")
    finally:
        libc.acl_free(acl)


def _private_directory(path: Path) -> None:
    if os.name != "posix":
        raise ValueError("strict control storage currently requires POSIX ownership checks")
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("strict control directory must be owned by the current user and private")
    _check_acl(path, private=True)


def check_trusted_directory(path: Path, info: os.stat_result) -> None:
    if sys.platform == "win32":
        raise ValueError("strict control storage currently requires POSIX ownership checks")
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid not in {0, os.geteuid()}
        or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
    ):
        raise PermissionError("strict filesystem path has an untrusted parent directory")
    _check_acl(path, private=False)


def _check_control_path(root: Path, *, create: bool = False) -> None:
    if os.name != "posix":
        raise ValueError("strict control storage currently requires POSIX ownership checks")
    # A private leaf can still be renamed by someone who controls its parent.
    # Starting at the filesystem root, require trusted ownership before using
    # each next name. A sticky shared directory protects its trusted-owned child.
    for path in (*reversed(root.parents), root):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                return
            try:
                path.mkdir(mode=0o700)
            except FileExistsError:
                pass
            info = path.lstat()
        if path == root:
            _private_directory(path)
        else:
            check_trusted_directory(path, info)


def _sync_directory(path: Path) -> None:
    if sys.platform == "win32":
        raise ValueError("strict control storage currently requires POSIX ownership checks")
    handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _policy_settings(policy: ToolPolicy) -> dict:
    return {"mode": policy.mode, "allowed": sorted(policy.allowed_tools), "denied": sorted(policy.denied_tools)}


class Transaction:
    # ReAct keeps local bookkeeping outside the source and uses the independently
    # frozen volume for changes. Model-supplied paths never name host artifacts.
    remote_workspace = True

    @property
    def workdir(self) -> str:
        return str(self.root)

    def __init__(self, root: Path, identity: str):
        self.root = root
        self.id = identity

    @classmethod
    async def start(
        cls,
        source: Path,
        paths: list[str],
        *,
        owner: str,
        image: str = "python:3.12-slim",
        timeout: int = 30,
        allow_writeback: bool = False,
        new_paths: list[str] | None = None,
    ) -> Transaction:
        if not owner or not 1 <= timeout <= 120 or not 1 <= len(paths) <= MAX_FILES:
            raise ValueError("select at least one ordinary input and a timeout between 1 and 120 seconds")
        source = source.resolve(strict=True)
        storage = _storage(source)
        info = source.stat()
        identities = {}
        files = capture_selected(source, paths, identities=identities)
        if new_paths and not allow_writeback:
            raise ValueError("--new requires explicit --allow-writeback")
        capability = None
        if allow_writeback:
            from .writeback import admission

            capability = admission(source, identities, new_paths or [])
        if not os.path.samestat(info, source.stat()):
            raise ValueError("source root changed during admission")
        endpoint, engine = await engine_id(source)
        image_id = await local_image(image, endpoint, source)
        identity = uuid.uuid4().hex
        txn = cls(storage / identity, identity)
        _check_control_path(storage, create=True)
        txn.root.mkdir(mode=0o700)
        _private_directory(txn.root)
        _sync_directory(storage)
        with txn.lock():
            base = manifest(files)
            permissions = _policy_settings(ToolPolicy.from_env())
            record = {
                "version": 1,
                "id": identity,
                "owner": digest(owner),
                "source": str(source),
                "source_identity": [info.st_dev, info.st_ino],
                "file_identities": identities,
                "admitted": sorted(paths),
                "baseline_digest": digest(base),
                "baseline_manifest": base,
                "state": "preparing",
                "image_id": image_id,
                "engine": engine,
                "engine_endpoint": endpoint,
                "timeout": timeout,
                "admission": {
                    "authority": "explicit user file selection",
                    "scope": "isolated task execution",
                    "source_writeback": False,
                },
                "tool_policy": permissions,
                "policy_digest": digest(
                    {
                        "policy": POLICY,
                        "tools": sorted(TOOLS),
                        "timeout": timeout,
                        "tool_policy": permissions,
                        "admitted": sorted(paths),
                    }
                ),
                "created_at": time.time(),
                "receipts": [],
                "cleanup": "pending",
            }
            if capability is not None:
                record.update(version=2, writeback_capability=capability)
                record["admission"]["may_request_writeback"] = True
                record["policy_digest"] = digest([record["policy_digest"], capability])
            txn.save(record)
            backend = txn.backend(record)
            try:
                write_json(txn.root / "baseline.json", files)
                record["holder"] = await backend.setup(files)
                await backend.ready(record["holder"])
                record["state"] = "active"
                txn.save(record)
            except BaseException as exc:
                await txn._cleanup_failure(record, backend)
                if record["cleanup"] == "verified":
                    record["state"] = "failed"
                txn.save(record)
                exc.add_note(f"strict transaction {identity}")
                raise
        return txn

    @classmethod
    def open(cls, source: Path, identity: str, *, owner: str) -> Transaction:
        if not re.fullmatch("[0-9a-f]{32}", identity):
            raise ValueError("invalid transaction identifier")
        source = source.resolve()
        txn = cls(_storage(source) / identity, identity)
        _private_directory(txn.root.parent)
        _private_directory(txn.root)
        record = _read(txn.root / "state.json")
        if record["id"] != identity or record["owner"] != digest(owner) or record["source"] != str(source):
            raise PermissionError("transaction belongs to another workspace or session")
        return txn

    def lock(self):
        return InstanceLock(self.root / "owner.lock")

    @classmethod
    def list_owned(cls, source: Path, owner: str) -> list[dict]:
        source = source.resolve()
        root = _storage(source)
        rows = []
        if root.exists():
            _private_directory(root)
            for path in root.iterdir():
                if not re.fullmatch("[0-9a-f]{32}", path.name):
                    continue
                try:
                    txn = cls.open(source, path.name, owner=owner)
                except (PermissionError, FileNotFoundError):
                    continue
                try:
                    state = txn.status()["state"]
                except InstanceAlreadyRunning:
                    state = "busy"
                rows.append({"id": txn.id, "state": state})
        return sorted(rows, key=lambda row: row["id"])

    def save(self, record: dict):
        write_json(self.root / "state.json", record)
        # Publish the intent durably before dispatching a Docker side effect.
        _sync_directory(self.root)

    def read_state(self) -> dict:
        # Called under the kernel lease. An in-flight state without its owner is uncertain.
        record = _read(self.root / "state.json")
        if record["state"] in {"discarding", "unknown"} and record.get("writeback", {}).get("releasing_unpublished"):
            record["state"] = "writeback_not_applied"
            self.save(record)
        elif record["state"] in {"applying", "restoring_originals"}:
            record["state"] = "writeback_unknown"
            self.save(record)
        elif record["state"] in INTERRUPTIBLE:
            record.update(state="unknown", cleanup="unverified")
            if record["receipts"] and record["receipts"][-1]["status"] == "started":
                record["receipts"][-1]["status"] = "unknown"
            self.save(record)
        return record

    def status(self) -> dict:
        with self.lock():
            return self.read_state()

    async def observe(self) -> dict:
        with self.lock():
            record = self.read_state()
            if record["state"] == "active":
                try:
                    await self.backend(record).ready(record["holder"])
                except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                    record.update(state="unknown", cleanup="unverified", observation=str(exc)[:1000])
                    self.save(record)
            return record

    def backend(self, record: dict) -> StrictDocker:
        return StrictDocker(
            self.id, record["image_id"], record["engine"], record.get("engine_endpoint"), Path(record["source"])
        )

    async def _cleanup_failure(self, record: dict, backend: StrictDocker):
        record.update(state="unknown", cleanup="unverified")
        # Retain the lease through cleanup even if the outer model or CLI cancels again.
        cleanup = asyncio.create_task(backend.clean())
        try:
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    if cleanup.cancelled():
                        raise
            cleanup.result()
        except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
            record["cleanup_error"] = str(exc)[:1000]
        else:
            record["cleanup"] = "verified"

    async def invoke(self, name: str, args: dict, call_id: str):
        with self.lock():
            record = self.read_state()
            if record["state"] != "active" or name not in TOOLS:
                raise ValueError("operation requires an active strict transaction")
            if _policy_settings(ToolPolicy.from_env()) != record["tool_policy"]:
                raise ValueError("tool policy changed; start a new strict task under the current policy")
            if len(record["receipts"]) >= MAX_TASK_CALLS:
                raise ValueError("strict task call budget exhausted")
            if any(r["call_id"] == call_id for r in record["receipts"]):
                raise ValueError("this task call already has an execution receipt")
            data = call_input(name, args)
            backend = self.backend(record)
            receipt = {
                "call_id": call_id,
                "tool": name,
                "status": "started",
                "started_at": time.time(),
                "arguments_digest": digest(args),
                "transaction_id": self.id,
                "image_id": record["image_id"],
                "policy_digest": record["policy_digest"],
            }
            record["receipts"].append(receipt)
            record["state"] = "executing"
            self.save(record)
            started = time.monotonic()
            try:
                await backend.ready(record["holder"])
                result = await backend.run(name, data, record["timeout"])
                await backend.ready(record["holder"])
                ref = f"call-{len(record['receipts']):03d}.json"
                write_json(self.root / ref, {"stdout": result["output"], "stderr": result["error"]})
                receipt.update(
                    status=result["status"],
                    exit_code=result["exit_code"],
                    output_ref=ref,
                    output_truncated=result.get("output_truncated", False),
                    output_digest=digest([result["output"], result["error"]]),
                    oom_killed=result.get("oom_killed", False),
                    cleanup="verified",
                )
                record["state"] = "active"
            except BaseException as exc:
                receipt["status"] = "cancelled" if isinstance(exc, asyncio.CancelledError) else "unknown"
                await self._cleanup_failure(record, backend)
                receipt["cleanup"] = record["cleanup"]
                raise
            finally:
                receipt["duration_ms"] = round((time.monotonic() - started) * 1000)
                self.save(record)
        text = result["output"]
        if result["error"]:
            text += "\n" + result["error"]
        if result.get("output_truncated"):
            text += "\n[output limit reached]"
        if result["exit_code"] != 0:
            raise ExecutionFailure(text or f"process exit {result['exit_code']}", result)
        return ExecutionResult(text, result)

    def registry(self) -> ToolRegistry:
        tools = ToolRegistry(artifact_dir=self.root / "tool-results")
        if _policy_settings(tools.policy) != self.status()["tool_policy"]:
            raise ValueError("tool policy changed; start a new strict task under the current policy")
        tools.disclosure = "full"

        def bind(tool_name: str):
            async def run(_permission_call_id: str = "", **arguments):
                return await self.invoke(tool_name, arguments, _permission_call_id)

            return run

        for name, (risk, description, fields) in TOOLS.items():
            schema = {
                "type": "object",
                "properties": {f: {"type": "string"} for f in fields},
                "required": list(fields),
                "additionalProperties": False,
            }
            tools.register(
                ToolDef(
                    name=name,
                    description=description,
                    parameters=schema,
                    fn=bind(name),
                    group="code" if risk == "execute" else "files",
                    risk=risk,
                    sandboxed=True,
                    timeout=None,
                    cache_results=False,
                    strict_schema=True,
                    approval="on_risk" if risk != "read" else "never",
                )
            )
        return tools

    async def review(self) -> dict:
        with self.lock():
            record = self.read_state()
            if record["state"] == "reviewed":
                return _read(self.root / "review.json")
            if record["state"] != "active":
                raise ValueError(f"cannot review transaction in state {record['state']}")
            record["state"] = "freezing"
            self.save(record)
            backend = self.backend(record)
            try:
                await backend.ready(record["holder"])
                candidate = json.loads(await backend.helper(record["holder"]["id"], "snapshot"))
                final = manifest(candidate)
                baseline = _read(self.root / "baseline.json")
                if digest(manifest(baseline)) != record["baseline_digest"]:
                    raise EngineError("stored baseline failed verification")
                report = {
                    "id": self.id,
                    "state": "reviewed",
                    "baseline_digest": record["baseline_digest"],
                    "candidate_digest": digest(final),
                    "policy_digest": record["policy_digest"],
                    "scope": "regular file paths, bytes and permission bits",
                    "changes": changes(baseline, candidate),
                    "cleanup": "verified",
                }
                write_json(self.root / "candidate.json", candidate)
                await backend.clean()
                write_json(self.root / "review.json", report)
                record.update(state="reviewed", candidate_digest=report["candidate_digest"], cleanup="verified")
                self.save(record)
                return report
            except BaseException:
                await self._cleanup_failure(record, backend)
                self.save(record)
                raise

    async def discard(self) -> dict:
        with self.lock():
            record = self.read_state()
            if record["state"] == "applied":
                from .writeback import checked_receipt

                checked_receipt(self, record)
                return record
            if record.get("writeback") and record["state"] not in {"writeback_not_applied", "discarded"}:
                raise ValueError("source writeback is unresolved; use reconcile before disposing of evidence")
            if record["state"] == "writeback_not_applied":
                from .writeback import release_unpublished

                release_unpublished(self, record)
            if record["state"] == "discarded":
                return record
            needs_cleanup = record["cleanup"] != "verified"
            record["state"] = "discarding"
            self.save(record)
            try:
                if needs_cleanup:
                    await self.backend(record).clean()
                for filename in ("baseline.json", "candidate.json", "review.json"):
                    (self.root / filename).unlink(missing_ok=True)
                record.update(state="discarded", cleanup="verified")
            except BaseException:
                record.update(state="unknown", cleanup="unverified")
                raise
            finally:
                self.save(record)
            return record

    def purge(self, source: Path, *, include_originals: bool = False) -> dict:
        if not re.fullmatch("[0-9a-f]{32}", self.id) or self.root != _storage(source.resolve()) / self.id:
            raise PermissionError("invalid strict task directory for purge")
        _private_directory(self.root)
        lease = self.lock()
        try:
            lease.acquire(existing=True)
        except InstanceAlreadyRunning as exc:
            raise RuntimeError("strict task is busy; discard or reconcile it first") from exc
        try:
            _private_directory(self.root)
            # Inspect the recorded state without changing interrupted states or their receipts.
            state = _read(self.root / "state.json")["state"]
            if state == "applied" and not include_originals:
                raise ValueError(
                    "the writeback kept the originals for rollback; add --include-originals once they are no longer needed"
                )
            if state not in {"discarded", "applied"}:
                raise ValueError(f"cannot purge a strict task in state {state}; discard or reconcile it first")
            retired = self.root.with_name(f".{self.id}.purging-{uuid.uuid4().hex}")
            self.root.rename(retired)
            try:
                shutil.rmtree(retired)
            except OSError as exc:
                raise RuntimeError(f"failed to remove renamed transaction directory {retired}: {exc}") from exc
            return {"id": self.id, "state": state, "result": "deleted"}
        finally:
            lease.release()
