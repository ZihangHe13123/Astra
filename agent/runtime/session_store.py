"""Append-only session storage with legacy JSON compatibility."""

import hashlib
import json
import logging
import mmap
import os
import re
import shutil
import stat
import tempfile
import time
import uuid
from collections.abc import Iterable, Iterator
from itertools import chain
from pathlib import Path
from typing import Any

from agent.ui.session_ownership import SessionLease
from .history_receipts import PENDING_APPEND as _PENDING, AppendCapture
from .utf8_text import utf8_values
from .json_preferences import _replace as replace_with_retry
from .process_env import pid_alive
from .session_journal import JournalState, SessionWriteConflict, session_journal

logger = logging.getLogger(__name__)


DEFAULT_SESSION_DATA = {
    "system_prompt": "",
    "persona_id": "",
    "persona_definition_version": 0,
    "persona_state_revision": 0,
    "persona_state": {},
    "messages": [],
    "show_reasoning": True,
    "total_prompt_tokens": 0,
    "total_completion_tokens": 0,
    "total_cache_hit_tokens": 0,
    "total_cache_miss_tokens": 0,
    "last_prompt_tokens": 0,
}

_LIFECYCLE_TYPES = frozenset({"session_started", "session_ended", "session_interrupted"})
_LIFECYCLE_MARKERS = (b"session_started", b"session_ended", b"session_interrupted")
_MESSAGE_PREFIXES = (b'{"type": "message"', b'{"type":"message"')
_REPLACE_PREFIXES = (b'{"type": "replace"', b'{"type":"replace"')
_STATE_PREFIXES = (b'{"type": "state"', b'{"type":"state"')

_LEASED_APPEND = "_leased_journal_append"


def _staging_key(path: Path) -> str:
    # Keep even long Unicode session names within the filename length limit.
    return hashlib.sha256(os.fsencode(os.path.normcase(path.name))).hexdigest()[:24]


