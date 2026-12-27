"""Host filesystem tools governed by an explicit per-root access policy.

Code execution remains sandboxed by ``tools.code``.  File reads and writes run
on the host so explicitly mounted Windows and WSL paths remain accessible.
"""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import difflib
import fnmatch
import io
import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import zip_longest
from pathlib import Path, PurePath
from typing import NamedTuple, TypeVar

from ..approved_file_write import BoundFile, Change, publish
from ..bounded_artifacts import positive_int_env
from ..protected_files import installation_paths, is_git_metadata, protected_kind, safety_keys
from ..unicode_guard import guarded_excerpt, render_hidden_unicode_preview, sensitive_approval_text
from ..paths import state_path
from ..tool_execution import PartialResult
from ..tool_failure import ToolFailure
from ..file_checkpoints import FileCheckpointStore, RestorePlan
from agent.sandbox.capabilities import capabilities_of
from .. import approval_policy, review_sources
from ..turn_change_store import current_turn_change_store
from .file_staging import FileStaging
from .file_patch import (
    PatchError,
    PatchFormatError,
    apply_patch as apply_file_patch,
    parse_patch,
    plan_patch,
    patch_summary,
)
from .registry import (
    ToolRegistry,
    PermissionArguments,
    ToolPreparationError,
    ToolDef,
    _set_tool_timeout_failure,
    approval_justification_schema,
)


logger = logging.getLogger(__name__)

_T = TypeVar("_T")


DEFAULT_SEARCH_SKIP_DIRS = frozenset({
    ".agent_system",
    ".astra",
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".sessions",
    ".tox",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
})


def _check_read_handle(full: Path, handle) -> None:
    approval_policy.path_boundary(full)
    scope = approval_policy.current()
    if scope and scope.read_target:
        target, identity = scope.read_target
        if full != target or not os.path.samestat(identity, os.fstat(handle.fileno())):
            raise ToolPreparationError(ToolFailure("approval_expired", "The approved file was replaced.", False))
    if scope and scope.approved_file:
        st = os.fstat(handle.fileno())
        if (full, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns) != scope.approved_file:
            raise ToolPreparationError(ToolFailure("approval_expired", "The approved file was replaced.", False))


def _is_search_noise(part: str) -> bool:
    return part in DEFAULT_SEARCH_SKIP_DIRS or part.startswith(".sandbox_")


def _strip_regex_meta(needle: str) -> str:
    """Remove regex metacharacters so a pattern can be matched approximately."""
    return re.sub(r"[.*+?^${}()|[\]\\]", "", needle).strip()


def _glob_segments_match(parts: tuple[str, ...], segments: tuple[str, ...]) -> bool:
    import fnmatch as _fnmatch

    if not segments:
        return not parts
    if segments[0] == "**":
        return any(
            _glob_segments_match(parts[index:], segments[1:])
            for index in range(len(parts) + 1)
        )
    return (
        bool(parts)
        and _fnmatch.fnmatch(parts[0], segments[0])
        and _glob_segments_match(parts[1:], segments[1:])
    )


def _search_glob_matches(relative_parts: tuple[str, ...], glob_filter: str) -> bool:
    """Apply a content-search glob to one file below the search directory.

    A glob without ``/`` filters by file name. A glob with ``/`` is matched
    against the path relative to the search directory, where ``**`` spans any
    number of directories.
    """
    import fnmatch as _fnmatch

    pattern = glob_filter.replace("\\", "/")
    if "/" not in pattern:
        return _fnmatch.fnmatch(relative_parts[-1], pattern)
    segments = tuple(part for part in pattern.split("/") if part not in {"", "."})
    return _glob_segments_match(relative_parts, segments)


def _decode_search_text(raw: bytes, *, complete: bool = True) -> str:
    """Search UTF-8 first, then GBK/GB18030. A bounded preview may end inside a character."""
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            if complete:
                return raw.decode(encoding)
            return codecs.getincrementaldecoder(encoding)().decode(raw, final=False)
        except UnicodeDecodeError:
            continue
    # Preserve searchable text on either side of malformed bytes.
    return raw.decode("utf-8-sig", errors="replace")


