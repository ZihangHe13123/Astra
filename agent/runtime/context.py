"""AgentContext — 对话上下文管理"""

import asyncio
import copy
import hashlib
import inspect
import json
import logging
import math
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, TYPE_CHECKING, cast

from .idle_compaction import cache_seconds_for, model_identity
from .prompt_budget import CACHED_PREFIX_ONLY, TURN_OVERSHOOT, WORTHWHILE_GAIN, completion_safe_limit
from .session_store import SessionStore, SessionWriteConflict
from .learning_evidence import SkillEvidence
from .conversation_folder import current_folder
from .async_io import durable_io
from . import compacted_results, review_sources
from .token_estimator import estimate_value_tokens
from .utf8_text import utf8_values
from .persona import PersonaState, parse_persona_metadata, split_persona_prompt
from .prompts import get_prompt_profile, is_legacy_persona_prompt, normalize_system_prompt
from .system_prompt_projection import SystemPromptProjection
from .runtime_context_projection import (
    PlanProjection, RecentChat, RecentChatProjection, RuntimeContextProjection, StandingMemoryProjection, history_anchors,
)
from .system_suffix import split_legacy_suffix
from .time_utils import message_times_need_date_anchor, relative_date_anchor, relative_date_metadata, weekday_label

if TYPE_CHECKING:
    from .context_compressor import ContextCompressor

logger = logging.getLogger(__name__)


class SessionSaveError(OSError):
    code = "session_save_failed"
    message = "无法确认本地对话已保存。请检查磁盘空间和目录写入权限，避免重复执行已完成的操作。"


def _save_session(store: SessionStore, data: dict, append_from: int, lease: Any) -> None:
    try:
        store.save(data, append_from=append_from, lease=lease)
    except SessionWriteConflict:
        raise
    except OSError as exc:
        raise SessionSaveError(SessionSaveError.message) from exc

_NO_OVERRIDE = object()
_IDLE_HISTORY_CHANGED = "the history it was written on has changed"


def _valid_message_timestamp(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return None
    return timestamp if math.isfinite(timestamp) and timestamp > 0 else None


def _model_timestamp_marker(value: Any) -> str | None:
    timestamp = _valid_message_timestamp(value)
    if timestamp is None:
        return None
    try:
        authored_at = datetime.fromtimestamp(timestamp).astimezone()
    except (OverflowError, OSError, ValueError):
        return None
    return f"<message_time>{authored_at.isoformat(timespec='seconds')} {weekday_label(authored_at)}</message_time>"


def _timestamped_content(content: Any, marker: str | None) -> Any:
    if not marker or content in (None, ""):
        return content
    if isinstance(content, str):
        return f"{marker}\n{content}"
    if isinstance(content, list):
        return [{"type": "text", "text": marker}, *copy.deepcopy(content)]
    return content


def _usage_int(value: Any) -> int:
    """Coerce provider usage fields to non-negative integers defensively."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _strip_image_content(content) -> str | list | None:
    """Remove image_url blocks from message content, keeping text only.

    Returns the stripped content, or None if nothing meaningful remains.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if content and all(isinstance(part, dict) and part.get("type") == "text" for part in content):
            # Nothing to strip (an attached image is stored as its "[Image: name]" text). Kept as it
            # was added: joined into one text, a reloaded conversation would differ from the one its
            # snapshots were placed in and its provider's cache was written for.
            return content
        texts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                t = part.get("text", "")
                if t.strip():
                    texts.append(t)
        return "\n".join(texts) if texts else None
    return str(content)


def _strip_images_from_messages(messages: list[dict]) -> list[dict]:
    """Remove base64 image data from session messages to prevent context bloat."""
    cleaned = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "appshot_image" for p in content):
            # Durable opaque references remain canonical. Hydration is validated
            # separately and never written back to message history.
            stripped = [p for p in content if isinstance(p, dict) and p.get("type") in {"text", "appshot_image"}]
        else:
            stripped = _strip_image_content(content)
        if stripped is None:
            continue
        msg_copy = dict(msg)
        msg_copy["content"] = stripped
        cleaned.append(msg_copy)
    return cleaned


def _restore_legacy_reasoning_content(messages: list[dict]) -> list[dict]:
    """Move legacy reasoning-context messages back onto their tool-call assistant.

    Older sessions stored DeepSeek reasoning as a synthetic user message after
    the tool result. Thinking mode instead requires the original assistant
    tool-call message to carry ``reasoning_content`` on every replay.
    """
    restored: list[dict] = []
    for msg in messages:
        meta = msg.get("_meta")
        is_legacy_reasoning = (
            msg.get("role") == "user"
            and isinstance(meta, dict)
            and meta.get("type") == "reasoning_context"
        )
        if not is_legacy_reasoning:
            restored.append(msg)
            continue

        target_index = len(restored) - 1
        while target_index >= 0 and restored[target_index].get("role") == "tool":
            target_index -= 1
        target = restored[target_index] if target_index >= 0 else None
        if not (
            target
            and target.get("role") == "assistant"
            and target.get("tool_calls")
            and not target.get("reasoning_content")
        ):
            target = None
        if target is None:
            restored.append(msg)
            continue

        content = str(msg.get("content", ""))
        marker = "\n\n"
        reasoning = content.split(marker, 1)[1] if marker in content else content
        if reasoning.strip():
            target["reasoning_content"] = reasoning.strip()
        # The synthetic user message is no longer part of the conversation.

    return restored


def normalize_replay_messages(messages: list[dict], *, validate: Callable[[dict], Any] | None = None) -> tuple[list[dict], bool]:
    """Return the runtime's replay form without modifying the stored source.

    A fork must freeze this form before generation: image placeholders, retired
    sidecars and tool compatibility cleanup can change both shape and count.
    """
    migrated = _restore_legacy_reasoning_content(_strip_images_from_messages(copy.deepcopy(messages)))
    if validate is not None:
        for message in migrated:
            validate(message)
    normalized = _strip_orphan_tool_calls(migrated)
    retired_sidecar = False
    for message in normalized:
        retired_sidecar = message.pop("api_content", None) is not None or retired_sidecar
    return normalized, retired_sidecar