def _publish_json(path: Path, data: dict) -> None:
    """Publish only a complete sibling file, even when Windows has a reader."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".session-{os.getpid()}-{_staging_key(path)}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        replace_with_retry(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class _HeaderChanged(OSError):
    """A concurrent publication invalidated the read before journal replay."""


class _PendingJournalChanged(OSError):
    """A well-formed commit boundary outlived its original file or full length."""


class SessionStore:
    # Use read-only mmap + reverse-search for journals at or above 256 KiB so
    # both append-only and multi-replace journals avoid redundant disk reads.
    _MMAP_MIN_BYTES = 256 * 1024

    @classmethod
    def for_subagent(cls, session_path: str | Path, key: str, *, branch_id: str | None = None) -> "SessionStore":
        """Return an isolated canonical journal for one worker identity."""
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", key):
            raise ValueError("subagent identity must be 1-128 safe ASCII filename characters")
        parent = cls(session_path, branch_id=branch_id)
        return cls(parent.legacy_path.parent / ".artifacts" / f"{parent.legacy_path.stem}.{key}.conv.json")

    def __init__(self, path: str | Path, branch_id: str | None = None):
        from .conversation_branches import ConversationBranches, branch_scope
        self.logical_path = Path(path)
        if self.logical_path.suffix != ".json":
            self.logical_path = self.logical_path.with_suffix(".json")
        self._branches = ConversationBranches(self.logical_path)
        # Resolve once: an in-flight save remains attached to its original head.
        self.branch_id, self.legacy_path = self._branches.resolve(branch_id)
        self.session_scope = branch_scope(self.logical_path, self.branch_id)
        self.jsonl_path = self.legacy_path.with_suffix(".jsonl")
        self._journal = session_journal(self.legacy_path)
        self._observed_state: JournalState | None = None
        self._preview_start: tuple[tuple[int, int, int] | None, ...] | None = None
        self._snapshot_only_inode: int | None = None
        self.write_conflicted = False
        self.snapshot_path = self.legacy_path.with_name(f"{self.legacy_path.stem}.snapshot.json")
        self.header_path = self.header_path_for(self.legacy_path)
        self.diagnostic_path = (
            self.legacy_path.parent
            / ".artifacts"
            / f"{self.legacy_path.stem}.tool-failures.jsonl"
        )
        self.context_index_feedback_path = (
            self.legacy_path.parent
            / ".artifacts"
            / f"{self.legacy_path.stem}.context-index-feedback.jsonl"
        )
        self.hindsight_sync_path = (
            self.legacy_path.parent
            / ".artifacts"
            / f"{self.legacy_path.stem}.hindsight-sync.json"
        )
        self.subagent_path = (
            self.legacy_path.parent
            / ".artifacts"
            / f"{self.legacy_path.stem}.subagents.jsonl"
        )
        self.raw_tool_calls_path = (
            self.legacy_path.parent
            / ".artifacts"
            / f"{self.legacy_path.stem}.raw-tool-calls.jsonl"
        )
        self.approval_audit_path = (
            self.legacy_path.parent
            / ".artifacts"
            / f"{self.legacy_path.stem}.approvals.jsonl"
        )
        self._run_id = ""
        self._closed = False
        self._cached_signature: tuple[
            tuple[int, int, int] | None,
            tuple[int, int, int] | None,
            tuple[int, int, int] | None,
        ] | None = None
        self._cached_message_count: int | None = None
        self._pending_view: list[int] | None = None
        self._preview_warning = ""
        self._tool_archive_offsets: dict[str, int] = {}
        self._recovered_jsonl_signature: tuple[int, int, int] | None = None
        self._last_start_bytes: int | None = None
        if self.branch_id != "main":
            for related in self.related_paths(include_branches=False):
                self._branches._safe(related)

    def matches_saved_head(self, path: Path) -> bool:
        """May an idle writer be reused for another request to this name?

        Changes on the same journal still go through the usual conflict check
        before dispatch. A deleted, replaced or deselected journal must never
        supply the previous conversation to a new request.
        """
        if path != self.logical_path or self._branches.resolve() != (self.branch_id, self.legacy_path):
            return False
        with self._journal.lock:
            saved = self._observed_state
            if saved is None or saved != self._journal.seen or saved[0] is None:
                return False
            current = self._journal.state()[0]
            return current is not None and current[0] == saved[0][0] and current[1] >= saved[0][1]

    def after_rename(self, path: str | Path) -> "SessionStore":
        """Follow a completed, leased file move without starting a new writer run."""
        moved = SessionStore(path)
        moved._run_id = self._run_id
        moved._closed = self._closed
        moved._pending_view = self._pending_view
        moved._preview_warning = self._preview_warning
        moved._observed_state = self._observed_state
        moved._snapshot_only_inode = self._snapshot_only_inode
        moved.write_conflicted = self.write_conflicted
        return moved

    @staticmethod
    def header_path_for(head_path: Path) -> Path:
        """The header file of a head file (`legacy_path`; the logical path for main)."""
        return head_path.with_name(f"{head_path.stem}.header.json")

    @property
    def exists(self) -> bool:
        return self.legacy_path.exists() or self.jsonl_path.exists() or self.snapshot_path.exists()

    @property
    def appshot_media(self):
        from .appshot_media import AppshotMediaStore
        return AppshotMediaStore(self.logical_path)

    def _abandoned_target(self, temp: Path) -> str | None:
        match = re.fullmatch(r"\.session-([1-9][0-9]{0,9})-([a-f0-9]{24})-[a-z0-9_]+\.tmp", temp.name)
        if match and int(match[1]) < 2**31 and not self._process_alive(int(match[1])):
            return match[2]
        return None

    def discard_abandoned_saves(self, paths: Iterable[Path]) -> None:
        """Remove only dead writers' staging files for these exact session targets."""
        targets = {(path.parent, _staging_key(path)) for path in paths if path.suffix == ".json"}
        for directory in {parent for parent, _ in targets}:
            for temp in directory.glob(".session-*.tmp"):
                key = self._abandoned_target(temp)
                if not key or (directory, key) not in targets:
                    continue
                self._branches._safe(temp)
                temp.unlink(missing_ok=True)

    def related_paths(self, *, include_branches: bool = True) -> list[Path]:
        paths = [
            self.legacy_path,
            self.jsonl_path,
            self.snapshot_path,
            self.header_path,
            self.diagnostic_path,
            self.context_index_feedback_path,
            self.hindsight_sync_path,
            self.subagent_path,
            self.raw_tool_calls_path,
            self.approval_audit_path,
        ]
        if include_branches:
            if self.branch_id != "main":
                paths.extend(SessionStore(self.logical_path, branch_id="main").related_paths(include_branches=False))
            artifacts = self.logical_path.parent / ".artifacts"
            if artifacts.exists():
                self._branches._safe(artifacts)
                pattern = re.compile(re.escape(self.logical_path.stem) + r"\.([A-Za-z0-9][A-Za-z0-9_-]{0,127})\.conv\.")
                for path in artifacts.iterdir():
                    match = pattern.match(path.name)
                    if not match:
                        continue
                    self._branches._safe(path)
                    if path.is_file():
                        paths.append(path)
                        child = SessionStore(artifacts / f"{self.logical_path.stem}.{match[1]}.conv.json", branch_id="main")
                        paths.extend(child.related_paths(include_branches=False))
            # The branch directory belongs to this session, even when an
            # inactive head crashed before its first target was published.
            for path in self._branches.all_related_paths():
                if path.name.startswith(".session-") and path.suffix == ".tmp" and not self._abandoned_target(path):
                    continue
                paths.append(path)
            for path in paths:
                self._branches._safe(path)
        return list(dict.fromkeys(paths))

    def append_diagnostic(self, event: dict[str, Any]) -> Path:
        """Persist non-canonical provider/tool diagnostics for audit."""
        self.diagnostic_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.diagnostic_path, "a", encoding="utf-8", errors="backslashreplace") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        return self.diagnostic_path

    def append_context_index_feedback(self, event: dict[str, Any]) -> Path:
        """Append one model-invisible Context Index feedback event."""
        payload = dict(event)
        payload["recorded_at"] = time.time()
        self.context_index_feedback_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.context_index_feedback_path, "a", encoding="utf-8", errors="backslashreplace") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        return self.context_index_feedback_path

    def append_subagent_event(self, event: dict[str, Any]) -> Path:
        """Append one durable, non-canonical subagent transcript event."""
        payload = dict(event)
        payload.setdefault("recorded_at", time.time())
        self.subagent_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.subagent_path, "a", encoding="utf-8", errors="backslashreplace") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        return self.subagent_path

    def append_approval_audit(self, event: dict[str, Any]) -> Path:
        """Append one model-invisible approval lifecycle record."""
        payload = dict(event)
        payload.setdefault("recorded_at", time.time())
        self.approval_audit_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.approval_audit_path, "a", encoding="utf-8", errors="backslashreplace") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        return self.approval_audit_path

    def append_raw_tool_call(self, event: dict[str, Any]) -> Path:
        """Append a model-invisible call with caller-sanitized arguments.

        The legacy raw-tool-calls filename is retained. Records declare their
        argument persistence policy; request-local values are not raw wire data.
        """
        payload = dict(event)
        payload.setdefault("recorded_at", time.time())
        self.raw_tool_calls_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.raw_tool_calls_path, "a", encoding="utf-8", errors="backslashreplace") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        return self.raw_tool_calls_path

    def load_subagent_events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        try:
            with open(self.subagent_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict):
                        events.append(event)
        except OSError:
            pass
        return events

    def load_hindsight_sync_state(self) -> dict[str, Any]:
        """Load the durable per-session Hindsight delivery cursor."""
        return self._read_json(self.hindsight_sync_path) or {}

    def save_hindsight_sync_state(self, state: dict[str, Any]) -> Path:
        """Atomically persist the per-session Hindsight delivery cursor."""
        _publish_json(self.hindsight_sync_path, state)
        return self.hindsight_sync_path

    @staticmethod
    def _file_signature(path: Path) -> tuple[int, int, int] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        return (st.st_ino, st.st_size, st.st_mtime_ns)

    @staticmethod
    def _same_file_grew_by(
        before: tuple[int, int, int] | None,
        after: tuple[int, int, int] | None,
        delta: int,
    ) -> bool:
        if after is None:
            return False
        if before is None:
            return after[1] == delta
        if before[0] and after[0] and before[0] != after[0]:
            return False
        return after[1] == before[1] + delta

    def _storage_signature(
        self,
    ) -> tuple[tuple[int, int, int] | None, tuple[int, int, int] | None, tuple[int, int, int] | None]:
        return (
            self._file_signature(self.jsonl_path),
            self._file_signature(self.legacy_path),
            self._file_signature(self.snapshot_path),
        )

    def _invalidate_message_count_cache(self) -> None:
        self._cached_message_count = None
        self._cached_signature = None

    def _read_json_checked(self, path: Path) -> tuple[dict[str, Any] | None, bool]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f), True
        except json.JSONDecodeError:
            return None, True
        except OSError:
            return None, False

    def load(self, *, readonly: bool = False, allow_partial: bool = True) -> dict[str, Any]:
        """Only display readers may use a damaged journal's surviving committed prefix."""
        with self._journal.lock:
            # A reply can be durable at done while another process publishes
            # its final bookkeeping. Only a read-only view can be discarded.
            if readonly:
                for _ in range(2):
                    try:
                        return self._load(readonly=True, allow_partial=allow_partial)
                    except _HeaderChanged:
                        continue
            data = self._load(readonly=readonly, allow_partial=allow_partial)
            if not readonly:
                try:
                    self.discard_abandoned_saves((self.snapshot_path, self.header_path, self.hindsight_sync_path))
                except OSError as exc:
                    logger.warning("Deferred session temporary file cleanup: %s", type(exc).__name__)
            return data

    def observe_staged_load(self) -> None:
        """Use the validated candidate's preloaded state for writing."""
        with self._journal.lock:
            if self._preview_warning:
                raise OSError(self._preview_warning)
            if self._preview_start is None:
                return
            observed = self._observe_loaded_head(self._preview_start)
            if self._cached_signature is not None and self._journal.seen != self._journal.state():
                # Use the signature that was read. A newer local save may already
                # have refreshed the journal while the candidate was validated.
                self._journal.seen = observed

    def _observe_loaded_head(self, storage: tuple[tuple[int, int, int] | None, ...]) -> JournalState:
        state = self._journal_state(storage)
        self._observed_state = state
        # Old snapshot-only sessions have neither a journal nor a legacy
        # dialogue. Only in that case is the snapshot itself the authority.
        snapshot = storage[2]
        self._snapshot_only_inode = snapshot[0] if state == (None, None) and snapshot else None
        return state

    def _lost_writer_head(self, current: JournalState) -> bool:
        # A writer that already holds history cannot recreate it after a
        # concurrent delete or rename. A shared journal may already have
        # observed the move through a different writer. Before the first
        # journal append, older conversations live in the legacy file.
        saved = self._observed_state
        if saved is None:
            return False
        # An interrupted first read may have no complete process-local
        # observation. It still cannot overwrite a concurrent append.
        if self._journal.seen is None and current != saved:
            return True
        if saved == (None, None) and self._snapshot_only_inode is not None:
            snapshot = self._file_signature(self.snapshot_path)
            return snapshot is None or snapshot[0] != self._snapshot_only_inode
        index = 0 if saved[0] is not None else 1
        previous, now = saved[index], current[index]
        return previous is not None and (now is None or now[0] != previous[0])

    @staticmethod
    def _journal_state(storage: tuple[tuple[int, int, int] | None, ...]) -> JournalState:
        log, legacy = storage[:2]
        return log[:2] if log else None, legacy[:2] if legacy else None

    def _header(self) -> dict[str, Any]:
        try:
            with self.header_path.open(encoding="utf-8") as source:
                header = json.load(source)
        except (FileNotFoundError, json.JSONDecodeError):
            return {}
        return header if isinstance(header, dict) else {}

    @staticmethod
    def _pending_marker(header: dict) -> list[int] | None:
        if _PENDING not in header:
            return None
        marker = header[_PENDING]
        if (not isinstance(marker, list) or len(marker) != 5
                or not all(type(item) is int for item in marker)
                or min(marker) < 0 or marker[3] == 0):
            raise OSError("Session journal changed during an incomplete save")
        return marker

    @classmethod
    def _pending_offset(cls, header: dict, info: os.stat_result) -> int | None:
        marker = cls._pending_marker(header)
        if marker is None:
            return None
        if marker[:2] != [info.st_dev, info.st_ino] or marker[2] > info.st_size:
            raise _PendingJournalChanged("Session journal changed during an incomplete save")
        return marker[2]

    def missing_journal_warning(self, header: dict | None = None) -> str:
        """A snapshot-only legacy conversation is healthy unless a save was pending."""
        if self._pending_marker(self._header() if header is None else header) is None:
            return ""
        try:
            self.jsonl_path.lstat()
        except FileNotFoundError:
            if self.exists:
                return "上次保存未完成，日志文件缺失。现有历史仅供只读预览，无法继续写入。"
        raise _HeaderChanged("Session changed during preview")

    def preview_size(self, info: os.stat_result, *, header: dict | None = None) -> tuple[int, str]:
        """Use the smaller of the original commit boundary and the remaining file size."""
        header = self._header() if header is None else header
        try:
            offset = self._pending_offset(header, info)
        except _PendingJournalChanged:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or self.jsonl_path.is_symlink():
                raise
            end = self._complete_prefix(info, min(header[_PENDING][2], info.st_size))
            logger.warning("Session journal changed during an incomplete save. Showing a read-only prefix.")
            return end, "上次保存未完成，日志已复制或截短。当前只显示可确认的历史，无法继续写入。"
        return (info.st_size if offset is None else offset), ""

    def _complete_prefix(self, info: os.stat_result, end: int) -> int:
        # A truncated UTF-8 sequence must not reach a streaming history decoder.
        # A missing final newline alone, however, does not lose a valid record.
        with self.jsonl_path.open("rb") as source:
            current = os.fstat(source.fileno())
            if not os.path.samestat(current, info) or current.st_size < end:
                raise _HeaderChanged("Session changed during preview")
            cursor = end
            start = 0
            while cursor:
                length = min(cursor, 64 * 1024)
                cursor -= length
                source.seek(cursor)
                newline = source.read(length).rfind(b"\n")
                if newline >= 0:
                    start = cursor + newline + 1
                    break
            if start < end:
                source.seek(start)
                try:
                    json.loads(source.read(end - start))
                except (ValueError, RecursionError):
                    return start
            return end

    def committed_size(self, info: os.stat_result) -> int:
        """Pin a reader to the last published batch, including during a writer crash."""
        offset = self._pending_offset(self._header(), info)
        return info.st_size if offset is None else offset

    def _recover_pending(self, header: dict, leased: bool) -> None:
        """Only a writer may quarantine an interrupted tail, never a preview."""
        if _PENDING not in header:
            return
        with self.jsonl_path.open("r+b") as stream:
            info = os.fstat(stream.fileno())
            offset = self._pending_offset(header, info)
            assert offset is not None
            pid = header[_PENDING][3]
            # Classic CLI and API writers can publish without holding a lease.
            # Only two verified leases exclude overlap. Old headers have no proof.
            both_leased = leased and header.get(_LEASED_APPEND) == header[_PENDING][4]
            if pid != os.getpid() and not both_leased and self._process_alive(pid):
                raise OSError("Session save is still in progress")
            if info.st_size > offset:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or self.jsonl_path.is_symlink():
                    raise OSError("Cannot recover an aliased session journal")
                # Keep the original tail as evidence. A damaged legacy line BEFORE
                # the transaction boundary is never touched.
                directory = self.legacy_path.parent / ".conflicts"
                directory.mkdir(mode=0o700, exist_ok=True)
                path = directory / f"{self.legacy_path.stem}-{uuid.uuid4().hex}.uncommitted"
                stream.seek(offset)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as backup:
                    shutil.copyfileobj(stream, backup)
                current = self.jsonl_path.stat()
                if (not os.path.samestat(current, info) or current.st_size != info.st_size
                        or current.st_mtime_ns != info.st_mtime_ns or self._header() != header):
                    raise OSError("Session journal changed during recovery")
                stream.truncate(offset)
        del header[_PENDING]
        header.pop(_LEASED_APPEND, None)
        self._write_header(header)
        self._journal.seen = self._journal.state()
        self._invalidate_message_count_cache()

    def _load(self, *, readonly: bool, allow_partial: bool) -> dict[str, Any]:
        custom_recover = type(self).recover_interrupted is not SessionStore.recover_interrupted
        if not readonly and custom_recover:
            self.recover_interrupted()
        # Pin both documents and the journal end before replay. A concurrent
        # append after this point belongs to the next read, even on the mmap path.
        header_stamp = self._file_signature(self.header_path)
        sig_before = self._storage_signature()
        header = self._header()
        complete = True
        data = dict(DEFAULT_SESSION_DATA)
        data["messages"] = []

        if sig_before[2] is not None or self.snapshot_path.exists():
            loaded, read_ok = self._read_json_checked(self.snapshot_path)
            if not read_ok:
                complete = False
            elif loaded:
                data.update(loaded)
                data["messages"] = list(loaded.get("messages", []))
        elif sig_before[1] is not None or self.legacy_path.exists():
            loaded, read_ok = self._read_json_checked(self.legacy_path)
            if not read_ok:
                complete = False
            elif loaded:
                data.update(loaded)
                data["messages"] = list(loaded.get("messages", []))

        last_lifecycle: dict[str, Any] | None = None
        track_lifecycle = not readonly and not custom_recover
        if header_stamp != self._file_signature(self.header_path):
            raise _HeaderChanged("Session changed during load; reopen the conversation")
        jsonl_existed = sig_before[0] is not None
        warning = ""
        if _PENDING in header:
            # A batch can end in the middle of an otherwise valid call chain.
            # Keep its physical signature for conflict detection on the next save.
            if readonly and allow_partial and not jsonl_existed:
                end, warning = 0, self.missing_journal_warning(header)
            elif readonly and allow_partial:
                end, warning = self.preview_size(self.jsonl_path.stat(), header=header)
            else:
                end = self._pending_offset(header, self.jsonl_path.stat())
            track_lifecycle = False
        else:
            end = sig_before[0][1] if sig_before[0] is not None else 0
        if jsonl_existed:
            last_lifecycle, replay_ok = self._replay_jsonl_with_lifecycle(
                data, track_lifecycle=track_lifecycle, limit=end
            )
            if not replay_ok:
                complete = False

        sig_after_replay = self._storage_signature()
        if warning and (sig_after_replay != sig_before or header_stamp != self._file_signature(self.header_path)
                        or self._header().get(_PENDING) != header[_PENDING]):
            # Never use the previous file's limit to expose a replacement's pending tail.
            raise _HeaderChanged("Session changed during preview")
        stable_read = complete and not warning and sig_after_replay == sig_before
        # Even a partial replay belongs to the head it started from.
        # Ordinary previews never change the writer. A staged preview can
        # be adopted explicitly once the caller has validated its history.
        self._preview_warning = warning
        if readonly:
            self._preview_start = sig_before
        else:
            observed = self._observe_loaded_head(sig_before)
            if stable_read:
                self._journal.seen = observed
        if stable_read:
            self._cached_message_count = len(data["messages"])
            self._cached_signature = sig_after_replay
        else:
            self._invalidate_message_count_cache()

        if track_lifecycle:
            if jsonl_existed and complete:
                _recovered, live_start, checked_sig = self._recover_from_lifecycle_event_state(
                    last_lifecycle,
                    checked_jsonl_sig=sig_after_replay[0] if stable_read else None,
                )
                self._recovered_jsonl_signature = None if live_start else checked_sig
            else:
                self._recovered_jsonl_signature = None

        # Two readers can see the same journal length on opposite sides of
        # publication. A pending view must be reopened before editing the commit.
        self._pending_view = header.pop(_PENDING, None)
        header.pop(_LEASED_APPEND, None)
        # Only the committed header attests the current evidence window. A
        # legacy or missing header must not resurrect a stale snapshot's proof.
        data.pop("skill_evidence", None)
        if header:
            data.update(header)

        if "work_prompt" in data:
            # Old snapshots can outlive a migrated header. Retire the original
            # projection once, without resetting a new header on every load.
            if not header or "work_prompt" in header:
                data["system_prompt_projection"] = {}
            data.pop("work_prompt", None)

        # Legacy JSON may have legal \u escapes that decode to lone surrogates.
        # Keep workspace paths intact, but never replay invalid text to a provider.
        data["messages"] = utf8_values(data["messages"])
        data["system_prompt"] = utf8_values(data["system_prompt"])
        return data

    def save(self, data: dict[str, Any], append_from: int = 0, snapshot: bool = False,
             *, lease: SessionLease | None = None) -> None:
        with self._journal.lock:
            if self._preview_warning:
                raise OSError(self._preview_warning)
            previous = self._header()
            current = self._journal.state()
            if (self._lost_writer_head(current) or self._journal.changed(current)
                    or self._pending_view is not None and self._pending_view != previous.get(_PENDING)):
                self.write_conflicted = True
                raise SessionWriteConflict(self.logical_path, data)
            leased = isinstance(lease, SessionLease) and lease.owns(self.logical_path)
            self._recover_pending(previous, leased)
            self._pending_view = None
            capture = None
            # An opened or recovered run first writes lifecycle bytes. Only a
            # steady writer may vouch for the entire interval around _save.
            if leased and self._run_id and not self._closed and not snapshot:
                try:
                    capture = AppendCapture.begin(self)
                except Exception:
                    logger.debug("History index receipt sampling unavailable", exc_info=True)
            self._save(data, append_from, snapshot, capture, previous, leased)
            self._journal.seen = self._journal.state()
            self._observed_state = self._journal.seen
            self.write_conflicted = False
            if capture is not None and capture.end is not None:
                try:
                    capture.publish(self)
                except Exception:
                    # The journal is committed. A missing link just costs a rebuild.
                    logger.debug("History index receipt publication unavailable", exc_info=True)

    def _save(self, data: dict[str, Any], append_from: int, snapshot: bool,
              capture: AppendCapture | None, previous: dict, leased: bool) -> None:
        archives = data.get("_pending_tool_archives", {})
        if archives:
            data = dict(data)
            del data["_pending_tool_archives"]
            append_from = 0
        self.legacy_path.parent.mkdir(parents=True, exist_ok=True)
        pre_start_sig = self._storage_signature()
        self.ensure_started()
        messages = list(data.get("messages", []))
        append_from = max(0, min(append_from, len(messages)))

        # If history shrank or was rewritten, append a replace record so replay is deterministic.
        post_start_sig = self._storage_signature()
        baseline_sig: tuple[
            tuple[int, int, int] | None,
            tuple[int, int, int] | None,
            tuple[int, int, int] | None,
        ] | None
        if (
            pre_start_sig == (None, None, None)
            and self._last_start_bytes is not None
            and self._same_file_grew_by(None, post_start_sig[0], self._last_start_bytes)
            and post_start_sig[1:] == (None, None)
        ):
            existing_count = 0
            baseline_sig = post_start_sig
        elif (
            self._cached_message_count is not None
            and self._cached_signature is not None
            and post_start_sig == self._cached_signature
        ):
            existing_count = self._cached_message_count
            baseline_sig = post_start_sig
        else:
            existing_count = len(self.load(readonly=True, allow_partial=False).get("messages", []))
            baseline_sig = self._cached_signature
        replace = existing_count > append_from

        header = self._state_without_messages(data)
        if replace:
            records = iter([json.dumps({"type": "replace", "messages": messages}, ensure_ascii=False)])
        else:
            records = (
                json.dumps({"type": "message", "index": idx, "message": msg}, ensure_ascii=False)
                for idx, msg in enumerate(messages[append_from:], start=append_from)
            )
        if archives:
            from .compacted_results import journal_groups
            records = chain(journal_groups(self, list(archives.values())), records)
        # Publish the old header plus a rollback boundary before writing ANY
        # part of a batch. Replacing it with the new plain header commits the
        # whole batch. Snapshots and the history index are rebuildable.
        if replace or archives or append_from < len(messages):
            with self.jsonl_path.open("ab") as journal:
                info = os.fstat(journal.fileno())
            marker = [info.st_dev, info.st_ino, info.st_size, os.getpid(), uuid.uuid4().int]
            pending = {**previous, _PENDING: marker}
            if leased:
                # Bind the proof to this append without changing the legacy marker shape.
                pending[_LEASED_APPEND] = marker[4]
            self._publish_header(pending)
            self._pending_view = marker
        try:
            written = self._append_jsonl(records, capture=capture if not replace and not archives else None)
        except Exception:
            # Remember only this writer's failed attempt. The next save can
            # quarantine it without mistaking the partial growth for a conflict.
            if self._pending_view is not None and self._header().get(_PENDING) == self._pending_view:
                self._journal.seen = self._journal.state()
            raise
        self._journal.seen = self._journal.state()
        self._write_header(header)
        self._pending_view = None

        wrote_snapshot = snapshot or not self.snapshot_path.exists()
        if wrote_snapshot:
            if capture is not None:
                capture.end = None
            self.save_snapshot(data)
            return

        if (
            baseline_sig is not None
            and (
                replace
                or (
                    existing_count == append_from
                    and all(isinstance(msg, dict) for msg in messages[append_from:])
                )
            )
        ):
            post_write_sig = self._storage_signature()
            jsonl_exact = self._same_file_grew_by(baseline_sig[0], post_write_sig[0], written)
            legacy_exact = post_write_sig[1] == baseline_sig[1]
            snap_exact = post_write_sig[2] == baseline_sig[2]
            if jsonl_exact and legacy_exact and snap_exact:
                self._cached_message_count = len(messages)
                self._cached_signature = post_write_sig
            else:
                self._invalidate_message_count_cache()
        else:
            self._invalidate_message_count_cache()

    def save_snapshot(self, data: dict[str, Any]) -> None:
        _publish_json(self.snapshot_path, data)
        self._invalidate_message_count_cache()

    def _write_header(self, header: dict[str, Any]) -> None:
        """Persist mutable session metadata outside the append-only message stream."""
        self._publish_header(header)

    def _publish_header(self, header: dict[str, Any]) -> None:
        _publish_json(self.header_path, header)

    def _append_lifecycle(
        self,
        event_type: str,
        *,
        expected_jsonl_sig: tuple[int, int, int] | None = None,
        **payload: Any,
    ) -> tuple[int, tuple[int, int, int] | None]:
        with self._journal.lock:
            pre_sig = self._storage_signature()
            current = self._journal_state(pre_sig)
            if self._lost_writer_head(current) or self._journal.changed(current) or _PENDING in self._header():
                # Leave the foreign journal and the last trusted observation alone.
                return 0, None
            return self._write_lifecycle(event_type, expected_jsonl_sig=expected_jsonl_sig, **payload)

    def _write_lifecycle(
        self,
        event_type: str,
        *,
        expected_jsonl_sig: tuple[int, int, int] | None,
        **payload: Any,
    ) -> tuple[int, tuple[int, int, int] | None]:
        pre_sig = self._storage_signature()
        cache_valid = (
            self._cached_message_count is not None
            and self._cached_signature is not None
            and pre_sig == self._cached_signature
        )
        event = {"type": event_type, "recorded_at": time.time(), **payload}
        written = self._append_jsonl([json.dumps(event, ensure_ascii=False, default=str)])
        post_sig = self._storage_signature()
        if self._same_file_grew_by(pre_sig[0], post_sig[0], written) and post_sig[1] == pre_sig[1]:
            self._journal.seen = self._journal_state(post_sig)
            self._observed_state = self._journal.seen
        if cache_valid:
            if self._same_file_grew_by(pre_sig[0], post_sig[0], written) and post_sig[1:] == pre_sig[1:]:
                self._cached_signature = post_sig
            else:
                self._invalidate_message_count_cache()
        verified_jsonl_sig = (
            post_sig[0]
            if (
                expected_jsonl_sig is not None
                and pre_sig[0] == expected_jsonl_sig
                and self._same_file_grew_by(expected_jsonl_sig, post_sig[0], written)
            )
            else None
        )
        return written, verified_jsonl_sig

    def _append_jsonl(self, records: Iterable[str], *, capture: AppendCapture | None = None) -> int:
        """Keep every new record separate, preserving any torn tail as evidence."""
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        bytes_written = 0
        with open(self.jsonl_path, "a+b") as handle:
            start = handle.tell()
            if capture is not None:
                capture.start = start
            if start:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    handle.write(b"\n")
                    if capture is not None:
                        capture.observe(b"\n")
                    bytes_written += 1
            for record in records:
                encoded = record.encode("utf-8", "backslashreplace") + b"\n"
                handle.write(encoded)
                if capture is not None:
                    capture.observe(encoded)
                bytes_written += len(encoded)
        if capture is not None:
            capture.end = start + bytes_written
        return bytes_written

    def committed_lines(self, *, preview: bool = False) -> Iterator[bytes]:
        """Raw published lines for importers which also count malformed records."""
        with self.jsonl_path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            end = self.preview_size(info)[0] if preview else self.committed_size(info)
            if end:
                yield from self._lines_until(stream, end)

    @staticmethod
    def _lines_until(stream: Iterable[bytes], end: int) -> Iterator[bytes]:
        for line in stream:
            yield line[:end]
            end -= len(line)
            if end <= 0:
                break

    def history_records(self, *, archives_only: bool = False) -> Iterator[tuple[int, dict[str, Any]]]:
        """Read complete branch records and their exact byte positions without repairing the journal."""
        try:
            with open(self.jsonl_path, "rb") as handle:
                end = self.committed_size(os.fstat(handle.fileno()))
                while (offset := handle.tell()) < end:
                    line = handle.readline(end - offset)
                    if not line:
                        break
                    if archives_only and not line.startswith(b'{"type": "tool_archive",'):
                        continue
                    try:
                        event = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if isinstance(event, dict):
                        yield offset, event
        except OSError:
            return

    def history_record_at(self, offset: int) -> dict:
        try:
            with self.jsonl_path.open("rb") as handle:
                end = self.committed_size(os.fstat(handle.fileno()))
                if not 0 <= offset < end:
                    return {}
                handle.seek(offset)
                event = json.loads(handle.readline(end - offset))
                return event if isinstance(event, dict) else {}
        except (OSError, ValueError):
            return {}

    def tool_archive_group(self, identity: str) -> dict | None:
        """Resolve internal index IDs. Following a page or an older index seeks directly in the same file."""
        with self._journal.lock:
            offset = self._tool_archive_offsets.get(identity)
            if offset is not None:
                event = self.history_record_at(offset)
                if event.get("type") == "tool_archive" and event.get("id") == identity:
                    return event
            for at, group in self.history_records(archives_only=True):
                if isinstance(key := group.get("id"), str):
                    self._tool_archive_offsets[key] = at
                    if key == identity:
                        return group
        return None

    def _read_lifecycle_events_checked(self) -> tuple[list[dict[str, Any]], bool]:
        events: list[dict[str, Any]] = []
        try:
            with open(self.jsonl_path, "rb") as handle:
                for line in handle:
                    stripped = line.lstrip()
                    if (
                        not stripped
                        or stripped.startswith(_MESSAGE_PREFIXES)
                        or stripped.startswith(_REPLACE_PREFIXES)
                        or stripped.startswith(_STATE_PREFIXES)
                    ):
                        continue
                    if not any(marker in stripped for marker in _LIFECYCLE_MARKERS):
                        continue
                    try:
                        event = json.loads(stripped)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if isinstance(event, dict) and event.get("type") in _LIFECYCLE_TYPES:
                        events.append(event)
        except FileNotFoundError:
            return [], True
        except OSError:
            return [], False
        return events, True

    def lifecycle_events(self) -> list[dict[str, Any]]:
        events, _ok = self._read_lifecycle_events_checked()
        return events

    # Sessions and branches must agree about writer exit. Opening a Windows
    # handle alone does not prove liveness, and a failed query cannot prove exit.
    _process_alive = staticmethod(pid_alive)

    def _recover_from_lifecycle_event_state(
        self,
        last_event: dict[str, Any] | None,
        *,
        checked_jsonl_sig: tuple[int, int, int] | None,
    ) -> tuple[dict[str, Any] | None, bool, tuple[int, int, int] | None]:
        """Recover an unended run and report (recovered, live_start, verified_post_sig)."""
        if not last_event or last_event.get("type") != "session_started":
            return None, False, checked_jsonl_sig
        pid = int(last_event.get("pid") or 0)
        if self._process_alive(pid):
            return None, True, None
        recovered = {
            "run_id": str(last_event.get("run_id") or ""),
            "previous_pid": pid,
            "reason": "process_exit_without_session_end",
        }
        _written, verified_sig = self._append_lifecycle(
            "session_interrupted",
            expected_jsonl_sig=checked_jsonl_sig,
            **recovered,
        )
        return recovered, False, verified_sig

    def recover_interrupted(self) -> dict[str, Any] | None:
        sig_before = self._file_signature(self.jsonl_path)
        events, read_ok = self._read_lifecycle_events_checked()
        sig_after = self._file_signature(self.jsonl_path)
        stable_sig = sig_after if (read_ok and sig_after == sig_before) else None
        recovered, live_start, verified_sig = self._recover_from_lifecycle_event_state(
            events[-1] if events else None,
            checked_jsonl_sig=stable_sig,
        )
        self._recovered_jsonl_signature = None if live_start else verified_sig
        return recovered

    def ensure_started(self) -> str:
        if self._run_id or self._closed:
            return self._run_id
        custom_recover = type(self).recover_interrupted is not SessionStore.recover_interrupted
        if (
            custom_recover
            or self._recovered_jsonl_signature is None
            or self._file_signature(self.jsonl_path) != self._recovered_jsonl_signature
        ):
            self.recover_interrupted()
        self._run_id = uuid.uuid4().hex
        self._last_start_bytes, _verified = self._append_lifecycle(
            "session_started", run_id=self._run_id, pid=os.getpid()
        )
        self._recovered_jsonl_signature = None
        return self._run_id

    def begin(self) -> None:
        """Allow a new lifecycle explicitly; late saves alone cannot reopen one."""
        self._closed = False

    def record_end(self, reason: str) -> None:
        self._closed = True
        if not self._run_id:
            return
        self._append_lifecycle(
            "session_ended", run_id=self._run_id, pid=os.getpid(), reason=str(reason),
        )
        self._run_id = ""

    def markdown(self, name: str) -> str:
        """Render the complete existing export without mutating session storage."""
        from agent.cli.images import message_display_text

        data = self.load(readonly=True, allow_partial=False)
        lines = [f"# Session: {name}", ""]
        for msg in data.get("messages", []):
            role = msg.get("role", "unknown")
            content = message_display_text(msg.get("content", ""))
            if not content and msg.get("tool_calls"):
                content = "[tool calls]"
            lines.extend([f"## {role}", "", content, ""])
        subagent_events = self.load_subagent_events()
        if subagent_events:
            lines.extend(["# Subagent transcripts", ""])
            for event in subagent_events:
                event_type = str(event.get("type") or "event")
                process_id = str(event.get("process_id") or "unknown")
                lines.extend([f"## {event_type} · {process_id}", ""])
                for key in (
                    "worker_type", "goal", "turn", "status", "content",
                    "tool_calls", "tool_name", "arguments", "output", "result", "error",
                ):
                    value = event.get(key)
                    if value not in (None, "", [], {}):
                        text = message_display_text(value) if key == "content" else str(value)
                        lines.extend([f"**{key}:**", "", text, ""])
        return "\n".join(lines).rstrip() + "\n"

    def export_markdown(self, name: str, out: Path) -> Path:
        markdown = self.markdown(name)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(markdown, encoding="utf-8")
        return out

    def _read_json(self, path: Path) -> dict[str, Any] | None:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return None

    def _state_without_messages(self, data: dict[str, Any]) -> dict[str, Any]:
        return {
            "system_prompt": data.get("system_prompt", ""),
            "system_prompt_migration": data.get("system_prompt_migration", {}),
            "system_prompt_projection": data.get("system_prompt_projection", {}),
            "runtime_context_projection": data.get("runtime_context_projection", {}),
            "standing_memory_projection": data.get("standing_memory_projection", {}),
            "plan_projection": data.get("plan_projection", {}),
            "recent_chat_projection": data.get("recent_chat_projection", {}),
            "guidance_snapshot": data.get("guidance_snapshot", {}),
            "workspace": data.get("workspace", ""),
            "skill_evidence": data.get("skill_evidence", []),
            "persona_id": data.get("persona_id", ""),
            "persona_definition_version": data.get("persona_definition_version", 0),
            "persona_state_revision": data.get("persona_state_revision", 0),
            "persona_state": data.get("persona_state", {}),
            "show_reasoning": data.get("show_reasoning", True),
            "total_prompt_tokens": data.get("total_prompt_tokens", 0),
            "total_completion_tokens": data.get("total_completion_tokens", 0),
            "total_cache_hit_tokens": data.get("total_cache_hit_tokens", 0),
            "total_cache_miss_tokens": data.get("total_cache_miss_tokens", 0),
            "last_prompt_tokens": data.get("last_prompt_tokens", 0),
            # A summary written while the conversation sat idle, not applied yet (AgentContext).
            "idle_summary": data.get("idle_summary"),
        }

    @staticmethod
    def _apply_replay_event(
        event: dict[str, Any],
        data: dict[str, Any],
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        event_type = event.get("type")
        if event_type == "state":
            data.update(event.get("state", {}))
        elif event_type == "replace":
            messages = list(event.get("messages", []))
        elif event_type == "message":
            idx = event.get("index", len(messages))
            msg = event.get("message")
            if not isinstance(msg, dict):
                return messages
            if isinstance(idx, int) and idx < len(messages):
                return messages
            messages.append(msg)
        elif event_type == "subagent_checkpoint":
            from .subagent_conversation import apply_checkpoint

            messages, data["subagent_state"] = apply_checkpoint(event, messages)
        return messages

    def _replay_lines(
        self,
        line_iter: Iterable[bytes],
        data: dict[str, Any],
        messages: list[dict[str, Any]],
        *,
        track_lifecycle: bool,
        last_lifecycle: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Replay lines into *messages* in place so partial progress survives mid-stream OSError."""
        loads = json.loads
        append_msg = messages.append
        try:
            for line in line_iter:
                try:
                    event = loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(event, dict):
                    continue
                event_type = event.get("type")
                if event_type == "message":
                    msg = event.get("message")
                    if not isinstance(msg, dict):
                        continue
                    idx = event.get("index", len(messages))
                    if isinstance(idx, int) and idx < len(messages):
                        continue
                    append_msg(msg)
                elif event_type == "replace":
                    messages[:] = event.get("messages", [])
                elif event_type == "state":
                    data.update(event.get("state", {}))
                elif track_lifecycle and event_type in _LIFECYCLE_TYPES:
                    last_lifecycle = event
                elif event_type == "subagent_checkpoint":
                    updated = self._apply_replay_event(event, data, messages)
                    if updated is not messages:
                        messages[:] = updated
        except OSError:
            return last_lifecycle, False
        return last_lifecycle, True

    @staticmethod
    def _find_last_lifecycle_in_mmap(mm: mmap.mmap) -> dict[str, Any] | None:
        line_end = len(mm)
        loads = json.loads
        while line_end > 0:
            line_start = mm.rfind(b"\n", 0, line_end) + 1
            if line_start < line_end:
                head = mm[line_start : min(line_start + 32, line_end)].lstrip()
                if (
                    head
                    and not head.startswith(_MESSAGE_PREFIXES)
                    and not head.startswith(_REPLACE_PREFIXES)
                    and not head.startswith(_STATE_PREFIXES)
                ):
                    line = mm[line_start:line_end]
                    if any(marker in line for marker in _LIFECYCLE_MARKERS):
                        try:
                            event = loads(line)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            pass
                        else:
                            if isinstance(event, dict) and event.get("type") in _LIFECYCLE_TYPES:
                                return event
            line_end = line_start - 1
        return None

    @staticmethod
    def _apply_states_before_in_mmap(
        mm: mmap.mmap,
        limit: int,
        data: dict[str, Any],
    ) -> None:
        pos = 0
        loads = json.loads
        while pos < limit:
            found = mm.find(b'"state"', pos, limit)
            if found == -1:
                return
            line_start = mm.rfind(b"\n", 0, found) + 1
            line_end = mm.find(b"\n", found, limit)
            if line_end == -1:
                line_end = limit
            head = mm[line_start : min(line_start + 32, line_end)].lstrip()
            if head.startswith(_MESSAGE_PREFIXES) or head.startswith(_REPLACE_PREFIXES):
                pos = line_end + 1
                continue
            try:
                event = loads(mm[line_start:line_end])
            except (json.JSONDecodeError, UnicodeDecodeError):
                pos = line_end + 1
                continue
            if isinstance(event, dict) and event.get("type") == "state":
                data.update(event.get("state", {}))
            pos = line_end + 1

    def _replay_jsonl_with_lifecycle(
        self,
        data: dict[str, Any],
        *,
        track_lifecycle: bool = False,
        limit: int | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        messages = list(data.get("messages", []))
        last_lifecycle: dict[str, Any] | None = None

        try:
            with open(self.jsonl_path, "rb") as handle:
                file_size = os.fstat(handle.fileno()).st_size
                if limit is not None:
                    file_size = min(file_size, limit)
                if file_size == 0:
                    data["messages"] = messages
                    return None, True

                if file_size >= self._MMAP_MIN_BYTES:
                    try:
                        mm = mmap.mmap(handle.fileno(), file_size, access=mmap.ACCESS_READ)
                    except (OSError, ValueError):
                        mm = None
                    if mm is not None:
                        try:
                            loads = json.loads
                            chosen_replace_start: int | None = None
                            chosen_replace_end = 0
                            if (
                                mm.rfind(b'"replace"') != -1
                                and mm.find(b"subagent_checkpoint") == -1
                            ):
                                search_end = len(mm)
                                while search_end > 0:
                                    pos = mm.rfind(b'"replace"', 0, search_end)
                                    if pos == -1:
                                        break
                                    line_start = mm.rfind(b"\n", 0, pos) + 1
                                    line_end = mm.find(b"\n", pos)
                                    if line_end == -1:
                                        line_end = len(mm)
                                    head = mm[line_start : min(line_start + 32, line_end)].lstrip()
                                    if head.startswith(_MESSAGE_PREFIXES) or head.startswith(_STATE_PREFIXES):
                                        search_end = line_start
                                        continue
                                    try:
                                        event = loads(mm[line_start:line_end])
                                    except (json.JSONDecodeError, UnicodeDecodeError):
                                        search_end = line_start
                                        continue
                                    if isinstance(event, dict) and event.get("type") == "replace":
                                        chosen_replace_start = line_start
                                        chosen_replace_end = (
                                            line_end + 1 if line_end < len(mm) else len(mm)
                                        )
                                        messages[:] = event.get("messages", [])
                                        break
                                    search_end = line_start

                            if chosen_replace_start is not None:
                                if chosen_replace_start > 0:
                                    self._apply_states_before_in_mmap(mm, chosen_replace_start, data)
                                if track_lifecycle:
                                    last_lifecycle = self._find_last_lifecycle_in_mmap(mm)
                                mm.seek(chosen_replace_end)
                                _, replay_ok = self._replay_lines(
                                    iter(mm.readline, b""),
                                    data,
                                    messages,
                                    track_lifecycle=False,
                                )
                            else:
                                mm.seek(0)
                                last_lifecycle, replay_ok = self._replay_lines(
                                    iter(mm.readline, b""),
                                    data,
                                    messages,
                                    track_lifecycle=track_lifecycle,
                                )
                        finally:
                            mm.close()
                        data["messages"] = messages
                        return last_lifecycle, replay_ok

                last_lifecycle, replay_ok = self._replay_lines(
                    self._lines_until(handle, file_size),
                    data,
                    messages,
                    track_lifecycle=track_lifecycle,
                )
        except OSError:
            data["messages"] = messages
            return last_lifecycle, False

        data["messages"] = messages
        return last_lifecycle, replay_ok

    def _replay_jsonl(self, data: dict[str, Any]) -> None:
        self._replay_jsonl_with_lifecycle(data, track_lifecycle=False)