def _content_near_miss_suggestions(
    search: Path,
    needle: str,
    *,
    access: FilesystemPolicy,
    include_ignored: bool = False,
    glob_filter: str = "*",
    limit: int = 3,
    max_entries: int = 2000,
    max_bytes_per_file: int = 32 * 1024,
    control: _WorkerControl | None = None,
) -> list[str]:
    """Probe file contents for close token matches after a failed search.

    Uses 4-gram overlap on the first ``max_bytes_per_file`` of each candidate
    (case-insensitive). A file is suggested when at least half of the needle's
    grams appear in its content, which catches typos like "compresion" against
    content containing "compression" without false-positiving on unrelated
    words. Bounded the same way as :func:`_near_miss_suggestions`.
    """
    clean = _strip_regex_meta(needle)
    if len(clean) < 4:
        return []
    grams = {clean[i:i + 4] for i in range(len(clean) - 3)}
    threshold = max(2, (len(grams) + 1) // 2)
    suggestions: list[str] = []
    scanned = 0
    for candidate in search.rglob("*"):
        if control is not None:
            control.check()
        scanned += 1
        if scanned > max_entries:
            break
        readable = _readable_search_path(candidate, access)
        if readable is None:
            continue
        if candidate.is_dir():
            continue
        relative = candidate.relative_to(search)
        if not include_ignored and any(
            _is_search_noise(part) for part in relative.parts
        ):
            continue
        if not _search_glob_matches(relative.parts, glob_filter):
            continue
        try:
            st = readable.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1024 * 1024:
            continue
        try:
            with readable.open("rb") as handle:
                raw = handle.read(max_bytes_per_file)
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue
        content_lower = _decode_search_text(raw, complete=len(raw) >= st.st_size).lower()
        hits = sum(1 for gram in grams if gram in content_lower)
        if hits >= threshold:
            suggestions.append(str(relative))
            if len(suggestions) >= limit:
                break
    return suggestions


def _near_miss_suggestions(
    search: Path,
    needle: str,
    *,
    access: FilesystemPolicy,
    include_ignored: bool = False,
    glob_filter: str = "*",
    dirname: str = "",
    limit: int = 3,
    max_entries: int = 2000,
    control: _WorkerControl | None = None,
) -> list[str]:
    """Probe close filename matches after a failed search.

    Mirrors the search loops' noise pruning and stays bounded so a zero-result
    search costs little. Returns up to ``limit`` paths relative to ``search``,
    trying the full relative path before the file name alone.
    """
    clean = _strip_regex_meta(needle)
    dirname = "/".join(
        p for p in dirname.replace("\\", "/").split("/")
        if p and p != "**"
    )
    if not clean:
        return []
    relative_paths: list[str] = []
    basenames: list[str] = []
    scanned = 0
    for candidate in search.rglob("*"):
        if control is not None:
            control.check()
        scanned += 1
        if scanned > max_entries:
            break
        if _readable_search_path(candidate, access) is None:
            continue
        if candidate.is_dir():
            continue
        relative = candidate.relative_to(search)
        if not include_ignored and any(
            _is_search_noise(part) for part in relative.parts
        ):
            continue
        if dirname and not str(relative).replace("\\", "/").startswith(dirname + "/"):
            continue
        if not _search_glob_matches(relative.parts, glob_filter):
            continue
        relative_paths.append(str(relative))
        basenames.append(candidate.name)
    if not relative_paths:
        return []
    suggestions: list[str] = []
    for pool in (relative_paths, basenames):
        for match in difflib.get_close_matches(clean, pool, n=limit, cutoff=0.6):
            # A file-name match is reported by its path so it can be opened.
            paths = [match] if pool is relative_paths else [
                path for path, name in zip(relative_paths, basenames) if name == match
            ]
            for path in paths:
                if path not in suggestions:
                    suggestions.append(path)
        if len(suggestions) >= limit:
            break
    return suggestions[:limit]


def _readable_search_path(candidate: Path, access: FilesystemPolicy) -> Path | None:
    """A directory grant does not authorize a symlink's external target."""
    try:
        resolved = access.resolve(str(candidate))
        if access.permission_request(str(resolved), write=False, operation="search") is not None:
            return None
        return resolved
    except (OSError, ValueError, RuntimeError):
        return None


class _WorkerCancelled(Exception):
    """The tool call that owns a worker-thread operation has ended."""


class _WorkerOutOfTime(Exception):
    """A worker reached its time budget; it returns what it has found so far."""


class _WorkerControl:
    """Cross-thread state for blocking filesystem work run off the event loop.

    ``cancelled`` is set as soon as the awaiting tool call ends for any reason
    (cancellation or the tool time limit). The worker checks it per directory
    and file, so it stops instead of walking on after nobody awaits it.

    With a ``time_budget`` the same checks raise :class:`_WorkerOutOfTime`
    once that many seconds have passed since the call started, so a search
    can return its matches before the tool time limit discards them.
    """

    def __init__(self, time_budget: float | None = None) -> None:
        self.cancelled = threading.Event()
        self.directories_listed = 0
        self.started = time.monotonic()
        self.deadline = None if time_budget is None else self.started + time_budget

    def check(self) -> None:
        if self.cancelled.is_set():
            raise _WorkerCancelled()
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise _WorkerOutOfTime()

    def stopped_note(self) -> str:
        """How far a walk got before its time budget ran out."""
        elapsed = time.monotonic() - self.started
        return (
            f"the search stopped at its time limit after {elapsed:.1f} s and "
            f"{self.directories_listed} directories"
        )

    def enter_directory(self) -> None:
        self.check()
        self.directories_listed += 1


def _list_directory(directory: Path, control: _WorkerControl) -> list[os.DirEntry[str]]:
    control.check()
    try:
        with os.scandir(directory) as entries:
            # Name order, not the filesystem's: a walk stopped at its time
            # budget then covers the same part of the tree on every platform.
            return sorted(entries, key=lambda entry: entry.name)
    except OSError:
        return []


def _cancellable_rglob(
    search: Path,
    pattern: str,
    control: _WorkerControl,
    *,
    prune_noise: bool,
) -> Iterator[Path]:
    """Yield the paths of ``search.rglob(pattern)`` from a walk ``control`` can stop.

    Follows CPython 3.12's ``Path.rglob`` selectors: ``**`` recurses without
    entering directory symlinks, every other segment is matched against
    directory entries, a trailing separator selects directories, and
    unreadable directories are skipped. With ``prune_noise`` the walk does not
    enter search-noise entries, whose matches the caller filters out anyway.
    """
    parsed = PurePath(pattern)
    if parsed.drive or parsed.root:
        raise NotImplementedError("Non-relative patterns are unsupported")
    parts = parsed.parts
    if pattern and pattern[-1] in (os.sep, os.altsep):
        parts += ("",)
    if any(part != "**" and "**" in part for part in parts):
        raise ValueError("Invalid pattern: '**' can only be an entire path component")
    flags = 0 if os.path.normcase("Aa") == "Aa" else re.IGNORECASE
    matchers: dict[str, Callable[[str], object]] = {}

    def directories(top: Path) -> Iterator[Path]:
        yield top
        pending = [top]
        while pending:
            directory = pending.pop()
            control.enter_directory()
            children = []
            for entry in _list_directory(directory, control):
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    is_dir = False
                if is_dir and not (prune_noise and _is_search_noise(entry.name)):
                    children.append(directory / entry.name)
            yield from children
            pending.extend(reversed(children))

    def select(parent: Path, segments: tuple[str, ...]) -> Iterator[Path]:
        if not segments or not segments[0]:
            yield parent
            return
        head, rest = segments[0], segments[1:]
        if head == "**":
            while rest and rest[0] == "**":
                rest = rest[1:]
            if "**" not in rest:
                for directory in directories(parent):
                    yield from select(directory, rest)
                return
            # Non-adjacent recursive wildcards reach a path more than once.
            seen: set[Path] = set()
            for directory in directories(parent):
                for path in select(directory, rest):
                    if path not in seen:
                        seen.add(path)
                        yield path
            return
        if head == "..":
            yield from select(parent / "..", rest)
            return
        match = matchers.get(head)
        if match is None:
            match = matchers[head] = re.compile(fnmatch.translate(head), flags).match
        for entry in _list_directory(parent, control):
            if prune_noise and _is_search_noise(entry.name):
                continue
            if rest:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
            if match(entry.name):
                yield from select(parent / entry.name, rest)

    yield from select(search, ("**", *parts))


SEARCH_TIME_BUDGET_SHARE = 0.9


def _search_time_budget(tool_timeout: float | None) -> float | None:
    """Seconds a search may walk before it returns the matches found so far.

    The walk stops a little before the tool's own time limit, so its matches
    reach the model instead of a timeout error that discards them.
    ``ASTRA_SEARCH_TIME_BUDGET_SECONDS`` can shorten the budget, never extend
    it past that limit.
    """
    budget = None if tool_timeout is None else float(tool_timeout) * SEARCH_TIME_BUDGET_SHARE
    configured = os.getenv("ASTRA_SEARCH_TIME_BUDGET_SECONDS", "").strip()
    if configured:
        try:
            override = float(configured)
        except ValueError:
            override = 0.0
        if override > 0:
            return override if budget is None else min(override, budget)
        logger.warning("ignoring invalid ASTRA_SEARCH_TIME_BUDGET_SECONDS=%r", configured)
    return budget


async def _run_off_loop(
    operation: str,
    work: Callable[..., _T],
    *args: object,
    time_budget: float | None = None,
) -> _T:
    """Run blocking filesystem work in a worker thread the tool call can stop.

    ``work`` receives a :class:`_WorkerControl` after ``args``. Ending the call
    (cancellation or the tool time limit) frees the event loop at once and
    stops the worker at its next directory or file. ``time_budget`` makes the
    control's checks raise :class:`_WorkerOutOfTime` after that many seconds,
    which ``work`` handles itself.
    """
    control = _WorkerControl(time_budget)
    try:
        return await asyncio.to_thread(work, *args, control)
    except asyncio.CancelledError:
        if control.directories_listed:
            _set_tool_timeout_failure(ToolFailure(
                code="search_interrupted",
                message=f"{operation} stopped after listing {control.directories_listed} directories.",
                retryable=True,
                recovery_hint="Search a narrower directory with path, or use a more specific pattern or glob.",
                details={"directories_listed": control.directories_listed},
            ))
        raise
    finally:
        control.cancelled.set()


@dataclass(frozen=True)
class FilesystemRoot:
    path: Path
    mode: str = "ro"
    requires_approval: bool = False


@dataclass(frozen=True)
class FilesystemGrant:
    key: str
    previous: FilesystemRoot | None = None
    local: dict[str, FilesystemRoot] | None = field(default=None, repr=False, compare=False)


@dataclass
class FileWriteTransaction:
    write_id: str
    requested_path: str
    target: Path
    temp_path: Path
    overwrite: bool
    expected_size: int | None
    manifest_path: Path
    created_at: float
    next_sequence: int = 0
    chars: int = 0
    bytes_written: int = 0
    running_sha256: str = hashlib.sha256(b"").hexdigest()


class PlannedEdit(NamedTuple):
    source: bytes
    mode: int
    before_sha256: str
    matched: str
    replacement: str
    encoded: bytes
    has_bom: bool
    original_text: str


@dataclass
class PreparedWrite:
    paths: dict[str, Path]
    changes: tuple[Change, ...] = ()
    kinds: dict[str, str | None] = field(default_factory=dict)
    private_preview: bool = False
    prepare_only: bool = False
    manifest_version: str = ""
    transaction_version: tuple | None = None
    approved: bool = False
    consumed: bool = False



def _is_unc_path(path: Path) -> bool:
    """Return whether *path* is a Windows UNC / WSL network path."""
    if os.name != "nt":
        return False
    raw = str(path)
    return raw.startswith(("\\\\", "//")) and not re.match(r"^[\\/]{2}[?.][\\/][a-zA-Z]:[\\/]", raw)


def _unc_share_key(path: Path) -> tuple[str, str] | None:
    """Return a normalized (host, share) authority key for a Windows UNC path."""
    if not _is_unc_path(path):
        return None
    stripped = str(path).lstrip("\\/")
    parts = [part for part in re.split(r"[\\/]+", stripped) if part]
    if len(parts) < 2:
        return None
    host = parts[0].casefold()
    if host == "wsl$":
        host = "wsl.localhost"
    return (host, parts[1].casefold())


def _is_wsl_unc_path(path: Path) -> bool:
    share = _unc_share_key(path)
    return share is not None and share[0] == "wsl.localhost"


def _normalize_configured_root_path(path: Path) -> Path:
    """Normalize a configured root without waking stopped UNC/WSL hosts."""
    expanded = path.expanduser()
    if _is_unc_path(expanded):
        return Path(os.path.normpath(str(expanded)))
    return expanded.resolve()


class FilesystemPolicy:
    """Resolve paths against workspace and explicitly configured host roots."""

    def __init__(self, workspace: Path, roots: list[FilesystemRoot] | None = None):
        self.workspace = workspace.resolve()
        self.config_path = state_path("filesystem.json")
        # Configured host roots are visibility hints, not standing permission.
        # Temporary roots last for one call. The registry remembers broader decisions.
        configured: list[FilesystemRoot] = []
        for item in roots or []:
            mode = item.mode.strip().lower()
            if mode not in {"ro", "rw"}:
                raise ValueError(f"Invalid filesystem root mode '{item.mode}' for {item.path}")
            configured.append(
                FilesystemRoot(
                    _normalize_configured_root_path(item.path),
                    mode,
                    requires_approval=True,
                )
            )
        self.configured_roots = tuple(configured)
        self._resolved_unc_paths: dict[str, Path] = {}
        self.roots = self._with_workspace(self.configured_roots)

    def _with_workspace(self, configured: tuple[FilesystemRoot, ...]) -> list[FilesystemRoot]:
        deduplicated: dict[str, FilesystemRoot] = {}
        for item in (*configured, FilesystemRoot(self.workspace, "rw")):
            key = os.path.normcase(str(item.path))
            previous = deduplicated.get(key)
            if previous is None or item.mode == "rw":
                deduplicated[key] = item
        return sorted(deduplicated.values(), key=lambda item: len(str(item.path)), reverse=True)

    def for_workspace(self, workdir: str | Path) -> "FilesystemPolicy":
        """The same configured roots around another workspace, such as a delegate's.

        The roots are already normalized, so rebinding does no host IO for them (a
        stopped WSL distribution takes seconds to answer). Grants stay with the
        policy whose user approved them.
        """
        rebound = FilesystemPolicy(Path(workdir))
        rebound.config_path = self.config_path
        rebound.configured_roots = self.configured_roots
        rebound._resolved_unc_paths = dict(self._resolved_unc_paths)
        rebound.roots = rebound._with_workspace(self.configured_roots)
        return rebound

    @classmethod
    def load(cls, workdir: str, config_path: str | None = None) -> "FilesystemPolicy":
        workspace = Path(workdir).expanduser().resolve()
        # The policy belongs to the installation, like settings.json: every
        # workspace sees the same roots, and a checkout cannot add its own.
        path = Path(
            config_path
            or os.getenv("AGENT_FILESYSTEM_CONFIG", "")
            or state_path("filesystem.json")
        ).expanduser()
        if not path.is_absolute():
            path = workspace / path
        roots: list[FilesystemRoot] = []
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            raw_roots = payload.get("roots", []) if isinstance(payload, dict) else []
            if not isinstance(raw_roots, list):
                raise ValueError(f"Filesystem config roots must be a list: {path}")
            for item in raw_roots:
                if not isinstance(item, dict) or not str(item.get("path", "")).strip():
                    raise ValueError(f"Invalid filesystem root in {path}: {item!r}")
                raw_path = os.path.expandvars(str(item["path"]))
                root_path = Path(raw_path).expanduser()
                if not root_path.is_absolute():
                    root_path = workspace / root_path
                roots.append(FilesystemRoot(root_path, str(item.get("mode", "ro"))))
        policy = cls(workspace, roots)
        policy.config_path = path
        return policy

    @staticmethod
    def _contains(root: Path, candidate: Path) -> bool:
        try:
            common = os.path.normcase(os.path.commonpath([str(root), str(candidate)]))
            return common == os.path.normcase(str(root))
        except ValueError:  # Different Windows drives, or incompatible path forms.
            return False

    def _resolve_unc_root(self, root_path: Path) -> Path:
        key = os.path.normcase(str(root_path))
        cached = self._resolved_unc_paths.get(key)
        if cached is not None:
            return cached
        try:
            resolved = root_path.resolve()
        except OSError:
            resolved = root_path
        self._resolved_unc_paths[key] = resolved
        return resolved

    def _raw_candidate(self, path: str) -> Path:
        cleaned = _clean_path(path)
        candidate = Path(cleaned).expanduser()
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        return candidate

    def _requested_candidate(self, path: str) -> Path:
        return Path(os.path.normpath(self._raw_candidate(path)))

    def network_request(self, path: str, *, write: bool, operation: str) -> dict | None:
        """Describe an ungranted UNC operand using lexical operations only."""
        if os.name != "nt":
            return None
        target = self._requested_candidate(path)
        if not _is_unc_path(target) or any(
            not root.requires_approval and (not write or root.mode == "rw") and self._contains(root.path, target)
            for root in self._effective_roots()
        ):
            return None
        access = "write" if write else "read"
        action = "修改" if write else "读取"
        summary = f"{operation} · {action}网络路径 {guarded_excerpt(str(target), limit=1200)}"
        return {
            "kind": "filesystem", "access": access, "operation": operation, "scope_kind": "path",
            "scope": f"filesystem:{access}:{os.path.normcase(str(target))}",
            "target": str(target), "targets": [str(target)], "outside_workspace": True,
            "workspace": str(self.workspace), "human_only": True, "choices": ["once", "deny"],
            "approval_title": "确认访问网络路径", "approval_summary": summary, "guard_summary": summary,
            "approval_boundary": "仅限本次调用。批准后才会连接共享目录并检查实际目标。",
            "reason": "解析网络路径可能连接远程主机或启动 WSL。", "arguments": {},
        }

    def network_preflight(self, tool: ToolDef, args: dict) -> dict[str, dict]:
        if os.name != "nt":
            return {}
        paths = [args.get("path")]
        if tool.group == "git":
            from .git import _path_tokens
            files = args.get("files")
            if isinstance(files, str):
                paths.extend(_path_tokens(files))
            elif isinstance(files, list):
                paths.extend(files)
            paths.extend(args.get(key) for key in ("url", "remote", "target", "commit"))
        elif tool.name in {"read_image", "inspect_image_metadata"}:
            from .image import image_operand
            raw = args.get("path")
            if not isinstance(raw, str) or not raw:
                return {}
            request = self.network_request(image_operand(raw), write=False, operation=tool.name)
            return {raw: request} if request else {}
        elif tool.group != "files" and tool.name != "str_replace_editor":
            return {}
        elif tool.name in {"commit_file_write", "write_file_chunk", "abort_file_write"} and tool.policy_targets:
            paths = [path for path, _ in tool.policy_targets(args)]
        write = tool.risk == "write" and not (tool.name == "str_replace_editor" and args.get("command") == "view")
        return {path: request for path in paths if isinstance(path, str) and path
                and (request := self.network_request(path, write=write, operation=tool.name))}

    def _effective_roots(self) -> list[FilesystemRoot]:
        call = approval_policy.current()
        local = call.file_grants.get(self) if call is not None else None
        if not local:
            return self.roots
        # Only an exact match is replaced. More specific configured roots still win.
        roots = [item for item in self.roots if os.path.normcase(str(item.path)) not in local]
        roots.extend(local.values())
        return sorted(roots, key=lambda item: len(str(item.path)), reverse=True)

    def _matching_root(
        self,
        candidate: Path,
        *,
        requested: Path | None = None,
    ) -> FilesystemRoot | None:
        roots = self._effective_roots()
        if not _is_unc_path(candidate):
            for item in roots:
                if self._contains(item.path, candidate):
                    return item
            return None
        # An exact resolved grant cannot be outranked by any configured
        # root. Do not connect to unrelated shares to look for aliases.
        for item in roots:
            if not item.requires_approval and os.path.normcase(str(item.path)) == os.path.normcase(str(candidate)):
                return item
        relevant_shares = {
            share
            for share in (
                _unc_share_key(candidate),
                _unc_share_key(requested) if requested is not None else None,
            )
            if share is not None
        }
        candidate_is_wsl = _is_wsl_unc_path(candidate)
        best_item: FilesystemRoot | None = None
        best_rank: tuple[int, bool, bool] = (-1, False, False)
        for item in roots:
            root_path = item.path
            if _is_unc_path(root_path):
                key = os.path.normcase(str(root_path))
                cached = self._resolved_unc_paths.get(key)
                if cached is not None:
                    root_path = cached
                elif not item.requires_approval:
                    # Grants and workspace paths were already resolved at creation time.
                    pass
                elif _is_wsl_unc_path(root_path) and _unc_share_key(root_path) not in relevant_shares:
                    # Never wake an unrelated stopped WSL distribution.
                    continue
                elif candidate_is_wsl and _unc_share_key(root_path) not in relevant_shares:
                    # Accessing a WSL distro does not need to probe unrelated SMB hosts.
                    continue
                else:
                    root_path = self._resolve_unc_root(root_path)
            if self._contains(root_path, candidate):
                rank = (len(str(root_path)), not item.requires_approval, item.mode == "rw")
                if rank > best_rank:
                    best_item = item
                    best_rank = rank
        return best_item

    def _candidate(self, path: str) -> Path:
        candidate = self._raw_candidate(path)
        if os.name == "nt" and ".." in candidate.parts and candidate.is_absolute():
            # Win32 collapses ".." before following a directory link. Resolve
            # each prefix first so the tool, approval and guest agree on the
            # physical target. Keep _requested_candidate for logical checks.
            resolved = Path(candidate.anchor)
            for part in candidate.parts[1:]:
                if part == "..":
                    resolved = resolved.resolve().parent
                else:
                    resolved = resolved / part
            candidate = resolved
        return candidate.resolve()

    def resolve(self, path: str, *, write: bool = False) -> Path:
        requested = self._requested_candidate(path)
        resolved = self._candidate(path)
        approval_policy.path_boundary(self._raw_candidate(path))
        approval_policy.path_boundary(resolved)
        item = self._matching_root(resolved, requested=requested)
        if item is not None:
            if write and item.mode != "rw":
                raise PermissionError(f"Filesystem root is read-only: {item.path}")
            return resolved
        allowed = ", ".join(f"{item.path} ({item.mode})" for item in self._effective_roots())
        raise ValueError(f"Path is outside allowed filesystem roots: {path}. Allowed: {allowed}")

    def permission_request(self, path: str, *, write: bool, operation: str) -> dict | None:
        """Return a frontend-safe request for every workspace-external path."""
        if request := self.network_request(path, write=write, operation=operation):
            return request
        requested = self._requested_candidate(path)
        target = self._candidate(path)
        matching_root = self._matching_root(target, requested=requested)
        outside_workspace = not self._contains(self.workspace, target)
        detail = ""
        try:
            self.resolve(path, write=write)
        except (PermissionError, ValueError) as exc:
            detail = str(exc)
        needs_approval = (
            matching_root is None
            or matching_root.requires_approval
            or (write and matching_root.mode != "rw")
        )
        if not needs_approval:
            return None
        access = "write" if write else "read"
        scope_kind = "directory" if target.exists() and target.is_dir() else "file"
        resource = "目录" if scope_kind == "directory" else "文件"
        action = "修改" if write else "读取"
        if not detail:
            detail = (
                "该路径已配置为可见，但在当前工作区之外；"
                "仍需明确批准。"
            )
        return {
            "kind": "filesystem",
            "scope": f"filesystem:{access}:{os.path.normcase(str(target))}",
            "scope_kind": scope_kind,
            "target": str(target),
            "targets": [str(target)],
            "workspace": str(self.workspace),
            "outside_workspace": outside_workspace,
            "operation": operation,
            "access": access,
            "approval_title": f"{action}工作区外的宿主机{resource}",
            "approval_summary": f"{operation}: {target}",
            "approval_effect": (
                f"Agent 将{action}该宿主机{resource}；"
                "不授予 shell 权限。"
            ),
            "approval_boundary": (
                "该目录及其子目录"
                if scope_kind == "directory"
                else "仅该文件"
            ),
            "approval_question": (
                f"是否允许我{action}工作区外的宿主机{resource}？"
                if outside_workspace
                else f"是否允许我{action}该宿主机{resource}？"
            ),
            "reason": (
                f"{operation} 请求访问工作区外的宿主机路径；"
                "需要审批"
                if outside_workspace
                else f"{operation} 请求访问超出当前文件系统策略的路径"
            ),
            "detail": detail,
        }

    def grant(self, path: str, mode: str) -> FilesystemGrant:
        """Grant an exact path, returning enough state for one-shot rollback."""
        resolved = self._candidate(path)
        normalized_mode = mode.strip().lower()
        if normalized_mode not in {"ro", "rw"}:
            raise ValueError(f"Invalid filesystem grant mode: {mode}")
        key = os.path.normcase(str(resolved))
        root = FilesystemRoot(resolved, normalized_mode, requires_approval=False)
        call = approval_policy.current()
        if call is not None:
            local = call.file_grants.setdefault(self, {})
            grant = FilesystemGrant(key, local.get(key), local)
            local[key] = root
            return grant
        # Explicit grants made outside a tool call live until their owner revokes them.
        previous = next(
            (item for item in self.roots if os.path.normcase(str(item.path)) == key),
            None,
        )
        self.roots = [
            item for item in self.roots
            if os.path.normcase(str(item.path)) != key
        ]
        self.roots.append(root)
        self.roots.sort(key=lambda item: len(str(item.path)), reverse=True)
        return FilesystemGrant(key=key, previous=previous)

    def revoke(self, grant: FilesystemGrant) -> None:
        # Cleanup may run after the registry has restored the caller's context.
        if grant.local is not None:
            if grant.previous is None:
                grant.local.pop(grant.key, None)
            else:
                grant.local[grant.key] = grant.previous
            return
        self.roots = [
            item for item in self.roots
            if os.path.normcase(str(item.path)) != grant.key
        ]
        if grant.previous is not None:
            self.roots.append(grant.previous)
        self.roots.sort(key=lambda item: len(str(item.path)), reverse=True)

    def grant_for_call(self, request: dict) -> Callable[[], None]:
        if request.get("kind") == "filesystem_patch":
            return self.grant_paths_for_call(request["targets"], "rw").close
        mode = "rw" if request.get("access") == "write" else "ro"
        return self.grant_paths_for_call((request["target"],), mode).close

    def grant_paths_for_call(self, targets: Iterable[str], mode: str) -> ExitStack:
        """Roll back a partial batch and otherwise transfer cleanup to the caller."""
        with ExitStack() as cleanup:
            for target in targets:
                grant = self.grant(str(target), mode)
                cleanup.callback(self.revoke, grant)
            return cleanup.pop_all()


def _clean_path(path: str) -> str:
    """Normalize Docker-style workspace paths emitted by models."""
    normalized = path.strip()
    if normalized.startswith("/workspace/"):
        return normalized[len("/workspace/"):]
    if normalized == "/workspace":
        return "."
    if os.name == "nt":
        match = re.match(r"^/mnt/([a-zA-Z])(?:/(.*))?$", normalized)
        if match:
            drive = match.group(1).upper()
            remainder = (match.group(2) or "").replace("/", "\\")
            return f"{drive}:\\{remainder}" if remainder else f"{drive}:\\"
    return normalized


def _note_turn_capture(pending, checkpoint_id: str) -> None:
    """Feed captured before-bytes into the active turn-change store (best effort).

    The store is only visible while a turn store scope is bound; turn-change
    bookkeeping must never propagate failures into the file tools, so every
    path here degrades to a logged no-op.
    """
    try:
        store = current_turn_change_store()
        if store is None or pending is None:
            return
        for captured in pending.files:
            # 传文件策略根解析出的绝对路径（稳定身份），并用策略相对名做展示名；
            # store 的 after 读取因此始终指向被编辑的那一份文件（review R4）。
            if captured.existed:
                store.note_capture(
                    captured.path,
                    captured.before,
                    checkpoint_id=checkpoint_id,
                    display=captured.relative,
                )
            else:
                store.note_absent(
                    captured.path,
                    checkpoint_id=checkpoint_id,
                    display=captured.relative,
                )
    except Exception:
        logger.exception("Failed to note turn-change capture")


def register_file_tools(
    registry: ToolRegistry,
    workdir: str = ".",
    sandbox=None,
    *,
    policy: FilesystemPolicy | None = None,
    config_path: str | None = None,
    recover_abandoned_writes: bool = True,
):
    """Register host file tools.

    The filesystem policy owns access. Host files can contain private text
    regardless of which backend runs commands.
    Only workspace startup may sweep staged writes. Delegates and scheduled
    checks can share a directory with an active writer.
    """
    access = policy or FilesystemPolicy.load(workdir, config_path)

    def private_read(_args):
        return (registry.approval_tier == "auto"
                or capabilities_of(getattr(sandbox, "current", sandbox)).direct_workspace is not None)

    # M2 review P2: expose the resolved policy so runtime path bookkeeping can
    # unify tool-reported paths with the capture-chain identity.
    active_write: ContextVar[PreparedWrite | None] = ContextVar("prepared_file_write", default=None)
    registry.filesystem_policy = access
    registry.safety_config_paths.add(access.config_path)
    checkpoints = FileCheckpointStore(access.workspace)

    def _capture_checkpoint(paths, *, operation: str, task_id: str = ""):
        """Keep checkpoint bookkeeping best-effort so it never blocks a write."""
        try:
            pending = checkpoints.capture(paths, operation=operation, task_id=task_id)
        except Exception:
            logger.exception("Failed to capture file checkpoint for %s", operation)
            return None
        prepared = active_write.get()
        if pending and prepared and prepared.approved:
            logical = {change.target.path: change.target.raw_path for change in prepared.changes}
            for captured in pending.files:
                if (raw := logical.get(captured.path)) is not None and raw != captured.path:
                    captured.requested = str(raw.relative_to(access.workspace) if raw.is_relative_to(access.workspace) else raw)
        if pending is not None and pending.skipped_paths:
            logger.warning(
                "File checkpoint skipped approved paths outside workspace for %s: %s",
                operation,
                ", ".join(pending.skipped_paths[:8]),
            )
        _note_turn_capture(pending, "")
        return pending

    def _finalize_checkpoint(pending, applied: dict[Path, str]) -> str:
        from ..edit_diagnostics import active_feedback, snapshot

        feedback = active_feedback(access.workspace)
        edits = []

        def observe(captured, after: bytes, digest: str) -> None:
            if applied.get(captured.path) != digest:
                return
            try:
                if edit := snapshot(captured.path, captured.before, after, digest):
                    edits.append(edit)
            except (OSError, ValueError, RuntimeError):
                logger.debug("Could not capture edit diagnostics", exc_info=True)

        try:
            checkpoint_id = (checkpoints.finalize(pending, observe_change=observe) if feedback is not None
                             else checkpoints.finalize(pending))
        except Exception:
            logger.exception("Failed to finalize file checkpoint")
            return ""
        if checkpoint_id:
            _note_turn_capture(pending, checkpoint_id)
            if feedback is not None and edits:
                try:
                    feedback.schedule(access.workspace, edits)
                except (OSError, RuntimeError, ValueError):
                    logger.debug("Could not schedule edit diagnostics", exc_info=True)
        return checkpoint_id
    transactions: dict[str, FileWriteTransaction] = {}
    staging = FileStaging(access.workspace)
    transaction_dir = staging.directory

    chunk_char_limit = positive_int_env("TOOL_FILE_CHUNK_CHARS", 6_000)

    def read_file_limits() -> tuple[int, int, int]:
        """Return read_file's page byte cap, line byte cap and default line limit."""
        try:
            return (
                max(1_024, int(os.getenv("READ_FILE_MAX_PAGE_BYTES", str(1024 * 1024)))),
                max(1_024, int(os.getenv("READ_FILE_MAX_LINE_BYTES", str(256 * 1024)))),
                max(1, int(os.getenv("READ_FILE_DEFAULT_LINES", "400"))),
            )
        except ValueError:
            return 1024 * 1024, 256 * 1024, 400

    # Counting every line of a larger file on each partial page would make
    # paging slow; include_metadata already reads the whole file for its hash.
    read_file_count_lines_max_bytes = 64 * 1024 * 1024

    def _tool_path(target: Path) -> str:
        """Render a path the file tools accept back: workspace-relative inside it."""
        try:
            return str(target.relative_to(access.workspace))
        except ValueError:
            return str(target)

    def audit_transaction(event: str, transaction: FileWriteTransaction, **details) -> None:
        record = {
            "timestamp": time.time(),
            "event": event,
            "write_id": transaction.write_id,
            "path": str(transaction.target),
            "next_sequence": transaction.next_sequence,
            "chars": transaction.chars,
            "bytes": transaction.bytes_written,
            "running_sha256": transaction.running_sha256,
            **details,
        }
        staging.write(transaction_dir / "audit.jsonl", (json.dumps(record, ensure_ascii=False) + "\n").encode(), "audit")

    def persist_transaction(transaction: FileWriteTransaction) -> None:
        payload = {
            "write_id": transaction.write_id,
            "requested_path": transaction.requested_path,
            "target": str(transaction.target),
            "temp_path": str(transaction.temp_path),
            "overwrite": transaction.overwrite,
            "expected_size": transaction.expected_size,
            "created_at": transaction.created_at,
            "next_sequence": transaction.next_sequence,
            "chars": transaction.chars,
            "bytes_written": transaction.bytes_written,
            "running_sha256": transaction.running_sha256,
        }
        staging.manifest(transaction.manifest_path, json.dumps(payload, ensure_ascii=False, indent=2).encode())

    def discard_transaction(transaction: FileWriteTransaction, reason: str) -> None:
        staging.remove(transaction.temp_path)
        staging.remove(transaction.manifest_path)
        audit_transaction("discarded", transaction, reason=reason)
        transactions.pop(transaction.write_id, None)

    def cleanup_abandoned_transactions() -> None:
        if not transaction_dir.is_dir() or transaction_dir.resolve() != transaction_dir:
            return
        for manifest_path in transaction_dir.glob("*.manifest.json"):
            write_id = manifest_path.name.removesuffix(".manifest.json")
            temp_path = transaction_dir / f"{write_id}.part"
            transaction = FileWriteTransaction(
                write_id=write_id,
                requested_path="",
                target=Path("<unknown>"),
                temp_path=temp_path,
                overwrite=False,
                expected_size=None,
                manifest_path=manifest_path,
                created_at=0,
            )
            try:
                payload = json.loads(staging.read(manifest_path))
                transaction.requested_path = str(payload.get("requested_path") or "")
                transaction.target = Path(str(payload.get("target") or "<unknown>"))
                transaction.next_sequence = int(payload.get("next_sequence") or 0)
                transaction.chars = int(payload.get("chars") or 0)
                transaction.bytes_written = int(payload.get("bytes_written") or 0)
                transaction.running_sha256 = str(
                    payload.get("running_sha256") or hashlib.sha256(b"").hexdigest()
                )
            except (OSError, ValueError, json.JSONDecodeError):
                pass
            discard_transaction(transaction, "process_restart")
        for orphan in transaction_dir.glob("*.part"):
            staging.remove(orphan)
        for orphan in transaction_dir.glob("*.tmp"):
            staging.remove(orphan)

    if recover_abandoned_writes:
        cleanup_abandoned_transactions()

    def _preview_lines(lines: list[str], limit: int = 18, max_chars: int = 1600) -> str:
        preview = "\n".join(lines[:limit])
        if len(lines) > limit:
            preview += f"\n… ({len(lines) - limit} more lines)"
        if len(preview) > max_chars:
            preview = preview[: max_chars - 1] + "…"
        return preview

    def _file_change_preview(operation: str, args: dict, target: str) -> tuple[dict, str]:
        if operation == "Write file":
            content = str(args.get("content") or "")
            lines = content.splitlines()
            diff = list(difflib.unified_diff(
                [],
                lines,
                fromfile="/dev/null",
                tofile=target,
                lineterm="",
                n=2,
            ))
            return {
                "kind": "create_or_overwrite",
                "additions": len(lines),
                "deletions": 0,
            }, _preview_lines(diff)
        if operation == "Edit file":
            old = str(args.get("old") or "")
            new = str(args.get("new") or "")
            old_lines = old.splitlines()
            new_lines = new.splitlines()
            diff = list(difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"{target} (matched text)",
                tofile=f"{target} (replacement)",
                lineterm="",
                n=2,
            ))
            matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
            additions = deletions = 0
            for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
                if tag in {"replace", "delete"}:
                    deletions += old_end - old_start
                if tag in {"replace", "insert"}:
                    additions += new_end - new_start
            return {
                "kind": "edit",
                "additions": additions,
                "deletions": deletions,
            }, _preview_lines(diff)
        return {}, ""

    def permission_check(operation: str, *, write: bool, default_path: str = "."):
        def check(args: dict) -> dict | None:
            request = access.permission_request(
                str(args.get("path", default_path)),
                write=write,
                operation=operation,
            )
            if request and not write and request["outside_workspace"]:
                scope = approval_policy.current()
                if scope and scope.tier() == "auto":
                    target = Path(request["target"])
                    try:
                        scope.read_target = target, target.stat()
                    except OSError:
                        pass  # No identity to reuse. Keep the file tool's normal missing-path result.
            if request is not None and write:
                summary, preview = _file_change_preview(
                    operation,
                    args,
                    str(request["target"]),
                )
                if summary:
                    request["change_summary"] = summary
                if preview:
                    request["preview"] = preview
            return request
        return check

    def resolve_write(path: str) -> Path:
        prepared = active_write.get()
        if prepared and prepared.approved:
            target = access._candidate(path)
            if prepared.paths.get(path) == target:
                return target
            raise ValueError("Path is outside this invocation's approved targets")
        return access.resolve(path, write=True)

    def guarded_grant() -> None:
        prepared = active_write.get()
        if prepared is None or not (prepared.changes or prepared.prepare_only) or prepared.approved:
            raise ValueError("Missing or already consumed file approval")
        for change in prepared.changes:
            change.target.verify(access._candidate)
        prepared.approved = True

    def permission_grant(_args: dict, request: dict, _decision: str):
        if request.get("kind") == "protected_instruction_file":
            guarded_grant()
            return None
        scope = approval_policy.current()
        if scope and scope.read_target:
            target, identity = scope.read_target
            try:
                current = access._candidate(_args["path"])
                if current != target or not os.path.samestat(identity, current.stat()):
                    raise ValueError("Read target changed")
            except (OSError, ValueError, RuntimeError) as exc:
                raise ToolPreparationError(ToolFailure("approval_expired", "The approved read target changed.", False)) from exc
        return access.grant_for_call(request)

    def patch_permission_check(args: dict) -> dict | None:
        try:
            operations = parse_patch(str(args.get("patch") or ""))
        except PatchError:
            return None
        requests = []
        targets = []
        for operation in operations:
            target = access._candidate(operation.path)
            targets.append(str(target))
            request = access.permission_request(
                operation.path,
                write=True,
                operation=f"Apply patch ({operation.kind})",
            )
            if request is not None:
                requests.append(request)
        destructive = any(operation.kind == "delete" for operation in operations)
        if not requests and not destructive:
            return None
        summary = patch_summary(operations)
        outside_workspace = any(
            not access._contains(access.workspace, Path(target).resolve())
            for target in targets
        )
        return {
            "kind": "filesystem_patch",
            "scope_kind": "batch",
            "scopes": [
                f"filesystem:write:{os.path.normcase(str(Path(target).resolve()))}"
                for target in targets
            ],
            "target": ", ".join(targets),
            "targets": targets,
            "workspace": str(access.workspace),
            "outside_workspace": outside_workspace,
            "operation": "Apply multi-file patch",
            "access": "write",
            "approval_title": (
                "Modify host files outside workspace"
                if outside_workspace
                else "Apply multi-file patch"
            ),
            "approval_summary": (
                f"Apply a patch to {summary['files']} path(s)"
            ),
            "approval_effect": "The patch may create, modify, or delete files.",
            "approval_boundary": "This batch of paths only",
            "reason": (
                "补丁将删除文件，需要确认"
                if destructive and not requests
                else "补丁请求写入工作区外的宿主机路径，需要审批"
            ),
            "detail": json.dumps(summary, ensure_ascii=False),
            "change_summary": {
                "kind": "patch",
                "files": summary["files"],
                "additions": summary["additions"],
                "deletions": summary["deletions"],
            },
            "preview": _preview_lines(str(args.get("patch") or "").splitlines()),
            "arguments": {
                "files": str(summary["files"]),
                "operations": ", ".join(summary["operations"]),
                "changes": f"+{summary['additions']} / -{summary['deletions']}",
            },
        }

    def _read_file_blocking(
        path: str,
        offset: int,
        limit: int | None,
        include_metadata: bool,
        byte_offset: int | None,
        control: _WorkerControl,
    ) -> str | ToolFailure:
        full = access.resolve(path)
        if not full.exists():
            return ToolFailure(
                code="file_not_found",
                message=f"File not found: {full}",
                retryable=True,
                recovery_hint="Check the path or search the workspace before retrying.",
                details={"path": str(full)},
            )
        try:
            file_stat = full.stat()
        except OSError as exc:
            return ToolFailure(
                code="file_read_failed",
                message=f"Could not inspect file: {full}",
                retryable=True,
                recovery_hint="Check file permissions and whether another process has locked the file.",
                details={"path": str(full), "error": str(exc)},
            )
        if not stat.S_ISREG(file_stat.st_mode):
            return ToolFailure(
                code="not_a_file",
                message=f"Not a regular file: {full}",
                retryable=True,
                recovery_hint="Provide a regular file path rather than a directory, pipe, socket, or device.",
                details={"path": str(full)},
            )
        max_page_bytes, max_line_bytes, default_lines = read_file_limits()
        if byte_offset is not None and offset:
            return ToolFailure(
                code="invalid_arguments",
                message="byte_offset and a non-zero line offset cannot be combined",
                retryable=True,
                recovery_hint="Use line offset for normal paging or byte_offset for a truncated long line.",
            )
        resolved_limit = limit if limit is not None else default_lines
        selected_raw = bytearray()
        start_byte = max(0, int(byte_offset or 0))
        page_start = start_byte
        next_byte_offset: int | None = None
        line_truncated = False
        reached_eof = False
        requested_line_offset = 0 if byte_offset is not None else min(offset, 2**31 - 1)
        selected_lines = 0
        scanned_lines = 0
        try:
            with full.open("rb") as handle:
                _check_read_handle(full, handle)
                review_sources.file_operation("read_file", "workspace file read", access.workspace, full, handle)
                probe = handle.read(min(8192, file_stat.st_size))
                if b"\x00" in probe:
                    raise UnicodeDecodeError("utf-8", probe, probe.index(b"\x00"), probe.index(b"\x00") + 1, "NUL byte")
                # final=False accepts an otherwise-valid UTF-8 sequence cut by
                # the probe boundary, while still rejecting malformed bytes.
                codecs.getincrementaldecoder("utf-8")("strict").decode(probe, final=False)
                handle.seek(start_byte if byte_offset is not None else 0)

                if byte_offset is not None:
                    payload = handle.read(max_page_bytes + 4)
                    candidate = payload[:max_page_bytes]
                    while candidate:
                        try:
                            candidate.decode("utf-8")
                            break
                        except UnicodeDecodeError as exc:
                            if exc.reason != "unexpected end of data" or len(candidate) - exc.start > 4:
                                raise
                            candidate = candidate[:exc.start]
                    # limit counts lines here too: stop after that many line ends.
                    page_end = 0
                    for _ in range(max(0, resolved_limit)):
                        newline_at = candidate.find(b"\n", page_end)
                        if newline_at < 0:
                            page_end = len(candidate)
                            break
                        page_end = newline_at + 1
                    candidate = candidate[:page_end]
                    selected_raw.extend(candidate)
                    reached_eof = start_byte + len(candidate) >= file_stat.st_size
                    if not reached_eof:
                        next_byte_offset = start_byte + len(candidate)
                        line_truncated = bool(candidate) and not candidate.endswith(b"\n")
                else:
                    # Skip requested logical lines with bounded memory. Very
                    # long lines are drained in chunks rather than materialized.
                    while scanned_lines < requested_line_offset:
                        control.check()
                        chunk = handle.readline(max_line_bytes + 1)
                        if not chunk:
                            reached_eof = True
                            break
                        if len(chunk) > max_line_bytes and not chunk.endswith(b"\n"):
                            while chunk and not chunk.endswith(b"\n"):
                                control.check()
                                chunk = handle.readline(max_line_bytes + 1)
                        scanned_lines += 1

                    page_start = handle.tell()
                    while not reached_eof and selected_lines < resolved_limit:
                        line_start = handle.tell()
                        chunk = handle.readline(max_line_bytes + 1)
                        if not chunk:
                            reached_eof = True
                            break
                        oversized_line = len(chunk) > max_line_bytes and not chunk.endswith(b"\n")
                        keep = max_line_bytes if oversized_line else len(chunk)
                        remaining = max_page_bytes - len(selected_raw)
                        if keep > remaining:
                            if selected_lines:
                                # The page is full: leave this line whole for the next page.
                                handle.seek(line_start)
                                break
                            keep = remaining
                        prefix = chunk[:keep]
                        if keep < len(chunk):
                            # The line is cut here; keep only whole characters.
                            while prefix:
                                try:
                                    prefix.decode("utf-8")
                                    break
                                except UnicodeDecodeError as exc:
                                    if exc.reason != "unexpected end of data":
                                        raise
                                    prefix = prefix[:exc.start]
                            line_truncated = True
                            next_byte_offset = line_start + len(prefix)
                            while chunk and not chunk.endswith(b"\n"):
                                control.check()
                                chunk = handle.readline(max_line_bytes + 1)
                        selected_raw.extend(prefix)
                        selected_lines += 1
                        if line_truncated or len(selected_raw) >= max_page_bytes:
                            break
                    if handle.tell() >= file_stat.st_size:
                        reached_eof = True

            content = bytes(selected_raw).decode("utf-8")
            review_sources.record_page(page_start, selected_raw)
        except UnicodeDecodeError as exc:
            return ToolFailure(
                code="file_not_utf8",
                message=f"File is not valid UTF-8 text: {full}",
                retryable=False,
                recovery_hint="Use a binary-aware tool or convert the file to UTF-8 before reading it as text.",
                details={"path": str(full), "error": str(exc)},
            )
        except OSError as exc:
            return ToolFailure(
                code="file_read_failed",
                message=f"Could not read file: {full}",
                retryable=True,
                recovery_hint="Check file permissions and whether another process has locked the file.",
                details={"path": str(full), "error": str(exc)},
            )

        actual_line_offset = scanned_lines if byte_offset is None else 0
        # truncated means more of the file remains after this page.
        truncated = not reached_eof or line_truncated
        if not truncated and not include_metadata and not actual_line_offset and not start_byte:
            return content
        digest = ""
        total_lines = actual_line_offset + selected_lines if reached_eof and byte_offset is None else None
        if include_metadata or (
            total_lines is None and file_stat.st_size <= read_file_count_lines_max_bytes
        ):
            hasher = hashlib.sha256()
            newline_count = 0
            final_byte = b""
            try:
                with full.open("rb") as handle:
                    _check_read_handle(full, handle)
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        control.check()
                        if include_metadata:
                            hasher.update(chunk)
                        newline_count += chunk.count(b"\n")
                        final_byte = chunk[-1:]
            except OSError as exc:
                if include_metadata:
                    return ToolFailure(
                        code="file_read_failed",
                        message=f"Could not hash file: {full}",
                        retryable=True,
                        details={"path": str(full), "error": str(exc)},
                    )
            else:
                if include_metadata:
                    digest = hasher.hexdigest()
                total_lines = newline_count + (1 if final_byte not in {b"", b"\n"} else 0)
        metadata = {
            "path": str(full),
            "bytes": file_stat.st_size,
            "mtime_ns": file_stat.st_mtime_ns,
            "line_offset": actual_line_offset if byte_offset is None else None,
            "line_start": actual_line_offset + 1 if byte_offset is None and content else None,
            "line_end": actual_line_offset + selected_lines if byte_offset is None else None,
            "total_lines": total_lines,
            "next_offset": (
                actual_line_offset + selected_lines
                if byte_offset is None and not reached_eof
                else None
            ),
            "byte_offset": start_byte if byte_offset is not None else None,
            "next_byte_offset": next_byte_offset,
            "line_truncated": line_truncated,
            "truncated": truncated,
        }
        if digest:
            metadata["sha256"] = digest
        text = (
            f"[File metadata: {json.dumps(metadata, ensure_ascii=False)}]\n"
            f"{content}"
        )
        return PartialResult(text) if truncated else text

    async def _read_file(
        path: str,
        offset: int = 0,
        limit: int | None = None,
        include_metadata: bool = False,
        byte_offset: int | None = None,
    ) -> str | ToolFailure:
        # Hashing, counting or skipping through a large file can take seconds.
        return await _run_off_loop(
            "read_file", _read_file_blocking, path, offset, limit, include_metadata, byte_offset
        )

    def _stat_file_blocking(path: str, preview_lines: int, control: _WorkerControl) -> str | ToolFailure:
        full = access.resolve(path)
        if not full.exists():
            return ToolFailure(
                code="file_not_found",
                message=f"File not found: {full}",
                retryable=True,
                recovery_hint="Check the path or search the workspace before retrying.",
                details={"path": str(full)},
            )
        try:
            file_stat = full.stat()
        except OSError as exc:
            return ToolFailure(
                code="file_read_failed",
                message=f"Could not inspect file: {full}",
                retryable=True,
                details={"path": str(full), "error": str(exc)},
            )
        if not stat.S_ISREG(file_stat.st_mode):
            return ToolFailure(
                code="not_a_file",
                message=f"Not a regular file: {full}",
                retryable=True,
                recovery_hint="Provide a regular file path rather than a directory, pipe, socket, or device.",
                details={"path": str(full)},
            )
        preview_bytes = 64 * 1024
        hasher = hashlib.sha256()
        first_raw = bytearray()
        last_raw = bytearray()
        newline_count = 0
        final_byte = b""
        utf8_valid = True
        try:
            decoder = codecs.getincrementaldecoder("utf-8-sig")("strict")
            with full.open("rb") as handle:
                _check_read_handle(full, handle)
                review_sources.file_operation("stat_file", "workspace file inspected", access.workspace, full, handle)
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    control.check()
                    hasher.update(chunk)
                    newline_count += chunk.count(b"\n")
                    final_byte = chunk[-1:]
                    if len(first_raw) < preview_bytes:
                        first_raw.extend(chunk[:preview_bytes - len(first_raw)])
                    last_raw.extend(chunk)
                    if len(last_raw) > preview_bytes:
                        del last_raw[:-preview_bytes]
                    if b"\x00" in chunk:
                        utf8_valid = False
                    if utf8_valid:
                        try:
                            decoder.decode(chunk, final=False)
                        except UnicodeDecodeError:
                            utf8_valid = False
                if utf8_valid:
                    try:
                        decoder.decode(b"", final=True)
                    except UnicodeDecodeError:
                        utf8_valid = False
        except OSError as exc:
            return ToolFailure(
                code="file_read_failed",
                message=f"Could not read file metadata: {full}",
                retryable=True,
                details={"path": str(full), "error": str(exc)},
            )
        def preview_text(payload: bytes, *, tail: bool = False) -> list[str]:
            if not utf8_valid:
                return []
            if tail:
                # A tail window may begin within one UTF-8 code point.
                for skip in range(4):
                    try:
                        return payload[skip:].decode("utf-8-sig").splitlines()
                    except UnicodeDecodeError:
                        continue
                return []
            try:
                return payload.decode("utf-8-sig", errors="strict").splitlines()
            except UnicodeDecodeError:
                # The preview boundary alone may split a valid code point.
                return payload.decode("utf-8-sig", errors="ignore").splitlines()

        first_lines = preview_text(bytes(first_raw))
        last_lines = preview_text(bytes(last_raw), tail=True)
        count = max(0, min(preview_lines, 20))
        total_lines = newline_count + (1 if file_stat.st_size and final_byte != b"\n" else 0)
        return json.dumps({
            "path": str(full),
            "bytes": file_stat.st_size,
            "sha256": hasher.hexdigest(),
            "mtime_ns": file_stat.st_mtime_ns,
            "total_lines": total_lines if utf8_valid else None,
            "encoding": "utf-8-sig" if bytes(first_raw).startswith(b"\xef\xbb\xbf") else (
                "utf-8" if utf8_valid else "binary-or-non-utf8"
            ),
            "first_lines": first_lines[:count],
            "last_lines": last_lines[-count:] if count else [],
        }, ensure_ascii=False)

    async def _stat_file(path: str, preview_lines: int = 3) -> str | ToolFailure:
        # The whole file is hashed, whatever its size.
        return await _run_off_loop("stat_file", _stat_file_blocking, path, preview_lines)

    def write_precondition(full: Path, overwrite: bool, expected_sha256: str, existed: bool) -> ToolFailure | None:
        normalized_expected = expected_sha256.strip().lower()
        if existed and not overwrite:
            return ToolFailure(
                code="existing_file_requires_edit",
                message=f"write_file will not overwrite existing file: {full}",
                retryable=True,
                recovery_hint=(
                    "Read the relevant region, then use edit_file for one exact replacement "
                    "or apply_patch for multi-hunk changes."
                ),
                details={"path": str(full)},
            )
        if existed:
            if not normalized_expected:
                return ToolFailure(
                    code="file_changed",
                    message=f"Explicit overwrite requires expected_sha256 for existing file: {full}",
                    retryable=True,
                    recovery_hint=(
                        "Read the file with include_metadata=true and retry only if a whole-file "
                        "replacement is genuinely required; otherwise use edit_file or apply_patch."
                    ),
                    details={"path": str(full), "reason": "missing_expected_sha256"},
                )
            current_sha256 = hashlib.sha256(full.read_bytes()).hexdigest()
            if normalized_expected != current_sha256:
                return ToolFailure(
                    code="file_changed",
                    message=(
                        f"File version changed before overwrite: expected {normalized_expected}, "
                        f"found {current_sha256}"
                    ),
                    retryable=True,
                    recovery_hint="Read the current file and regenerate the edit against its latest version.",
                    details={
                        "path": str(full),
                        "expected_sha256": normalized_expected,
                        "actual_sha256": current_sha256,
                    },
                )
        return None

    async def _write_file(
        path: str,
        content: str,
        overwrite: bool = False,
        expected_sha256: str = "",
        _task_id: str = "",
    ) -> str | ToolFailure:
        full = resolve_write(path)
        existed = full.exists()
        existing_mode = stat.S_IMODE(full.stat().st_mode) if existed else None
        if failure := write_precondition(full, overwrite, expected_sha256, existed):
            return failure
        normalized_expected = expected_sha256.strip().lower()
        prepared = check_dispatch([path])
        if not prepared:
            full.parent.mkdir(parents=True, exist_ok=True)
        checkpoint = _capture_checkpoint(
            [full], operation="write_file", task_id=_task_id
        )
        temporary: Path | None = None
        try:
            if prepared:
                checked_publish(prepared, [(full, content.encode("utf-8"), existing_mode)])
            else:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    newline="",
                    dir=full.parent,
                    prefix=f".{full.name}.agent-",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    temporary = Path(handle.name)
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                if existing_mode is not None:
                    temporary.chmod(existing_mode)
                if (full.exists() != existed or (existed and (
                        hashlib.sha256(full.read_bytes()).hexdigest() != normalized_expected
                        or stat.S_IMODE(full.stat().st_mode) != existing_mode))):
                    return ToolFailure(
                        code="file_changed",
                        message=f"File changed while preparing the write: {full}",
                        retryable=True,
                        recovery_hint="Read the current file before attempting another write.",
                        details={"path": str(full)},
                    )
                os.replace(temporary, full)
                temporary = None
            contents = content.encode("utf-8")
            written_sha = hashlib.sha256(contents).hexdigest()
            checkpoint_id = _finalize_checkpoint(checkpoint, {full: written_sha})
            byte_count = len(contents)
            return json.dumps({
                "path": str(full),
                "operation": "overwrite" if existed else "create",
                "bytes": byte_count,
                "chars": len(content),
                "sha256": written_sha,
                "status": "written",
                "checkpoint_id": checkpoint_id,
            }, ensure_ascii=False)
        except Exception as exc:
            return ToolFailure(
                code="file_write_failed",
                message=f"Could not write file {full}: {exc}",
                retryable=True,
                recovery_hint="The file was not written. Check the content and that the directory is writable, then retry.",
                details={"path": str(full)},
            )
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def _verify_write_file(args: dict, result: dict) -> tuple[bool, str]:
        output = str(result.get("output") or "")
        if output.startswith("Error"):
            return False, output
        try:
            full = resolve_write(str(args.get("path") or ""))
            expected = str(args.get("content") or "")
            if not full.is_file():
                return False, f"written file does not exist: {full}"
            # Compare bytes: reading as text would translate "\r\n" and "\r".
            if full.read_bytes() != expected.encode("utf-8"):
                return False, f"written file content does not match: {full}"
        except (OSError, ValueError) as exc:
            return False, f"could not verify written file: {exc}"
        return True, f"verified written file: {full}"

    def _verify_no_error(args: dict, result: dict) -> tuple[bool, str]:
        output = str(result.get("output") or "")
        if output.startswith("Error:"):
            return False, output
        return True, "file operation completed"

    def _search_files_blocking(
        pattern: str,
        path: str,
        include_ignored: bool,
        control: _WorkerControl,
    ) -> str | ToolFailure:
        search = access.resolve(path)
        if not search.exists():
            return ToolFailure("file_not_found", f"Path not found: {search}", False,
                               "List the parent directory and use an existing path; do not repeat this path unchanged.", details={"path": str(search)})
        if not search.is_dir():
            return ToolFailure("not_a_directory", f"Not a directory: {search}", False,
                               "Use a directory path for search_files; use read_file for a single file.", details={"path": str(search)})
        matches = []
        stopped = False
        try:
            for match in _cancellable_rglob(search, pattern, control, prune_noise=not include_ignored):
                if _readable_search_path(match, access) is None:
                    continue
                relative = match.relative_to(search)
                if (
                    not include_ignored
                    and any(_is_search_noise(part) for part in relative.parts)
                ):
                    continue
                matches.append(match)
        except _WorkerOutOfTime:
            stopped = True
        review_sources.file_operation("search_files", "workspace directory searched", access.workspace, search)
        matches.sort()
        incomplete = (
            f"Results are incomplete: {control.stopped_note()}. "
            "Search a narrower directory with path, or use a more specific pattern."
        ) if stopped else ""
        if not matches:
            if stopped:
                return PartialResult(
                    f"No files matching '{pattern}' found in the part of {search} searched so far.\n"
                    + incomplete
                )
            pattern_parts = pattern.replace("\\", "/").rsplit("/", 1)
            dirname = pattern_parts[0] if len(pattern_parts) > 1 else ""
            needle = pattern_parts[-1]
            try:
                suggestions = _near_miss_suggestions(
                    search, needle, access=access, include_ignored=include_ignored, dirname=dirname,
                    control=control,
                )
            except _WorkerOutOfTime:
                suggestions = []
            if suggestions:
                return (
                    f"No files matching '{pattern}' found in {search}\n"
                    "Did you mean one of these files?\n"
                    + "\n".join(f"- {_tool_path(search / name)}" for name in suggestions)
                )
            return f"No files matching '{pattern}' found in {search}"
        lines = [_tool_path(match) for match in matches[:100]]
        if len(matches) > 100:
            lines.append(
                f"... and {len(matches) - 100} more not listed; "
                "narrow the pattern or path to see them"
            )
        if stopped:
            lines.append(incomplete)
        if len(matches) > 100 or stopped:
            return PartialResult("\n".join(lines))
        return "\n".join(lines)

    async def _search_files(
        pattern: str,
        path: str = ".",
        include_ignored: bool = False,
    ) -> str | ToolFailure:
        # A walk over a large root takes seconds to minutes; it must not stall
        # model streaming, heartbeats and cancellation on the event loop.
        tool = registry.get("search_files")
        return await _run_off_loop(
            "search_files", _search_files_blocking, pattern, path, include_ignored,
            time_budget=_search_time_budget(tool.timeout if tool is not None else None),
        )

    def _search_text_blocking(
        pattern: str,
        path: str,
        glob: str,
        max_results: int,
        include_ignored: bool,
        control: _WorkerControl,
    ) -> str | ToolFailure:
        import re as _re

        _MAX_FILE_BYTES = 1_048_576   # 1 MiB
        _MAX_PATTERN_LEN = 500

        if len(pattern) > _MAX_PATTERN_LEN:
            return ToolFailure(
                "invalid_arguments",
                f"pattern too long ({len(pattern)} > {_MAX_PATTERN_LEN})",
                True,
                f"Use a regex of at most {_MAX_PATTERN_LEN} characters.",
            )

        search = access.resolve(path)
        if not search.exists():
            return ToolFailure("file_not_found", f"Path not found: {search}", False,
                               "List the parent directory and use an existing path; do not repeat this path unchanged.", details={"path": str(search)})
        if not search.is_dir():
            return ToolFailure("not_a_directory", f"Not a directory: {search}", False,
                               "Use a directory path for search_text; to search one file, pass its directory as path and its name as glob.", details={"path": str(search)})
        try:
            compiled = _re.compile(pattern)
        except _re.error as exc:
            return ToolFailure(
                "invalid_arguments",
                f"Invalid regex pattern: {exc}",
                True,
                "Correct the regex; escape characters such as ( [ . * with a backslash to match them literally.",
            )

        review_sources.file_operation("search_text", "workspace directory searched", access.workspace, search)
        max_results = max(1, max_results)
        results: list[str] = []
        capped = False
        stopped = False
        candidate_files = 0
        glob_files = 0

        try:
            for dirpath_str, dirnames, filenames in os.walk(str(search)):
                control.enter_directory()
                # Prune noise directories in-place so we don't descend into
                # them, and descend in name order like search_files does.
                dirnames[:] = sorted(
                    d for d in dirnames
                    if include_ignored or not _is_search_noise(d)
                )
                relative_dir = Path(dirpath_str).relative_to(search).parts

                for fname in sorted(filenames):
                    if not include_ignored and _is_search_noise(fname):
                        continue
                    candidate_files += 1
                    if not _search_glob_matches((*relative_dir, fname), glob):
                        continue
                    glob_files += 1
                    control.check()
                    fp = Path(dirpath_str) / fname
                    readable = _readable_search_path(fp, access)
                    if readable is None:
                        continue
                    # Check size before reading
                    try:
                        st = readable.stat()
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_FILE_BYTES:
                        continue
                    # Read once, then reject obvious binary content before decoding.
                    try:
                        raw = readable.read_bytes()
                    except OSError:
                        continue
                    if b"\x00" in raw[:8192]:
                        continue
                    text = _decode_search_text(raw)
                    shown = _tool_path(fp)
                    # Match read_file's LF offsets. Form feeds and Unicode line
                    # separators are part of the text, even before a regex hit.
                    for lineno, line in enumerate(io.StringIO(text, newline="\n"), 1):
                        line = line.removesuffix("\r\n").removesuffix("\n")
                        if compiled.search(line):
                            if len(results) >= max_results:
                                # One more match exists, so the list really is cut short.
                                capped = True
                                break
                            results.append(f"{shown}:{lineno}: {line.rstrip()}")
                    if capped:
                        break
                if capped:
                    break
        except _WorkerOutOfTime:
            stopped = True

        if stopped:
            incomplete = (
                f"Results are incomplete: {control.stopped_note()}. "
                "Search a narrower directory with path, or narrow the glob or pattern."
            )
            if not results:
                return PartialResult(
                    f"No lines matching '{pattern}' found in the part of {search} searched so far.\n"
                    + incomplete
                )
            return PartialResult(
                f"{len(results)} match(es) so far. {incomplete}\n" + "\n".join(results)
            )
        if not results:
            if candidate_files and not glob_files:
                return (
                    f"No files in {search} match glob '{glob}', so no file contents were searched. "
                    "A glob without '/' is matched against file names; a glob with '/' is matched "
                    "against the path relative to the search directory, where '**/' spans directories."
                )
            try:
                content_suggestions = _content_near_miss_suggestions(
                    search, pattern, access=access, include_ignored=include_ignored, glob_filter=glob,
                    control=control,
                )
                suggestions = _near_miss_suggestions(
                    search, pattern, access=access, include_ignored=include_ignored, glob_filter=glob,
                    control=control,
                )
            except _WorkerOutOfTime:
                # The search itself finished; suggestions are only a courtesy.
                content_suggestions, suggestions = [], []
            content_only = [
                name for name in content_suggestions if name not in suggestions
            ]
            if suggestions or content_only:
                lines = [f"No lines matching '{pattern}' found in {search}"]
                if suggestions:
                    lines.append("Did you mean one of these files?")
                    lines.extend(f"- {_tool_path(search / name)}" for name in suggestions)
                if content_only:
                    lines.append("Content near-miss in:")
                    lines.extend(f"- {_tool_path(search / name)}" for name in content_only)
                return "\n".join(lines)
            return f"No lines matching '{pattern}' found in {search}"
        if capped:
            return PartialResult(
                f"{len(results)} match(es) (capped at {max_results}); more exist, so raise "
                "max_results or narrow the pattern, path or glob:\n" + "\n".join(results)
            )
        return f"{len(results)} match(es):\n" + "\n".join(results)

    async def _search_text(
        pattern: str,
        path: str = ".",
        glob: str = "*",
        max_results: int = 50,
        include_ignored: bool = False,
    ) -> str | ToolFailure:
        """Grep file contents with a regex pattern under an allowed directory.

        Skips the same noise directories as search_files by default. The *glob*
        parameter restricts by filename (e.g. ``"*.py"``) or, when it contains
        ``/``, by path relative to the search directory. *max_results* caps the
        total match count. Files larger than 1 MiB and binary files (null byte
        in first 8 KiB) are silently skipped.

        Set *include_ignored* to True to also search dependency, cache, and
        build directories, including .sandbox_* files and directories.

        The walk and file reads run in a worker thread that stops when the
        call is cancelled. Shortly before the tool's time limit it stops on
        its own and returns the matches found so far as a partial result.
        """
        tool = registry.get("search_text")
        return await _run_off_loop(
            "search_text", _search_text_blocking, pattern, path, glob, max_results, include_ignored,
            time_budget=_search_time_budget(tool.timeout if tool is not None else None),
        )

    def _plan_edit(full: Path, old: str, new: str, expected_sha256: str):
        if not full.exists():
            return ToolFailure("file_not_found", f"File not found: {full}", False,
                               "List the parent directory and read the intended file before editing it.", details={"path": str(full)})
        if not old:
            return ToolFailure("invalid_arguments", "old must not be empty", False,
                               "Read the file and supply an exact non-empty old string; use write_file to create a file.")
        raw = full.read_bytes()
        existing_mode = stat.S_IMODE(full.stat().st_mode)
        before_sha256 = hashlib.sha256(raw).hexdigest()
        normalized_expected = expected_sha256.strip().lower()
        if normalized_expected and normalized_expected != before_sha256:
            return ToolFailure(
                code="file_changed",
                message=(
                    f"File version changed at {full}; expected SHA-256 {normalized_expected}, "
                    f"found {before_sha256}"
                ),
                retryable=True,
                recovery_hint="Read the current file and regenerate the edit against the latest content.",
                details={
                    "path": str(full),
                    "expected_sha256": normalized_expected,
                    "actual_sha256": before_sha256,
                },
            )
        has_bom = raw.startswith(b"\xef\xbb\xbf")
        try:
            content = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            return ToolFailure(
                code="file_not_utf8",
                message=f"File is not valid UTF-8: {full}",
                retryable=False,
                recovery_hint="Convert the file to UTF-8 before editing it.",
                details={"path": str(full), "error": str(exc)},
            )

        match_old = old
        replacement = new
        count = content.count(match_old)
        if count == 0 and "\r\n" in content and "\r\n" not in old:
            match_old = old.replace("\n", "\r\n")
            count = content.count(match_old)
        elif count == 0 and "\r\n" not in content and "\r\n" in old:
            match_old = old.replace("\r\n", "\n")
            count = content.count(match_old)
        if count == 1 and match_old.startswith("\n"):
            # An LF anchor can match the second byte of CRLF directly. Take
            # the whole terminator even when the replacement deletes it.
            start = content.index(match_old)
            if start and content[start - 1] == "\r":
                match_old = "\r" + match_old
        if count == 1 and "\n" in new:
            # A one-line match has no newline to translate. Use the matched
            # line's terminator, or the preceding one at unterminated EOF.
            newline = content.find("\n", content.index(match_old))
            if newline < 0:
                newline = content.rfind("\n")
            if newline >= 0:
                replacement = new.replace("\r\n", "\n")
                if newline > 0 and content[newline - 1] == "\r":
                    replacement = replacement.replace("\n", "\r\n")
        fuzzy_span: tuple[int, int] | None = None
        if count == 0:
            # Fuzzy fallback: find closest whitespace-normalized match
            lines = content.splitlines(keepends=True)
            old_lines = [line.rstrip() for line in old.split("\n")]
            # A line break at the end of old belongs to its last line; it is
            # not one more (blank) line to match.
            through_line_end = len(old_lines) > 1 and old.endswith("\n")
            if through_line_end:
                old_lines.pop()
            best_line = -1
            best_score = 0
            perfect_lines: list[int] = []
            for i in range(len(lines)):
                remaining = lines[i:]
                matched = 0
                for j, ol in enumerate(old_lines):
                    if j >= len(remaining):
                        break
                    if remaining[j].rstrip() == ol:
                        matched += 1
                    else:
                        break
                if matched > best_score:
                    best_score = matched
                    best_line = i
                if matched == len(old_lines) and any(old_lines):
                    perfect_lines.append(i)
            if len(perfect_lines) > 1:
                return ToolFailure(
                    code="edit_match_ambiguous",
                    message=(
                        f"Edit text matched {len(perfect_lines)} places in {full} "
                        "when trailing whitespace is ignored"
                    ),
                    retryable=True,
                    recovery_hint="Include more surrounding context so old matches exactly once.",
                    details={"path": str(full), "matches": len(perfect_lines)},
                )
            # If fuzzy matcher found a perfect match (all lines equal
            # after rstrip), use the actual file text for replacement
            # instead of failing.  This handles trailing-whitespace drift.
            if perfect_lines:
                first_line = perfect_lines[0]
                matched_lines = "".join(lines[first_line:first_line + len(old_lines)])
                start = sum(len(line) for line in lines[:first_line])
                end = start + len(matched_lines)
                if not through_line_end:
                    # old stops before the line break, so the last line keeps
                    # its line ending and any trailing whitespace.
                    last_line = lines[first_line + len(old_lines) - 1]
                    end -= len(last_line) - len(last_line.rstrip())
                # Preserve the file's line-ending style in replacement.
                replacement = new.replace("\r\n", "\n")
                if "\r\n" in matched_lines or ("\n" not in matched_lines and "\r\n" in content):
                    replacement = replacement.replace("\n", "\r\n")
                # Report and replace the text that is really in the file.
                match_old = content[start:end]
                fuzzy_span = (start, end)
            else:
                context = ""
                if best_line >= 0 and best_score > 0:
                    start = max(0, best_line - 2)
                    end = min(len(lines), best_line + len(old_lines) + 2)
                    snippet = "".join(lines[start:end])
                    context = (
                        f"\nClosest match at line {best_line + 1} "
                        f"({best_score}/{len(old_lines)} lines match):\n"
                        f"```\n{snippet}```"
                    )
                return ToolFailure(
                    code="edit_match_not_found",
                    message=f"Exact edit text was not found in {full}{context}",
                    retryable=True,
                    recovery_hint="Read the target region and retry with exact current text.",
                    details={"path": str(full), "matches": 0, "closest_line": best_line + 1 if best_line >= 0 else None},
                )
        if count > 1:
            return ToolFailure(
                code="edit_match_ambiguous",
                message=f"Exact edit text matched {count} places in {full}",
                retryable=True,
                recovery_hint="Include more surrounding context so old matches exactly once.",
                details={"path": str(full), "matches": count},
            )
        if fuzzy_span is not None:
            updated = content[:fuzzy_span[0]] + replacement + content[fuzzy_span[1]:]
        else:
            updated = content.replace(match_old, replacement, 1)
        encoded = updated.encode("utf-8")
        if has_bom:
            encoded = b"\xef\xbb\xbf" + encoded
        return PlannedEdit(raw, existing_mode, before_sha256, match_old, replacement, encoded, has_bom, content)

    async def _edit_file(
        path: str,
        old: str,
        new: str,
        expected_sha256: str = "",
        _task_id: str = "",
    ) -> str | ToolFailure:
        full = resolve_write(path)
        prepared = check_dispatch([path])
        planned = _plan_edit(full, old, new, expected_sha256)
        if isinstance(planned, ToolFailure):
            return planned
        return _publish_edit(full, prepared, planned, _task_id)

    def _publish_edit(
        full: Path, prepared: PreparedWrite | None, planned: PlannedEdit, task_id: str,
    ) -> str | ToolFailure:
        raw, existing_mode, before_sha256, match_old, replacement, encoded, has_bom, content = planned
        temporary: Path | None = None
        checkpoint = _capture_checkpoint(
            [full], operation="edit_file", task_id=task_id
        )
        checkpoint_id = ""
        try:
            if prepared:
                checked_publish(prepared, [(full, encoded, existing_mode)])
            else:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=full.parent,
                    prefix=f".{full.name}.agent-edit-",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    temporary = Path(handle.name)
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                temporary.chmod(existing_mode)
                if full.read_bytes() != raw or stat.S_IMODE(full.stat().st_mode) != existing_mode:
                    return ToolFailure(
                        code="file_changed",
                        message=f"File changed while preparing the edit: {full}",
                        retryable=True,
                        recovery_hint="Read the current file and regenerate the edit against its latest version.",
                        details={"path": str(full)},
                    )
                os.replace(temporary, full)
                temporary = None
            after_sha = hashlib.sha256(encoded).hexdigest()
            checkpoint_id = _finalize_checkpoint(checkpoint, {full: after_sha})
            # Verify the edit actually landed on disk: the returned sha must
            # match the bytes on disk, not just the in-memory buffer. This
            # turns silent write failures (e.g. locked file views) into an
            # explicit, retryable error instead of a false success.
            try:
                landed = Path(full).read_bytes()
            except OSError as exc:
                return ToolFailure(
                    code="edit_write_verify_failed",
                    message=f"Committed edit to {full} but could not re-read it: {exc}",
                    retryable=True,
                    recovery_hint="Check the file is accessible and retry.",
                    details={"path": str(full)},
                )
            if hashlib.sha256(landed).hexdigest() != hashlib.sha256(encoded).hexdigest():
                return ToolFailure(
                    code="edit_write_mismatch",
                    message=(
                        f"Edit reported success but did not land on disk for {full} "
                        "(content mismatch after write)"
                    ),
                    retryable=True,
                    recovery_hint=(
                        "The file may be under an external watcher or locked by "
                        "another process; re-read and retry the edit."
                    ),
                    details={"path": str(full)},
                )
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return json.dumps({
            "path": str(full),
            "replacements": 1,
            "removed_chars": len(match_old),
            "added_chars": len(replacement),
            "before_sha256": before_sha256,
            "after_sha256": after_sha,
            "encoding": "utf-8-sig" if has_bom else "utf-8",
            "line_endings": "crlf" if "\r\n" in content else "lf",
            "checkpoint_id": checkpoint_id,
        }, ensure_ascii=False)

    def _minimal_editor_max_chars() -> int:
        try:
            value = int(os.getenv("MINIMAL_EDITOR_MAX_OUTPUT_CHARS", "16000"))
        except ValueError:
            value = 16000
        return value if value > 0 else 16000

    def _minimal_editor_clip(content: str) -> str:
        limit = _minimal_editor_max_chars()
        if len(content) <= limit:
            return content
        return PartialResult(content[:limit] + (
            "<response clipped><NOTE>Retry after viewing or searching the relevant range "
            "to keep the next response within the context budget.</NOTE>"
        ))

    def _minimal_editor_file_view(full: Path, view_range: list[int] | None) -> str | ToolFailure:
        try:
            with full.open(encoding="utf-8-sig") as handle:
                review_sources.file_operation("str_replace_editor", "workspace file viewed", access.workspace, full, handle)
                content = handle.read()
        except UnicodeDecodeError as exc:
            return ToolFailure(
                code="file_not_utf8",
                message=f"File is not valid UTF-8: {full}",
                retryable=False,
                recovery_hint="This editor reads UTF-8 text only.",
                details={"path": str(full), "error": str(exc)},
            )
        lines = content.split("\n")
        initial_line = 1
        final_line: int | None = None
        prompt = (
            f"Here's the content of {full} with line numbers "
            f"(which has a total of {len(lines)} lines)"
        )
        if view_range is not None:
            if (
                len(view_range) != 2
                or not all(isinstance(item, int) and not isinstance(item, bool) for item in view_range)
            ):
                raise ValueError("Invalid view_range. It must contain two integers.")
            initial_line, final_line = view_range
            if initial_line < 1 or initial_line > len(lines):
                raise ValueError(
                    f"Invalid view_range: [{initial_line}, {final_line}]. "
                    f"The first line must be within [1, {len(lines)}]."
                )
            if final_line != -1 and final_line > len(lines):
                raise ValueError(
                    f"Invalid view_range: [{initial_line}, {final_line}]. "
                    f"The second line must be within [1, {len(lines)}]."
                )
            if final_line != -1 and final_line < initial_line:
                raise ValueError(
                    f"Invalid view_range: [{initial_line}, {final_line}]. "
                    "The second line must not precede the first."
                )
            prompt += f" with view_range=[{initial_line}, {final_line}]"
            selected = lines[initial_line - 1:] if final_line == -1 else lines[initial_line - 1:final_line]
        else:
            selected = lines
        numbered = "\n".join(
            f"{initial_line + index:6d}  {line.rstrip(chr(13))}"
            for index, line in enumerate(selected)
        )
        return _minimal_editor_clip(f"{prompt}:\n{numbered}\n")

    def _minimal_editor_directory_view(full: Path) -> str:
        rows = [f"d\t{full}"]

        def visit(directory: Path, depth: int) -> None:
            try:
                entries = sorted(directory.iterdir(), key=lambda item: str(item))
            except OSError as exc:
                rows.append(f"[directory read failed: {exc}]")
                return
            for entry in entries:
                if entry.name.startswith(".") or entry.name in {"node_modules", "__pycache__"}:
                    continue
                try:
                    kind = "d" if entry.is_dir() else "f" if entry.is_file() else "?"
                except OSError:
                    kind = "?"
                rows.append(f"{kind}\t{entry}")
                if kind == "d" and depth < 2:
                    visit(entry, depth + 1)

        visit(full, 1)
        rows.sort(key=lambda row: row.split("\t", 1)[-1])
        listing = _minimal_editor_clip("\n".join(rows) + "\n")
        text = (
            f"Here're the files and directories up to 2 levels deep in {full}, "
            "excluding hidden items, node_modules, and Python cache directories:\n"
            + listing
        )
        return PartialResult(text) if isinstance(listing, PartialResult) else text

    def _minimal_editor_permission_check(args: dict) -> dict | None:
        command = str(args.get("command") or "")
        if command == "view":
            return permission_check("View file", write=False)(args)
        mapped = dict(args)
        if command == "create":
            mapped["content"] = args.get("file_text") or ""
            return permission_check("Create file", write=True)(mapped)
        if command == "str_replace":
            mapped["old"] = args.get("old_str") or ""
            mapped["new"] = args.get("new_str") or ""
            return permission_check("Edit file", write=True)(mapped)
        if command == "insert":
            return permission_check("Insert into file", write=True)(args)
        return None

    def _plan_insert(full: Path, insert_line: int, new_str: str) -> PlannedEdit:
        if not isinstance(insert_line, int) or isinstance(insert_line, bool):
            raise ValueError("insert_line must be an integer")
        raw = full.read_bytes()
        mode = stat.S_IMODE(full.stat().st_mode)
        content = raw.decode("utf-8-sig")
        total = content.count("\n") + 1
        if insert_line < 0 or insert_line > total:
            raise ValueError(f"Invalid insert_line: {insert_line}. It must be within [0, {total}].")
        # Preserve existing bytes on both sides. Only the inserted lines
        # take the adjacent terminator (the first one for an insertion at 0).
        offset = 0
        for _ in range(min(insert_line, total - 1)):
            offset = content.index("\n", offset) + 1
        end = offset - 1 if offset else content.find("\n")
        newline = "\r\n" if end > 0 and content[end - 1] == "\r" else "\n"
        inserted = new_str.replace("\r\n", "\n").replace("\n", newline)
        if insert_line == total:
            updated = content + newline + inserted
        else:
            updated = content[:offset] + inserted + newline + content[offset:]
        has_bom = raw.startswith(b"\xef\xbb\xbf")
        encoded = updated.encode("utf-8-sig" if has_bom else "utf-8")
        return PlannedEdit(raw, mode, hashlib.sha256(raw).hexdigest(), content, updated, encoded, has_bom, content)

    async def _str_replace_editor(
        command: str,
        path: str,
        file_text: str | None = None,
        insert_line: int | None = None,
        new_str: str | None = None,
        old_str: str | None = None,
        view_range: list[int] | None = None,
        _task_id: str = "",
    ) -> str | ToolFailure:
        if command == "view":
            full = access.resolve(path)
            if not full.exists():
                return ToolFailure(
                    code="file_not_found",
                    message=f"The path {full} does not exist. Please provide a valid path.",
                    retryable=True,
                    recovery_hint="Check the path or search the workspace before retrying.",
                    details={"path": str(full)},
                )
            if full.is_dir():
                if view_range is not None:
                    raise ValueError("view_range is not allowed when path points to a directory.")
                review_sources.file_operation("str_replace_editor", "workspace directory viewed", access.workspace, full)
                return _minimal_editor_directory_view(full)
            if not full.is_file():
                return ToolFailure(
                    code="not_a_file",
                    message=f"The path {full} is not a regular file or directory.",
                    retryable=True,
                    recovery_hint="Provide a regular file or directory path.",
                    details={"path": str(full)},
                )
            return _minimal_editor_file_view(full, view_range)

        if command == "create":
            if file_text is None:
                raise ValueError("Parameter file_text is required for command: create")
            existing = resolve_write(path)
            if existing.exists():
                # write_file's own refusal points at tools this editor's caller may not have.
                return ToolFailure(
                    code="existing_file_requires_edit",
                    message=f"File already exists at: {existing}. The create command does not overwrite files.",
                    retryable=True,
                    recovery_hint=(
                        "Use the view command to read the file, then change it with "
                        "str_replace or insert."
                    ),
                    details={"path": str(existing)},
                )
            result = await _write_file(path, file_text, False, "", _task_id)
            if isinstance(result, ToolFailure):
                return result
            return f"New file created successfully at: {resolve_write(path)}"

        if command == "str_replace":
            if old_str is None:
                raise ValueError("Parameter old_str is required for command: str_replace")
            if not old_str:
                raise ValueError("Parameter old_str must be non-empty for command: str_replace")
            result = await _edit_file(path, old_str, new_str or "", "", _task_id)
            if isinstance(result, ToolFailure):
                return result
            return f"The file {resolve_write(path)} has been edited successfully."

        if command == "insert":
            if insert_line is None:
                raise ValueError("Parameter insert_line is required for command: insert")
            if new_str is None:
                raise ValueError("Parameter new_str is required for command: insert")
            full = resolve_write(path)
            if not full.exists() or not full.is_file():
                return ToolFailure(
                    code="file_not_found",
                    message=f"The path {full} does not exist as a regular file.",
                    retryable=True,
                    recovery_hint="View the file before inserting into it.",
                    details={"path": str(full)},
                )
            prepared = check_dispatch([path])
            try:
                planned = _plan_insert(full, insert_line, new_str)
            except UnicodeDecodeError as exc:
                return ToolFailure(
                    code="file_not_utf8",
                    message=f"File is not valid UTF-8: {full}",
                    retryable=False,
                    recovery_hint="Convert the file to UTF-8 before editing it.",
                    details={"path": str(full), "error": str(exc)},
                )
            # The insertion was already formatted for its exact location.
            # A whole-file replacement would change unrelated line endings.
            result = _publish_edit(full, prepared, planned, _task_id)
            if isinstance(result, ToolFailure):
                return result
            return f"The file {full} has been edited successfully."

        raise ValueError(
            "Unknown command. Allowed options are: view, create, str_replace, insert."
        )

    async def _begin_file_write(
        path: str,
        overwrite: bool = False,
        expected_size: int | None = None,
    ) -> str | ToolFailure:
        prepared = active_write.get()
        if prepared and prepared.paths.get(path) != access._candidate(path):
            raise ValueError("Transaction preparation target changed")
        target = resolve_write(path)
        if expected_size is not None and expected_size < 0:
            return ToolFailure(
                code="invalid_arguments",
                message="expected_size must be zero or greater",
                retryable=True,
                recovery_hint="Omit expected_size or pass the final UTF-8 byte count.",
            )
        if target.exists() and not overwrite:
            return ToolFailure(
                code="target_exists",
                message=f"Target already exists and overwrite is false: {target}",
                retryable=True,
                recovery_hint="Pass overwrite=true to replace the whole file, or choose another path.",
                details={"path": str(target)},
            )
        write_id = uuid.uuid4().hex
        temp_path = transaction_dir / f"{write_id}.part"
        manifest_path = transaction_dir / f"{write_id}.manifest.json"
        staging.write(temp_path, b"", "xb")
        transaction = FileWriteTransaction(
            write_id=write_id,
            requested_path=path,
            target=target,
            temp_path=temp_path,
            overwrite=overwrite,
            expected_size=expected_size,
            manifest_path=manifest_path,
            created_at=time.time(),
        )
        try:
            persist_transaction(transaction)
            audit_transaction("begun", transaction)
        except (OSError, ValueError):
            staging.remove(transaction.temp_path)
            staging.remove(transaction.manifest_path)
            raise
        transactions[write_id] = transaction
        return json.dumps({
            "write_id": write_id,
            "path": str(target),
            "next_sequence": 0,
            "chunk_char_limit": chunk_char_limit,
            "expected_size": expected_size,
            "status": "open",
        }, ensure_ascii=False)

    def unknown_write_id(write_id: str) -> ToolFailure:
        return ToolFailure(
            code="unknown_write_id",
            message=f"Unknown or closed write_id: {write_id}",
            retryable=False,
            recovery_hint=(
                "This transaction was already committed, aborted or discarded. To write "
                "the file, call begin_file_write again and send every chunk from sequence 0."
            ),
            details={"write_id": write_id},
        )

    async def _write_file_chunk(
        write_id: str,
        sequence: int,
        content: str,
    ) -> str | ToolFailure:
        transaction = transactions.get(write_id)
        if transaction is None:
            return unknown_write_id(write_id)
        if sequence != transaction.next_sequence:
            return ToolFailure(
                code="chunk_out_of_order",
                message=(
                    f"out-of-order chunk for {write_id}; "
                    f"expected sequence {transaction.next_sequence}, received {sequence}"
                ),
                retryable=True,
                recovery_hint=(
                    f"Send the chunk with sequence {transaction.next_sequence} next. "
                    "Chunks already accepted are kept; this one was not written."
                ),
                details={
                    "write_id": write_id,
                    "expected_sequence": transaction.next_sequence,
                    "received_sequence": sequence,
                },
            )
        if len(content) > chunk_char_limit:
            return ToolFailure(
                code="chunk_too_large",
                message=(
                    f"Chunk has {len(content)} characters; hard limit is "
                    f"{chunk_char_limit}"
                ),
                retryable=True,
                recovery_hint="Retry this sequence with a smaller complete chunk.",
                details={
                    "write_id": write_id,
                    "sequence": sequence,
                    "characters": len(content),
                    "limit": chunk_char_limit,
                },
            )
        encoded = content.encode("utf-8")
        expected_bytes = transaction.bytes_written + len(encoded)
        staging.write(transaction.temp_path, encoded, "ab")
        payload = staging.read(transaction.temp_path)
        if len(payload) != expected_bytes:
            actual_bytes = len(payload)
            discard_transaction(transaction, "chunk_integrity_failed")
            return ToolFailure(
                code="transaction_integrity_failed",
                message=(
                    f"Transactional write storage mismatch after sequence {sequence}: "
                    f"expected {expected_bytes} bytes, found {actual_bytes}"
                ),
                retryable=False,
                recovery_hint="Start a new file transaction; the damaged temporary data was discarded.",
                partial=True,
                details={
                    "write_id": write_id,
                    "sequence": sequence,
                    "expected_bytes": expected_bytes,
                    "actual_bytes": actual_bytes,
                },
            )
        transaction.next_sequence += 1
        transaction.chars += len(content)
        transaction.bytes_written = expected_bytes
        transaction.running_sha256 = hashlib.sha256(payload).hexdigest()
        persist_transaction(transaction)
        chunk_sha256 = hashlib.sha256(encoded).hexdigest()
        audit_transaction(
            "chunk",
            transaction,
            sequence=sequence,
            chunk_sha256=chunk_sha256,
        )
        return json.dumps({
            "write_id": write_id,
            "accepted_sequence": sequence,
            "next_sequence": transaction.next_sequence,
            "chars": transaction.chars,
            "bytes": transaction.bytes_written,
            "chunk_sha256": chunk_sha256,
            "running_sha256": transaction.running_sha256,
            "status": "open",
        }, ensure_ascii=False)

    def _validated_transaction(transaction: FileWriteTransaction, expected_sha256: str) -> tuple[bytes, str, str] | ToolFailure:
        write_id = transaction.write_id
        try:
            current_target = access._candidate(transaction.requested_path)
        except (OSError, ValueError) as exc:
            return ToolFailure(
                code="transaction_target_unavailable",
                message=f"Could not re-resolve transaction target: {exc}",
                retryable=True,
                recovery_hint=(
                    "The target was not modified and the transaction is still open. "
                    "Commit again once the path is reachable, or abort it."
                ),
                details={"write_id": write_id, "path": str(transaction.target)},
            )
        if os.path.normcase(str(current_target)) != os.path.normcase(str(transaction.target)):
            return ToolFailure(
                code="transaction_target_changed",
                message=(
                    "Transaction target changed after approval; "
                    f"was {transaction.target}, now {current_target}"
                ),
                retryable=False,
                recovery_hint=(
                    "The target was not modified. Abort this transaction and begin a new "
                    "one for the intended path."
                ),
                details={
                    "write_id": write_id,
                    "path": str(transaction.target),
                    "current_path": str(current_target),
                },
            )

        payload = staging.read(transaction.temp_path)
        actual_bytes = len(payload)
        if actual_bytes != transaction.bytes_written:
            return ToolFailure(
                code="transaction_integrity_failed",
                message=(
                    f"Transactional write byte count mismatch for {write_id}: "
                    f"accepted {transaction.bytes_written} bytes, found {actual_bytes}"
                ),
                retryable=False,
                recovery_hint="Abort this transaction and start a new one; the target was not modified.",
                partial=True,
                details={
                    "write_id": write_id,
                    "accepted_bytes": transaction.bytes_written,
                    "actual_bytes": actual_bytes,
                    "accepted_chunks": transaction.next_sequence,
                },
            )
        digest = hashlib.sha256(payload).hexdigest()
        if digest != transaction.running_sha256:
            return ToolFailure(
                code="transaction_integrity_failed",
                message=(
                    f"Transactional write running hash mismatch for {write_id}: "
                    f"accepted {transaction.running_sha256}, found {digest}"
                ),
                retryable=False,
                recovery_hint="Abort this transaction and start a new one; the target was not modified.",
                partial=True,
                details={
                    "write_id": write_id,
                    "accepted_sha256": transaction.running_sha256,
                    "actual_sha256": digest,
                    "accepted_chunks": transaction.next_sequence,
                },
            )
        if transaction.expected_size is not None and len(payload) != transaction.expected_size:
            return ToolFailure(
                code="transaction_size_mismatch",
                message=(
                    f"Transactional write size mismatch for {write_id}: expected "
                    f"{transaction.expected_size} UTF-8 bytes, found {len(payload)}"
                ),
                retryable=True,
                recovery_hint=(
                    "expected_size is optional. Abort and restart without it, or provide "
                    "the exact final UTF-8 byte count."
                ),
                details={
                    "write_id": write_id,
                    "expected_bytes": transaction.expected_size,
                    "actual_bytes": len(payload),
                },
            )
        normalized_expected = expected_sha256.strip().lower()
        if normalized_expected and digest != normalized_expected:
            return ToolFailure(
                code="transaction_hash_mismatch",
                message=(
                    f"Transactional write SHA-256 mismatch for {write_id}: "
                    f"expected {normalized_expected}, found {digest}"
                ),
                retryable=True,
                recovery_hint="Abort and restart with the intended complete content.",
                details={
                    "write_id": write_id,
                    "expected_sha256": normalized_expected,
                    "actual_sha256": digest,
                },
            )
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            return ToolFailure(
                code="transaction_integrity_failed",
                message=f"Transactional write is not valid UTF-8: {exc}",
                retryable=False,
                recovery_hint="Abort this transaction and restart with valid UTF-8 text.",
                partial=True,
                details={"write_id": write_id},
            )
        target = transaction.target
        if target.exists() and not transaction.overwrite:
            return ToolFailure(
                code="target_exists",
                message=f"Target already exists and overwrite is false: {target}",
                retryable=False,
                recovery_hint=(
                    "The file appeared after this transaction began and was not modified. "
                    "Abort this transaction, then begin a new one with overwrite=true or "
                    "another path."
                ),
                details={"write_id": write_id, "path": str(target)},
            )
        return payload, digest, text

    async def _commit_file_write(
        write_id: str,
        expected_sha256: str = "",
        _task_id: str = "",
    ) -> str | ToolFailure:
        transaction = transactions.get(write_id)
        if transaction is None:
            return unknown_write_id(write_id)
        validated = _validated_transaction(transaction, expected_sha256)
        if isinstance(validated, ToolFailure):
            return validated
        payload, digest, text = validated
        target = transaction.target
        prepared = check_dispatch([transaction.requested_path])
        if prepared and transaction_version(transaction) != prepared.transaction_version:
            raise ValueError("Approved transaction version changed")
        previous_text = ""
        previous_bytes = b""
        target_existed = target.exists()
        existing_mode = stat.S_IMODE(target.stat().st_mode) if target_existed else None
        if target_existed:
            previous_bytes = target.read_bytes()
            previous_text = previous_bytes.decode("utf-8", errors="replace")

        if not prepared:
            target.parent.mkdir(parents=True, exist_ok=True)
        checkpoint = _capture_checkpoint(
            [target], operation="commit_file_write", task_id=_task_id
        )
        checkpoint_id = ""
        sibling_temp: Path | None = None
        try:
            if prepared:
                checked_publish(prepared, [(target, payload, existing_mode)])
            else:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=target.parent,
                    prefix=f".{target.name}.agent-commit-",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    sibling_temp = Path(handle.name)
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                if existing_mode is not None:
                    sibling_temp.chmod(existing_mode)
                if (target.exists() != target_existed or (target_existed and (
                        target.read_bytes() != previous_bytes
                        or stat.S_IMODE(target.stat().st_mode) != existing_mode))):
                    return ToolFailure(
                        code="file_changed",
                        message=f"File changed while preparing the commit: {target}",
                        retryable=True,
                        recovery_hint="Read the current file before committing this transaction again.",
                        details={"write_id": write_id, "path": str(target)},
                    )
                os.replace(sibling_temp, target)
                sibling_temp = None
            checkpoint_id = _finalize_checkpoint(checkpoint, {target: digest})
        except Exception as exc:
            return ToolFailure(
                code="transaction_commit_failed",
                message=f"Could not commit file transaction: {exc}",
                retryable=True,
                recovery_hint=(
                    "The target was not replaced and the transaction is still open. "
                    "Check the target directory, then commit again or abort it."
                ),
                details={"write_id": write_id, "path": str(target)},
            )
        finally:
            if sibling_temp is not None:
                try:
                    sibling_temp.unlink(missing_ok=True)
                except OSError:
                    pass

        # Publication is final even if the staging directory disappears during cleanup.
        transactions.pop(write_id, None)
        try:
            staging.remove(transaction.temp_path)
            staging.remove(transaction.manifest_path)
            audit_transaction("committed", transaction, sha256=digest)
        except (OSError, ValueError):
            logger.warning("Committed file transaction %s; staging cleanup is pending", write_id)
        previous_lines = previous_text.splitlines()
        current_lines = text.splitlines()
        additions = 0
        deletions = 0
        matcher = difflib.SequenceMatcher(a=previous_lines, b=current_lines, autojunk=False)
        for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
            if tag in {"replace", "delete"}:
                deletions += old_end - old_start
            if tag in {"replace", "insert"}:
                additions += new_end - new_start
        return json.dumps({
            "write_id": write_id,
            "path": str(target),
            "bytes": len(payload),
            "chars": len(text),
            "lines": len(text.splitlines()),
            "sha256": digest,
            "chunks": transaction.next_sequence,
            "artifact_ref": str(target),
            "diff": {
                "kind": "overwrite" if target_existed else "create",
                "additions": additions,
                "deletions": deletions,
            },
            "status": "committed",
            "checkpoint_id": checkpoint_id,
        }, ensure_ascii=False)

    async def _abort_file_write(write_id: str) -> str | ToolFailure:
        transaction = transactions.pop(write_id, None)
        if transaction is None:
            return unknown_write_id(write_id)
        staging.remove(transaction.temp_path)
        staging.remove(transaction.manifest_path)
        audit_transaction("aborted", transaction, reason="tool_call")
        return json.dumps({
            "write_id": write_id,
            "path": str(transaction.target),
            "status": "aborted",
        }, ensure_ascii=False)

    def cleanup_session_transactions(session_id: str, reason: str) -> None:
        for transaction in list(transactions.values()):
            discard_transaction(transaction, f"session_end:{session_id}:{reason}")

    registry.hooks.on_session_end(cleanup_session_transactions)

    async def _apply_patch(
        patch: str,
        dry_run: bool = False,
        _task_id: str = "",
    ) -> str | ToolFailure:
        try:
            operations = parse_patch(patch)
            prepared = None if dry_run else check_dispatch([operation.path for operation in operations])
            def publish_patch(items):
                assert prepared is not None
                checked_publish(prepared, [(i["target"], i["payload"], i["before_mode"]) for i in items])
            checkpoint = None if dry_run else _capture_checkpoint(
                [resolve_write(operation.path) for operation in operations],
                operation="apply_patch",
                task_id=_task_id,
            )
            result = apply_file_patch(
                patch,
                resolve_write,
                dry_run=dry_run, publish_checked=publish_patch if prepared else None,
            )
            if checkpoint is not None:
                payload = json.loads(result)
                applied = {Path(r["path"]): r["after_sha256"] for r in payload.get("results", [])}
                if checkpoint_id := _finalize_checkpoint(checkpoint, applied):
                    payload["checkpoint_id"] = checkpoint_id
                    result = json.dumps(payload, ensure_ascii=False)
            return result
        except PatchError as exc:
            return patch_failure(exc, dry_run)

    def patch_failure(exc: PatchError, dry_run: bool) -> ToolFailure:
        if isinstance(exc, PatchFormatError):
            recovery_hint = (
                "Correct the patch text and resend it; no file was changed. The first "
                "line is *** Begin Patch and the last is *** End Patch, with no "
                "indentation or code fence. Each file has one *** Update File:, "
                "*** Add File: or *** Delete File: section. In an Update File section "
                "every hunk starts with an @@ line and needs at least one context or "
                "removed line; each hunk line starts with +, - or one space, and a "
                "blank context line is a single space. Add File lines start with +."
            )
        else:
            recovery_hint = (
                f"Use paths relative to workspace root {access.workspace}; then read the "
                "current target region and retry one smaller, complete patch with enough "
                "unique context."
            )
        return ToolFailure(
            code="patch_precondition_failed",
            message=(
                f"Patch was not applied: {exc}. "
                f"Workspace root: {access.workspace}"
            ),
            retryable=True,
            recovery_hint=recovery_hint,
            details={
                "dry_run": dry_run,
                "workspace_root": str(access.workspace),
                "paths": "workspace-relative",
            },
        )

    def display_target(requested: str, path: Path) -> str:
        from agent.channels.approval_display import visible_approval_text
        physical = visible_approval_text(str(path))
        return physical if requested == str(path) else f"{visible_approval_text(requested)} → {physical}"

    def current_settings():
        return safety_keys(installation_paths(*registry.safety_config_paths))

    def classify(path: str, target: Path, settings) -> str | None:
        logical = access._requested_candidate(path)
        kind = protected_kind(logical, target, settings)
        if kind is None and is_git_metadata(logical, target):
            return "protected_instruction_file"
        return kind

    def transaction_version(transaction: FileWriteTransaction) -> tuple:
        return (transaction.write_id, transaction.next_sequence, transaction.bytes_written,
                transaction.running_sha256, transaction.expected_size, transaction.overwrite)

    def patch_targets(args):
        try:
            return [(op.path, False) for op in parse_patch(args.get("patch", ""))]
        except PatchError:
            return []  # Malformed patches cannot dispatch.

    def transaction_targets(args):
        tx = transactions.get(args.get("write_id", ""))
        return [(tx.requested_path, False), (str(tx.target), False)] if tx is not None else []

    def restore_targets(args):
        restore = checkpoints.prepare_restore(args.get("checkpoint_id", ""))
        return [(str(entry.get("requested") or target), False) for target, entry, _ in restore.files]

    def check_dispatch(paths: list[str]) -> PreparedWrite | None:
        for requested in paths:
            approval_policy.path_boundary(access._raw_candidate(requested))
        prepared = active_write.get()
        current = {path: access._candidate(path) for path in paths}
        if prepared and prepared.paths != current:
            raise ValueError("Approval target changed while waiting")
        settings = current_settings()
        kinds = {path: classify(path, target, settings) for path, target in current.items()}
        if prepared and prepared.approved:
            if prepared.consumed or kinds != prepared.kinds:
                raise ValueError("File approval expired or the protected configuration changed")
            return prepared
        if any(kinds.values()):
            raise ValueError("This protected write requires fresh approval")
        return None

    def checked_publish(prepared: PreparedWrite, updates: list[tuple[Path, bytes | None, int | None]]) -> None:
        if (not prepared.approved or prepared.consumed or
                updates != [(c.target.path, c.content, c.mode) for c in prepared.changes]):
            raise ValueError("Approved targets, bytes or mode changed; request a fresh approval")
        prepared.consumed = True
        publish(prepared.changes, access._candidate)

    def describe_change(change: Change, kind: str | None) -> str:
        file = change.target
        file.verify(access._candidate)
        line = f"{change.operation} {display_target(file.requested, file.path)}"
        if not file.path.is_relative_to(access.workspace):
            line += "（工作区外）"
        if change.content is None:
            return line
        digest = hashlib.sha256(change.content).hexdigest()
        line += f" · {len(change.content)} B · SHA-256 {digest}"
        if not kind:
            return line
        try:
            text = change.content.decode("utf-8")
        except UnicodeDecodeError:
            return line + " · 二进制内容"
        sensitive = kind == "astra_safety_settings" or any(
            p.suffix.casefold() == ".json" for p in (file.raw_path, file.path)
        )
        warning = render_hidden_unicode_preview(text, file_bom=True, sensitive=sensitive)
        if warning:
            line += f" · {warning}"
        if not sensitive:
            # Report where the edit lands, including a change late in a large
            # file. Free-form instructions may contain credentials of any shape.
            original = file.path.read_bytes() if file.before else b""
            if file.before and hashlib.sha256(original).hexdigest() != file.before.digest:
                raise ValueError(f"Approved source changed: {file.path}")
            old = original.splitlines()
            new = change.content.splitlines()
            first = next((i for i, (a, b) in enumerate(zip_longest(old, new), 1) if a != b), None)
            if first is not None:
                line += f" · 第 {first} 行起有变更（{len(old)} → {len(new)} 行）"
                # A key or private-block header can live on a different line from its value.
                if sensitive_approval_text(original.decode("utf-8", errors="replace")) or sensitive_approval_text(text):
                    return line + " · 〔敏感内容已隐去〕"
                for sign, lines in (("−", old), ("+", new)):
                    if first <= len(lines):
                        line += f" · {sign} {guarded_excerpt(lines[first - 1].decode('utf-8', errors='replace'))}"
        return line

    def plan_write(tool: str, args: dict) -> tuple[PreparedWrite, dict | None]:
        command = str(args.get("command") or "")
        patch = []
        restore: RestorePlan | None = None
        tx = None
        if tool == "apply_patch":
            try:
                patch = parse_patch(args["patch"])
            except PatchError:
                return PreparedWrite({}), None  # Normal entry point owns patch errors.
            operands = [(op.path, op.kind) for op in patch]
        elif tool == "checkpoint_restore":
            restore = checkpoints.prepare_restore(args["checkpoint_id"])
            operands = [(str(entry.get("requested") or entry["path"]), "restore" if data is not None else "delete")
                        for _, entry, data in restore.files]
        elif tool == "commit_file_write":
            tx = transactions.get(args["write_id"])
            if tx is None:
                return PreparedWrite({}), None
            operands = [(tx.requested_path, "commit")]
        elif tool == "str_replace_editor" and command == "view":
            return PreparedWrite({}), None
        else:
            operands = [(args["path"], command or tool)]
        paths = {path: access._candidate(path) for path, _ in operands}
        settings = current_settings()
        kinds = {path: classify(path, target, settings) for path, target in paths.items()}
        prepared = PreparedWrite(paths, kinds=kinds, manifest_version=restore.manifest_sha256 if restore else "")
        if not any(kinds.values()):
            return prepared, None
        if tool == "apply_patch" and args.get("dry_run"):
            prepared.private_preview = True
            return prepared, None
        if tool == "begin_file_write":
            path, _ = operands[0]
            resource = access.permission_request(path, write=True, operation="begin_file_write")
            if resource is None:
                return prepared, None
            prepared.prepare_only = True
            summary = f"准备分块写入 · {display_target(path, paths[path])} · 仅建立暂存，提交时另行确认完整内容"
            return prepared, {**resource, "kind": "protected_instruction_file", "guard_summary": summary,
                              "approval_summary": summary, "arguments": {}}
        if len(set(paths.values())) != len(operands):
            raise ValueError("Batch contains overlapping approval targets")
        bound = {path: BoundFile.capture(path, access._raw_candidate(path), target) for path, target in paths.items()}
        changes = []
        if patch:
            try:
                by_path = plan_patch(patch, paths.__getitem__)
            except PatchError as exc:
                raise ToolPreparationError(patch_failure(exc, False)) from exc
            for item in by_path:
                op = item["operation"]
                changes.append(Change(bound[op.path], op.kind, item["payload"], item["before_mode"]))
        elif restore:
            for target, entry, data in restore.files:
                file = bound[str(entry.get("requested") or entry["path"])]
                if file.path != target:
                    raise ValueError("Checkpoint target changed")
                mode = entry.get("before_mode")
                if data is not None and mode is None:
                    mode = file.before.mode if file.before else 0o600
                changes.append(Change(file, "restore" if data is not None else "delete", data, mode))
        else:
            path, operation = operands[0]
            file = bound[path]
            mode = file.before.mode if file.before else None
            data = None
            if tx is not None:
                validated = _validated_transaction(tx, args.get("expected_sha256", ""))
                if isinstance(validated, ToolFailure):
                    raise ToolPreparationError(validated)
                data, _, _ = validated
                prepared.transaction_version = transaction_version(tx)
            elif tool == "write_file" or command == "create":
                if failure := write_precondition(file.path, args.get("overwrite", False),
                                                 args.get("expected_sha256", ""), file.before is not None):
                    raise ToolPreparationError(failure)
                data = args["content" if tool == "write_file" else "file_text"].encode("utf-8")
            elif tool == "edit_file" or command == "str_replace":
                old = args["old" if tool == "edit_file" else "old_str"]
                new = args.get("new" if tool == "edit_file" else "new_str") or ""
                result = _plan_edit(file.path, old, new, args.get("expected_sha256", ""))
                if isinstance(result, ToolFailure):
                    # Preflight can read sensitive files. Keep nearby source text local.
                    raise ToolPreparationError(ToolFailure(
                        result.code, f"Cannot prepare edit for {file.path}: {result.code}", result.retryable,
                        result.recovery_hint, details={"path": str(file.path)},
                    ))
                data = result.encoded
            elif command == "insert":
                data = _plan_insert(file.path, args["insert_line"], args["new_str"]).encoded
            else:
                raise ValueError("Unknown protected file operation")
            changes.append(Change(file, operation, data, mode))
        prepared.changes = tuple(changes)
        lines = [describe_change(change, kinds[change.target.requested]) for change in changes]
        if tx is not None:
            lines.append(f"write_id {tx.write_id} · {tx.next_sequence} 块")
        summary = "\n".join(lines)
        if len(summary) > 24000:
            raise ValueError("Approval details exceed the display limit; split the batch")
        return prepared, {
            "kind": "protected_instruction_file", "approval_title": "确认受保护文件操作",
            "guard_summary": summary, "approval_summary": summary, "reason": "本次操作涉及持久指令或安全配置",
            "_review_floor": "astra_safety_settings" if "astra_safety_settings" in kinds.values() else "protected_instruction_file",
            "target": str(changes[0].target.path), "targets": [str(c.target.path) for c in changes],
            "outside_workspace": any(not target.is_relative_to(access.workspace) for target in paths.values()),
            "operation": tool, "access": "write", "arguments": {},
        }

    def manual_write_check(tool: str):
        async def check(args: dict):
            async with asyncio.timeout(30):
                prepared, request = await asyncio.to_thread(plan_write, tool, args)
            if prepared.private_preview and isinstance(args, PermissionArguments):
                args.display_arguments = {"dry_run": True, "paths": [
                    display_target(path, target) for path, target in prepared.paths.items()]}
            args["__file_plan_token"] = active_write.set(prepared)
            return request
        return check

    def finish_write(args: dict) -> None:
        if (token := args.pop("__file_plan_token", None)) is not None:
            prepared = active_write.get()
            if prepared:
                prepared.approved = False
            active_write.reset(token)

    async def _checkpoint_list(limit: int = 20) -> str:
        return json.dumps(checkpoints.list(limit), ensure_ascii=False)

    async def _checkpoint_restore(checkpoint_id: str, _task_id: str = "") -> str:
        pending = None
        applied: dict[Path, str] = {}

        def check_manifest(plan: RestorePlan) -> bool:
            nonlocal pending
            checked = active_write.get()
            if checked and checked.manifest_version != plan.manifest_sha256:
                raise ValueError("Checkpoint manifest changed after preflight")
            items = plan.files
            prepared = check_dispatch([str(entry.get("requested") or entry["path"]) for _, entry, _ in items])
            # Both ordinary and approved restores publish from this validated
            # plan. Capture before publication, then finalize only on success.
            pending = _capture_checkpoint([target for target, _, _ in items],
                                          operation="checkpoint_restore", task_id=_task_id)
            if pending is not None and (len(pending.files) != len(items) or
                                        any(data is not None and len(data) > checkpoints.max_file_bytes
                                            for _, _, data in items)):
                # A smaller current quota must not turn a batch into a partial undo.
                pending = None
            applied.update((target, entry.get("before_sha256", "")) for target, entry, _ in items)
            if not prepared:
                return False
            changes = []
            for target, entry, data in items:
                mode = entry.get("before_mode")
                if data is not None and mode is None:
                    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o600
                changes.append((target, data, mode))
            checked_publish(prepared, changes)
            return True
        result = checkpoints.restore(checkpoint_id, publish_checked=check_manifest)
        result["undo_checkpoint_id"] = _finalize_checkpoint(pending, applied)
        return json.dumps(result, ensure_ascii=False)

    registry.register(ToolDef(
        name="read_file",
        description=(
            "Read a UTF-8 regular file with bounded memory. A read returns up to limit lines "
            f"(default {read_file_limits()[2]}) starting at line offset, or fewer when the page "
            "size cap is reached. A result that is not the whole file begins with a "
            "[File metadata: {...}] line: truncated=true means more of the file remains after "
            "this page, and next_offset is the offset to pass for the next page. Use "
            "byte_offset only when line_truncated=true, which means one line was too long and "
            "was cut: byte_offset=next_byte_offset continues inside that line. "
            "Set include_metadata=true when a stable SHA-256 is needed."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path"},
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Zero-based starting line; pass a previous next_offset to read the next page",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "description": (
                        f"Maximum lines to return (default {read_file_limits()[2]}); "
                        "it also applies to byte_offset reads"
                    ),
                },
                "byte_offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": (
                        "Byte position from a previous next_byte_offset, for continuing a line "
                        "that was cut (line_truncated=true). The read continues from there for "
                        "up to limit lines, so limit=1 stops at the end of that line; line "
                        "numbers are not reported. Cannot be combined with non-zero offset"
                    ),
                },
                "include_metadata": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Always include the metadata line and add the file's SHA-256. "
                        "total_lines is then counted for any file; otherwise it may be null "
                        "for a file larger than "
                        f"{read_file_count_lines_max_bytes // (1024 * 1024)} MiB"
                    ),
                },
                **approval_justification_schema(),
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        private_read_check=private_read,
        fn=_read_file, risk="read", group="files", sandboxed=False, ptc_observation=True,
        permission_check=permission_check("Read file", write=False),
        permission_grant=permission_grant,
        approval_justification=True,
    ))
    registry.register(ToolDef(
        name="stat_file",
        description=(
            "Read fresh file verification metadata without returning the whole file: "
            "UTF-8 byte size, SHA-256, mtime, line count, and a small first/last-line preview."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path"},
                "preview_lines": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 20,
                    "default": 3,
                    "description": "Number of first and last lines to include",
                },
                **approval_justification_schema(),
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        private_read_check=private_read,
        fn=_stat_file,
        ptc_observation=True,
        risk="read",
        group="files",
        sandboxed=False,
        permission_check=permission_check("Inspect file metadata", write=False),
        permission_grant=permission_grant,
        approval_justification=True,
    ))
    registry.register(ToolDef(
        name="write_file",
        description=(
            "Create a new UTF-8 text file atomically. Do not use this to modify an existing file: "
            "use edit_file for one exact replacement or apply_patch for multi-hunk changes. "
            "A rare explicit whole-file overwrite requires overwrite=true and the SHA-256 returned "
            "by read_file(include_metadata=true)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path"},
                "content": {
                    "type": "string",
                    "description": "Complete content for the new file",
                },
                "overwrite": {
                    "type": "boolean",
                    "default": False,
                    "description": "Explicitly allow replacing an existing file",
                },
                "expected_sha256": {
                    "type": "string",
                    "description": "Required current file SHA-256 when overwrite=true",
                },
                **approval_justification_schema(),
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        fn=_write_file, risk="write", group="files", sandboxed=False,
        manual_approval_check=manual_write_check("write_file"),
        permission_finalizer=finish_write,
        postcondition=_verify_write_file,
        permission_check=permission_check("Write file", write=True),
        permission_grant=permission_grant,
        approval_justification=True,
    ))
    registry.register(ToolDef(
        name="begin_file_write",
        description=(
            "Begin a transactional UTF-8 file write. Returns a write_id; "
            "the target is not modified until commit_file_write succeeds."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Final file path"},
                "overwrite": {"type": "boolean", "default": False},
                "expected_size": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Optional expected final UTF-8 byte count",
                },
            },
            "required": ["path"],
        },
        fn=_begin_file_write,
        manual_approval_check=manual_write_check("begin_file_write"),
        permission_finalizer=finish_write,
        risk="write",
        group="files",
        sandboxed=False,
        permission_check=permission_check("Begin transactional file write", write=True),
        permission_grant=permission_grant,
        postcondition=_verify_no_error,
        expose_by_default=False,
    ))
    registry.register(ToolDef(
        name="write_file_chunk",
        description=(
            "Append one ordered chunk to an open file transaction. "
            f"Sequence starts at 0; each chunk is at most {chunk_char_limit} characters."
        ),
        parameters={
            "type": "object",
            "properties": {
                "write_id": {"type": "string"},
                "sequence": {"type": "integer", "minimum": 0},
                "content": {"type": "string", "maxLength": chunk_char_limit},
            },
            "required": ["write_id", "sequence", "content"],
        },
        policy_targets=transaction_targets,
        fn=_write_file_chunk,
        risk="write",
        group="files",
        sandboxed=False,
        postcondition=_verify_no_error,
        expose_by_default=False,
    ))
    registry.register(ToolDef(
        name="commit_file_write",
        description=(
            "Validate and atomically commit an open file transaction. "
            "An optional SHA-256 protects against missing or altered chunks."
        ),
        parameters={
            "type": "object",
            "properties": {
                "write_id": {"type": "string"},
                "expected_sha256": {"type": "string"},
            },
            "required": ["write_id"],
        },
        policy_targets=transaction_targets,
        fn=_commit_file_write,
        permission_check=lambda args: None,
        permission_grant=permission_grant,
        manual_approval_check=manual_write_check("commit_file_write"),
        permission_finalizer=finish_write,
        risk="write",
        group="files",
        sandboxed=False,
        postcondition=_verify_no_error,
        expose_by_default=False,
    ))
    registry.register(ToolDef(
        name="abort_file_write",
        description="Abort an open file transaction and remove its temporary data.",
        parameters={
            "type": "object",
            "properties": {"write_id": {"type": "string"}},
            "required": ["write_id"],
        },
        policy_targets=transaction_targets,
        fn=_abort_file_write,
        risk="write",
        group="files",
        sandboxed=False,
        postcondition=_verify_no_error,
        expose_by_default=False,
    ))
    registry.register(ToolDef(
        name="search_files",
        description=(
            "Search an allowed host directory using a glob pattern. Common dependency, "
            "runtime-state, cache, and build directories are skipped by default; an explicit "
            "search rooted inside one of those directories still works. Returns one path per "
            "line, relative to the workspace root (absolute outside it), ready to pass to the "
            "other file tools; at most 100 paths are listed."
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern"},
                "path": {"type": "string", "description": "Search directory"},
                "include_ignored": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include dependency, runtime-state, cache, and build directories, including .sandbox_* files and directories.",
                },
                **approval_justification_schema(),
            },
            "required": ["pattern"],
        },
        private_read_check=private_read,
        fn=_search_files, risk="read", group="files", sandboxed=False, ptc_observation=True,
        permission_check=permission_check("Search directory", write=False),
        permission_grant=permission_grant,
        approval_justification=True,
    ))
    registry.register(ToolDef(
        name="search_text",
        description=(
            "Search file contents with a regex pattern inside an allowed directory. "
            "The regex is applied to each line separately, so it cannot match across lines. "
            "Files larger than 1 MiB and binary files (a NUL byte in the first 8 KiB) are "
            "skipped. Common dependency, runtime-state, cache, and build directories are skipped "
            "by default. Use *glob* to filter files (e.g. \"*.py\" or \"src/**/*.py\") and "
            "*max_results* to cap matches. Returns path:line: text for each hit; paths are "
            "relative to the workspace root (absolute outside it), ready to pass to read_file."
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regex pattern to search for in file contents; applied per line"},
                "path": {"type": "string", "description": "Search directory (default: workspace root)", "default": "."},
                "glob": {
                    "type": "string",
                    "description": (
                        "File filter. Without '/' it is matched against the file name at any "
                        "depth (e.g. \"*.py\"); with '/' it is matched against the path relative "
                        "to the search directory, where '**/' spans directories "
                        "(e.g. \"src/**/*.py\")"
                    ),
                    "default": "*",
                },
                "max_results": {"type": "integer", "description": "Maximum total matches (default: 50)", "default": 50, "minimum": 1, "maximum": 200},
                "include_ignored": {"type": "boolean", "description": "Include all ignored dependency, runtime-state, cache, and build paths, including .sandbox_*.", "default": False},
                **approval_justification_schema(),
            },
            "required": ["pattern"],
        },
        private_read_check=private_read,
        fn=_search_text, risk="read", group="files", sandboxed=False, ptc_observation=True,
        permission_check=permission_check("Search file contents", write=False),
        permission_grant=permission_grant,
        approval_justification=True,
    ))
    registry.register(ToolDef(
        name="edit_file",
        description=(
            "Atomically replace one exact string occurrence in an existing UTF-8 file. "
            "Prefer this over write_file for focused edits; it rejects stale or ambiguous matches."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path"},
                "old": {"type": "string", "description": "Exact string to replace"},
                "new": {"type": "string", "description": "Replacement string"},
                "expected_sha256": {
                    "type": "string",
                    "description": "Optional SHA-256 of the file read before editing",
                },
                **approval_justification_schema(),
            },
            "required": ["path", "old", "new"],
        },
        fn=_edit_file, risk="write", group="files", sandboxed=False,
        manual_approval_check=manual_write_check("edit_file"),
        permission_finalizer=finish_write,
        permission_check=permission_check("Edit file", write=True),
        permission_grant=permission_grant,
        postcondition=_verify_no_error,
        approval_justification=True,
    ))
    registry.register(ToolDef(
        name="str_replace_editor",
        description=(
            "DSH-compatible editor for viewing, creating, and editing files. "
            "Commands are view, create, str_replace, and insert. View output includes "
            "line numbers; str_replace requires one exact, unique old_str match. "
            "Paths may be workspace-relative or use the /workspace form."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "enum": ["view", "create", "str_replace", "insert"],
                    "description": (
                        "The command to run: view, create, str_replace, or insert."
                    ),
                },
                "path": {
                    "type": "string",
                    "description": "File or directory path; /workspace is accepted.",
                },
                "file_text": {
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                    "description": "Required for create; omit or use null for other commands.",
                },
                "insert_line": {
                    "anyOf": [{"type": "integer"}, {"type": "null"}],
                    "description": (
                        "Required for insert: new_str is inserted after this line number, "
                        "as numbered by view; 0 inserts at the top of the file. "
                        "Omit or use null for other commands."
                    ),
                },
                "new_str": {
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                    "description": "Replacement or inserted text; omit or use null when unused.",
                },
                "old_str": {
                    "anyOf": [{"type": "string"}, {"type": "null"}],
                    "description": "Required for str_replace; omit or use null for other commands.",
                },
                "view_range": {
                    "anyOf": [{
                        "type": "array",
                        "items": {"type": "integer"},
                    }, {"type": "null"}],
                    "description": (
                        "Optional one-based [start, end] range for view; use -1 as end "
                        "to continue through the end of the file."
                    ),
                },
            },
            "required": ["command", "path"],
            "additionalProperties": False,
        },
        private_read_check=lambda args: args.get("command") == "view" and private_read(args),
        fn=_str_replace_editor,
        manual_approval_check=manual_write_check("str_replace_editor"),
        permission_finalizer=finish_write,
        risk="write",
        group="minimal",
        sandboxed=False,
        permission_check=_minimal_editor_permission_check,
        permission_grant=permission_grant,
        expose_by_default=False,
    ))
    registry.register(ToolDef(
        name="apply_patch",
        description=(
            "Apply a validated multi-file patch. "
            f"Every path must be relative to workspace root {access.workspace}; absolute "
            "paths and '..' are rejected. Prefer this for existing code instead of resending "
            "whole files.\n\n"
            "Format (not standard unified diff):\n"
            "The first line is `*** Begin Patch` and the last line is `*** End Patch`. "
            "Write every line of the patch without extra indentation.\n"
            "Each file has one section that starts with a directive line (these replace the "
            "unified-diff ---/+++ headers):\n"
            "`*** Update File: <relpath>` modifies an existing file with hunks\n"
            "`*** Add File: <relpath>` creates a new file; every content line is prefixed with +\n"
            "`*** Delete File: <relpath>` removes a file; no content lines\n"
            "\n"
            "Each hunk starts with a line beginning with @@. Line numbers after @@ are "
            "ignored: a hunk is located by its context and removed lines, which together "
            "must match exactly one place in the file. Hunk line prefixes: + (add), "
            "- (remove), one space (context); a blank context line is a single space.\n"
            "Do not include --- a/ or +++ b/ unified-diff headers.\n"
            "\n"
            "Example:\n"
            "*** Begin Patch\n"
            "*** Update File: src/main.py\n"
            "@@\n"
            " def hello():\n"
            "-    print(\"old\")\n"
            "+    print(\"new\")\n"
            "+    print(\"extra\")\n"
            "*** End Patch"
        ),
        parameters={
            "type": "object",
            "properties": {
                "patch": {
                    "type": "string",
                    "description": (
                        "Complete patch text, from the line *** Begin Patch to the line "
                        "*** End Patch.\n"
                        f"Paths are relative to {access.workspace}\n"
                        "\n"
                        "Directives:\n"
                        "*** Update File: <relpath>, then hunks (each starts with @@; no ---/+++ headers)\n"
                        "*** Add File: <relpath>, then lines prefixed with +\n"
                        "*** Delete File: <relpath>, no content needed\n"
                        "\n"
                        "See the tool description for a full example."
                    ),
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "Validate and summarize without changing files",
                },
                **approval_justification_schema(),
            },
            "required": ["patch"],
        },
        policy_targets=patch_targets,
        fn=_apply_patch,
        manual_approval_check=manual_write_check("apply_patch"),
        permission_finalizer=finish_write,
        risk="write",
        group="files",
        sandboxed=False,
        permission_check=patch_permission_check,
        permission_grant=permission_grant,
        postcondition=_verify_no_error,
        approval_justification=True,
    ))
    registry.register(ToolDef(
        name="checkpoint_list",
        description=(
            "List recent local Agent-only file checkpoints. These are short-lived "
            "undo points separate from Git and do not include manual user edits."
        ),
        parameters={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
        },
        fn=_checkpoint_list,
        risk="read",
        group="files",
        sandboxed=False,
        expose_by_default=False,
    ))
    registry.register(ToolDef(
        name="checkpoint_restore",
        description=(
            "Restore one Agent-only checkpoint only when every affected file still "
            "matches the exact post-change hash. Refuses to overwrite later user edits. "
            "Use the returned undo_checkpoint_id, when present, to reverse the restore."
        ),
        parameters={
            "type": "object",
            "properties": {"checkpoint_id": {"type": "string"}},
            "required": ["checkpoint_id"],
            "additionalProperties": False,
        },
        policy_targets=restore_targets,
        fn=_checkpoint_restore,
        permission_check=lambda args: None,
        permission_grant=permission_grant,
        manual_approval_check=manual_write_check("checkpoint_restore"),
        permission_finalizer=finish_write,
        risk="write",
        approval="always",
        group="files",
        sandboxed=False,
        postcondition=_verify_no_error,
        expose_by_default=False,
    ))