def _history_digest(messages: list[dict]) -> str:
    """A hash of ``messages`` as they are saved, which is how the conversation has them after a restart."""
    return hashlib.sha256(json.dumps(messages, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _minutes(seconds: float) -> str:
    return f"{max(0.0, seconds) / 60:.0f} min"


def _written_from(report: dict) -> str:
    """What a compaction's summary was written from, for its log line."""
    return "".join(f" {name}={value}" for name, value in (report.get("summary") or {}).items())


def _strip_orphan_tool_calls(messages: list[dict], *, journaled: dict | None = None) -> list[dict]:
    """Clean malformed and orphaned tool-call chains before provider replay.

    Provider APIs validate historical function arguments again. A single
    truncated JSON string can therefore make every future turn fail before
    generation starts. Preserve useful assistant prose, but remove malformed
    calls and their tool results from canonical history.
    """
    sanitized: list[dict] = []
    invalid_ids: set[str] = set()
    repaired_calls = 0
    for original in messages:
        if original.get("role") != "assistant" or not original.get("tool_calls"):
            if (
                original.get("role") == "tool"
                and str(original.get("tool_call_id") or "") in invalid_ids
            ):
                continue
            sanitized.append(original)
            continue

        # A later assistant batch can legitimately reuse these call IDs.
        invalid_ids.clear()
        valid_calls = []
        invalid_names = []
        for tc in original.get("tool_calls") or []:
            call_id = str(tc.get("id") or "") if isinstance(tc, dict) else ""
            function = tc.get("function") if isinstance(tc, dict) else None
            name = str(function.get("name") or "") if isinstance(function, dict) else ""
            arguments = function.get("arguments") if isinstance(function, dict) else None
            if call_id and name and isinstance(arguments, str):
                try:
                    valid = isinstance(json.loads(arguments), dict)
                except json.JSONDecodeError:
                    valid = False
            else:
                valid = False
            if valid:
                valid_calls.append(tc)
                continue
            if call_id:
                invalid_ids.add(call_id)
            invalid_names.append(name or "tool")

        if not invalid_names:
            sanitized.append(original)
            continue

        repaired_calls += len(invalid_names)
        msg = copy.deepcopy(original)
        if valid_calls:
            msg["tool_calls"] = valid_calls
        else:
            msg.pop("tool_calls", None)
        notice = (
            "[Session recovery: removed an incomplete "
            f"{', '.join(invalid_names)} call; it was not executed.]"
        )
        content = str(msg.get("content") or "").strip()
        msg["content"] = f"{content}\n\n{notice}" if content else notice
        sanitized.append(msg)

    if repaired_calls:
        logger.warning("session recovery removed malformed tool calls count=%s", repaired_calls)

    # Enforce the provider protocol structurally, not merely by finding the
    # same call id somewhere in history. Tool messages must be the contiguous
    # messages immediately following their assistant tool_calls message.
    result: list[dict] = []
    i = 0
    while i < len(sanitized):
        msg = sanitized[i]
        if msg.get("role") == "tool":
            # A standalone tool result is always invalid, even if a matching
            # id appeared much earlier in the session.
            i += 1
            continue

        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            tc_ids = {tc["id"] for tc in msg["tool_calls"] if "id" in tc}
            j = i + 1
            tool_messages: list[dict] = []
            while j < len(sanitized) and sanitized[j].get("role") == "tool":
                tool_messages.append(sanitized[j])
                j += 1
            found = {
                str(tool_message.get("tool_call_id") or "")
                for tool_message in tool_messages
            }
            complete = bool(tc_ids) and found == tc_ids and len(tool_messages) == len(tc_ids)
            if complete:
                result.append(msg)
                result.extend(tool_messages)
                i = j
                continue
            if msg is journaled and j == len(sanitized):
                # The task journal owns this unfinished batch. Even a repair
                # notice would change the prefix required by crash recovery.
                break
            repaired = copy.deepcopy(msg)
            repaired.pop("tool_calls", None)
            notice = "[Session recovery: removed an incomplete or cancelled tool call.]"
            content = str(repaired.get("content") or "").strip()
            repaired["content"] = f"{content}\n\n{notice}" if content else notice
            result.append(repaired)
            i = j
            continue

        result.append(msg)
        i += 1

    return result


def _estimate_value_tokens(value) -> int:
    """Cheap provider-agnostic estimate without serializing full history."""
    return estimate_value_tokens(value)


@dataclass
class AgentContext:
    system_prompt: str = ""
    persona_id: str = ""
    persona_definition_version: int = 0
    persona_state_revision: int = 0
    persona_active_mode: str = ""
    persona_relationship_context: str = ""
    persona_affect: str = ""
    messages: list[dict] = field(default_factory=list)
    # Retained for constructor/session compatibility only. Compression is
    # token-budget driven; long tool-heavy conversations must not compact just
    # because they contain many small protocol messages.
    _review_returns: review_sources.ReturnIndex = field(default_factory=review_sources.ReturnIndex, init=False, repr=False, compare=False)
    max_messages: int = 500
    max_prompt_tokens: int = 100_000
    show_reasoning: bool = True
    # Some isolated profiles deliberately have no compaction service at all.
    # Keep that boundary explicit: ``compressor is None`` alone is not enough,
    # because the deterministic and legacy fallback layers can still rewrite
    # the message history before they consult the service.
    compaction_enabled: bool = True
    compressor: "ContextCompressor | None" = field(default=None, init=False, repr=False)
    compaction_observer: Callable[[dict], None] | None = field(default=None, init=False, repr=False)
    _last_compaction_report: dict | None = field(default=None, init=False, repr=False)
    # The size the last compaction of the current turn left (``compaction_threshold``).
    _compacted_to: int | None = field(default=None, init=False, repr=False)
    # Resolves a tool name to its risk tier ("read"/"network"/"write"/"execute"/
    # "secret") for the deterministic compaction layers. None treats every tool
    # as read. Installed by the owning agent, which knows the tool registry.
    tool_risk_provider: Callable[[str], str] | None = field(default=None, init=False, repr=False)
    tool_request_local_provider: Callable[[str], bool] | None = field(default=None, init=False, repr=False)
    # Trailing completed tool steps to preserve during deterministic
    # compaction (active tool chains must never be collapsed mid-flight).
    compact_keep_recent: int = 4
    _session_path: str = ""
    enforce_session_ownership: bool = False
    _session_lease: Any = field(default=None, init=False, repr=False)

    # Token 统计（跨会话持久化）
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_cache_hit_tokens: int = 0
    total_cache_miss_tokens: int = 0
    last_prompt_tokens: int = 0  # 最近一次请求的 prompt 大小（用于上下文百分比显示）
    _session_store: SessionStore | None = field(default=None, init=False, repr=False)
    # Detached admission previews still render references for the head they are sizing.
    _session_branch_id: str = field(default="main", init=False, repr=False)
    _pending_tool_archives: dict[str, dict] = field(default_factory=dict, init=False, repr=False)
    _journaled_assistant: dict | None = field(default=None, init=False, repr=False, compare=False)
    _saved_message_count: int = field(default=0, init=False, repr=False)
    _edit_revision: int = field(default=0, init=False, repr=False)
    _save_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _message_token_costs: list[int] = field(default_factory=list, init=False, repr=False)
    _system_token_cost: int = field(default=0, init=False, repr=False)
    _tools_token_cost: int = 0
    _stable_system_suffix: str = field(default="", init=False, repr=False)
    # How to talk on the channel this conversation belongs to (WeChat's chat style), sent after the guidance
    # suffix. Its owner, the channel router, sets it on each chat context it builds; it is never saved.
    _channel_style: str = field(default="", init=False, repr=False)
    _system_prompt_migration: dict = field(default_factory=dict, init=False, repr=False)
    guidance_snapshot: dict = field(default_factory=dict, init=False, repr=False)
    workspace: str = field(default="", init=False, repr=False)
    skill_evidence: SkillEvidence = field(default_factory=SkillEvidence, init=False, repr=False, compare=False)
    system_projection: SystemPromptProjection = field(default_factory=SystemPromptProjection, init=False, repr=False)
    runtime_projection: RuntimeContextProjection = field(default_factory=RuntimeContextProjection, init=False, repr=False)
    # Core memory, sent once and again only when it changes (not inside every turn snapshot).
    memory_projection: StandingMemoryProjection = field(default_factory=StandingMemoryProjection, init=False, repr=False)
    plan_projection: PlanProjection = field(default_factory=PlanProjection, init=False, repr=False)
    # An excerpt of the owner's other conversation (runtime/followups/recent.py), resent when something new was said there.
    recent_projection: RecentChatProjection = field(default_factory=RecentChatProjection, init=False, repr=False)
    # The last request sent for this conversation, as the provider received it, so a
    # compaction summary can replay it and reuse its cached prefix (see summary_replay).
    _sent_request: dict | None = field(default=None, init=False, repr=False)
    # A summary written while the conversation sat idle (agent/runtime/idle_compaction.py), kept beside
    # the history until the next turn uses or drops it; when that summary request read the cache; and
    # which history its last attempt was made for. All three are this process's own.
    _idle_summary: dict | None = field(default=None, init=False, repr=False)
    cache_touched_at: float | None = field(default=None, init=False, repr=False)
    _idle_attempt: tuple | None = field(default=None, init=False, repr=False)
    # The id of the last idle summary kept, which every log line about it names.
    kept_idle_summary_id: str | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.max_prompt_tokens == 100_000:
            # This is a token budget, not a limit on the serialized request size.
            # 显式传值优先于环境，免得把评估回放/隔离 profile 的预算悄悄改掉。
            # See specs/llm-request-byte-budget.md for the unresolved byte-budget proposal.
            override = os.getenv("CONTEXT_MAX_PROMPT_TOKENS", "").strip()
            if override.isdigit() and int(override) > 0:
                self.max_prompt_tokens = int(override)
        if self.messages:
            self.messages = utf8_values(self.messages)
            self._review_returns = review_sources.ReturnIndex(self.messages)
        self._system_token_cost = _estimate_value_tokens(self.effective_system_prompt)

    @property
    def session_path(self) -> str:
        return self._session_path

    def tool_batch_checkpoint(self) -> dict:
        """Keep interim saves at the task's last complete history until results arrive."""
        self._journaled_assistant = self.messages[-1]
        return {"assistant": self._journaled_assistant, "saved_prefix": self.saved_prefix()}

    def saved_prefix(self) -> dict:
        """Identify the committed history, excluding any pending assistant call."""
        from .session_identity import session_key
        prefix = self.messages[:self._saved_message_count]
        return {
            "session": session_key(self.session_path), "branch": self.branch_id,
            "count": len(prefix), "last": _history_digest(prefix[-1:]),
            # An earlier edit can leave the tail and the count unchanged.
            "history": _history_digest(prefix),
        }

    @property
    def has_unsaved_messages(self) -> bool:
        return self._saved_message_count != len(self.messages)

    @property
    def branch_id(self) -> str:
        return self._session_branch_id

    def matches_saved_head(self, path: Path) -> bool:
        return self._session_store is not None and self._session_store.matches_saved_head(path)

    @property
    def session_write_conflicted(self) -> bool:
        return self._session_store is not None and self._session_store.write_conflicted

    @property
    def session_scope(self) -> str:
        if self._session_store is not None:
            return self._session_store.session_scope
        # Detached admission previews still size the selected branch's memory.
        if self._session_path:
            from .conversation_branches import branch_scope
            return branch_scope(self._session_path, self.branch_id)
        return "default"

    @property
    def total_tokens(self) -> int:
        return self.total_prompt_tokens + self.total_completion_tokens

    def set_session(self, path: str, *, branch_id: str | None = None):
        if self.enforce_session_ownership:
            from agent.ui.session_ownership import claim_session
            lease = claim_session(path)
        else:
            lease = None
        # Resolve the selected head only after another writer can no longer change it.
        store = SessionStore(path, branch_id=branch_id)
        self._sent_request = None
        self._forget_idle_summary()
        self._system_prompt_migration = {}
        self.guidance_snapshot = {}
        self.workspace = ""
        self.skill_evidence = SkillEvidence()
        self.system_projection.reset()
        self.runtime_projection.reset()
        self.memory_projection.reset()
        self.plan_projection.reset()
        self.recent_projection.reset()
        self._review_returns = review_sources.ReturnIndex(self.messages)
        self._session_path = path
        self._session_lease = lease
        self._session_store = store
        self._session_branch_id = store.branch_id
        self._pending_tool_archives = {}
        self._journaled_assistant = None
        self._saved_message_count = 0
        if self.compressor is not None:
            self.compressor.reset()

    def follow_session_rename(self, path: str) -> None:
        """Rebind the active writer only. The saved history and applied guidance haven't changed."""
        from agent.ui.session_ownership import claim_session

        if self._session_store is None:
            raise ValueError("No active session to rename")
        lease = claim_session(path) if self.enforce_session_ownership else None
        store = self._session_store.after_rename(path)
        self._session_store = store
        self._session_path = path
        self._session_lease = lease

    def set_system_prompt(self, prompt: str):
        self.system_prompt = prompt
        self.persona_id = ""
        self.persona_definition_version = 0
        self.persona_state_revision = 0
        self.persona_active_mode = ""
        self.persona_relationship_context = ""
        self.persona_affect = ""
        self._system_token_cost = _estimate_value_tokens(self.effective_system_prompt)

    @property
    def effective_system_prompt(self) -> str:
        prompt = self.system_prompt
        if self._stable_system_suffix:
            parts = split_persona_prompt(prompt)
            if parts is None:
                prompt = f"{prompt}\n\n{self._stable_system_suffix}".strip()
            else:
                head, tail = parts
                prompt = f"{head}\n\n{self._stable_system_suffix}\n\n{tail}".strip()
        if self._channel_style:
            prompt = f"{prompt}\n\n{self._channel_style}".strip()
        return prompt

    def set_channel_style(self, style: str):
        """Set how to talk on this conversation's channel, sent after the guidance suffix.

        Guidance rebuilds only its own suffix, so applying, refreshing or resetting it keeps the style.
        """
        self._channel_style = str(style or "").strip()
        self._system_token_cost = _estimate_value_tokens(self.effective_system_prompt)

    def set_stable_system_suffix(self, suffix: str):
        """Set deterministic capability guidance kept outside session state.

        The suffix is reconstructed from installed capabilities on startup, so
        legacy generated tails can be retired without losing custom prompt text.
        """
        self._stable_system_suffix = str(suffix or "").strip()
        self._migrate_system_suffix()
        self._system_token_cost = _estimate_value_tokens(self.effective_system_prompt)

    def _migrate_system_suffix(self) -> None:
        base, catalogs, projects = split_legacy_suffix(self.system_prompt, self._stable_system_suffix)
        if not (catalogs or projects):
            return
        # Audit-only reversible backup: persisted atomically with the new base,
        # never included in provider messages or token accounting.
        migration = dict(self._system_prompt_migration)
        migration.setdefault("version", 1)
        migration.setdefault("original_system_prompt", self.system_prompt)
        for key, count in (("skill_catalogs", catalogs), ("project_blocks", projects)):
            migration[key] = int(migration.get(key, 0)) + count
        self._system_prompt_migration = migration
        self.system_prompt = base
        self.system_projection.reset()
        logger.info("Retired legacy system suffix: %s catalogs, %s project blocks", catalogs, projects)
        if "<available-skills>" in base or "## Project guidance:" in base:
            logger.warning("Unrecognized legacy prompt blocks retained; original prompt backed up")

    def set_persona(self, state: PersonaState, prompt: str):
        """Set an assembled persona prompt and persist its identity separately."""
        self.system_prompt = prompt
        self.persona_id = state.persona_id
        self.persona_definition_version = state.definition_version
        self.persona_state_revision = state.state_revision
        self.persona_active_mode = state.active_mode
        self.persona_relationship_context = state.relationship_context
        self.persona_affect = state.affect
        self._system_token_cost = _estimate_value_tokens(self.effective_system_prompt)

    def set_tools_token_cost(self, cost: int):
        self._tools_token_cost = cost

    def add_usage(self, usage: dict | None):
        """累加一次 LLM 调用的 token 用量"""
        if not usage:
            return
        pt = _usage_int(usage.get("prompt_tokens", 0))
        ct = _usage_int(usage.get("completion_tokens", 0))
        cache_hit = _usage_int(usage.get("prompt_cache_hit_tokens", 0))
        cache_miss = _usage_int(usage.get("prompt_cache_miss_tokens", 0))
        self.total_prompt_tokens += pt
        self.total_completion_tokens += ct
        self.total_cache_hit_tokens += cache_hit
        self.total_cache_miss_tokens += cache_miss
        self.last_prompt_tokens = _usage_int(usage.get("last_prompt_tokens", pt))
        if self._sent_request is not None:
            # The size the provider reported for the request just sent, which a repeat of it has.
            self._sent_request["tokens"] = self.last_prompt_tokens

    def append_diagnostic(self, event: dict) -> str:
        """Write audit-only data without adding it to model-visible history."""
        if not self._session_path or not self._session_store:
            return ""
        return str(self._session_store.append_diagnostic(event))

    def append_raw_tool_call(self, event: dict) -> str:
        """Archive a model-invisible call after its argument persistence policy.

        The caller supplies safe arguments; this archive is a durable sink too.
        """
        if not self._session_path or not self._session_store:
            return ""
        return str(self._session_store.append_raw_tool_call(event))

    def append_context_index_feedback(self, event: dict) -> str:
        """Persist Context Index feedback outside model-visible history."""
        if not self._session_store:
            return ""
        return str(self._session_store.append_context_index_feedback(event))

    def record_session_start(self) -> None:
        if self._session_store is not None:
            self._session_store.begin()

    def record_session_end(self, reason: str) -> None:
        if self._session_store is not None:
            self._session_store.record_end(reason)

    def append_approval_audit(self, event: dict) -> str:
        if not self._session_store:
            return ""
        return str(self._session_store.append_approval_audit(event))

    def save(self, *, allow_empty: bool = False):
        """Persist the session.

        ``allow_empty`` lets a deliberate wipe (isolated-session undo/retry)
        clear the stored history instead of being skipped.
        """
        data = self._prepare_save(allow_empty=allow_empty)
        if data is None or self._session_store is None:
            return
        prefix = self._matching_prefix(data["messages"])
        _save_session(self._session_store, data, min(prefix, self._saved_message_count), self._session_lease)
        self._forget_saved_archives(data)
        self._saved_message_count = prefix

    async def save_async(self, *, allow_empty: bool = False) -> None:
        """Snapshot on the owning loop; only immutable snapshot I/O is threaded."""
        async with self._save_lock:
            data = self._prepare_save(allow_empty=allow_empty)
            store = self._session_store
            if data is None or store is None:
                return
            snapshot = copy.deepcopy(data)
            append_from = min(self._matching_prefix(data["messages"]), self._saved_message_count)
            edit_revision = self._edit_revision
            lease = self._session_lease
            saved = False

            def write() -> None:
                nonlocal saved
                _save_session(store, snapshot, append_from, lease)
                saved = True

            try:
                await durable_io(write)
            finally:
                # durable_io drains cancellation, so this flag is settled.
                if saved and self._session_store is store:
                    # A compaction may have replaced the history during I/O.
                    # Compare its live entries with the original projection,
                    # and keep any shorter cursor set by an in-place edit.
                    if self._edit_revision == edit_revision:
                        self._saved_message_count = self._matching_prefix(data["messages"])
                    self._forget_saved_archives(snapshot)

    def _forget_saved_archives(self, data: dict) -> None:
        for identity in data.get("_pending_tool_archives", {}):
            self._pending_tool_archives.pop(identity, None)

    def _matching_prefix(self, projected: list[dict]) -> int:
        # Recovery keeps the original objects for intact messages. A temporary
        # replacement for an in-flight call must be rewritten once its results arrive.
        for index, (live, saved) in enumerate(zip(self.messages, projected)):
            if live is not saved:
                return index
        return min(len(self.messages), len(projected))

    def _prepare_save(self, *, allow_empty: bool) -> dict | None:
        if not self._session_path or not self._session_store:
            return None
        if not self.messages and not allow_empty:
            return None
        # A display setting can be saved while a tool batch is still running.
        # Repair only the storage projection, leaving the live batch intact.
        clean = _strip_orphan_tool_calls(self.messages, journaled=self._journaled_assistant)
        if len(clean) == len(self.messages):
            self._journaled_assistant = None
        for i, message in enumerate(clean):
            if "api_content" in message:
                clean[i] = {k: v for k, v in message.items() if k != "api_content"}
        if not self.workspace:
            self.workspace = current_folder()
        data = {
            "workspace": self.workspace,
            "skill_evidence": list(self.skill_evidence.receipts),
            "system_prompt": self.system_prompt,
            "system_prompt_migration": self._system_prompt_migration,
            "system_prompt_projection": self.system_projection.state,
            "runtime_context_projection": self.runtime_projection.state,
            "standing_memory_projection": self.memory_projection.state,
            "plan_projection": self.plan_projection.state,
            "recent_chat_projection": self.recent_projection.state,
            "persona_id": self.persona_id,
            "persona_definition_version": self.persona_definition_version,
            "persona_state_revision": self.persona_state_revision,
            "persona_state": {
                "active_mode": self.persona_active_mode,
                "relationship_context": self.persona_relationship_context,
                "affect": self.persona_affect,
            },
            "messages": clean,
            "show_reasoning": self.show_reasoning,
            "total_prompt_tokens": self.total_prompt_tokens,
            "total_completion_tokens": self.total_completion_tokens,
            "total_cache_hit_tokens": self.total_cache_hit_tokens,
            "total_cache_miss_tokens": self.total_cache_miss_tokens,
            "last_prompt_tokens": self.last_prompt_tokens,
            # Always written, so a header without one replaces an older snapshot's.
            "idle_summary": self._idle_summary_state(),
        }
        if self.guidance_snapshot:
            data["guidance_snapshot"] = copy.deepcopy(self.guidance_snapshot)
        if self._pending_tool_archives:
            data["_pending_tool_archives"] = self._pending_tool_archives.copy()
        return data

    def save_history_prefix(self, messages: list[dict]) -> "AgentContext":
        """Save an edited prefix on this head and return its context for adoption."""
        candidate = copy.copy(self)
        candidate.messages = copy.deepcopy(messages)
        candidate._review_returns = review_sources.ReturnIndex(candidate.messages)
        candidate._saved_message_count = 0
        candidate._pending_tool_archives = self._pending_tool_archives.copy()
        candidate.system_projection = SystemPromptProjection()
        candidate.runtime_projection = RuntimeContextProjection()
        candidate.memory_projection = StandingMemoryProjection()
        candidate.plan_projection = PlanProjection()
        candidate.recent_projection = RecentChatProjection()
        candidate._sent_request = None
        candidate._forget_idle_summary()
        candidate.kept_idle_summary_id = None
        candidate._last_compaction_report = None
        candidate._compacted_to = None
        candidate.last_prompt_tokens = 0
        candidate._rebuild_token_cache()
        try:
            candidate.save(allow_empty=True)
        except OSError:
            # A late snapshot error can follow a committed journal replacement.
            store = candidate._session_store
            if (store is None or store.write_conflicted
                    or store.load(readonly=True, allow_partial=False).get("messages") != candidate.messages):
                raise
            store.observe_staged_load()
            candidate._saved_message_count = len(candidate.messages)
        if self._idle_summary is not None:
            logger.info("idle compaction: summary %s dropped: %s", self._idle_summary["id"], _IDLE_HISTORY_CHANGED)
        return candidate

    def stage_session(self, path: str, *, branch_id: str | None = None, require_new: bool = False):
        """Load a candidate without resetting the active session on bad media."""
        candidate = copy.copy(self)
        candidate.system_projection = copy.deepcopy(self.system_projection)
        candidate.runtime_projection = copy.deepcopy(self.runtime_projection)
        candidate.memory_projection = copy.deepcopy(self.memory_projection)
        candidate.plan_projection = copy.deepcopy(self.plan_projection)
        candidate.recent_projection = copy.deepcopy(self.recent_projection)
        candidate.messages = []
        candidate._message_token_costs = []
        candidate.compressor = None  # never reset the live compressor in preview
        candidate.set_session(path, branch_id=branch_id)
        candidate.reset()
        assert candidate._session_store is not None  # initialized by set_session
        if candidate._session_store.exists:
            if require_new:
                raise FileExistsError("The new session already exists. Try resetting again.")
            if not candidate.load(readonly=True):
                raise OSError("session_load_failed")
            candidate._session_store.observe_staged_load()
        candidate.compressor = self.compressor
        return candidate

    def adopt_session(self, candidate):
        """Called after the agent resets its per-session runtime state."""
        self.__dict__.update(candidate.__dict__)

    def load(self, *, readonly: bool = False) -> bool:
        if not self._session_path:
            return False
        if not self._session_store:
            self._session_store = SessionStore(self._session_path)
            self._session_branch_id = self._session_store.branch_id
        if not self._session_store.exists:
            return False
        try:
            data = self._session_store.load(readonly=readonly)
            # Verify media before changing any live prompt/persona/history state.
            raw = data.get("messages", [])
            from .appshot_media import hydrate_content
            normalized, retired_sidecar = normalize_replay_messages(
                raw, validate=lambda message: hydrate_content(message.get("content"), self.session_path))
            self.system_projection = SystemPromptProjection(data.get("system_prompt_projection"))
            self.runtime_projection = RuntimeContextProjection(data.get("runtime_context_projection"))
            self.memory_projection = StandingMemoryProjection(data.get("standing_memory_projection"))
            self.plan_projection = PlanProjection(data.get("plan_projection"))
            self.recent_projection = RecentChatProjection(data.get("recent_chat_projection"))
            guidance = data.get("guidance_snapshot")
            self.guidance_snapshot = copy.deepcopy(guidance) if isinstance(guidance, dict) else {}
            value = data.get("workspace")
            self.workspace = value if isinstance(value, str) else ""
            self.skill_evidence = SkillEvidence.restore(data.get("skill_evidence"))
            migration = data.get("system_prompt_migration")
            self._system_prompt_migration = dict(migration) if isinstance(migration, dict) else {}
            loaded_prompt = data.get("system_prompt")
            if isinstance(loaded_prompt, str) and loaded_prompt.strip():
                persona_id = data.get("persona_id") if isinstance(data.get("persona_id"), str) else ""
                persona_version = data.get("persona_definition_version", 0)
                state_revision = data.get("persona_state_revision", 0)
                if not isinstance(persona_version, int):
                    persona_version = 0
                if not isinstance(state_revision, int) or state_revision < 0:
                    state_revision = 0
                raw_state = data.get("persona_state")
                raw_state = raw_state if isinstance(raw_state, dict) else {}

                def state_text(key: str) -> str:
                    value = raw_state.get(key)
                    return value if isinstance(value, str) else ""

                active_mode = state_text("active_mode")
                relationship_context = state_text("relationship_context")
                affect = state_text("affect")
                # Migrate before persona normalization: that may rebuild the
                # base itself, but cannot be allowed to hide a contaminated
                # persisted projection or discard the original backup.
                self.system_prompt = loaded_prompt
                self._migrate_system_suffix()
                retiring_persona = is_legacy_persona_prompt(self.system_prompt, persona_id or None)
                if retiring_persona:
                    active_mode = relationship_context = affect = ""
                self.system_prompt = normalize_system_prompt(
                    self.system_prompt,
                    persona_id=persona_id or None,
                    persona_version=persona_version,
                    state_revision=state_revision,
                    active_mode=active_mode,
                    relationship_context=relationship_context,
                    affect=affect,
                )
                if self.system_prompt != loaded_prompt:
                    # Do not retain a retired persona or core body through a
                    # previously saved projection head.
                    self.system_projection.reset()
                metadata = parse_persona_metadata(self.system_prompt)
                self.persona_id = metadata.persona_id if metadata else ""
                self.persona_definition_version = metadata.definition_version if metadata else 0
                self.persona_state_revision = metadata.state_revision if metadata else 0
                if metadata:
                    profile = get_prompt_profile(metadata.persona_id)
                    self.persona_active_mode = active_mode or profile.active_mode
                    self.persona_relationship_context = relationship_context
                    self.persona_affect = affect
                else:
                    self.persona_active_mode = ""
                    self.persona_relationship_context = ""
                    self.persona_affect = ""
                self._system_token_cost = _estimate_value_tokens(self.effective_system_prompt)
            self.messages = normalized
            self._review_returns = review_sources.ReturnIndex(normalized)
            self._pending_tool_archives = {}
            self._journaled_assistant = None
            self._rebuild_token_cache()
            self.show_reasoning = data.get("show_reasoning", True)
            self.total_prompt_tokens = data.get("total_prompt_tokens", 0)
            self.total_completion_tokens = data.get("total_completion_tokens", 0)
            self.total_cache_hit_tokens = data.get("total_cache_hit_tokens", 0)
            self.total_cache_miss_tokens = data.get("total_cache_miss_tokens", 0)
            self.last_prompt_tokens = 0  # 加载后重置，让 estimate_prompt_tokens 走实际计算
            # Force one replace event on the next save so legacy dynamic
            # memory sidecars are removed from durable session history too.
            self._saved_message_count = 0 if retired_sidecar else len(self.messages)
            self._restore_idle_summary(data.get("idle_summary"))
            return True
        except KeyError:
            return False

    def add_user(self, content: Any, *, provenance: str = "", skill_source: bool = True):
        message = {"role": "user", "content": content}
        if message_times_need_date_anchor():
            # Persist only date/offset, never injected prose in the user's
            # text. Reconstruct the same provider-only anchor on later turns
            # and restore; a transient anchor would invalidate cached history.
            message["relative_date"] = relative_date_metadata()
        if provenance:
            message["provenance"] = provenance
        self._append_message(message)
        if skill_source:
            self.skill_evidence = self.skill_evidence.append(self.workspace or current_folder(), self.messages)

    def replace_message_content(self, index: int, content: Any):
        if index < 0 or index >= len(self.messages):
            return
        self.messages[index]["content"] = utf8_values(content)
        self._edit_revision += 1
        self._saved_message_count = min(self._saved_message_count, index)
        # The sidecar is byte-exact for the old content. Replaying it after a
        # rewrite would silently resurrect content the caller intentionally
        # replaced (for example stripped image data).
        self.messages[index].pop("api_content", None)
        self._ensure_token_cache()
        self._message_token_costs[index] = self._message_cost(self.messages[index])

    def remove_last_message(self, *, role: str | None = None) -> dict | None:
        """Drop the trailing message, optionally only when it has this role.

        Returns the removed message, or None when nothing matched. Callers
        persist separately (see save); the removal is remembered until then,
        so a message appended in its place is saved as a rewrite of history,
        not mistaken for one already stored.
        """
        if not self.messages:
            return None
        if role is not None and self.messages[-1].get("role") != role:
            return None
        removed = self.messages.pop()
        if len(self._message_token_costs) == len(self.messages) + 1:
            self._message_token_costs.pop()
        self._edit_revision += 1
        self._saved_message_count = min(self._saved_message_count, len(self.messages))
        return removed

    def add_assistant(self, content: str, tool_calls: list | None = None):
        msg: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        self._append_message(msg)

    def add_assistant_raw(self, msg: dict):
        self._append_message(msg)

    def add_tool(self, tool_call_id: str, content: str, *, review_source: review_sources.Dispatch | None = None):
        message = {"role": "tool", "tool_call_id": tool_call_id, "content": content}
        self._append_message(message)
        fact = None
        if (review_source and review_source.context is self and review_source.call_id == tool_call_id
                and review_source.scope == (self.session_path, self.branch_id)):
            fact = review_source.fact
        self._review_returns.note(self.messages[-1], fact)
        self.skill_evidence = self.skill_evidence.append(self.workspace or current_folder(), self.messages)

    def _append_message(self, msg: dict):
        msg = utf8_values(msg)
        if msg.get("role") in {"user", "assistant"}:
            msg["timestamp"] = _valid_message_timestamp(msg.get("timestamp")) or time.time()
        self.messages.append(msg)
        self._message_token_costs.append(self._message_cost(msg))

    def _message_cost(self, msg: dict) -> int:
        return _estimate_value_tokens(self._provider_message(msg))

    def _provider_message(self, stored: dict, content_override: Any = _NO_OVERRIDE) -> dict:
        model_message = copy.deepcopy(stored)
        timestamp = model_message.pop("timestamp", None)
        date_metadata = model_message.pop("relative_date", None)
        # Old sessions may contain the retired memory-injection sidecar.
        # Never replay it: current user and assistant messages are canonical.
        model_message.pop("api_content", None)
        model_message.pop("provenance", None)
        model_message.pop("display_command", None)
        model_message.pop("_tool_disclosures", None)
        model_message.pop("_tool_receipt", None)
        model_message.pop("_outside_content", None)
        model_message.pop("_plan_receipt", None)
        # Sessions from 2026-11-13 recorded when an idle summary request had read the cache.
        model_message.pop("cache_read_at", None)
        if content_override is not _NO_OVERRIDE:
            model_message["content"] = utf8_values(copy.deepcopy(content_override))
        from .appshot_media import hydrate_content
        model_message["content"] = hydrate_content(model_message.get("content"), self.session_path)
        compacted_results.project(model_message, self.branch_id)
        if model_message.get("role") == "user":
            marker = _model_timestamp_marker(timestamp)
            model_message["content"] = _timestamped_content(
                model_message.get("content"), marker
            )
            if date_metadata is not None:
                anchor = relative_date_anchor(date_metadata)
                if anchor:
                    model_message["content"] = _timestamped_content(model_message.get("content"), anchor + "\n")
        return model_message

    def _rebuild_token_cache(self):
        self._message_token_costs = [self._message_cost(msg) for msg in self.messages]

    def _ensure_token_cache(self):
        if len(self._message_token_costs) != len(self.messages):
            self._rebuild_token_cache()

    def get_prompt(
        self,
        content_overrides: dict[int, Any] | None = None,
        *,
        runtime_context: str | None = None,
        include_runtime_context: bool = True,
        standing_memory: str | None = None,
        working_plan: dict | None = None,
        recent_chat: RecentChat | None = None,
    ) -> list[dict]:
        """Build provider context with optional non-canonical message content.

        Overrides are applied only to the returned deep copy. The canonical
        message list remains safe for checkpoints and session persistence.
        Work-mode runtime context is recorded separately: None replays existing
        snapshots, an empty string clears current state, and unchanged text is
        deduplicated. Restricted interaction modes can exclude this projection.
        """
        result = []
        effective_system = self.effective_system_prompt
        if effective_system:
            result.append({"role": "system", "content": effective_system})
        inserts = self._projection_inserts(
            runtime_context, standing_memory, working_plan, recent_chat) if include_runtime_context else {}
        result.extend(inserts.get(0, []))
        for index, stored in enumerate(self.messages):
            override = _NO_OVERRIDE
            if content_overrides is not None and index in content_overrides:
                override = content_overrides[index]
            message = self._provider_message(stored, override)
            result.append(message)
            result.extend(inserts.get(index + 1, []))
        return result

    def _projection_inserts(
        self, runtime_context: str | None = None, standing_memory: str | None = None, working_plan: dict | None = None,
        recent_chat: RecentChat | None = None,
    ) -> dict[int, list[dict]]:
        """Share history hashes across independent provider-only snapshot streams."""
        anchors = history_anchors(self.messages) if self.messages else {}
        memory = self.memory_projection.project(self.messages, standing_memory, anchors=anchors)
        latest, excerpt = recent_chat if recent_chat is not None else (0, None)
        recent = self.recent_projection.project(self.messages, excerpt, anchors=anchors, latest=latest)
        turn = self.runtime_projection.project(self.messages, runtime_context, anchors=anchors)
        missing = self.plan_projection.missing(self.messages, working_plan)
        plan = self.plan_projection.project(self.messages, missing, anchors=anchors)
        return {after: [*memory.get(after, []), *recent.get(after, []), *turn.get(after, []), *plan.get(after, [])]
                for after in sorted({*memory, *recent, *turn, *plan})}

    def _runtime_context_tokens(self) -> int:
        return sum(
            _estimate_value_tokens(message)
            for items in self._projection_inserts().values()
            for message in items
        )

    def _compaction_messages(self) -> list[dict]:
        """Build canonical compaction input without provider-only time markers."""
        result = []
        effective_system = self.effective_system_prompt
        if effective_system:
            result.append({"role": "system", "content": effective_system})
        for stored in self.messages:
            message = copy.deepcopy(stored)
            message.pop("api_content", None)
            result.append(message)
        return result

    def sanitize_tool_history(self) -> bool:
        """Repair tool protocol chains before persistence or provider replay."""
        cleaned = _strip_orphan_tool_calls(self.messages)
        if cleaned == self.messages:
            return False
        self._saved_message_count = min(self._saved_message_count, self._matching_prefix(cleaned))
        self._edit_revision += 1
        self.messages = cleaned
        self._rebuild_token_cache()
        return True

    def estimate_prompt_tokens(self) -> int:
        """估算 prompt token 数，用于提前压缩。

        优先用 API 返回的精确 last_prompt_tokens（来自 llama.cpp 等），
        没有则用缓存的 system+tools 固定开销 + 消息 token 估算。
        """
        if self.last_prompt_tokens > 0:
            return self.last_prompt_tokens
        self._ensure_token_cache()
        return max(1, (
            self._system_token_cost + self._tools_token_cost
            + sum(self._message_token_costs) + self._runtime_context_tokens()
        ))

    def prompt_token_breakdown(self) -> dict[str, Any]:
        """Return a cheap, model-agnostic breakdown for local diagnostics."""
        self._ensure_token_cache()
        role_tokens: dict[str, int] = {}
        role_messages: dict[str, int] = {}
        for message, cost in zip(self.messages, self._message_token_costs):
            role = str(message.get("role") or "unknown")
            role_tokens[role] = role_tokens.get(role, 0) + int(cost)
            role_messages[role] = role_messages.get(role, 0) + 1
        runtime_tokens = self._runtime_context_tokens()
        estimated_current = max(
            1,
            self._system_token_cost + self._tools_token_cost + sum(self._message_token_costs) + runtime_tokens,
        )
        return {
            "system": int(self._system_token_cost),
            "tools": int(self._tools_token_cost),
            "messages": int(sum(self._message_token_costs)),
            "runtime_context": runtime_tokens,
            "estimated_current": estimated_current,
            "last_request": int(self.last_prompt_tokens),
            "limit": int(self.max_prompt_tokens),
            "message_count": len(self.messages),
            "role_tokens": role_tokens,
            "role_messages": role_messages,
        }

    def estimate_compaction_tokens(self, *, tool_tokens: int | None = None) -> int:
        """Fresh request size. A known next tool list replaces the cached catalog cost."""
        schemas = self._tools_token_cost if tool_tokens is None else tool_tokens
        estimate = getattr(getattr(self.compressor, "llm", None), "estimate_tokens", None)
        if callable(estimate):
            return max(1, cast(Callable[[list[dict]], int], estimate)(self.get_prompt()) + schemas)
        self._ensure_token_cache()
        return max(1, (
            self._system_token_cost + schemas
            + sum(self._message_token_costs) + self._runtime_context_tokens()
        ))

    def remember_request(self, messages: list[dict], tools: list[dict], *, model: str = "") -> None:
        """Record the request just sent, and which conversation messages it was built from."""
        self._sent_request = {
            "messages": messages,
            "tools": tools,
            "count": len(self.messages),
            "last": copy.deepcopy(self.messages[-1]) if self.messages else None,
            "at": time.time(),
            "model": model,
        }

    def forget_request(self) -> None:
        """Discard the replay prefix for an oversized or single-use request."""
        self._sent_request = None

    def _forget_idle_summary(self) -> None:
        self._idle_summary = None
        self.cache_touched_at = None
        self._idle_attempt = None

    def _history_mark(self) -> tuple:
        return (self._session_path, self.branch_id, len(self.messages), id(self.messages[-1]) if self.messages else 0)

    def _last_cache_read(self) -> float | None:
        """When a request last read this conversation's cache, if one is known: one of this process,
        or the idle summary request saved with the conversation before a restart."""
        sent = self._sent_request.get("at") if self._sent_request is not None else None
        known = [moment for moment in (sent, self.cache_touched_at) if moment is not None]
        return max(known) if known else None

    def idle_summary_due(self, now: float, *, idle_after: float, cache_seconds: float, min_tokens: int,
                         min_gain: int, model: str) -> bool:
        """Whether to write this conversation's summary now, while its cache is still warm.

        The rules are in agent/runtime/idle_compaction.py: a finished turn on this ``model``, quiet
        since for ``idle_after`` but for less than ``cache_seconds``, a summary that would take off
        ``min_gain`` tokens or more, a last request of ``min_tokens`` or more (0: any), and no
        summary or attempt for this history yet.
        """
        sent = self._sent_request
        if (not self.compaction_enabled or self.compressor is None or sent is None
                or sent.get("model") != model or self._idle_summary is not None
                or self.last_prompt_tokens < min_tokens or not self.messages):
            return False
        last = self.messages[-1]
        read = self._last_cache_read()
        if last.get("role") != "assistant" or last.get("tool_calls") or read is None:
            return False
        # The summary request has to reach the provider while the cache is still there.
        if not idle_after <= now - read < cache_seconds - 30:
            return False
        mark = self._history_mark()
        if self._idle_attempt == mark or self.summary_replay() is None:
            return False
        gain = self.idle_summary_gain()
        if gain < min_gain:
            # The summary request costs a read of the whole conversation and the summary's own
            # tokens, and is wasted if the person comes back within the hour. Weighed once for this
            # history: its plan changes only when the conversation does.
            self._idle_attempt = mark
            logger.info("Idle summary not written: it would take off about %d tokens, less than %d",
                        gain, min_gain)
            return False
        return True

    def idle_summary_gain(self) -> int:
        """About how many tokens the idle summary would take off, from the plan it would be written on."""
        planned = getattr(self.compressor, "planned_gain", None)
        if planned is None:
            return 0
        try:
            return int(planned(self._compaction_messages(), self.max_prompt_tokens))
        except Exception:
            logger.warning("could not plan an idle summary", exc_info=True)
            return 0

    async def prepare_idle_summary(self, now: float) -> bool:
        """Write the summary of this conversation's older part from its cached last request; keep it aside.

        Kept only if the conversation is where it was when the summary was asked for.
        """
        mark = self._history_mark()
        self._idle_attempt = mark
        replay = self.summary_replay()
        if replay is None or self.compressor is None or self._sent_request is None:
            return False
        count, digest = len(self.messages), _history_digest(self.messages)
        # Read from the cache or not at all: the provider must not send it another way either.
        prefix_only = CACHED_PREFIX_ONLY.set(True)
        try:
            prepared = await self.compressor.prepare(self._compaction_messages(), self.max_prompt_tokens, replay)
        except asyncio.CancelledError:
            # Interrupted (a turn needed the model): a later check may try this history again.
            self._idle_attempt = None
            raise
        finally:
            CACHED_PREFIX_ONLY.reset(prefix_only)
        if prepared is None or self._history_mark() != mark:
            return False
        # When the last turn's request read the cache too: the log of what became of the summary
        # tells a cache kept by the summary request from one the turn left.
        summary_id = uuid.uuid4().hex[:8]
        self._idle_summary = {"prepared": prepared, "session": mark[:2], "count": count, "digest": digest,
                              "turn_at": self._sent_request.get("at"), "id": summary_id}
        # The summary request read the cache when it was asked for: it lasts from then.
        self.cache_touched_at = max(self.cache_touched_at or now, now)
        # Ready from here, whatever becomes of the save: a cancellation that reaches it there (a turn
        # needs the model) leaves it kept, and the next turn uses or drops it.
        self.kept_idle_summary_id = summary_id
        logger.info("idle compaction: summary %s ready (session=%s)", summary_id, self.session_scope)
        # Saved with the conversation, so a restart before the person comes back keeps it.
        await self.save_async()
        return True

    def _idle_summary_state(self) -> dict | None:
        """The idle summary as the session saves it, with the cache read the next turn counts from."""
        pending = self._idle_summary
        if pending is None:
            return None
        prepared = pending["prepared"]
        return {"summary": prepared.summary, "carried": prepared.carried, "start": prepared.start,
                "end": prepared.end, "size": prepared.size, "split": prepared.split, "count": pending["count"],
                "digest": pending["digest"], "read_at": self._last_cache_read(), "turn_at": pending.get("turn_at"),
                "id": pending["id"], "report": prepared.report}

    def _restore_idle_summary(self, state: Any) -> None:
        """An idle summary saved before a restart: the next turn applies the same rules to it."""
        if not isinstance(state, dict):
            return
        from .context_compressor import PreparedCompaction, from_conversation
        saved = state.get("report")
        counts = saved if isinstance(saved, dict) else {}  # not saved by earlier versions
        try:
            prepared = PreparedCompaction(str(state["summary"]), str(state.get("carried") or ""),
                                          int(state["start"]), int(state["end"]), int(state["size"]),
                                          from_conversation(counts.get("prompt_tokens"), counts.get("cached_tokens")),
                                          None if state.get("split") is None else int(state["split"]))
            count, digest, read_at = int(state["count"]), str(state["digest"]), float(state["read_at"])
            # Neither saved by the versions before 2026-11-17.
            turn_at = None if state.get("turn_at") is None else float(state["turn_at"])
            summary_id = str(state.get("id") or "untagged")
        except (KeyError, TypeError, ValueError):
            logger.warning("Saved idle summary not restored: it is not in the expected form")
            return
        self._idle_summary = {"prepared": prepared, "session": (self._session_path, self.branch_id),
                              "count": count, "digest": digest, "turn_at": turn_at, "id": summary_id}
        self.cache_touched_at = max(self.cache_touched_at or read_at, read_at)

    def apply_idle_summary(self, now: float, cache_seconds: float | None) -> bool:
        """At the start of a turn: use the idle summary if the cache has gone since, else drop it.

        ``cache_seconds`` is how long the current model's provider keeps a request; None (no lifetime,
        or idle compaction turned off) drops it, as does this conversation's compaction being off.
        """
        pending, self._idle_summary = self._idle_summary, None
        if pending is None:
            return False
        # Each outcome is logged, so the summaries' cost can be weighed against what they saved.
        dropped = self._idle_summary_unusable(pending, now, cache_seconds)
        if dropped or self.compressor is None:
            logger.info("idle compaction: summary %s dropped: %s", pending["id"], dropped)
            return False
        before = len(self.messages)
        tokens_before = self.estimate_compaction_tokens()
        compressed = self.compressor.apply_prepared(pending["prepared"], self._compaction_messages(),
                                                    self.max_prompt_tokens)
        if compressed is None:
            logger.info("idle compaction: summary %s dropped: the history no longer starts as it did", pending["id"])
            return False
        report: dict[str, Any] = {"tokens_before": tokens_before, "target_tokens": self.max_prompt_tokens,
                                  "method": "summary", "trigger": "idle", "dropped_steps": 0, "cleared_results": 0,
                                  "summary": dict(pending["prepared"].report)}
        self.report_compaction("started", before, details=report)
        original = self.messages
        self.messages = compressed[1:] if compressed and compressed[0].get("role") == "system" else compressed
        if self._session_store is not None:
            self._preserve_compacted_results(original)
        self._message_token_costs.clear()
        self.last_prompt_tokens = 0
        self._saved_message_count = 0
        self._sent_request = None
        # Measured on a copy: the turn's own message is still to come, and only after it are the latest
        # snapshots placed. Placed here, one that changed meanwhile would be sent beside its successor.
        report["tokens_after"] = self._compaction_preview(self.messages).estimate_compaction_tokens()
        self._last_compaction_report = dict(report)
        self.report_compaction("completed", before, details=report)
        turn_at = pending.get("turn_at")
        logger.info("idle compaction: summary %s used: %d -> %d messages, about %d -> %d tokens, last turn %s%s",
                    pending["id"], before, len(self.messages), tokens_before, report["tokens_after"],
                    "at an unknown time" if turn_at is None else _minutes(now - turn_at) + " ago", _written_from(report))
        return True

    def _idle_summary_unusable(self, pending: dict, now: float, cache_seconds: float | None) -> str:
        """Why the idle summary cannot be used by a turn starting ``now``; empty when it can."""
        if not self.compaction_enabled or self.compressor is None:
            return "compaction is off for this conversation"
        if cache_seconds is None:
            return "idle compaction is off, or this model keeps no cache for a known time"
        count = pending["count"]
        if (pending["session"] != (self._session_path, self.branch_id) or not 0 < count <= len(self.messages)
                or _history_digest(self.messages[:count]) != pending["digest"]):
            return _IDLE_HISTORY_CHANGED
        read = self._last_cache_read()
        if read is None:
            return "when the cache was last read is not known"
        if now - read >= cache_seconds:
            return ""
        # A return within the lifetime of the summary request's read but after that of the last
        # turn's found the cache only because the summary request read it.
        turn_at = pending.get("turn_at")
        if turn_at is None:
            return f"the cache is still warm (read {_minutes(now - read)} ago; when the last turn was is not known)"
        if now - turn_at >= cache_seconds:
            return (f"the cache was kept warm by the summary request (last turn {_minutes(now - turn_at)} ago, "
                    f"summary {_minutes(now - read)} ago)")
        return f"the cache is still warm from the last turn ({_minutes(now - turn_at)} ago)"

    def summary_replay(self) -> dict | None:
        """The last sent request plus what the conversation gained since, for a summary.

        A summary request that starts with the bytes of the last request reuses the
        provider's prompt cache for all of it. None when that request no longer describes
        this conversation (it was compacted, rewound, switched or never sent).
        """
        sent = self._sent_request
        if sent is None:
            return None
        count = sent["count"]
        if count > len(self.messages) or (count and self.messages[count - 1] != sent["last"]):
            return None
        added = [self._provider_message(stored) for stored in self.messages[count:]]
        limit, limited_by = self._replay_limit(sent)
        return {"messages": [*sent["messages"], *added], "tools": sent["tools"], "limit": limit, "limited_by": limited_by,
                "sent_count": len(sent["messages"]), "sent_tokens": sent.get("tokens")}

    def _replay_limit(self, sent: dict) -> tuple[int, str]:
        """The largest summary request that repeats ``sent``, the last request, and what sets that limit.

        What the model's window takes with room for its answer. Not the line at which the history
        is compacted: a conversation that reached the line is past it, so its summary would always
        be written from a transcript, which leaves out most of a long conversation. A request known
        to have left the provider's cache (its lifetime is over, or another model was chosen since)
        would be read again at the full price: repeating it stays within the line. So does one for
        a model whose window is not known.
        """
        line, llm = int(self.max_prompt_tokens), getattr(self.compressor, "llm", None)
        config = getattr(llm, "config", None)
        window = getattr(config, "context_limit", None)
        if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
            return line, "unknown_window"
        read, cached_for = self._last_cache_read(), cache_seconds_for(llm)
        if cached_for is not None and read is not None and time.time() - read >= cached_for:
            return line, "cache_gone"
        if sent.get("model") and sent["model"] != model_identity(llm):
            return line, "model_changed"
        return completion_safe_limit(window, getattr(config, "max_tokens", 0) or 0), "window"

    def reset(self):
        self._sent_request = None
        self._pending_tool_archives = {}
        self._journaled_assistant = None
        self._forget_idle_summary()
        self.guidance_snapshot = {}
        self.system_projection.reset()
        self.runtime_projection.reset()
        self.memory_projection.reset()
        self.plan_projection.reset()
        self.recent_projection.reset()
        self.messages.clear()
        self.skill_evidence = SkillEvidence()
        self._review_returns = review_sources.ReturnIndex()
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.total_cache_hit_tokens = 0
        self.total_cache_miss_tokens = 0
        self.last_prompt_tokens = 0
        self._saved_message_count = 0
        self._message_token_costs.clear()
        self._last_compaction_report = None
        self._compacted_to = None
        if self.compressor is not None:
            self.compressor.reset()
        # system + tools token costs are preserved (tied to agent config, not conversation)

    def report_compaction(self, status: str, messages_before: int, *, details: dict | None = None) -> None:
        """Report lifecycle and estimates without exposing conversation content."""
        if self.compaction_observer is not None:
            try:
                self.compaction_observer({
                    **(details or {}),
                    "type": "context_compaction", "status": status,
                    "messages_before": messages_before, "messages_after": len(self.messages),
                })
            except Exception:
                logger.warning("compaction observer failed")

    def compaction_threshold(self, *, within_turn: bool, cache_seconds: float | None,
                             window_limit: int | None, size: int | None = None) -> int:
        """The prompt size at which the next request, of ``size`` tokens, compacts the history first.

        A compaction rewrites the history, and the provider reads the request again at the uncached
        price from the first message it changed; what it takes off is then not read again, at the
        cached price, in each request after it. The first request of a turn compacts at the line
        (``max_prompt_tokens``), and so does one inside a turn whose compaction would take off a
        good part of it (``WORTHWHILE_GAIN`` of the line, by the compressor's plan). One that would
        take off little waits until the conversation is a third past the line (``TURN_OVERSHOOT``),
        within ``window_limit`` (what the model's window takes with room for its answer): a long
        turn whose history was summarized already then rewrites it once more at most, instead of
        each time it reaches the line, and the next turn compacts at the line. A provider that keeps
        a request for ``cache_seconds`` has nothing cached any more after that pause: such a request
        compacts at the line, which then costs nothing more. Without a known window there is no
        overshoot. After a compaction of this turn that left the conversation past that third (a long
        request in a small window, or nothing that could be summarized), another one at the next
        request would do no better: the next is due when the window is full.
        """
        line = max(1, int(self.max_prompt_tokens))
        if window_limit:
            line = min(line, window_limit)
        if not within_turn:
            self._compacted_to = None
            return line
        if not window_limit or window_limit <= line:
            return line
        read = self._last_cache_read()
        if cache_seconds is not None and read is not None and time.time() - read >= cache_seconds:
            return line
        ceiling = min(int(window_limit), line + int(line * TURN_OVERSHOOT))
        if self._compacted_to is not None and self._compacted_to >= ceiling:
            return int(window_limit)
        if size is not None and line <= size < ceiling and self.compaction_gain() >= int(line * WORTHWHILE_GAIN):
            return line
        return ceiling

    def compaction_gain(self) -> int:
        """About how many tokens a compaction now would take off the history (0 when unknown)."""
        planned = getattr(self.compressor, "planned_gain", None)
        if planned is None:
            return 0
        try:
            return int(planned(self._compaction_messages(), max(1, int(self.max_prompt_tokens * 0.9))))
        except Exception:
            logger.warning("could not plan a compaction", exc_info=True)
            return 0

    def _compaction_preview(self, prompt: list[dict]) -> "AgentContext":
        """Measure a proposed history without rebasing the live conversation's projections."""
        preview = copy.copy(self)
        preview._session_store = None
        preview._session_lease = None
        preview.messages = prompt[1:] if prompt and prompt[0].get("role") == "system" else prompt
        preview._message_token_costs = []
        preview.last_prompt_tokens = 0
        preview.system_projection = copy.deepcopy(self.system_projection)
        preview.runtime_projection = copy.deepcopy(self.runtime_projection)
        preview.memory_projection = copy.deepcopy(self.memory_projection)
        preview.plan_projection = copy.deepcopy(self.plan_projection)
        preview.recent_projection = copy.deepcopy(self.recent_projection)
        return preview

    async def compress_if_needed(
        self, force: bool = False, *, preserve_on_failure: bool = False,
        measure_tokens: Callable[[], int] | None = None, threshold: int | None = None,
        deterministic: bool = False, tokens_before: int | None = None,
        fallback_fits: Callable[["AgentContext"], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Compact history when needed and return the report for this attempt, if any.

        ``threshold`` is the size that triggers it (``compaction_threshold``; the line by default).
        A caller that just measured the request may pass that value as ``tokens_before`` to avoid
        another tokenizer call. Rebuilt prompts always go through ``measure_tokens`` again.
        ``fallback_fits`` can reject a lossy recovery on a detached preview.
        A conversation in use is compacted by a summary only: anything else that rewrites earlier
        messages costs a provider's cached prefix more than it saves. ``deterministic`` (a
        conversation being rebuilt to fit a budget, with nothing cached to keep) first retires
        superseded snapshots, drops completed read steps and clears old read results.
        """
        if not self.compaction_enabled:
            return
        measure = measure_tokens or self.estimate_compaction_tokens
        if tokens_before is None:
            tokens_before = measure()
        trigger = self.max_prompt_tokens if threshold is None else threshold
        if not force and max(tokens_before, self.last_prompt_tokens) < trigger:
            return
        before = len(self.messages)
        # Leave room for the next tool results instead of stopping just below
        # the trigger and immediately compacting again on the next iteration.
        target = max(1, int(self.max_prompt_tokens * (1.0 if force else 0.9)))
        report: dict[str, Any] = {
            "tokens_before": tokens_before, "target_tokens": target,
            "method": "none", "dropped_steps": 0, "cleared_results": 0,
        }
        self.report_compaction("started", before, details=report)
        outcome = "failed"
        original = list(self.messages) if self._session_store is not None else []
        try:
            changed = await self._compress_history(
                force, preserve_on_failure=preserve_on_failure,
                measure_tokens=measure, target_tokens=target, report=report, deterministic=deterministic,
                fallback_fits=fallback_fits,
            )
            if changed and original:
                self._preserve_compacted_results(original)
            outcome = "completed" if changed else "failed"
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            try:
                report["tokens_after"] = self._compacted_to = measure()
                if report["method"] != "none":
                    self.last_prompt_tokens = report["tokens_after"]
            except Exception:
                # Optional diagnostics must never mask cancellation or failure.
                logger.warning("compaction token readback failed")
            self._last_compaction_report = dict(report)
            self.report_compaction(outcome, before, details=report)
            self._log_compaction(outcome, force=force, trigger=trigger, tokens_before=tokens_before,
                                 messages_before=before, report=report)
        return report

    def _preserve_compacted_results(self, before: list[dict]) -> None:
        branch = self.branch_id
        group = compacted_results.preserve(before, self.messages, self.tool_request_local_provider or (lambda _: False),
                                           branch)
        if group:
            self._pending_tool_archives = {**self._pending_tool_archives, group["id"]: group}
        if group or compacted_results.archive_head(before, branch):
            self._message_token_costs.clear()
            self._saved_message_count = 0

    def _log_compaction(self, outcome: str, *, force: bool, trigger: int, tokens_before: int,
                        messages_before: int, report: dict) -> None:
        """One log line per compaction, with sizes only, never conversation text."""
        try:
            config = getattr(getattr(self.compressor, "llm", None), "config", None)
            logger.info(
                "context compaction %s: session=%s provider=%s trigger=%s line=%d "
                "tokens %d -> %s messages %d -> %d method=%s%s",
                outcome, self.session_scope, getattr(config, "provider", "") or "unknown",
                "forced" if force else f"over_{trigger}", self.max_prompt_tokens, tokens_before,
                report.get("tokens_after", "unknown"), messages_before, len(self.messages), report.get("method"),
                _written_from(report),
            )
        except Exception:
            # Optional diagnostics must never mask cancellation or failure.
            logger.debug("compaction log line failed", exc_info=True)

    def _retire_superseded_snapshots(self, report: dict) -> bool:
        """When no summary shortened the history: keep only the latest runtime and memory snapshots.

        Superseded snapshots stay in a conversation only so that its cached prefix stays the same.
        Retiring them rewrites the request from the first one, so it is the last resort, for a
        prompt over its threshold that no summary could shorten; it loses nothing of the
        conversation. After a summary the snapshots rebase on their own (``project``).
        """
        retired = self.runtime_projection.compact(self.messages)
        retired = self.memory_projection.compact(self.messages) or retired
        retired = self.plan_projection.compact(self.messages) or retired
        retired = self.recent_projection.compact(self.messages) or retired
        if retired:
            report["method"] = "cleanup"
        return retired

    async def _compress_history(
        self, force: bool, *, preserve_on_failure: bool,
        measure_tokens: Callable[[], int], target_tokens: int, report: dict, deterministic: bool = False,
        fallback_fits: Callable[["AgentContext"], bool] | None = None,
    ):

        # Taken before anything below rewrites older messages: the summary may then
        # still replay what was last sent, cached, with everything those cleanups drop.
        replay = self.summary_replay()
        changed = False
        if deterministic:
            # A conversation rebuilt to fit a budget has no cached prefix to keep: cheapest first,
            # retire superseded runtime snapshots, drop completed read/network tool steps
            # (side-effecting and current-turn steps stay), then clear old read tool results in
            # place. When those sufficed, skip the summary. In a conversation in use each of them
            # rewrites an earlier message for a few thousand tokens, and the provider then reads
            # everything after it again uncached, so there only the summary below rewrites it.
            changed = self.runtime_projection.compact(self.messages)
            changed = self.memory_projection.compact(self.messages) or changed
            changed = self.plan_projection.compact(self.messages) or changed
            changed = self.recent_projection.compact(self.messages) or changed
            if changed:
                report["method"] = "cleanup"
                if not force and measure_tokens() <= target_tokens:
                    return True
            from .deterministic_compact import drop_completed_steps
            from .micro_compact import micro_compact_tool_results

            risk = self.tool_risk_provider or (lambda name: "read")
            is_request_local = self.tool_request_local_provider or (lambda name: False)
            self.messages, drop_stats = drop_completed_steps(
                self.messages,
                tool_risk=risk,
                tool_request_local=is_request_local,
                keep_recent=self.compact_keep_recent,
            )
            self.messages, micro_stats = micro_compact_tool_results(self.messages, tool_risk=risk, clear_batch=1)
            report.update(dropped_steps=drop_stats.dropped_steps, cleared_results=micro_stats.cleared_results)
            history_changed = bool(drop_stats.dropped_steps or micro_stats.cleared_results)
            changed = changed or history_changed
            if history_changed:
                self._message_token_costs.clear()
                self.last_prompt_tokens = 0
                self._saved_message_count = 0
                report["method"] = "cleanup"
            if not force and measure_tokens() <= target_tokens:
                return changed

        if self.compressor is not None:
            prompt = self._compaction_messages()
            options: dict[str, Any] = {"force": force}
            if preserve_on_failure:
                options["preserve_on_failure"] = True
            if fallback_fits is not None and "fallback_fits" in inspect.signature(self.compressor.compress).parameters:
                options["fallback_fits"] = lambda proposed: fallback_fits(self._compaction_preview(proposed))
            if replay is not None and "replay" in inspect.signature(self.compressor.compress).parameters:
                options["replay"] = replay
            compressed = await self.compressor.compress(prompt, target_tokens, **options)
            if compressed is prompt:
                if preserve_on_failure and getattr(self.compressor, "summary_report", {}).get("reason") == "failed":
                    # Manual failure must also leave projected snapshots and the cached prefix intact.
                    report["summary_unavailable"] = True
                    return changed
                # Compressor declined (nothing safely compressible, or the
                # summary failed on a non-forced pass). Keep history and save
                # bookkeeping untouched; a forced retry may still act.
                return self._retire_superseded_snapshots(report) or changed
            # The compressor's head is the effective prompt (base + runtime
            # suffix). It is input context, never authority to replace the base.
            if compressed and compressed[0].get("role") == "system":
                self.messages = compressed[1:]
            else:
                self.messages = compressed
            self._message_token_costs.clear()  # invalidate cache
            self.last_prompt_tokens = 0
            self._saved_message_count = 0
            self._sent_request = None
            report["method"] = "summary"
            if written := getattr(self.compressor, "summary_report", None):
                report["summary"] = dict(written)
            return True

        if self._retire_superseded_snapshots(report):
            changed = True
            if not force and measure_tokens() <= target_tokens:
                return True
        if preserve_on_failure:
            return changed

        # ── Legacy fallback: hard truncation ──
        token_excess = max(0, measure_tokens() - target_tokens)
        self._ensure_token_cache()
        spans: list[tuple[int, int, str, int]] = []
        idx = 0
        first_user_seen = False
        while idx < len(self.messages):
            msg = self.messages[idx]

            if msg["role"] == "tool":
                idx += 1
                continue

            if msg["role"] == "assistant" and msg.get("tool_calls"):
                tc_ids = {tc["id"] for tc in msg["tool_calls"] if "id" in tc}
                j = idx + 1
                found = set()
                while j < len(self.messages) and self.messages[j]["role"] == "tool":
                    tid = self.messages[j].get("tool_call_id", "")
                    if tid in tc_ids:
                        found.add(tid)
                    j += 1
                if tc_ids and found:
                    cost = sum(self._message_token_costs[idx:j])
                    spans.append((idx, j, "tool_chain", cost))
                    idx = j
                    continue

            role = msg.get("role", "")
            if role == "user":
                priority = "first_user" if not first_user_seen else "user"
                first_user_seen = True
            elif role == "assistant":
                priority = "assistant"
            else:
                priority = "other"
            cost = self._message_token_costs[idx]
            spans.append((idx, idx + 1, priority, cost))
            idx += 1

        priority_order = {"tool_chain": 0, "assistant": 1, "other": 2, "user": 3, "first_user": 4}
        candidates = sorted(spans, key=lambda item: (priority_order[item[2]], item[0]))
        selected: list[tuple[int, int]] = []
        removed_tokens = 0
        for start, end, _priority, cost in candidates:
            selected.append((start, end))
            removed_tokens += cost
            if removed_tokens >= token_excess:
                break

        summaries = []
        for start, end in selected:
            for i in range(start, end):
                if self.messages[i].get("role") == "user":
                    content = self.messages[i].get("content", "")
                    if isinstance(content, str) and len(content.strip()) > 10:
                        summaries.append(content.strip()[:80])

        for start, end in sorted(selected, reverse=True):
            del self.messages[start:end]
            del self._message_token_costs[start:end]

        if summaries:
            text = "[上下文摘要] " + " | ".join(summaries[:6])
            summary_msg = {"role": "assistant", "content": text}
            self.messages.insert(0, summary_msg)
            self._message_token_costs.insert(0, self._message_cost(summary_msg))
        if selected:
            self._saved_message_count = 0
            report["method"] = "truncate"
        return changed or bool(selected)
