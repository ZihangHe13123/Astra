"""ReActAgent — 基于 ReAct 循环的单 Agent"""

from agent.runtime.paths import state_path

from .async_io import durable_io
from .edit_diagnostics import EditDiagnostics, current_notes, edit_scope
from .latency import ToolTiming, current_profiler, tool_phase

import asyncio
import copy
import hashlib
import json
import logging
import math
import mimetypes
import os
import re
import shlex
import sys
import time as _time
import uuid
import weakref
from contextlib import nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

from ..core.agent import AgentBase
from ..core.msg import ContentBlock, Msg
from .code_mode import (
    CODE_CONTROLS, CODE_MODE_DIRECT_TOOLS, PtcOffer, _tool_allowed, format_nested_tool_signature, offered_ptc_runtime,
    project_quickjs, ptc_language_notice, requested_ptc_runtime, uses_quickjs,
)
from .code_runtime import CodeRuntime
from .coding_contracts import append_check, new_contract
from .native_preview import begin_preview_turn, end_preview_turn
from .context import AgentContext
from .context_compressor import (
    SUMMARY_PREFIX,
    ContextCompressor,
)
from .context_open_history import (
    CONTEXT_OPEN_RECOVERY_HINT,
    has_context_open_placeholder,
    without_context_open_placeholders,
)
from .core_rules import CORE_SKILL_NAME
from .agent_team import MESSAGE_ENVELOPE_START
from .deepseek import DEEPSEEK_VISION_MODELS
from .jobs.calendar import local_timezone_name, zone
from .llm import LLMClient, LLMIdleTimeout, LLMOverallTimeout, LLMResponseError
from .provider_errors import CONTEXT_OVERFLOW
from .turn_budget import (
    TurnBudgetExceeded,
    budgeted_events,
    check_work_budget,
    current_turn_budget,
    parse_turn_budget,
)
from .turn_change_store import (
    TurnChangeStore,
    current_turn_change_store,
    session_history_evidence,
    turn_store_scope,
)
from .message_source import RUNTIME_TURN_STARTS, USER_STEERING
from .message_time import filter_message_time_events
from .metrics import runtime_metrics
from . import idle_compaction
from .git_readonly import git_worktree_prefix, prepare_git_read
from .process_env import hidden_process_creationflags, inherited_environment
from .stream_progress import stream_with_progress
from .project_instructions import ProjectInstructions, file_tool_paths, tool_paths
from .prompt_budget import completion_safe_limit, prompt_cache_seconds
from .prompts import DEFAULT_SYSTEM_PROMPT, persona_generation_overrides
from .query_profiler import PROVIDER_PHASES_KEY, QueryProfiler
from .runtime_context_projection import RecentChat
from .session_journal import SessionWriteConflict
from .skills import BUILTIN_SKILL_NAMES
from .skill_provenance import context_changes, skill_scope, skill_stamp
from .source_writes import workspace_source_writes
from .token_estimator import estimate_value_tokens
from .utf8_text import utf8_text
from .tool_execution import approval_sources
from .tool_failure import OUTPUT_LIMIT_REASONS, ToolArgumentError, ToolFailure, parse_tool_arguments, validate_tool_call
from .tools.disclosure import (
    CALL_TOOL, DISPATCH_TOOLS, SEARCH_TOOL, loaded_result, register_dispatch_tools,
    run_code_only_tool, tool_search_context,
)
from . import review_sources
from .tools.registry import ApprovalTier, ToolRegistry, approval_conversation_scope
from . import compacted_results
from .tracing import TraceContext, trace_span
from .vision_policy import VisionPreprocessPolicy

if TYPE_CHECKING:
    from .context_index.broker import ContextIndexBroker
    from .hindsight_provider import HindsightMemoryProvider
    from .learning import LearningStore
    from .memory import MemoryStore
    from .memory_retainer import MemoryRetainer
    from .memory_router import MemoryRouter
    from .skills import SkillStore
    from .task_store import TaskStore
    from .tools.delegate import DelegateMailbox
    from .vision_preprocessor import VisionPreprocessError, VisionPreprocessor

logger = logging.getLogger(__name__)


def _schema_tokens(tools: list[dict]) -> int:
    return estimate_value_tokens(tools) if tools else 0


# Set by a tool batch around each call: told when the call's tool function is
# entered, so an interrupted batch knows which calls actually started.
_TOOL_ENTERED: ContextVar[Callable[[], None] | None] = ContextVar("astra_tool_entered", default=None)


# Request-local screenshots may be recompressed by the capture tool to stay inside the
# provider request-body budget, so the verified-bytes gate accepts those encodings.
# Tile payloads stay PNG-only and keep their own stricter check.
_REQUEST_LOCAL_IMAGE_DATA_URL_PREFIXES = (
    "data:image/png;base64,",
    "data:image/webp;base64,",
    "data:image/jpeg;base64,",
)


def _is_request_local_image_data_url(url: object) -> bool:
    return isinstance(url, str) and url.startswith(_REQUEST_LOCAL_IMAGE_DATA_URL_PREFIXES)


def tool_event_image_kind(event: dict) -> tuple[str, dict] | None:
    """Identify the image payload that a tool event offers to the model."""
    payload = event.get("_request_local_image_attachment")
    request_local = isinstance(payload, dict)
    if event.get("error") and not request_local:
        return None
    if not request_local:
        payload = event.get("_vision_tile_attachment")
    if not isinstance(payload, dict):
        raw = event.get("output", "")
        if event.get("output_truncated") and event.get("artifact_path"):
            # The preview can omit the attachment described by the full result.
            try:
                raw = Path(str(event["artifact_path"])).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return None
    if not isinstance(payload, dict):
        return None
    image_data_urls = payload.get("image_data_urls") or []
    if request_local and isinstance(image_data_urls, list):
        if not image_data_urls or not all(_is_request_local_image_data_url(url) for url in image_data_urls):
            return None
        return "request_local", payload
    if event.get("name") == "read_image_tiles" and isinstance(image_data_urls, list):
        if not image_data_urls or not all(
            isinstance(url, str) and url.startswith("data:image/png;base64,") for url in image_data_urls
        ):
            return None
        return "tiles", payload
    paths = payload.get("image_paths") or payload.get("paths") or []
    if not isinstance(paths, list) or not paths:
        return None
    if payload.get("type") != "image_attachment" and event.get("name") != "read_image":
        return None
    return "paths", payload


def _vision_preprocess_error_types() -> tuple[type[BaseException], ...]:
    """Return (VisionPreprocessError,) only when vision_preprocessor is already imported."""
    module = sys.modules.get("agent.runtime.vision_preprocessor")
    error_type = getattr(module, "VisionPreprocessError", None) if module is not None else None
    return (error_type,) if isinstance(error_type, type) and issubclass(error_type, BaseException) else ()


_VISION_STAGING_DIRECTORY_PATTERN = re.compile(r"[0-9a-f]{32}")


def _sweep_stale_vision_staging(cache_root: str | Path, *, quiet: bool = False) -> bool:
    """Remove confined, non-symlink staging directories from an earlier process without importing PIL."""
    import stat

    def _fail() -> bool:
        if not quiet:
            logger.warning("Stale inline image staging cleanup did not complete safely.")
        return False

    root_path = Path(cache_root).expanduser()
    try:
        root_meta = root_path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return _fail()
    if stat.S_ISLNK(root_meta.st_mode) or not stat.S_ISDIR(root_meta.st_mode):
        return _fail()
    if os.name == "posix":
        try:
            if stat.S_IMODE(root_meta.st_mode) != 0o700:
                root_path.chmod(0o700, follow_symlinks=False)
                root_meta = root_path.stat(follow_symlinks=False)
            if (
                not stat.S_ISDIR(root_meta.st_mode)
                or stat.S_ISLNK(root_meta.st_mode)
                or stat.S_IMODE(root_meta.st_mode) != 0o700
            ):
                return _fail()
        except (NotImplementedError, OSError, RuntimeError):
            return _fail()
    try:
        resolved_root = root_path.resolve()
    except OSError:
        return _fail()
    staging_root = resolved_root / ".staging"
    try:
        staging_meta = staging_root.stat(follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return _fail()
    if stat.S_ISLNK(staging_meta.st_mode) or not stat.S_ISDIR(staging_meta.st_mode):
        return _fail()
    import shutil

    try:
        if not staging_root.resolve().is_relative_to(resolved_root):
            return _fail()
        candidates = tuple(staging_root.iterdir())
        for candidate in candidates:
            candidate_meta = candidate.stat(follow_symlinks=False)
            if (
                not _VISION_STAGING_DIRECTORY_PATTERN.fullmatch(candidate.name)
                or stat.S_ISLNK(candidate_meta.st_mode)
                or not stat.S_ISDIR(candidate_meta.st_mode)
                or not candidate.resolve().is_relative_to(staging_root)
            ):
                return _fail()
            pending = [candidate]
            while pending:
                directory = pending.pop()
                for entry in directory.iterdir():
                    entry_meta = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(entry_meta.st_mode):
                        return _fail()
                    if stat.S_ISDIR(entry_meta.st_mode):
                        pending.append(entry)
                    elif not stat.S_ISREG(entry_meta.st_mode):
                        return _fail()
                    if not entry.resolve().is_relative_to(staging_root):
                        return _fail()
            shutil.rmtree(candidate)
        staging_root.rmdir()
    except (OSError, RuntimeError):
        return _fail()
    return True


# One tool failing this many times in a row in a turn, with different arguments each time: the model is told
# to stop and say what fails; at the limit the turn ends, like the same-signature circuit.
FAILURE_STREAK_NOTICE = 3
FAILURE_STREAK_LIMIT = 5
DIRECT_TOOL_RESULT = "[Atomic interaction committed successfully.]"
# Identical calls (same tool, same arguments) allowed in one turn. The last allowed one carries a warning;
# one more ends the turn as a loop. Tools whose answer changes on its own opt out (ToolDef.repeat_guard).
REPEATED_CALLS_PER_TURN = 3
_INTERRUPTED_ANSWER = "\n\n[Response interrupted before completion.]"


async def _stream_with_generation_stats(events):
    """Report provider-counted output over one successful request's wall time.

    The interval includes connection and first-token waiting, but ends before
    tool execution. Provider completion_tokens already includes reasoning.
    """
    started = _time.perf_counter()
    usage = None
    finished = None
    try:
        async for event in events:
            if event.get("type") in {"done", "tool_calls"}:
                usage = event.get("usage")
                finished = _time.perf_counter()
            yield event
    finally:
        close = getattr(events, "aclose", None)
        if close is not None:
            await close()
    completion_tokens = usage.get("completion_tokens") if isinstance(usage, dict) else None
    if (
        isinstance(completion_tokens, bool)
        or not isinstance(completion_tokens, int)
        or completion_tokens <= 0
        or finished is None
    ):
        return
    elapsed = finished - started
    if not math.isfinite(elapsed) or elapsed <= 0:
        return
    tokens_per_second = completion_tokens / elapsed
    if not math.isfinite(tokens_per_second):
        return
    yield {
        "type": "generation_stats",
        "completion_tokens": completion_tokens,
        "elapsed_seconds": elapsed,
        "tokens_per_second": tokens_per_second,
    }


async def _cancel_and_drain_task(task: asyncio.Task[Any]) -> bool:
    """Cancel an owned task and consume its outcome despite repeated cancellation."""
    if not task.done():
        task.cancel()
    drain = asyncio.gather(task, return_exceptions=True)
    interrupted = False
    while not drain.done():
        try:
            await asyncio.shield(drain)
        except asyncio.CancelledError:
            interrupted = True
            if not task.done():
                task.cancel()
    return interrupted


class ReActAgent(AgentBase):
    # A structured background consumer can require the same response format on a guard stop.
    stop_response_instruction = (
        "Give the user a concise final response using only results already present in the conversation. "
        "State what was completed, the blocker, and a practical next step."
    )

    def __init__(self, name: str, llm_client: LLMClient, tool_registry: ToolRegistry,
                 system_prompt: str = DEFAULT_SYSTEM_PROMPT, max_iterations: int = 50,
                 tool_concurrency: int = 4, task_store: "TaskStore | None" = None,
                 memory_store: "MemoryStore | None" = None,
                 memory_router: "MemoryRouter | None" = None,
                 memory_retainer: "MemoryRetainer | None" = None,
                 skill_store: "SkillStore | None" = None,
                 failure_threshold: int | None = None,
                 progressive_tools: bool | None = None,
                 code_mode: str = "native",
                 vision_cache_root: str | Path | None = None,
                 timing_log_enabled: bool = True,
                 minimal_mode: bool = False,
                 query_profile_enabled: bool | None = None,
                 context_index_broker: "ContextIndexBroker | None" = None,
                 turn_timeout_seconds: float | None = None):
        super().__init__(name)
        self.llm = llm_client
        self.tools = tool_registry
        # This preference is used when a conversation first applies its tool list.
        self.code_mode = code_mode if code_mode in {"native", "code", "both"} else "native"
        self.run_code_unavailable: Callable[[], str] = lambda: ""
        self.external_memory_provider: "HindsightMemoryProvider | None" = None
        builtin_memory_provider = None
        if memory_store is not None:
            from .hindsight_provider import HindsightMemoryProvider
            from .memory_provider import BuiltinMemoryProvider

            builtin_memory_provider = BuiltinMemoryProvider(memory_store)
            # Hindsight is reached on demand: its own tools, and memory search.
            self.external_memory_provider = HindsightMemoryProvider.from_env()
        if self.external_memory_provider is not None and self.tools.get("hindsight_retain") is None:
            from .tools.hindsight import register_hindsight_tools

            register_hindsight_tools(self.tools, self.external_memory_provider)
        if self.tools.get(SEARCH_TOOL) is None:
            # Sent only when disclosure is deferred (tools/disclosure.py); harmless otherwise.
            register_dispatch_tools(self.tools)
        self.context = AgentContext(system_prompt=system_prompt)
        self.context.set_system_prompt(system_prompt)
        self.progressive_tools = (
            progressive_tools
            if progressive_tools is not None
            else os.getenv("TOOL_PROGRESSIVE_EXPOSURE", "true").lower() in {"1", "true", "yes", "on"}
        )
        # Prefix-cache economics strongly favor a byte-stable tool manifest.
        # The legacy progressive schema mutation remains an explicit opt-out.
        self.prompt_cache_stable_tools = os.getenv(
            "PROMPT_CACHE_STABLE_TOOLS", "true"
        ).lower() in {"1", "true", "yes", "on"}
        self._stable_tool_schema_key: tuple | None = None
        self._stable_tool_schemas: list[dict] = []
        self.vision_tiles_enabled = True
        self._vision_cache_root = vision_cache_root or Path.cwd() / ".astra" / "image-cache" / "tiles"
        self._vision_preprocessor: "VisionPreprocessor | None" = None
        self._vision_staging_swept = _sweep_stale_vision_staging(self._vision_cache_root)
        self._timing_log_enabled = bool(timing_log_enabled)
        self._query_profile_enabled = query_profile_enabled
        self.context_index_broker = context_index_broker
        set_feedback_sink = getattr(context_index_broker, "set_feedback_sink", None)
        if callable(set_feedback_sink):
            set_feedback_sink(
                lambda event: self.context.append_context_index_feedback(event)
            )
        self._context_index_request_id = ""
        self._active_vision_request_id: str | None = None
        self._uncommitted_answer_stream = ""
        self._active_vision_prompt_overlays: list[tuple[dict, object, object]] = []
        self._active_vision_attachment_occurrences: set[tuple[str, str]] = set()
        self._request_local_image_overlay_messages: list[dict] = []
        # The registry's own disclosure while a restored conversation's applied one stands in for it.
        self._process_disclosure: str | None = None
        self.context.set_tools_token_cost(self._estimate_tools_cost())
        self._tool_cost_revision = self.tools.schema_revision
        self.context.compressor = ContextCompressor(llm_client, hooks=self.tools.hooks)

        def risk_of(name: str) -> str:
            tool = self.tools.get(name)
            return str(getattr(tool, "risk", "read")) if tool is not None else "read"

        def request_local_of(name: str) -> bool:
            tool = self.tools.get(name)
            return bool(tool is not None and getattr(tool, "result_persistence", "durable") == "request_local")

        self.context.tool_risk_provider = risk_of
        self.context.tool_request_local_provider = request_local_of
        # Zero means no fixed iteration ceiling. Other guards still stop exact
        # repeated calls, recurring failures, prompt exhaustion and cancellation.
        self._edit_feedback: EditDiagnostics | None = None
        self.max_iterations = max(0, max_iterations)
        self.tool_concurrency = max(1, tool_concurrency)
        self.code_runtime = CodeRuntime(self, managed=True)
        self.turn_timeout_seconds = parse_turn_budget(
            os.getenv("ASTRA_TURN_TIMEOUT_SECONDS", "0")
            if turn_timeout_seconds is None else turn_timeout_seconds
        )

        # Turn-change ledger (M1): session-owned snapshot area, never part of
        # model requests. Best-effort bookkeeping only; all failures degrade.
        self._turn_change_store: "TurnChangeStore | None" = None
        self._turn_change_store_session: str | None = None
        self._turn_changes_ready: dict | None = None
        self.failure_threshold = max(1, failure_threshold or self._int_env("TOOL_FAILURE_THRESHOLD", 3))
        # Tool -> (consecutive failed rounds, last round counted) in this turn.
        self._failure_streaks: dict[str, tuple[int, int]] = {}
        self._failure_round = 0
        # Runtime-owned resources are attached by the CLI entrypoints and
        # retained here so cleanup/diagnostics do not rely on dynamic attrs.
        self._sandbox: Any | None = None
        self._mcp_manager: Any | None = None
        self._learning_store: "LearningStore | None" = None
        self.task_store = task_store
        self._fetch_locks: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = weakref.WeakValueDictionary()
        self.memory_store = memory_store
        if memory_router is not None:
            self.memory_router = memory_router
        elif memory_store is not None:
            from .memory_router import MemoryRouter

            self.memory_router = MemoryRouter(memory_store, task_store)
        else:
            self.memory_router = None
        if memory_retainer is not None:
            self.memory_retainer = memory_retainer
            self.memory_retainer.hooks = self.tools.hooks
        elif memory_store is not None and builtin_memory_provider is not None:
            from .memory_retainer import MemoryRetainer

            self.memory_retainer = MemoryRetainer(
                builtin_memory_provider,
                memory_store,
                hooks=self.tools.hooks,
            )
        else:
            self.memory_retainer = None
        self.skill_store = skill_store
        self._skill_catalog_snapshot = ""
        self._available_skill_names: set[str] = set()
        self._active_skill_names: set[str] = set()
        self._project_instructions: ProjectInstructions | None = None
        self._project_instructions_workdir = ""
        self._guidance_state: dict | None = None
        self._task_mutated_paths: set[str] = set()
        self._task_context_paths: set[str] = set()
        self._verification_required = False
        # Minimal Mode suppresses skill/project suffix injection; initialized
        # before _refresh_skill_catalog() runs in __init__.
        self.minimal_mode = bool(minimal_mode)
        # Optional local controllers suppress work-context injection while active.
        self.local_mode = False
        self._refresh_skill_catalog()
        self.tools_enabled = True
        # None exposes the normal routed tool catalog. A non-empty set creates
        # a strict capability sandbox used by modes such as the private bar.
        self.tool_allowlist: set[str] | None = None
        self.runtime_context_provider: Callable[[], str] | None = None
        # Background delegate completions are delivered at safe ReAct
        # boundaries. The concrete mailbox lives with the delegate tools.
        self.delegate_mailbox: "DelegateMailbox | None" = None
        # Set by a host that watches this agent's background runs: the ended ones of a
        # session as (notice, display text), each given once (runtime/background_completion.py).
        self.background_notices: Callable[[str], list[tuple[str, str]]] | None = None
        # Set by a host that shows which saved memories a turn brought back, once per turn.
        self.on_memory_recall: Callable[[dict], None] | None = None
        # Local-only frontends attach the process-scoped Computer Use runtime.
        # Remote/API surfaces intentionally leave it as None.
        self._computer_runtime: Any | None = None
        # Some volatile state needs to sit next to the latest user turn to
        # outweigh stale narrative after context compression.  The provider is
        # applied only to the deep-copied LLM prompt, never to saved history.
        self.runtime_turn_context_provider: Callable[[], str] | None = None
        # Set by a host that keeps the owner's two conversations: an excerpt of the other one, read once
        # per turn (runtime/followups/recent.py). None keeps what the conversation already has.
        self.recent_chat_provider: Callable[[], Awaitable[RecentChat | None]] | None = None
        # For compatibility with a conversation's already applied tool descriptions.
        # Keep the explanation out of both message history and durable context projections.
        self.transient_tool_guidance: Callable[[list[dict]], str] | None = None
        # Interaction modes may override sampling for their own requests
        # without mutating the selected model's normal work configuration.
        self.generation_overrides_provider: Callable[[], dict] | None = None
        # A mode may declare a completed content+tool response terminal after
        # successful execution. Normal work mode leaves this unset and keeps
        # the full ReAct continuation cycle.
        self.finalize_after_tools_provider: Callable[[str, list[dict], list[dict]], bool] | None = None
        # Interaction modes may require one specific atomic tool on every
        # model turn. Normal work mode leaves this unset and keeps tool_choice
        # on auto.
        self.forced_tool_name: str | None = None
        self._fresh_tool_context: dict[str, str] = {}
        self._request_local_tool_context_ids: set[str] = set()
        self._user_question_answers: dict[str, tuple[str, str, str]] = {}
        self._consumed_user_question_answers: set[str] = set()
        # (request id, text): steering belongs to the one turn it was sent into.
        self._steering: list[tuple[str, str]] = []
        self._steering_seen: set[tuple[str, str]] = set()  # queued during that turn
        self._memory_turn_key = ""
        self._turn_context_key = ""
        self._turn_context_block = ""
        # Work mode: core memory, sent by the context's standing-memory stream (see get_prompt).
        self._standing_memory_block = ""
        # This turn's excerpt of the other conversation, and the one an Appshot preview already read for it.
        self._recent_chat: RecentChat | None = None
        self._recent_chat_read: tuple[RecentChat | None] | None = None
        self._working_plan: dict | None = None
        self._last_ended_session: str | None = None
        initial_context = self.context
        agent_ref = weakref.ref(self)

        async def record_approval_audit(event: dict) -> None:
            # A channel turn borrows this agent with its own context. Bind the writer before yielding.
            owner = agent_ref()
            context = owner.context if owner is not None else initial_context
            await durable_io(context.append_approval_audit, copy.deepcopy(event))

        self.tools.set_approval_audit_handler(record_approval_audit)
        # External memory is best-effort bookkeeping. A failed retain must not
        # be retried on every subsequent user turn: Hindsight already retries
        # LLM calls internally, so doing that here creates a multiplicative
        # retry/cost loop while the durable cursor remains unchanged.
        self._external_sync_failures = 0
        self._external_sync_retry_at = 0.0

    @property
    def sandbox_mode(self) -> str | None:
        """The selected backend, "auto" while selection is pending, or None for a fixed sandbox."""
        sandbox = self._sandbox
        mode = getattr(sandbox, "mode", None)
        return str(mode) if mode and callable(getattr(sandbox, "switch", None)) else None

    @sandbox_mode.setter
    def sandbox_mode(self, mode: str | None) -> None:
        # Set like the settings a private mode replaces, so a chat's turn can run where work tools run.
        switch = getattr(self._sandbox, "switch", None)
        if mode and callable(switch) and self.sandbox_mode != mode:
            switch(mode)

    @property
    def yolo(self) -> bool:
        """Whether eligible tool approvals are skipped: the registry's live switch, which delegates share."""
        return bool(self.tools.yolo)

    @yolo.setter
    def yolo(self, enabled: bool) -> None:
        # Set like the settings a private mode replaces, so a chat's turn can run with the work agent's.
        self.tools.yolo = bool(enabled)

    @property
    def approval_tier(self) -> ApprovalTier:
        return self.tools.approval_tier

    @approval_tier.setter
    def approval_tier(self, tier: ApprovalTier) -> None:
        self.tools.approval_tier = tier

    def end_session(self, reason: str = "shutdown") -> None:
        """Dispatch session lifecycle hooks once for the current session."""
        self.code_runtime.invalidate()
        session_id = self.context.session_scope
        if session_id == self._last_ended_session:
            return
        self._last_ended_session = session_id
        context_index_broker = getattr(self, "context_index_broker", None)
        if context_index_broker is not None:
            context_index_broker.end_session()
        record_end = getattr(self.context, "record_session_end", None)
        if callable(record_end):
            record_end(reason)
        self.tools.hooks.dispatch_session_end(session_id, reason)
        self._close_turn_change_store()

    async def sync_external_session(
        self,
        *,
        force: bool = False,
        reason: str = "turn",
    ) -> dict[str, Any]:
        """Deliver new canonical session messages without failing the user turn."""
        provider = self.external_memory_provider
        session_path = self.context.session_path
        if provider is None or not session_path:
            return {"decision": "unavailable", "synced_messages": 0}
        now = _time.monotonic()
        if now < self._external_sync_retry_at:
            retry_after = max(1, int(self._external_sync_retry_at - now + 0.999))
            provider.last_sync_detail = (
                f"cooldown after {self._external_sync_failures} failure(s); "
                f"retry in {retry_after}s"
            )
            return {
                "decision": "cooldown",
                "synced_messages": 0,
                "failures": self._external_sync_failures,
                "retry_after_seconds": retry_after,
            }
        try:
            outcome = await provider.sync_session(
                self.context._session_store.legacy_path if self.context._session_store is not None else session_path,
                list(self.context.messages),
                force=force,
                reason=reason,
            )
            self._external_sync_failures = 0
            self._external_sync_retry_at = 0.0
            return outcome
        except Exception as exc:
            self._external_sync_failures += 1
            try:
                base_cooldown = max(
                    1.0,
                    float(os.getenv("HINDSIGHT_SESSION_SYNC_FAILURE_COOLDOWN", "300")),
                )
            except ValueError:
                base_cooldown = 300.0
            try:
                max_cooldown = max(
                    base_cooldown,
                    float(os.getenv("HINDSIGHT_SESSION_SYNC_MAX_COOLDOWN", "21600")),
                )
            except ValueError:
                max_cooldown = max(base_cooldown, 21600.0)
            error_text = f"{type(exc).__name__}: {exc}"
            cooldown = min(
                max_cooldown,
                base_cooldown * (3 ** (self._external_sync_failures - 1)),
            )
            if re.search(r"(?:AuthenticationError|invalid api key|\b401\b)", error_text, re.IGNORECASE):
                cooldown = max_cooldown
            self._external_sync_retry_at = _time.monotonic() + cooldown
            provider.last_sync_detail = (
                f"{error_text}; retry cooldown={int(cooldown)}s; "
                f"failures={self._external_sync_failures}"
            )
            self.context.append_diagnostic({
                "type": "hindsight_session_sync_failed",
                "at": datetime.now(timezone.utc).isoformat(),
                "session_id": Path(session_path).stem,
                "reason": reason,
                "error_type": type(exc).__name__,
                "error": str(exc)[:1000],
                "retry_after_seconds": int(cooldown),
            })
            logger.warning(
                "Hindsight session sync failed session=%s cooldown=%ss failures=%s: %s",
                Path(session_path).stem,
                int(cooldown),
                self._external_sync_failures,
                exc,
            )
            return {
                "decision": "failed",
                "synced_messages": 0,
                "error": error_text,
                "retry_after_seconds": int(cooldown),
            }

    async def close_external_memory(self) -> None:
        provider = self.external_memory_provider
        if provider is not None:
            await self.sync_external_session(force=True, reason="shutdown")
            await provider.aclose()

    def close_external_memory_nowait(self) -> None:
        provider = self.external_memory_provider
        if provider is not None:
            provider.close_nowait()

    def begin_session(self) -> None:
        """Start a fresh lifecycle even when reset reuses the same session path."""
        self._last_ended_session = None
        record_start = getattr(self.context, "record_session_start", None)
        if callable(record_start):
            record_start()
        if hasattr(self, "_task_mutated_paths"):
            self._task_mutated_paths.clear()
        else:
            self._task_mutated_paths = set()
        self._verification_required = False
        if hasattr(self, "skill_store") and hasattr(self.context, "set_stable_system_suffix"):
            self._refresh_skill_catalog()

    def queue_steering(self, text: str, *, request_id: str) -> bool:
        """Inject a steering message into the running turn ``request_id``.

        That turn picks it up at the start of its next iteration and saves
        it as the person's own message (``_admit_steering``). Another turn
        using this agent, such as a channel's, never sees it. Call on the
        event-loop thread.

        Duplicate suppression: identical text is dropped for the rest of
        the turn (guards against TUI re-render / terminal echo re-sending
        the same steering text across iterations); returns False then.
        ``take_undelivered_steering`` ends the turn's steering.
        """
        key = (request_id, text)
        if key in self._steering_seen:
            return False
        self._steering_seen.add(key)
        self._steering.append(key)
        return True

    def take_undelivered_steering(self, request_id: str) -> list[str]:
        """End a turn's steering; return, in order, what its model never saw.

        A turn reads steering only when an iteration starts, so text sent
        during its last model call is still here when it ends. The caller
        decides what happens to it; it never reaches a later request.
        """
        undelivered = [text for owner, text in self._steering if owner == request_id]
        self._steering[:] = [item for item in self._steering if item[0] != request_id]
        self._steering_seen = {item for item in self._steering_seen if item[0] != request_id}
        return undelivered

    def _admit_steering(self, request_id: str) -> list[str]:
        """Add the steering queued into one turn to its history, as the person's words within that turn.

        It used to reach a single request and leave no record, so the model later saw its own answer to
        words that were no longer there, and took them back."""
        texts = [text for owner, text in self._steering if owner == request_id]
        self._steering[:] = [item for item in self._steering if item[0] != request_id]
        for text in texts:
            self.context.add_user(text, provenance=USER_STEERING)
        return texts

    def queue_user_question_answer(self, request_id: str, text: str, *, session_scope: str = "", task_id: str = "") -> None:
        """Queue a correlated user answer until a complete tool step can admit it."""
        if request_id not in self._consumed_user_question_answers:
            self._user_question_answers.setdefault(request_id, (text, session_scope, task_id))

    def user_question_answer_consumed(self, request_id: str) -> bool:
        return request_id in self._consumed_user_question_answers

    def remove_user_question_answer(self, request_id: str) -> None:
        self._user_question_answers.pop(request_id, None)
        self._consumed_user_question_answers.discard(request_id)

    def clear_user_question_answers(self) -> None:
        self._user_question_answers.clear()
        self._consumed_user_question_answers.clear()

    def _refresh_skill_catalog(self, *, force: bool = False) -> bool:
        """Refresh skill metadata and rebuild the stable system suffix."""
        if self.minimal_mode or self.local_mode:
            # Minimal and local modes are zero-injection presets: skills and
            # project instructions must never leak into their sessions.
            return False
        snapshot = getattr(self.context, "guidance_snapshot", {})
        if (snapshot.get("version") == 1 and isinstance(snapshot.get("catalog"), str)
                and isinstance(snapshot.get("names"), list)
                and all(isinstance(name, str) for name in snapshot["names"])):
            # Maintenance saves files immediately; the running conversation
            # keeps its applied catalog until an explicit application boundary.
            self._skill_catalog_snapshot = str(snapshot.get("catalog") or "")
            self._available_skill_names = set(snapshot.get("names", []))
            return False
        if self.skill_store is None:
            block = ""
            names: set[str] = set()
        else:
            workspace = self._source_tracking_workdir()
            items = self.skill_store.list(workspace=workspace)
            if not isinstance(items, (list, tuple)):
                items = []
            names = {
                str(item.get("name") or "").strip().lower()
                for item in items
                if isinstance(item, dict)
            }
            raw_block = self.skill_store.format_catalog(items)
            block = raw_block if isinstance(raw_block, str) else ""
        changed = block != self._skill_catalog_snapshot
        self._available_skill_names = {name for name in names if name}
        if changed or force:
            self._skill_catalog_snapshot = block
            project_block = (
                self._project_instructions.base_prompt
                if self._project_instructions is not None
                else ""
            )
            self.context.set_stable_system_suffix(
                "\n\n".join(part for part in (project_block, block) if part)
            )
        return changed

    def _refresh_project_instructions(self, *, force: bool = False) -> bool:
        """Reload AGENTS.md/rules and rebuild the stable system suffix."""
        if self.minimal_mode or self.local_mode:
            # Minimal and local modes are zero-injection presets; project
            # instructions must never leak into their sessions even on forced
            # refreshes.
            return False
        if getattr(self.context, "guidance_snapshot", {}).get("version") == 1:
            previous = self.context._stable_system_suffix
            self._ensure_session_guidance()
            return previous != self.context._stable_system_suffix
        workdir = str(self._source_tracking_workdir())
        changed_root = workdir != self._project_instructions_workdir
        if self._project_instructions is None or changed_root:
            self._project_instructions = ProjectInstructions(workdir)
            self._project_instructions_workdir = workdir
        elif force:
            self._project_instructions.reload()
        project_block = self._project_instructions.base_prompt
        suffix = "\n\n".join(
            part for part in (project_block, self._skill_catalog_snapshot) if part
        )
        changed = suffix != self.context._stable_system_suffix
        if changed:
            self.context.set_stable_system_suffix(suffix)
        return changed or changed_root

    def _guidance_scope(self) -> dict:
        from .paths import state_dir
        skills_root = getattr(self.skill_store, "root", None)
        return {"workdir": str(self._source_tracking_workdir()),
                "skills_root": str(Path(skills_root).resolve()) if skills_root is not None else "",
                "home": str(state_dir().resolve())}

    def _ensure_session_guidance(self, *, refresh: bool = False) -> None:
        """Apply one scoped snapshot; never silently refresh a live prefix."""
        if self.minimal_mode or self.local_mode:
            return
        scope = self._guidance_scope()
        snapshot = getattr(self.context, "guidance_snapshot", {})
        valid = (snapshot.get("version") == 1 and snapshot.get("scope") == scope
                 and isinstance(snapshot.get("catalog"), str)
                 and isinstance(snapshot.get("names"), list)
                 and all(isinstance(name, str) for name in snapshot["names"])
                 and isinstance(snapshot.get("project"), dict))
        if refresh or not valid:
            previous = snapshot.get("project", {}) if valid else {}
            self.context.guidance_snapshot = {}
            self._refresh_skill_catalog(force=True)
            project = ProjectInstructions(scope["workdir"])
            if isinstance(previous, dict) and isinstance(previous.get("seen"), list):
                project.discover({str(project.root / path) for path in previous["seen"]
                                  if isinstance(path, str) and not Path(path).is_absolute()
                                  and ".." not in Path(path).parts})
            snapshot = {"version": 1, "scope": scope, "catalog": self._skill_catalog_snapshot,
                        "names": sorted(self._available_skill_names), "project": project.snapshot()}
            self.context.guidance_snapshot = snapshot
            self._project_instructions = project
            self._guidance_state = snapshot
            self._tool_cost_revision = -1
        elif getattr(self, "_guidance_state", None) is not snapshot:
            self._project_instructions = ProjectInstructions(scope["workdir"], snapshot=snapshot["project"])
            self._guidance_state = snapshot
            self._tool_cost_revision = -1
        if (self.skill_store is not None and set(snapshot["names"]) - BUILTIN_SKILL_NAMES
                and not self.skill_store.can_read(Path(scope["workdir"]))):
            # Revoking project trust removes cached descriptions without refreshing tools.
            items = self.skill_store.list(workspace=Path(scope["workdir"]))
            snapshot["catalog"] = self.skill_store.format_catalog(items)
            snapshot["names"] = sorted(item["name"] for item in items)
        self._skill_catalog_snapshot = snapshot["catalog"]
        self._available_skill_names = set(snapshot["names"])
        self._project_instructions_workdir = scope["workdir"]
        project = self._project_instructions
        if project is not None:
            from .project_trust import ProjectTrust
            if project.trusted != ProjectTrust.for_path(scope["workdir"]).trusted:
                # Current authority wins immediately, independently of cache
                # economics. A snapshot is context, never a permission grant.
                project = ProjectInstructions(scope["workdir"], snapshot=snapshot["project"])
                self._project_instructions = project
            snapshot["project"] = project.snapshot()
        project_block = project.base_prompt if project is not None else ""
        suffix = "\n\n".join(part for part in (project_block, snapshot["catalog"]) if part)
        if suffix != self.context._stable_system_suffix:
            self.context.set_stable_system_suffix(suffix)

    def refresh_session_guidance(self) -> dict:
        """Explicit user-command application; callers must require an idle turn."""
        self._ensure_session_guidance(refresh=True)
        self._stable_tool_schema_key = None
        self._stable_tool_schemas = []
        return self.guidance_status()

    def guidance_status(self) -> dict:
        if self.minimal_mode or self.local_mode:
            return {"enabled": False, "pending": {"project": False, "skills": False, "tools": False},
                    "message": "Project and skill guidance is disabled in this mode."}
        self._ensure_session_guidance()
        snapshot = self.context.guidance_snapshot
        project = self._project_instructions
        assert project is not None
        fresh = ProjectInstructions(project.workdir)
        fresh.discover({str(project.root / path) for path in project.snapshot()["seen"]})

        def contents(state: dict) -> tuple:
            records = {item["path"]: (item["body"], item["base"]) for item in state["records"]}
            rules = {item["path"]: (item["body"], item["patterns"]) for item in state["rules"]}
            return records, rules

        disk_catalog = self.skill_store.catalog_prompt(workspace=project.workdir) if self.skill_store is not None else ""
        frozen_tools = snapshot.get("tools")
        notice = ptc_language_notice(self, self.context)
        tools_changed = (self.prompt_cache_stable_tools and isinstance(frozen_tools, dict) and "schemas" in frozen_tools
                         and frozen_tools.get("revision") != self.tools.schema_revision)
        return {"enabled": True, "scope": snapshot["scope"],
                "applied": {"project_sources": project.sources, "skills": sorted(self._available_skill_names)},
                "pending": {"project": contents(fresh.snapshot()) != contents(project.snapshot()),
                            "skills": disk_catalog != snapshot["catalog"],
                            "tools": tools_changed or bool(notice)},
                "warnings": list(project.warnings),
                "message": notice or "Saved changes apply in a new conversation. Use /guidance refresh --now to apply them here."}

    def _active_skill_contract(self, receipts: list[dict] | None = None) -> str:
        if receipts is not None:
            receipts.clear()  # Prompt fitting can rebuild the same request.
        if self.skill_store is None or not self._active_skill_names:
            return ""
        blocks: list[str] = []
        remaining = self._int_env("ACTIVE_SKILL_CONTRACT_CHARS", 24_000)
        for name in sorted(self._active_skill_names):
            if name == CORE_SKILL_NAME:
                # Core rules belong only in model-requested tool results.
                # Duplicating them in snapshots adds avoidable context and
                # hides whether the model actually remembered to read them.
                continue
            workspace = self._source_tracking_workdir()
            try:
                content = self.skill_store.view(name, workspace=workspace)
            except (OSError, ValueError):
                continue
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            body = content[:remaining]
            if receipts is not None and name not in BUILTIN_SKILL_NAMES and body:
                stamp = skill_stamp(self.skill_store.root, workspace, name, "SKILL.md", digest)
                if body != content:
                    stamp["shown"] = hashlib.sha256(body.encode()).hexdigest()
                receipts.append(stamp)
            blocks.append(
                f"## Active skill contract: {name} (sha256={digest[:16]})\n{body}"
            )
            remaining -= len(body)
            if remaining <= 0:
                break
        if not blocks:
            return ""
        return (
            "[ACTIVE SKILLS — current files override compacted historical descriptions]\n"
            + "\n\n".join(blocks)
            + "\n[END ACTIVE SKILLS]"
        )


    def _ledger_identity_paths(self, paths: set[str]) -> set[str]:
        """Resolve raw tool-reported paths to the capture-chain identity.

        The ledger resolves relative candidate paths against its sandbox
        workspace while the file tools resolve against their filesystem-policy
        root; when a supported configuration separates the two roots, the raw
        relative path registered a second (phantom) entry for the file the
        capture chain had already confirmed (M2 review P2). Resolve through the
        registered policy so both chains share one stable identity; paths the
        policy cannot resolve keep their previous treatment.
        """
        policy = getattr(self.tools, "filesystem_policy", None)
        if policy is None:
            return paths
        resolved: set[str] = set()
        for path in paths:
            try:
                resolved.add(str(policy.resolve(path)))
            except (OSError, ValueError, RuntimeError):
                resolved.add(path)
        return resolved

    def _is_source_path(
        self,
        path: str,
        _pattern=re.compile(r"(?:agent/|ui-tui/src/|tests/|scripts/|\.py\b|\.tsx?\b|\.jsx?\b)"),
    ) -> bool:
        """True when a mutated path is source/code that warrants post-write verification."""
        return bool(_pattern.search(path.replace("\\", "/").lower()))

    @staticmethod
    def _strip_heredocs(text: str) -> str:
        # Remove <<'DELIM' ... DELIM blocks so their bodies are not mistaken for commands.
        pattern = re.compile(
            r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?\r?\n.*?^\s*\1\s*$",
            re.MULTILINE | re.DOTALL,
        )
        return pattern.sub("", text)

    def _source_mutation_intent(self, name: str, args: dict) -> dict[str, Any]:
        """Classify source mutation as blocked, tracked, or ordinary execution."""
        if name not in {"execute_shell", "execute_python"}:
            return {"mode": "allow", "reason": "", "targets": ()}
        if writes := workspace_source_writes(name, args, self._source_tracking_workdir()):
            return {
                "mode": "block",
                "reason": ", ".join(sorted(set(writes.values()))),
                "targets": tuple(sorted(writes)),
            }
        lower = str(args.get("command") or "").lower().replace("\\", "/")
        if name == "execute_shell" and self._tracked_source_command(lower):
            return {
                "mode": "track",
                "reason": "approved formatter or code generator",
                "targets": (),
            }
        return {"mode": "allow", "reason": "", "targets": ()}

    @staticmethod
    def _tracked_source_command(command: str) -> bool:
        # Only the program a simple command runs counts. A formatter's name in
        # an argument, a quoted prompt or a heredoc body ("a small black cat")
        # is text, not an invocation.
        patterns = (
            r"(?:ruff\s+format|black|isort|cargo\s+fmt|rustfmt)\b",
            r"(?:prettier|eslint|biome)\b.*(?:--write|--fix)\b",
            r"(?:clang-format|gofmt)\b.*(?:\s-i\b|\s-w\b)",
            r"(?:npm|pnpm|yarn)(?:\s+run)?\s+(?:format|fmt|lint:fix|generate|codegen)\b",
            r"python(?:\d+(?:\.\d+)?)?\s+.*(?:generate|codegen)[\w.-]*\.py\b",
        )
        return any(
            re.match(pattern, " ".join(words))
            for words in ReActAgent._shell_invocations(command)
            for pattern in patterns
        )

    @staticmethod
    def _shell_invocations(command: str, depth: int = 0) -> list[list[str]]:
        """The words of each simple command, from the program it runs onwards.

        Environment assignments and launchers (`env`, `xargs`, `uv run`,
        `npx`, `python -m`, `bash -c`, ...) are unwrapped; the program is
        reduced to its file name. This reads shell syntax, not shell semantics.
        """
        separators = ";&|\n()"
        text = ReActAgent._strip_heredocs(command)
        try:
            lexer = shlex.shlex(text, posix=True, punctuation_chars=separators)
            lexer.whitespace = " \t\r"
            lexer.whitespace_split = True
            lexer.commenters = ""
            tokens = list(lexer)
        except ValueError:
            # Unbalanced quotes: fall back to plain words so a formatter that
            # does run is still tracked.
            tokens = [word.strip("\"'") for word in re.split(r"([;&|\n()])|\s+", text) if word]
        launchers = {
            "env", "command", "exec", "sudo", "nohup", "time", "nice", "timeout", "xargs",
            "npx", "bunx", "uvx", "!", "{", "if", "then", "else", "elif", "while", "until", "do",
        }
        runners = {"uv": {"run"}, "poetry": {"run"}, "pdm": {"run"}, "hatch": {"run"},
                   "pipx": {"run"}, "npm": {"exec"}, "pnpm": {"exec", "dlx"}, "yarn": {"exec", "dlx"}}
        shells = {"sh", "bash", "zsh", "dash", "fish", "powershell", "pwsh", "cmd"}
        invocations: list[list[str]] = []
        words: list[str] = []
        for token in [*tokens, ";"]:
            if not token or not all(char in separators for char in token):
                words.append(token)
                continue
            while words:
                program = words[0].rsplit("/", 1)[-1].removesuffix(".exe").removesuffix(".cmd")
                skip = 0
                if re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]) or program in launchers:
                    skip = 1
                elif len(words) > 1 and words[1] in runners.get(program, ()):
                    skip = 2
                elif re.fullmatch(r"python(?:\d+(?:\.\d+)?)?|py", program) and "-m" in words:
                    module = words.index("-m")
                    if all(word.startswith("-") for word in words[1:module]):
                        skip = module + 1
                elif program in shells:
                    flag = next((index for index, word in enumerate(words)
                                 if word in {"-c", "-lc", "-ic", "-command", "/c"}), None)
                    if flag is not None and depth < 4:
                        invocations.extend(
                            ReActAgent._shell_invocations(" ".join(words[flag + 1:]), depth + 1))
                        words = []
                        break
                if not skip:
                    words[0] = program
                    invocations.append(words)
                    break
                launcher = program in launchers or skip == 2
                words = words[skip:]
                while launcher and words and (words[0].startswith("-") or words[0].isdigit()):
                    # Launcher options and counts: `xargs -0`, `timeout 60`.
                    words = words[1:]
            words = []
        return invocations

    def _source_tracking_workdir(self) -> Path:
        sandbox = self._sandbox
        current = getattr(sandbox, "current", None)
        if callable(current):
            sandbox = current()
        return Path(getattr(sandbox, "workdir", Path.cwd())).resolve()

    async def _git_worktree_snapshot(self) -> dict[str, str] | None:
        """Fingerprint every currently changed Git path without touching the index."""
        root = self._source_tracking_workdir()
        try:
            argv, env = await asyncio.to_thread(
                prepare_git_read, root, ("status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "."),
                inherited_environment(),
            )
            prefix = await asyncio.to_thread(git_worktree_prefix, root, env)
            process = await asyncio.create_subprocess_exec(
                *argv, cwd=root, env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=hidden_process_creationflags(),
            )
            stdout, _stderr = await asyncio.wait_for(process.communicate(), timeout=10)
        except (OSError, asyncio.TimeoutError):
            logger.warning("source mutation tracking could not inspect Git status", exc_info=True)
            return None
        if process.returncode != 0:
            return None

        records = stdout.split(b"\0")
        paths: set[str] = set()
        index = 0
        while index < len(records):
            record = records[index]
            index += 1
            if len(record) < 4:
                continue
            status = record[:2].decode("ascii", errors="replace")
            paths.add(record[3:].decode("utf-8", errors="surrogateescape"))
            if "R" in status or "C" in status:
                if index < len(records) and records[index]:
                    paths.add(records[index].decode("utf-8", errors="surrogateescape"))
                index += 1

        snapshot: dict[str, str] = {}
        for relative in paths:
            # Porcelain v1 starts at the repository root. Git's prefix
            # also handles a caller using a different spelling of this
            # directory on a case-insensitive volume.
            if not relative.startswith(prefix):
                continue
            local = Path(relative.removeprefix(prefix))
            if local.anchor or ".." in local.parts:
                continue
            target = root / local
            try:
                if target.is_symlink():
                    fingerprint = f"symlink:{os.readlink(target)}"
                elif target.is_file():
                    hasher = hashlib.sha256()
                    with target.open("rb") as handle:
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            hasher.update(chunk)
                    fingerprint = f"file:{hasher.hexdigest()}"
                else:
                    fingerprint = "missing"
            except OSError as exc:
                fingerprint = f"error:{type(exc).__name__}"
            snapshot[local.as_posix()] = fingerprint
        return snapshot

    @staticmethod
    def _changed_snapshot_paths(
        before: dict[str, str],
        after: dict[str, str],
    ) -> set[str]:
        return {
            path
            for path in before.keys() | after.keys()
            if before.get(path, "<clean>") != after.get(path, "<clean>")
        }










    def _source_mutation_failure(self, name: str, args: dict, tool, intent: dict[str, Any]) -> dict | None:
        """Keep workspace source changes on version-aware tools without enforcing a workflow."""
        if (
            tool is None
            or tool.group not in {"code", "files", "git"}
            or tool.risk not in {"write", "execute"}
            or intent["mode"] != "block"
        ):
            return None
        targets = ", ".join(intent["targets"])
        message = f"[SourceMutationBlocked] `{name}` was blocked: {intent['reason']}. Mutation target(s): {targets}."
        files = "each patched file" if targets.startswith("<") else targets
        hint = (
            f"For existing files, read the current version of {files}, then use edit_file or apply_patch. "
            "Create new files with write_file; run a new test or script with execute_shell afterwards."
        )
        return {
            "type": "tool_result",
            "id": "",
            "name": name,
            "args": args,
            "output": "",
            "error": message,
            "code": "source_mutation_requires_file_tool",
            "tool_output": message,
            "duration_ms": 0,
            "error_type": "source_mutation_requires_file_tool",
            "recoverable": True,
            "not_executed": True,
            "retryable": False,
            "recovery_hint": hint,
            "details": {
                "reason": intent["reason"],
                "targets": list(intent["targets"]),
            },
        }

    @staticmethod
    def _int_env(name: str, default: int) -> int:
        try:
            return int(os.getenv(name, str(default)))
        except ValueError:
            return default

    @staticmethod
    def _float_env(name: str, default: float) -> float:
        try:
            return float(os.getenv(name, str(default)))
        except ValueError:
            return default

    def _estimate_tools_cost(self) -> int:
        """Cache the schemas actually exposed before per-turn routing."""
        try:
            if getattr(self, "local_mode", False):
                # An isolated local mode exposes no tools at all, so no tool schema is
                # charged to its prompt.
                return 0
            applied = self._keep_conversation_disclosure()
            if applied is not None:
                return _schema_tokens(applied)
            allowlist = getattr(self, "tool_allowlist", None)
            if allowlist is not None and getattr(self, "minimal_mode", False):
                # Minimal exposes a fixed catalog. Count that catalog,
                # including Code Mode's nested PTC description, instead of
                # charging the context for every registered tool.
                schemas = self.tools.to_openai_tools(names=allowlist)
                return _schema_tokens(self._apply_code_mode(schemas))
            if self.prompt_cache_stable_tools or not self.progressive_tools:
                return _schema_tokens(self.tools.to_openai_tools())
            schemas = self.tools.to_openai_tools(groups={"core"})
            activation = self.tools.activation_tool_schema()
            if activation is not None:
                schemas.append(activation)
            return _schema_tokens(schemas)
        except Exception:
            return 0

    def refresh_tool_token_cost(self) -> None:
        """Synchronize prompt accounting after dynamic registry changes."""
        revision = self.tools.schema_revision
        if revision == self._tool_cost_revision and self._applied_tool_schemas() is None:
            return
        self.context.set_tools_token_cost(self._estimate_tools_cost())
        self._tool_cost_revision = revision

    def invalidate_tool_schema_cache(self) -> None:
        """Force the next turn to rebuild the model-visible tool schemas."""
        self._stable_tool_schema_key = None
        self._stable_tool_schemas = []
        getattr(self.context, "guidance_snapshot", {}).pop("tools", None)
        # Reloading code can change schema accounting without changing the
        # registry revision, so refresh the prompt cost explicitly as well.
        self._tool_cost_revision = -1
        self.refresh_tool_token_cost()

    @property
    def vision_preprocessor(self) -> "VisionPreprocessor":
        preprocessor = getattr(self, "_vision_preprocessor", None)
        if preprocessor is None:
            from .vision_preprocessor import VisionPreprocessor

            cache_root = getattr(self, "_vision_cache_root", None) or (
                Path.cwd() / ".astra" / "image-cache" / "tiles"
            )
            swept = bool(getattr(self, "_vision_staging_swept", False))
            preprocessor = VisionPreprocessor(
                cache_root,
                sweep_stale_staging=not swept,
            )
            self._vision_preprocessor = preprocessor
        return preprocessor

    @vision_preprocessor.setter
    def vision_preprocessor(self, value: "VisionPreprocessor") -> None:
        self._vision_preprocessor = value

    def set_vision_tiles_enabled(self, enabled: bool) -> None:
        """Apply the tiling preference to the next vision request."""
        self.vision_tiles_enabled = bool(enabled)
        self.invalidate_tool_schema_cache()

    def select_vision_tiles(self, tile_set_id: str, tile_ids: list[str]) -> dict:
        """Resolve bounded detail tiles for the currently active request."""
        request_id = self._active_vision_request_id
        if request_id is None:
            from .vision_preprocessor import VisionTileSelectionError

            raise VisionTileSelectionError(
                "Vision tile selection is unavailable outside an active request."
            )
        selection = self.vision_preprocessor.select_tiles(
            tile_set_id,
            tile_ids,
            session_id=self._vision_session_id(),
            request_id=request_id,
        )
        return {
            "data_urls": list(selection.data_urls),
            "labels": list(selection.labels),
            "unserved_ids": list(selection.unserved_ids),
            "remaining_images": selection.remaining_images,
            "remaining_inline_bytes": selection.remaining_inline_bytes,
        }

    def _vision_tile_tool_enabled(self) -> bool:
        """Return whether the current model and preference authorize tiling."""
        config = getattr(self.llm, "config", None)
        policy = getattr(config, "vision_preprocess", None)
        capabilities = getattr(config, "capabilities", frozenset())
        if (
            not self.vision_tiles_enabled
            or getattr(config, "model", "") not in DEEPSEEK_VISION_MODELS
            or "vision" not in capabilities
            or not isinstance(policy, VisionPreprocessPolicy)
        ):
            return False
        integer_fields = (
            policy.tile_width,
            policy.tile_height,
            policy.overlap,
            policy.max_images_per_request,
            policy.max_inline_body_bytes,
        )
        if any(isinstance(value, bool) or not isinstance(value, int) for value in integer_fields):
            return False
        return bool(
            policy.strategy == "tiled"
            and policy.tile_width > 0
            and policy.tile_height > 0
            and 0 <= policy.overlap < min(policy.tile_width, policy.tile_height)
            and policy.max_images_per_request > 0
            and policy.max_inline_body_bytes > 0
            and policy.overflow_strategy == "model_select"
        )

    def _filter_vision_tile_schema(self, schemas: list[dict]) -> list[dict]:
        if self._vision_tile_tool_enabled():
            return schemas
        return [
            schema
            for schema in schemas
            if schema.get("function", {}).get("name") != "read_image_tiles"
        ]

    def _vision_session_id(self) -> str:
        if not self.context.session_path:
            return "default"
        return Path(self.context.session_path).stem or "default"

    def _vision_prompt_content_overrides(self, messages: list[dict] | None = None) -> dict[int, object]:
        """Resolve active provider-only image content onto canonical messages."""
        if messages is None:
            messages = self.context.messages
        overrides: dict[int, object] = {}
        used_indexes: set[int] = set()
        for original_message, storage_content, chat_content in self._active_vision_prompt_overlays:
            match = next(
                (
                    index
                    for index, message in enumerate(messages)
                    if index not in used_indexes and message is original_message
                ),
                None,
            )
            if match is None:
                provenance = original_message.get("provenance", "")
                match = next(
                    (
                        index
                        for index in range(len(messages) - 1, -1, -1)
                        if index not in used_indexes
                        and messages[index].get("role") == "user"
                        and messages[index].get("provenance", "") == provenance
                        and messages[index].get("content") == storage_content
                    ),
                    None,
                )
            if match is not None:
                overrides[match] = chat_content
                used_indexes.add(match)
        return overrides

    @staticmethod
    def _vision_request_id(msg: Msg) -> str:
        request_id = str(msg.metadata.get("request_id") or msg.id or "").strip()
        if request_id:
            return request_id
        request_id = uuid.uuid4().hex
        msg.metadata["request_id"] = request_id
        return request_id

    def _tool_application_key(self, disclosure: str | None = None) -> dict:
        key = {"allowlist": sorted(self.tool_allowlist) if self.tool_allowlist is not None else None,
               "code_mode": self.code_mode_for(), "vision": self._vision_tile_tool_enabled()}
        if (disclosure or self.tools.disclosure) == "deferred":
            # Only then: conversations frozen before disclosure existed keep their applied list.
            key["disclosure"] = "deferred"
        return key

    def _applied_code_mode(self, context: AgentContext) -> str | None:
        applied = getattr(context, "guidance_snapshot", {}).get("tools")
        if not isinstance(applied, dict) or "schemas" not in applied or not isinstance(applied.get("key"), dict):
            return None
        mode = applied["key"].get("code_mode")
        return mode if mode in ("native", "code", "both") else None

    def new_conversation_code_mode(self) -> str:
        """Resolve the preferred tool form for a fresh conversation."""
        if not self.tools_enabled or (self.tool_allowlist is not None and "run_code" not in self.tool_allowlist):
            return "native"
        if self.tool_allowlist is not None:
            # Minimal applies a fixed tool list, including run_code.
            return self.code_mode
        if self.code_mode != "native" and self.run_code_unavailable():
            return "native"
        return self.code_mode

    def code_mode_for(self, context: AgentContext | None = None) -> str:
        applied = self._applied_code_mode(self.context if context is None else context)
        return applied or self.new_conversation_code_mode()

    def _applied_disclosure(self) -> str | None:
        """The disclosure this conversation's tool list was applied with; full for one applied before
        disclosure existed. None when no list has been applied yet: the registry's own then holds."""
        applied = getattr(self.context, "guidance_snapshot", {}).get("tools")
        if not isinstance(applied, dict) or "schemas" not in applied or not isinstance(applied.get("key"), dict):
            return None
        return "deferred" if applied["key"].get("disclosure") == "deferred" else "full"

    def _keep_conversation_disclosure(self) -> list[dict] | None:
        """A conversation keeps the disclosure its tool list was applied with (agent/runtime/AGENTS.md).

        Restoring one applied under another default changes neither the list it is sent nor how its calls
        are read (tool_search, call_tool, direct calls); a new conversation takes the registry's own.
        """
        applied = self._applied_disclosure()
        if applied is None:
            if self._process_disclosure is not None:
                self.tools.disclosure, self._process_disclosure = self._process_disclosure, None
        elif self.tools.disclosure != applied:
            if self._process_disclosure is None:
                self._process_disclosure = self.tools.disclosure
            self.tools.disclosure = applied

        schemas = self._applied_tool_schemas()
        if schemas is None:
            self.tools.conversation_core = None
        else:
            core = self.context.guidance_snapshot["tools"].get("core")
            self.tools.conversation_core = (frozenset(core) if core is not None else
                                           self.tools.core_for_legacy_list({item["function"]["name"] for item in schemas}))
        return schemas

    def _applied_tool_schemas(self) -> list[dict] | None:
        snapshot = getattr(self.context, "guidance_snapshot", {})
        applied = snapshot.get("tools", {})
        if not isinstance(applied, dict) or "schemas" not in applied or not self.prompt_cache_stable_tools:
            return None
        if self.tool_allowlist is not None and not self.minimal_mode:
            return None
        schemas = applied.get("schemas")
        if (not isinstance(schemas, list)
                or applied.get("key") != self._tool_application_key(self._applied_disclosure())
                or not all(isinstance(item, dict) and item.get("type") == "function"
                           and isinstance(item.get("function"), dict)
                           and isinstance(item["function"].get("name"), str) for item in schemas)):
            return None
        return schemas

    def _available_tool_schemas(
        self,
        active_groups: set[str],
        tool_name_counts: dict[str, int],
        blocked_tools: set[str],
        *,
        apply: bool = True,
    ) -> list[dict]:
        if not self.tools_enabled:
            return []
        applied = self._keep_conversation_disclosure() if apply else self._applied_tool_schemas()
        if self.prompt_cache_stable_tools and (
            self.tool_allowlist is None or self.minimal_mode
        ):
            allowlist = (
                tuple(sorted(self.tool_allowlist))
                if self.tool_allowlist is not None
                else None
            )
            snapshot = getattr(self.context, "guidance_snapshot", {})
            application_key = self._tool_application_key()
            if applied is not None:
                return copy.deepcopy(applied)
            quickjs = uses_quickjs(getattr(self, "_sandbox", None))
            key = (
                allowlist,
                tuple(self.tools.tool_names),
                self.tools.schema_revision,
                self.tools.disclosure,
                self.tools.undiscoverable_names(),
                self.code_mode_for(),
                quickjs,
                self._vision_tile_tool_enabled(),
            )
            if key != self._stable_tool_schema_key:
                if self.tool_allowlist is not None:
                    schemas = self.tools.to_openai_tools(names=self.tool_allowlist)
                else:
                    schemas = self.tools.to_openai_tools()
                schemas = self._filter_vision_tile_schema(schemas)
                schemas = self._apply_code_mode(schemas)
                if not apply:
                    return schemas
                self._stable_tool_schema_key = key
                self._stable_tool_schemas = copy.deepcopy(schemas)
            if apply and snapshot.get("version") == 1:
                core = self.tools.core_names()
                snapshot["tools"] = {"key": application_key, "revision": self.tools.schema_revision,
                                     "schemas": copy.deepcopy(self._stable_tool_schemas), "core": sorted(core)}
                if quickjs and self.code_mode_for() != "native":
                    snapshot["tools"]["runtime"] = "quickjs"
                self.tools.conversation_core = core
            # Availability, call budgets and circuit breakers are enforced by
            # the execution layer. Removing schemas mid-loop destroys the
            # provider's cached prefix without adding safety.
            return copy.deepcopy(self._stable_tool_schemas)
        if self.tool_allowlist is not None:
            schemas = self.tools.to_openai_tools(names=self.tool_allowlist)
        elif self.progressive_tools:
            schemas = self.tools.to_openai_tools(groups=active_groups)
            # Code Mode keeps a native escape hatch for approval-gated calls:
            # the PTC subprocess pauses on approval, but a denied, cancelled,
            # or expired decision still needs a native retry route.
            # The model may not have activated the relevant group yet, so source
            # these fallback schemas from the complete registry rather than
            # only from the active groups.
            schemas = self._append_code_mode_fallbacks(schemas)
        else:
            schemas = self.tools.to_openai_tools()
        schemas = self._apply_code_mode(schemas)
        schemas = self._filter_vision_tile_schema(schemas)

        available = []
        for schema in schemas:
            schema_name = schema.get("function", {}).get("name", "")
            if schema_name in blocked_tools:
                continue
            tool_def = self.tools.get(schema_name)
            limit = tool_def.max_calls_per_turn if tool_def is not None else None
            if limit is not None and tool_name_counts.get(schema_name, 0) >= limit:
                continue
            available.append(schema)

        if self.tool_allowlist is None and self.progressive_tools:
            activation = self.tools.activation_tool_schema()
            if activation is not None:
                available.append(activation)
        return available

    def _append_code_mode_fallbacks(self, schemas: list[dict]) -> list[dict]:
        """Add direct interaction tools and fallbacks omitted by routing.

        The normal progressive catalog is intentionally narrow. ``run_code``
        pauses on interactive approval now, but a denied, cancelled, or
        expired decision still needs a native retry route, and progressive
        routing may omit the relevant group (for example, a short follow-up
        such as "retry"), so source these fallback schemas from the complete
        registry rather than only from the routed groups. A strict allowlist
        remains authoritative and is never widened here.
        """
        if self.code_mode_for() != "code" or self.tool_allowlist is not None:
            return schemas

        existing = {
            str(schema.get("function", {}).get("name", ""))
            for schema in schemas
        }
        candidates = self.tools.to_openai_tools()
        fallbacks = []
        for schema in candidates:
            name = str(schema.get("function", {}).get("name", ""))
            if name in existing:
                continue
            if (
                name == "run_code"
                or self._is_code_mode_direct_tool(name)
                or self._is_approval_fallback(name)
            ):
                fallbacks.append(schema)
                existing.add(name)
        return [*schemas, *fallbacks]

    def _apply_code_mode(self, schemas: list[dict]) -> list[dict]:
        """Filter tool schemas by Code Mode.

        ``native`` hides ``run_code``. ``code`` keeps the direct, approval,
        image and disclosure tools and lists the nested bindings on
        ``run_code``. ``both`` exposes the full native list and ``run_code``.
        """

        def schema_name(schema: dict) -> str:
            return str(schema.get("function", {}).get("name", ""))

        mode = self.code_mode_for()
        if mode == "native":
            return [schema for schema in schemas if schema_name(schema) not in CODE_CONTROLS | {"run_code"}]
        quickjs = uses_quickjs(getattr(self, "_sandbox", None))
        if quickjs:
            schemas = list(schemas)
            for idx, schema in enumerate(schemas):
                if schema_name(schema) == "run_code":
                    schemas[idx] = copy.deepcopy(schema)
                    project_quickjs(schemas[idx]["function"])
        names = {schema_name(schema) for schema in schemas}
        if "run_code" not in names or not CODE_CONTROLS.issubset(names):
            if CODE_CONTROLS.intersection(names):
                schemas = [s for s in schemas if schema_name(s) not in CODE_CONTROLS]
            for idx, schema in enumerate(schemas):
                if schema_name(schema) == "run_code" and "yield_time_ms" in schema["function"].get("parameters", {}).get("properties", {}):
                    schemas = list(schemas)
                    schemas[idx] = copy.deepcopy(schema)
                    schemas[idx]["function"]["parameters"]["properties"].pop("yield_time_ms")
        if mode == "both":
            # Minimal Mode deliberately exposes direct native tools alongside
            # PTC.  Keep the strict allowlist visible inside run_code too, so
            # the model does not have to infer the nested namespace from the
            # surrounding tool catalog.
            if self.tool_allowlist is None:
                return schemas
            tool_names = [
                name for name in self.tools.tool_names
                if name in self.tool_allowlist
                and name != "run_code"
                and name not in DISPATCH_TOOLS
                and not self._is_code_mode_direct_tool(name)
            ]
            listing = ", ".join(tool_names)
            prepared = []
            for schema in schemas:
                if schema_name(schema) != "run_code":
                    prepared.append(schema)
                    continue
                item = copy.deepcopy(schema)
                properties = item.get("function", {}).get("parameters", {}).get("properties", {})
                code_param = properties.get("code") if isinstance(properties, dict) else None
                if isinstance(code_param, dict) and listing:
                    existing = code_param.get("description", "")
                    if "Available tools (call as tools.<name>(...))" not in existing:
                        code_param["description"] = (
                            f"{existing}\n\nAvailable tools (call as tools.<name>(...)): {listing}"
                        )
                prepared.append(item)
            return prepared
        run_code = [schema for schema in schemas if schema_name(schema) == "run_code"]
        if not run_code:
            return schemas
        direct_tools = [
            schema
            for schema in schemas
            if self._is_code_mode_direct_tool(schema_name(schema))
        ]
        approval_fallbacks = [
            schema
            for schema in schemas
            if schema_name(schema) != "run_code"
            and not self._is_code_mode_direct_tool(schema_name(schema))
            and self._is_approval_fallback(schema_name(schema))
        ]
        prepared = copy.deepcopy(run_code[0])
        retained = {schema_name(schema) for schema in (prepared, *direct_tools, *approval_fallbacks)}
        image_tools = []
        dispatch_tools = []
        for schema in schemas:
            name = schema_name(schema)
            if name in retained:
                continue
            tool = self.tools.get(name)
            if tool is not None and tool.group == "image":
                image_tools.append(schema)
            elif name in DISPATCH_TOOLS:
                dispatch_tools.append(schema)
            else:
                continue
            retained.add(name)
        visible = [prepared, *direct_tools, *approval_fallbacks, *image_tools, *dispatch_tools]

        def nested_tool(name: str):
            if name == "run_code" or name in DISPATCH_TOOLS or self._is_code_mode_direct_tool(name):
                return None
            return self.tools.get(name)

        explicitly_scoped = self.tool_allowlist is not None or CALL_TOOL in retained
        if self.tool_allowlist is not None:
            candidates = [name for name in self.tools.tool_names if name in self.tool_allowlist]
        elif CALL_TOOL in retained:
            candidates = [schema_name(schema) for schema in schemas]
        else:
            candidates = self.tools.tool_names
        signatures = []
        for name in candidates:
            if name in retained:
                continue
            tool = nested_tool(name)
            if tool is not None and (explicitly_scoped or tool.expose_by_default):
                signatures.append(format_nested_tool_signature(tool, javascript=quickjs))
        callable_native = []
        for schema in visible:
            name = schema_name(schema)
            tool = self.tools.get(name)
            if name != "run_code" and tool is not None and tool.group != "image" and _tool_allowed(self, name):
                callable_native.append(name)

        properties = prepared.get("function", {}).get("parameters", {}).get("properties", {})
        code_param = properties.get("code") if isinstance(properties, dict) else None
        if isinstance(code_param, dict):
            lines = []
            if signatures:
                lines.append("Available tools (call as tools.<name>(...)):")
                lines.extend(f"- {signature}" for signature in signatures)
            if callable_native:
                names = ", ".join(callable_native)
                lines.append(f"Also callable via tools.<name>(...) (full schemas in your tool list): {names}")
            if CALL_TOOL in retained:
                lines.append(
                    "Deferred tools in the catalog: inspect with tool_search first, "
                    "then call via call_tool or tools.<name>(...)."
                )
            if lines:
                code_param["description"] = code_param.get("description", "") + "\n\n" + "\n".join(lines)
        return visible

    def _is_code_mode_direct_tool(self, name: str) -> bool:
        """Return whether a tool must remain a first-class model call."""
        if name in CODE_MODE_DIRECT_TOOLS:
            return True
        tool = self.tools.get(name)
        return tool is not None and tool.result_persistence == "request_local"

    def _is_approval_fallback(self, name: str) -> bool:
        """Keep native escape hatches visible for approval-gated tools.

        A ``run_code`` subprocess pauses on interactive approval and fails
        closed on a denied, cancelled, or expired decision. In ``code`` mode
        the model still needs a native route for that exact call so it can
        retry after a rejection. Permission hooks are included because
        filesystem tools use dynamic path approval while keeping their base
        ``approval`` as ``never``.
        """
        tool = self.tools.get(name)
        return tool is not None and (
            tool.approval != "never" or tool.permission_check is not None
        )

    def _generation_overrides(self) -> dict | None:
        if self.generation_overrides_provider is None:
            # No interaction mode is engaged: apply persona-declared sampling
            # (e.g. a profile's declared temperature) when the active
            # persona profile declares one. Modes still win by swapping the
            # provider, which they save and restore around their session.
            return persona_generation_overrides(
                getattr(self.context, "persona_id", "") or None
            )
        overrides = self.generation_overrides_provider()
        return dict(overrides) if overrides else None

    def _llm_stream(
        self,
        *,
        messages: list[dict],
        tools: list[dict],
        tool_choice: str | dict | None = None,
        omit_tool_choice: bool = False,
        profiler: QueryProfiler | None = None,
    ):
        from .system_prompt_projection import system_prompt_series
        check_work_budget()
        original = messages
        series = system_prompt_series(getattr(self.llm, "config", None), tools)
        projection = getattr(self.context, "system_projection", None)
        if projection is not None:
            messages = projection.project(messages, series)
        # Prefix reuse is optional; never crowd out the answer or defeat the
        # compaction/admission budget just to retain superseded system text.
        projected_tokens = None
        if projection is not None and messages != original:
            estimator = getattr(self.llm, "estimate_tokens", None)
            if estimator is not None:
                projected_tokens = estimator(messages) + _schema_tokens(tools)
                line = self.context.max_prompt_tokens
                if projected_tokens >= min(line, self._window_limit() or line):
                    projection.reset()
                    messages = original
                    projected_tokens = None
        if self._vision_tile_tool_enabled() and (
            getattr(self, "_vision_preprocessor", None) is not None
            or any(
                isinstance(message.get("content"), list)
                and any(
                    isinstance(part, dict) and part.get("type") == "image_url"
                    for part in message["content"]
                )
                for message in messages
            )
        ):
            policy = getattr(self.llm.config, "vision_preprocess", None)
            assert isinstance(policy, VisionPreprocessPolicy)
            self.vision_preprocessor.validate_provider_prompt(messages, policy)
        kwargs: dict[str, Any] = {"messages": messages, "tools": tools}
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        if omit_tool_choice:
            kwargs["omit_tool_choice"] = True
        overrides = self._generation_overrides()
        if overrides:
            kwargs["generation_overrides"] = overrides
        if any(
            isinstance(message.get("content"), list) and any(
                isinstance(part, dict) and part.get("type") == "appshot_image"
                for part in message["content"]
            ) for message in self.context.messages
        ):
            from agent.cli.appshot_admission import appshot_prompt_limit, request_token_bound
            from agent.cli.appshots import AppshotValidationError
            from agent.runtime.llm import _messages_for_capabilities
            if "vision" not in self.llm.config.capabilities:
                # Historical Appshots must not poison ordinary follow-ups after
                # a model switch. Preserve AX text and the adapter's explicit
                # image-unavailable notice; keep owned pixels in session storage.
                # Fresh Appshot admission still requires vision capability.
                messages = _messages_for_capabilities(
                    messages, self.llm.config.capabilities,
                    frozenset(tool.get("function", {}).get("name", "") for tool in tools),
                )
                kwargs["messages"] = messages
            limit = appshot_prompt_limit(self.context, self.llm.config, overrides)
            if request_token_bound(messages, tools, self.llm.config) >= limit:
                if projection is not None and messages != original:
                    projection.reset()
                    projected_tokens = None
                    messages = original
                    if "vision" not in self.llm.config.capabilities:
                        messages = _messages_for_capabilities(
                            messages, self.llm.config.capabilities,
                            frozenset(tool.get("function", {}).get("name", "") for tool in tools),
                        )
                    kwargs["messages"] = messages
                if request_token_bound(messages, tools, self.llm.config) >= limit:
                    raise AppshotValidationError("context_budget_exceeded")
        if projected_tokens is not None:
            self.context.last_prompt_tokens = projected_tokens
        broker = getattr(self, "context_index_broker", None)
        if broker is not None and getattr(broker, "native_memory", False):
            broker.mark_submitted(messages)
        if profiler is not None:
            profiler.set_request(messages, tools, self._active_skill_names)
        remember = getattr(self.context, "remember_request", None)
        if remember is not None:
            if self._request_local_tool_context_ids or self._request_local_image_overlay_messages:
                # The one permitted request can include observations and pixels
                # omitted from history. Neither it nor the preceding request is
                # a valid cache prefix for an immediate or idle summary.
                self.context.forget_request()
            else:
                remember(kwargs["messages"], tools, model=idle_compaction.model_identity(self.llm))
        provider_events = self.llm.chat_stream(**kwargs)
        return filter_message_time_events(stream_with_progress(_stream_with_generation_stats(provider_events)))

    async def _fit_appshot_request_budget(
        self, prompt: list[dict], tools: list[dict], *, user_text: str,
        transient_messages: list[dict] | None = None, profiler=None,
        skill_context: list[dict] | None = None,
    ) -> tuple[list[dict], int | None]:
        """Use the final image/schema bound before dispatch, including plain follow-ups.

        One forced compaction and rebuild is permitted. No provider request or
        input action is replayed, and request-local observations remain attached.
        The synchronous stream guard remains the final fail-closed check.
        """
        if not any(
            isinstance(message.get("content"), list) and any(
                isinstance(part, dict) and part.get("type") == "appshot_image"
                for part in message["content"]
            ) for message in self.context.messages
        ):
            return prompt, None
        from agent.cli.appshot_admission import appshot_prompt_limit, request_token_bound
        from agent.cli.appshots import AppshotValidationError
        from agent.runtime.llm import _messages_for_capabilities

        def bound(messages):
            if "vision" not in self.llm.config.capabilities:
                messages = _messages_for_capabilities(
                    messages, self.llm.config.capabilities,
                    frozenset(tool.get("function", {}).get("name", "") for tool in tools),
                )
            return request_token_bound(messages, tools, self.llm.config)

        limit = appshot_prompt_limit(self.context, self.llm.config, self._generation_overrides())
        if bound(prompt) < limit:
            return prompt, None
        await self._force_request_compaction(
            _schema_tokens(tools), admission=lambda ctx: bound(self._pending_tool_prompt(ctx)) < limit,
        )
        # Compaction changes message indices. Resolve the current user again.
        prompt, estimate = await self._prepare_prompt_for_llm(
            user_text, getattr(self.llm, "estimate_tokens", None),
            transient_messages=transient_messages, profiler=profiler, skill_context=skill_context,
            tool_cost=lambda: _schema_tokens(tools),
        )
        if bound(prompt) >= limit:
            raise AppshotValidationError("context_budget_exceeded")
        return prompt, estimate

    @staticmethod
    def _error_fingerprint(error: str) -> str:
        marker = re.search(r"\[([^\]]+)\]", error)
        status = re.search(r"\b([45]\d\d)\b", error)
        exc_type = re.search(r"\b([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception|Timeout))\b", error)
        stable = ":".join(
            part for part in (
                marker.group(1) if marker else "tool-error",
                status.group(1) if status else "",
                exc_type.group(1) if exc_type else "",
            )
            if part
        )
        if stable != "tool-error":
            return stable
        normalized = re.sub(r"\b\d+\b", "#", error.lower())
        return re.sub(r"\s+", " ", normalized).strip()[:160]

    @staticmethod
    def _is_deterministic_tool_error(error: str, event: dict | None = None) -> bool:
        lower = error.lower()
        normalized_path = lower.replace("\\", "/")
        if event is not None and event.get("error_type") == "overall_timeout":
            # The underlying outage may be transient, but immediately replaying
            # an identical invocation can double a long wait or duplicate paid
            # work. A changed invocation remains available as a recovery path.
            return True
        if event and event.get("name") in {"execute_shell", "execute_python"}:
            receipt = event.get("execution")
            # A program can print arbitrary diagnostics about mutable inputs.
            # A completed nonzero exit still counts towards both retry limits.
            if (isinstance(receipt, dict) and receipt.get("status") == "completed"
                    and type(receipt.get("exit_code")) is int and receipt["exit_code"] > 0
                    and not event.get("outcome_unknown")):
                return False
        if (
            event is not None
            and event.get("error_type") == "execution_failed"
            and event.get("recoverable")
            and "/.astra/processes/" in normalized_path
            and ("permissionerror" in lower or "access is denied" in lower or "拒绝访问" in lower)
        ):
            # This is an internal process-manifest persistence race, not proof
            # that the requested command and arguments will fail again.
            return False
        return any(marker in lower for marker in (
            "filenotfounderror",
            "no such file",
            "image not found",
            "toolinputerror",
            "permissionerror",
            "access is denied",
            "拒绝访问",
        ))

    @staticmethod
    def _fallback_stop_answer(reason: str) -> str:
        return (
            "工具执行已安全停止，避免继续重复调用或扩大错误。"
            f"停止原因：{reason}。"
            "当前已取得的工具结果仍保留在会话中；你可以根据上面的结果继续，或调整条件后让我重试。"
        )

    def _settle_idle_summary(self) -> None:
        """A summary written while the conversation sat idle replaces its older part if the cache has gone."""
        settle = getattr(self.context, "apply_idle_summary", None)
        if settle is not None:
            # Idle compaction turned off since the summary was written: it is dropped, not used.
            cached_for = idle_compaction.cache_seconds_for(self.llm) if idle_compaction.enabled() else None
            settle(idle_compaction.clock(), cached_for)

    async def _prepare_turn(
        self,
        msg: Msg,
    ) -> tuple[bool, int | None, object | None, dict | None]:
        if not msg.has_user_content():
            return False, None, None, None
        self._ensure_session_guidance()
        self._recent_chat_read = msg.metadata.get("recent_chat")
        user_text = msg.get_text()
        continuation = bool(
            re.fullmatch(
                r"\s*(继续|继续吧|接着|接着做|go on|continue)\s*[。.!！]?\s*",
                user_text.lower(),
            )
        )
        if not continuation:
            self._task_mutated_paths.clear()
            self._task_context_paths.clear()
            self._active_skill_names.clear()
            self._verification_required = False
        self._settle_idle_summary()
        observed = await self.drain_observed()
        for obs in observed:
            text = obs.get_text()
            if text:
                self.context.add_user(f"[通知 {obs.sender}]: {text}", provenance="notification")
        user_index = len(self.context.messages)
        source = msg.metadata.get("source")
        provenance = (
            str(source) if source in RUNTIME_TURN_STARTS
            else "goal_continuation" if msg.metadata.get("goal_round")
            # A person may type the exact envelope used for old untagged notifications.
            else "user" if user_text.lstrip().startswith("[通知 ") else ""
        )
        skill_source = not msg.metadata.get("skip_skill_evidence")
        chat_content = msg.to_chat_content()
        storage_content = msg.to_storage_content()
        vision_event = None
        def native_appshot(block):
            return block.type == "image_url" and (block.data.get("appshot_verified") or block.data.get("appshot_media"))

        if self._vision_tile_tool_enabled() and any(
            block.type == "image_url" and not native_appshot(block) for block in msg.content
        ):
            # Keep verified original Appshot bytes opaque to ordinary tiling.
            # Ordinary images in the same message retain existing preprocessing.
            preprocess_blocks = [
                ContentBlock("appshot_passthrough", block.data) if native_appshot(block) else block
                for block in msg.content
            ]

            def restore_appshots(blocks):
                return [
                    ContentBlock("image_url", block.data) if block.type == "appshot_passthrough" else block
                    for block in blocks
                ]
            policy = getattr(self.llm.config, "vision_preprocess", None)
            assert policy is not None
            try:
                bundle = self.vision_preprocessor.prepare_blocks(
                    preprocess_blocks,
                    policy=policy,
                    enabled=True,
                    session_id=self._vision_session_id(),
                    request_id=self._active_vision_request_id or "",
                    occurrence_id=f"user:{self._active_vision_request_id}:initial",
                )
            except _vision_preprocess_error_types():
                # The provider-facing bundle is fail-closed, but the user's
                # original attachment placeholder remains durable and retryable.
                self.context.add_user(storage_content, skill_source=skill_source, provenance=provenance)
                await self.context.save_async()
                raise
            chat_msg = Msg(
                sender=msg.sender,
                role=msg.role,
                content=restore_appshots(bundle.chat_blocks),
                metadata=msg.metadata,
            )
            storage_msg = Msg(
                sender=msg.sender,
                role=msg.role,
                content=restore_appshots(bundle.storage_blocks),
                metadata=msg.metadata,
            )
            chat_content = chat_msg.to_chat_content()
            storage_content = storage_msg.to_storage_content()
            vision_event = {
                "type": "vision_preprocess",
                "message": bundle.status,
                "protected": bundle.protected,
                "protected_local_images": bundle.protected_local_images,
                "unprotected_external_images": bundle.unprotected_external_images,
            }
        canonical_content = storage_content if storage_content != chat_content else chat_content
        self.context.add_user(canonical_content, skill_source=skill_source, provenance=provenance)
        msg.metadata["in_history"] = True  # from here on, the conversation knows this request
        if (msg.metadata.get("source") in {"command_workflow", "peer_message", "background_completion"}
                and msg.metadata.get("display_command")):
            self.context.messages[user_index]["display_command"] = msg.metadata["display_command"]
        if storage_content == chat_content:
            storage_content = None
        if storage_content is not None:
            # History already holds the placeholder; the image reaches the
            # provider only through this overlay, resolved by message identity.
            self._active_vision_prompt_overlays.append(
                (self.context.messages[user_index], storage_content, chat_content)
            )
        return True, user_index, storage_content, vision_event

    def _assistant_message(
        self,
        content: str,
        tool_calls: list | None,
        reasoning_content: str = "",
        provider_state: dict | None = None,
    ) -> dict:
        msg: dict[str, Any] = {"role": "assistant", "content": content}
        capabilities = getattr(getattr(self.llm, "config", None), "capabilities", frozenset())
        if reasoning_content and "reasoning" in capabilities:
            # DeepSeek V4 thinking mode requires this field to be replayed,
            # especially for assistant messages that contain tool calls.
            msg["reasoning_content"] = reasoning_content
        if tool_calls:
            persistent_calls = []
            for tc in tool_calls:
                arguments = self._persistent_tool_call_arguments(tc)
                tool = self.tools.get(str(tc.get("name") or ""))
                if tool is not None and tool.name == CALL_TOOL:
                    tool = self.tools.get(self._dispatch_target(tc)[0]) or tool
                self.context.append_raw_tool_call({
                    "type": "raw_tool_call",
                    "call_id": str(tc.get("id") or ""),
                    "name": str(tc.get("name") or "tool"),
                    "arguments": arguments,
                    "argument_persistence": tool.argument_persistence if tool is not None else "durable",
                })
                persistent_calls.append({
                    "id": tc["id"], "type": "function",
                    "function": {"name": tc["name"], "arguments": arguments},
                })
            msg["tool_calls"] = persistent_calls
        if provider_state:
            from .codex_wire import signature
            if provider_state.get("signature") == signature(msg):
                msg["_provider_state"] = provider_state
        return msg

    def _persistent_tool_call_arguments(self, tool_call: dict[str, Any]) -> str:
        """Return model tool arguments safe for events and durable history.

        Request-local tools declare an ``argument_redactor`` (keeps structure,
        hides sensitive fields); tools without one fall back to a content-free
        placeholder shape. Tool-specific redactors may retain ordinary values
        while excluding only credential-bearing or otherwise private fields.
        """
        raw = str(tool_call.get("arguments") or "")
        tool = self.tools.get(str(tool_call.get("name") or ""))
        if tool is not None and tool.name == CALL_TOOL:
            return self._persistent_dispatch_arguments(raw)
        if tool is None or tool.argument_persistence == "durable":
            return raw
        try:
            parsed = parse_tool_arguments(raw)
        except ToolArgumentError:
            safe = {
                "request_local_placeholder": True,
                "argument_keys": [],
                "collection_sizes": {},
            }
        else:
            safe = self.tools.persistence_safe_args(tool, parsed)
        return json.dumps(safe, ensure_ascii=False, separators=(",", ":"))

    def _persistent_dispatch_arguments(self, raw: str) -> str:
        """call_tool's arguments for events and history, its target's arguments redacted as that tool requires."""
        target, inner, problem = self._dispatch_target({"arguments": raw})
        tool = self.tools.get(target) if target else None
        if problem or inner is None or tool is None or tool.argument_persistence == "durable":
            return raw
        safe = self.tools.persistence_safe_args(tool, inner)
        return json.dumps({"name": target, "arguments": safe}, ensure_ascii=False, separators=(",", ":"))

    def _dispatch_target(self, tool_call: dict) -> tuple[str, dict | None, str]:
        """A call_tool call's target, the target's arguments, and why it cannot run ("" when it can)."""
        try:
            args = parse_tool_arguments(tool_call.get("arguments", ""))
        except ToolArgumentError as exc:
            return "", None, f"[ToolInputError] {CALL_TOOL}: {exc}"
        target = str(args.get("name") or "").strip()
        inner = args.get("arguments")
        if isinstance(inner, str):
            try:
                inner = json.loads(inner) if inner.strip() else {}
            except json.JSONDecodeError:
                return target, None, f"[ToolInputError] {CALL_TOOL}: the arguments for {target} are not valid JSON."
        if inner is None:
            inner = {}
        if not target:
            return "", None, f"[ToolInputError] {CALL_TOOL}: name is required."
        if not isinstance(inner, dict):
            return target, None, f"[ToolInputError] {CALL_TOOL}: arguments must be an object."
        if target in DISPATCH_TOOLS:
            return target, None, f"[ToolInputError] {CALL_TOOL} cannot call {target}; call {target} directly."
        return target, inner, ""

    def _sent_tool_names(self) -> set[str]:
        """The tools this conversation's requests carry."""
        schemas = self._applied_tool_schemas()
        if schemas is None:
            schemas = self._stable_tool_schemas
        return {str(item.get("function", {}).get("name") or "") for item in schemas or []}

    def _loaded_deferred_tools(self) -> set[str]:
        """Deferred tools whose definitions a result in this conversation's history handed over.

        Results carry an internal receipt, kept outside the provider projection. Legacy
        deferred histories without receipts redisclose on first use without rewriting history.
        Compaction drops a result and its receipt together.
        """
        loaded: set[str] = set()
        for message in self.context.messages:
            if message.get("role") != "tool":
                continue
            receipt = message.get("_tool_disclosures")
            if isinstance(receipt, list):
                loaded.update(name for name in receipt if isinstance(name, str))
        return loaded

    def _resolve_tool_dispatch(self, tool_calls: list[dict]) -> tuple[list[dict], dict[str, dict]]:
        """Run call_tool calls as the tools they name (specs/tool-disclosure.md §4.4).

        History keeps the model's own call; execution, approvals, repeat guards, events and the interface
        see the named tool. Returns the calls to run and, by call id, the result of each that cannot run:
        a tool that was not loaded (or was called directly) is handed over, so the next call can run it.
        """
        sent = self._sent_tool_names()
        if CALL_TOOL not in sent:
            return tool_calls, {}

        def _is_folded_into_run_code(name: str) -> bool:
            return "run_code" in sent and run_code_only_tool(self.tools, name, sent) is not None

        loaded: set[str] | None = None
        resolved: list[dict] = []
        refused: dict[str, dict] = {}
        for tc in tool_calls:
            name = str(tc.get("name") or "")
            direct = name != CALL_TOOL and name not in sent and (
                self.tools.is_deferred(name) or _is_folded_into_run_code(name)
            )
            if name != CALL_TOOL and not direct:
                resolved.append(tc)
                continue
            if direct:
                target, problem = name, ""
                try:
                    inner: dict | None = parse_tool_arguments(tc.get("arguments", ""))
                except ToolArgumentError:
                    inner = {}
            else:
                target, inner, problem = self._dispatch_target(tc)
            tool = self.tools.get(target) if target else None
            if not problem and _is_folded_into_run_code(target):
                problem = (
                    f"{target} is available inside run_code in this conversation; "
                    f"call it as await tools.{target}(...) inside run_code."
                )
            elif not problem and (tool is None or not tool.discoverable or not tool.expose_by_default):
                problem = (f"[ToolNotFound] {target} is not a tool you can call. "
                           f"Use {SEARCH_TOOL} to find one.")
                if tool and tool.hidden_reason and not tool.discoverable:
                    problem = tool.hidden_reason
                elif tool and tool.allow_hidden_execution and target in self._loaded_deferred_tools():
                    problem += " " + tool.description
            call_id = str(tc.get("id") or "")
            shown = {**tc, "name": target, "arguments": json.dumps(inner or {}, ensure_ascii=False)} if tool else tc
            if problem:
                refused[call_id] = {"name": target or CALL_TOOL, "error": problem, "code": "tool_dispatch"}
                resolved.append(shown)
                continue
            assert tool is not None and inner is not None
            if target not in sent:
                if loaded is None:
                    loaded = self._loaded_deferred_tools()
                if direct or target not in loaded:
                    note = (f"{target} did not run: it is not in your tool list. Its definition is below; "
                            f"call it with {CALL_TOOL}." if direct else
                            f"{target} did not run: it was not loaded yet. Its definition is below; "
                            f"call it again with {CALL_TOOL}.")
                    refused[call_id] = {"name": target, "error": loaded_result([tool], note),
                                        "code": "tool_not_loaded", "_tool_disclosures": [target]}
                    resolved.append(shown)
                    continue
            resolved.append(shown)
        return resolved, refused

    def _validated_tool_calls(
        self,
        tool_calls: list[dict] | None,
        finish_reason: str,
        usage: dict | None,
    ) -> tuple[list[dict] | None, ToolFailure | None]:
        """Validate and canonicalize tool arguments before history or execution."""
        if not tool_calls:
            return tool_calls, None

        output_limited = finish_reason.lower() in OUTPUT_LIMIT_REASONS
        validated: list[dict] = []
        seen_ids: set[str] = set()
        for tc in tool_calls:
            tc = self.tools.normalize_empty_call(tc)
            name = str(tc.get("name") or "")
            call_id = str(tc.get("id") or "")
            raw_args = tc.get("arguments", "")
            tool_def = self.tools.get(name)
            request_local_args = (
                tool_def is not None
                and tool_def.argument_persistence == "request_local"
            )
            try:
                parsed = validate_tool_call(tc, seen_ids, output_limited=output_limited)
            except ToolArgumentError as exc:
                provider_stop_mismatch = (
                    isinstance(raw_args, str)
                    and len(raw_args) >= 512
                    and self._looks_like_incomplete_json(raw_args)
                )
                truncated = output_limited or provider_stop_mismatch
                code = "tool_call_truncated" if truncated else "invalid_arguments"
                completion_tokens = (usage or {}).get("completion_tokens")
                if code == "tool_call_truncated":
                    message = (
                        f"OUTPUT LIMIT · {name or 'tool'} · incomplete arguments were discarded; "
                        "the tool was not executed."
                    )
                    hint = "Retry with a smaller edit, apply_patch, or transactional file chunks."
                else:
                    message = (
                        f"INVALID ARGUMENTS · {name or 'tool'} · malformed tool JSON was discarded; "
                        "the tool was not executed."
                    )
                    hint = "Submit one complete JSON object matching the tool schema."
                raw_prefix = (
                    raw_args[:512]
                    if isinstance(raw_args, str) and not request_local_args
                    else ""
                )
                path_match = re.search(r'"path"\s*:\s*"([^"]*)', raw_prefix)
                path_hint = path_match.group(1) if path_match else ""
                prefix_digest = (
                    hashlib.sha256(raw_prefix.encode("utf-8")).hexdigest()
                    if raw_prefix else ""
                )
                fingerprint = "|".join((
                    name or "tool",
                    "request-local" if request_local_args else path_hint,
                    prefix_digest[:16],
                    finish_reason or "unknown",
                ))
                diagnostic_arguments: object = (
                    {
                        "request_local_placeholder": True,
                        "argument_chars": len(raw_args) if isinstance(raw_args, str) else 0,
                    }
                    if request_local_args
                    else raw_args if isinstance(raw_args, str) else repr(raw_args)
                )
                artifact_ref = self.context.append_diagnostic({
                    "type": "tool_call_failure",
                    "code": code,
                    "tool_name": name,
                    "call_id": call_id,
                    "finish_reason": finish_reason or "unknown",
                    "usage": dict(usage or {}),
                    "parse_error": str(exc),
                    "raw_arguments": diagnostic_arguments,
                })
                return None, ToolFailure(
                    code=code,
                    message=message,
                    # Nothing ran, so the model may send the call again (bounded by the loop).
                    retryable=True,
                    recovery_hint=hint,
                    tool_name=name,
                    call_id=call_id,
                    partial=bool(raw_args),
                    details={
                        "finish_reason": finish_reason or "unknown",
                        "finish_reason_mismatch": provider_stop_mismatch and not output_limited,
                        "argument_chars": len(raw_args) if isinstance(raw_args, str) else 0,
                        "completion_tokens": completion_tokens,
                        "parse_error": str(exc),
                        "path": path_hint,
                        "argument_prefix_sha256": prefix_digest,
                        "fingerprint": fingerprint,
                    },
                    artifact_ref=artifact_ref,
                )
            canonical = dict(tc)
            context_open_placeholder = name == "context_open" and has_context_open_placeholder(parsed)
            if context_open_placeholder or (request_local_args and "request_local_placeholder" in parsed):
                # The model imitated the internal redaction placeholder
                # instead of emitting real schema arguments (seen with
                # computer_act after the placeholder leaked into history).
                # Reject with a teaching hint rather than a cryptic schema
                # failure downstream.
                marker = "redacted handle placeholder" if context_open_placeholder else "request_local_placeholder"
                artifact_ref = self.context.append_diagnostic({
                    "type": "tool_call_failure",
                    "code": "invalid_arguments",
                    "tool_name": name,
                    "call_id": call_id,
                    "finish_reason": finish_reason or "unknown",
                    "usage": dict(usage or {}),
                    "parse_error": (
                        f"arguments contained the {marker} "
                        "redaction marker instead of real tool arguments"
                    ),
                    "raw_arguments": {
                        "request_local_placeholder": True,
                        "argument_chars": len(raw_args) if isinstance(raw_args, str) else 0,
                    },
                })
                return None, ToolFailure(
                    code="invalid_arguments",
                    message=(
                        f"INVALID ARGUMENTS · {name} · arguments contained the internal "
                        f"{marker} redaction marker; the tool was not executed."
                    ),
                    retryable=True,
                    recovery_hint=(
                        CONTEXT_OPEN_RECOVERY_HINT if context_open_placeholder else
                        "Emit real arguments matching the tool schema (for example "
                        "snapshot_id and actions for computer_act). The "
                        "request_local_placeholder / argument_keys / collection_sizes "
                        "fields are internal redaction markers and are never accepted as input."
                    ),
                    tool_name=name,
                    call_id=call_id,
                    partial=False,
                    details={
                        "finish_reason": finish_reason or "unknown",
                        "argument_chars": len(raw_args),
                        "request_local_placeholder_rejected": True,
                    },
                    artifact_ref=artifact_ref,
                )
            canonical["id"] = call_id
            canonical["name"] = name
            canonical["arguments"] = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
            validated.append(canonical)
        return validated, None

    def _assistant_prefill_enabled(self) -> bool:
        """Use provider-specific prefill only when the model opts in."""
        capabilities = getattr(
            getattr(self.llm, "config", None),
            "capabilities",
            frozenset(),
        )
        return "assistant_prefill" in capabilities

    @staticmethod
    def _merge_assistant_prefill(prefix: str, continuation: str) -> str:
        """Reconstruct JSON from providers returning a suffix or full value."""
        if continuation.startswith(prefix):
            return continuation
        try:
            replacement = json.loads(continuation)
        except (json.JSONDecodeError, TypeError):
            return prefix + continuation
        return continuation if isinstance(replacement, dict) else prefix + continuation

    @staticmethod
    def _looks_like_incomplete_json(raw: str) -> bool:
        """Detect a long call cut inside a string/container despite a bad stop reason."""
        stack: list[str] = []
        in_string = False
        escaped = False
        pairs = {"}": "{", "]": "["}
        for char in raw:
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char in "[{":
                stack.append(char)
            elif char in "]}":
                if not stack or stack[-1] != pairs[char]:
                    return False
                stack.pop()
        return in_string or bool(stack)

    @staticmethod
    def _tool_signature(tc: dict) -> str:
        name = tc.get("name", "")
        raw_args = tc.get("arguments", "")
        try:
            parsed = json.loads(raw_args) if raw_args else {}
            args = json.dumps(parsed, sort_keys=True, ensure_ascii=False)
        except json.JSONDecodeError:
            args = raw_args.strip()
        return f"{name}:{args}"

    def _persistent_tool_signature_label(self, signature: str) -> str:
        """Hide request-local arguments when a circuit reason becomes durable."""
        name = signature.partition(":")[0]
        tool = self.tools.get(name)
        if tool is not None and tool.argument_persistence == "request_local":
            return f"{name}:[request-local arguments omitted]"
        return signature

    @staticmethod
    def _prepend_latest_user_context(prompt: list[dict], block: str, *, skip: int = 0) -> bool:
        """Put a block before the latest user message, leaving out the last ``skip`` of them."""
        for item in reversed(prompt):
            if item.get("role") != "user":
                continue
            if skip:
                skip -= 1
                continue
            content = item.get("content", "")
            if isinstance(content, str):
                item["content"] = f"{block}\n\n{content}"
            elif isinstance(content, list):
                item["content"] = [{"type": "text", "text": block}, *content]
            else:
                item["content"] = f"{block}\n\n{content}"
            return True
        return False

    def _added_within_turn(self) -> int:
        """How many of the latest user messages are steering, which joined a turn that was running.

        A block attached to the turn's own message stays there, where earlier requests had it."""
        count = 0
        for message in reversed(self.context.messages):
            if message.get("role") == "user":
                if message.get("provenance") != USER_STEERING:
                    return count
                count += 1
        return 0

    def _prompt_with_runtime_context(self, prompt: list[dict]) -> list[dict]:
        if self.runtime_context_provider is not None:
            try:
                runtime_block = str(self.runtime_context_provider() or "").strip()
            except Exception:
                logger.exception("runtime context provider failed")
                runtime_block = ""
            if runtime_block:
                if prompt and prompt[0].get("role") == "system":
                    prompt[0]["content"] = f"{prompt[0].get('content', '')}\n\n{runtime_block}"
                else:
                    prompt.insert(0, {"role": "system", "content": runtime_block})
        # Interaction modes use a strict allowlist and have their own
        # protocol-backed state semantics. Preserve their existing adjacent
        # runtime-state layout; the cache-stable work-mode projection must
        # not change Bar Atomic/Stream behavior.
        if self.tool_allowlist is not None and self.runtime_turn_context_provider is not None:
            try:
                turn_block = str(self.runtime_turn_context_provider() or "").strip()
            except Exception:
                logger.exception("runtime turn context provider failed")
                turn_block = ""
            if turn_block:
                wrapped = (
                    "[SYSTEM-SUPPLIED CURRENT RUNTIME STATE — authoritative, not user text]\n"
                    f"{turn_block}\n"
                    "[END CURRENT RUNTIME STATE]"
                )
                self._prepend_latest_user_context(prompt, wrapped, skip=self._added_within_turn())
        return prompt

    def _auto_image_message_from_tool_event(
        self,
        event: dict,
        *,
        occurrence_id: str,
    ) -> tuple[object, object, dict | None] | None:
        if getattr(self._sandbox, "remote_workspace", False) is True:
            # A filename printed by a guest process is text, never a host image attachment.
            return None
        image = tool_event_image_kind(event)
        if image is None:
            return None
        kind, payload = image
        image_data_urls = payload.get("image_data_urls") or []
        if kind == "request_local":
            if not occurrence_id:
                raise self._tool_image_preprocess_error(
                    "A request-local tool image lacked a stable call identity"
                )
            detail = str(payload.get("detail") or "original")
            if detail not in {"auto", "low", "high", "original"}:
                detail = "original"
            raw_labels = payload.get("image_labels")
            labels = (
                list(raw_labels)
                if isinstance(raw_labels, list)
                and len(raw_labels) == len(image_data_urls)
                and all(isinstance(label, str) for label in raw_labels)
                else [""] * len(image_data_urls)
            )
            blocks = [ContentBlock.text(
                "系统提示：以下是工具刚生成并仅限本次请求使用的已验证桌面截图。请直接查看像素后继续。"
            )]
            for data_url, label in zip(image_data_urls, labels):
                if label.strip():
                    blocks.append(ContentBlock.text(label.strip()))
                blocks.append(ContentBlock.image_url(data_url, detail=detail))
            source_msg = Msg(sender="tool", role="user", content=blocks)
            storage_msg = Msg(
                sender="tool",
                role="user",
                content=[ContentBlock.text(
                    "[Request-local Computer Use screenshot omitted after its one permitted model request.]"
                )],
            )
            return source_msg.to_chat_content(), storage_msg.to_storage_content(), None
        if kind == "tiles":
            if not occurrence_id:
                raise self._tool_image_preprocess_error(
                    "A tool-produced image lacked a stable call identity"
                )
            raw_labels = payload.get("image_labels")
            labels = (
                list(raw_labels)
                if isinstance(raw_labels, list)
                and len(raw_labels) == len(image_data_urls)
                and all(isinstance(label, str) for label in raw_labels)
                else [""] * len(image_data_urls)
            )
            blocks = [ContentBlock.text(
                "系统提示：以下是本次请求中原子验证并选定的原像素细节图块。请直接查看像素后回答。"
            )]
            for data_url, label in zip(image_data_urls, labels):
                if label.strip():
                    blocks.append(ContentBlock.text(label.strip()))
                blocks.append(ContentBlock.image_url(data_url, detail="original"))
            source_msg = Msg(sender="tool", role="user", content=blocks)
            return (
                source_msg.to_chat_content(),
                source_msg.to_storage_content(),
                None,
            )
        paths = payload.get("image_paths") or payload.get("paths") or []
        if not occurrence_id:
            raise self._tool_image_preprocess_error(
                "A tool-produced image lacked a stable call identity"
            )

        question = str(payload.get("question") or "").strip()
        intro = "系统提示：工具刚附加了以下图片。请直接查看图片内容并基于实际画面回答，不要只根据 prompt、文件名或路径猜测。"
        if question:
            # The model wrote this when it called the tool; it is not the user's wording.
            intro += f"\n调用工具时注明要检查的内容：{question}"
        detail = str(payload.get("detail") or "auto")
        if detail not in {"auto", "low", "high", "original"}:
            detail = "auto"
        raw_labels = payload.get("image_labels")
        labels = (
            list(raw_labels)
            if isinstance(raw_labels, list)
            and len(raw_labels) == len(paths)
            and all(isinstance(label, str) for label in raw_labels)
            else [""] * len(paths)
        )

        tiling_required = self._vision_tile_tool_enabled()
        max_bytes = int(os.getenv("MAX_AUTO_TOOL_IMAGE_BYTES", str(10 * 1024 * 1024)))
        blocks = [ContentBlock.text(intro)]
        # Images the result names but the model will not be shown, with the reason.
        not_attached: list[str] = []
        for raw_path, label in zip(paths, labels):
            shown_name = Path(str(raw_path)).name or str(raw_path)
            try:
                path = Path(str(raw_path)).expanduser()
                if not path.is_absolute():
                    path = Path.cwd() / path
                path = path.resolve()
                is_file = path.is_file()
                file_size = path.stat().st_size if is_file else 0
            except (OSError, RuntimeError) as exc:
                if tiling_required:
                    raise self._tool_image_preprocess_error(
                        "Unable to access a tool-produced local image"
                    ) from exc
                not_attached.append(f"{shown_name}（无法访问）")
                continue
            if not is_file:
                if tiling_required:
                    raise self._tool_image_preprocess_error(
                        "A tool-produced local image is not a regular file"
                    )
                not_attached.append(f"{shown_name}（文件不存在或不是普通文件）")
                continue
            if file_size > max_bytes:
                if tiling_required:
                    raise self._tool_image_preprocess_error(
                        "A tool-produced local image exceeded the safe materialization limit"
                    )
                not_attached.append(f"{shown_name}（{file_size} 字节，超过 {max_bytes} 字节的上限）")
                continue
            mime, _ = mimetypes.guess_type(str(path))
            if mime == "image/jpg":
                mime = "image/jpeg"
            if mime not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                if tiling_required:
                    raise self._tool_image_preprocess_error(
                        "A tool-produced local image has an unsupported format"
                    )
                not_attached.append(f"{shown_name}（不支持的格式）")
                continue
            try:
                block = ContentBlock.local_image(path.read_bytes(), mime, str(path), detail=detail)
            except OSError as exc:
                if tiling_required:
                    raise self._tool_image_preprocess_error(
                        "Unable to read a tool-produced local image"
                    ) from exc
                not_attached.append(f"{shown_name}（读取失败）")
                continue
            if label.strip():
                blocks.append(ContentBlock.text(label.strip()))
            blocks.append(block)

        if not_attached:
            # The tool result says its images are attached; say which are not,
            # so the model does not describe a picture it was never shown.
            note = "以下图片没有附加，你看不到它们的内容：" + "；".join(not_attached)
            if len(blocks) == 1:
                blocks = [ContentBlock.text("系统提示：工具结果提到了图片，但" + note)]
            else:
                blocks.append(ContentBlock.text(note))
        elif len(blocks) == 1:
            return None
        source_msg = Msg(sender="tool", role="user", content=blocks)
        chat_content = source_msg.to_chat_content()
        storage_blocks = list(blocks)
        vision_event = None
        if self._vision_tile_tool_enabled():
            policy = getattr(self.llm.config, "vision_preprocess", None)
            assert policy is not None
            bundle = self.vision_preprocessor.prepare_blocks(
                blocks,
                policy=policy,
                enabled=True,
                session_id=self._vision_session_id(),
                request_id=self._active_vision_request_id or "",
                occurrence_id=occurrence_id,
            )
            chat_content = Msg(
                sender="tool",
                role="user",
                content=list(bundle.chat_blocks),
            ).to_chat_content()
            storage_blocks = list(bundle.storage_blocks)
            vision_event = {
                "type": "vision_preprocess",
                "message": bundle.status,
                "protected": bundle.protected,
                "protected_local_images": bundle.protected_local_images,
                "unprotected_external_images": bundle.unprotected_external_images,
            }
        if event.get("name") == "read_image_tiles":
            storage_blocks = [
                ContentBlock.image_url(
                    str(block.data.get("url", "")),
                    detail=str(block.data.get("detail") or "auto"),
                )
                if block.type == "image_url"
                else block
                for block in storage_blocks
            ]
        storage_content = Msg(
            sender="tool",
            role="user",
            content=storage_blocks,
        ).to_storage_content()
        return chat_content, storage_content, vision_event

    @staticmethod
    def _tool_image_preprocess_error(reason: str) -> "VisionPreprocessError":
        from .vision_preprocessor import VisionPreprocessError

        return VisionPreprocessError(
            f"{reason}. Astra did not silently send a provider-downscaled substitute; "
            "disable vision tiles explicitly to restore direct sending."
        )

    def _with_current_tool_results(
        self, prompt: list[dict], transient_messages: list[dict] | None = None,
    ) -> list[dict]:
        # Old tool results go as the history holds them: clearing one would rewrite an earlier
        # message, and the provider would read everything after it again uncached. The complete
        # texts that only this request carries replace their previews here.
        diagnostics = current_notes(transient_messages)
        if not self._fresh_tool_context and not diagnostics:
            return prompt
        # IDs are unique within one response only. Only results after
        # the latest assistant call belong to the pending request, even
        # with trailing image, steering or runtime context messages.
        prepared = list(prompt)
        for index in range(len(prompt) - 1, -1, -1):
            item = prompt[index]
            if item.get("role") == "assistant":
                break
            if item.get("role") != "tool":
                continue
            call_id = str(item.get("tool_call_id") or "")
            fresh = self._fresh_tool_context.get(call_id)
            if note := diagnostics.get(call_id):
                content = fresh if fresh is not None else item.get("content", "")
                if isinstance(content, str):
                    fresh = content + "\n" + note
            if fresh is not None:
                prepared[index] = {**item, "content": fresh}
        return prepared

    def _pending_tool_prompt(self, context: AgentContext) -> list[dict]:
        """Include current scene state, full results and request-only image overlays."""
        prompt = context.get_prompt(content_overrides=self._vision_prompt_content_overrides(context.messages))
        prompt = self._prompt_with_runtime_context(without_context_open_placeholders(prompt))
        return self._with_current_tool_results(prompt)

    async def _read_recent_chat(self) -> RecentChat | None:
        if self._recent_chat_read is not None:
            return self._recent_chat_read[0]
        if self.recent_chat_provider is None:
            return None
        try:
            return await self.recent_chat_provider()
        except Exception:
            logger.exception("recent chat provider failed")
            return None

    async def _prepare_prompt_for_llm(
        self,
        user_text: str,
        estimate_tokens,
        trace_ctx: TraceContext | None = None,
        transient_messages: list[dict] | None = None,
        current_user_index: int | None = None,
        profiler: QueryProfiler | None = None,
        within_turn: bool = False,
        skill_context: list[dict] | None = None,
        tool_cost: Callable[[], int] | None = None,
    ) -> tuple[list[dict], int | None]:
        """The request's messages and their estimate, compacting the history first past its threshold.

        ``within_turn``: a request after the turn's first one, which may pass the compaction line
        (``AgentContext.compaction_threshold``).
        """
        # MCP servers may change their tool list between turns. Refresh the
        # schema overhead before deciding whether the context needs compaction.
        self.refresh_tool_token_cost()
        # Cancellation can interrupt a turn after assistant tool_calls were
        # recorded but before every tool result was appended. Never send that
        # transient protocol state to the next provider request.
        profile = profiler or QueryProfiler(
            enabled=False,
            session_id="",
            request_id="",
            step=0,
            model="",
            root=Path.cwd(),
        )
        with profile.phase("sanitize_tool_history"):
            self.context.sanitize_tool_history()
        session_id = self.context.session_scope
        if current_user_index is None:
            current_user_index = next(
                (
                    index
                    for index in range(len(self.context.messages) - 1, -1, -1)
                    if self.context.messages[index].get("role") == "user"
                ),
                None,
            )
        cache_key = self._memory_turn_key or f"turn:{current_user_index}"
        work_mode = self.tool_allowlist is None and not self.minimal_mode and not self.local_mode
        if cache_key != self._turn_context_key:
            self._working_plan = None
            blocks = []
            standing_memory = ""
            recent_chat = await self._read_recent_chat() if work_mode else None
            recalled: list[str] = []
            recalled_ids: list[str] = []
            context_index_broker = getattr(self, "context_index_broker", None)
            task_text = ""
            active_memory_text = ""
            # Interaction sandboxes such as Night Bar disable memory by
            # temporarily detaching memory_store. Freeze the resulting pack
            # once per user turn so TaskRun checkpoints cannot mutate the
            # already-cached prefix between tool iterations.
            with profile.phase("memory_and_turn_context"):
                workspace_key = self._memory_workspace_key()
                if self.memory_router is not None and self.memory_store is not None:
                    pack = await self.memory_router.build_context(session_id=session_id, workspace_key=workspace_key)
                    memory_block = pack.render(include_core=not work_mode)
                    if work_mode:
                        standing_memory = pack.core
                        self._working_plan = pack.working_plan
                    if getattr(context_index_broker, "native_memory", False):
                        task_text = pack.task
                        active_memory_text = "\n".join((pack.core, pack.working, pack.task))
                    if memory_block:
                        blocks.append(memory_block)
                elif self.memory_store is not None:
                    if work_mode:
                        standing_memory = self.memory_store.format_core_prompt(workspace_key)
                        memory_block, self._working_plan = self.memory_store.working_context(session_id)
                    else:
                        memory_block = self.memory_store.format_prompt(session_id, workspace_key)
                    if memory_block:
                        blocks.append(memory_block)
                context_index_broker = getattr(self, "context_index_broker", None)
                if (
                    context_index_broker is not None
                    and self.tool_allowlist is None
                    and not str(user_text).lstrip().startswith("/")
                ):
                    try:
                        from .context_index.session_source import (
                            active_context_fingerprints,
                        )
                        from .context_index.workspace import resolve_workspace

                        index_pack = await context_index_broker.build(
                            user_text,
                            request_id=cache_key,
                            session_id=session_id,
                            workspace=resolve_workspace(Path.cwd()),
                            now=datetime.now(zone(local_timezone_name())),
                            active_fingerprints=active_context_fingerprints(
                                self.context.messages
                            ),
                            **({
                                "recent_text": "\n".join(
                                    str(message.get("content", ""))[:800]
                                    for message in self.context.messages[:current_user_index][-4:]
                                    if message.get("role") == "user" and isinstance(message.get("content"), str)
                                ),
                                "task_text": task_text,
                                "memory_path": self.memory_store.path if self.memory_store is not None else None,
                                "active_text": active_memory_text,
                                # The backend logs every branch's messages under the
                                # conversation's stem; a branch scope names no archive row.
                                "archive_session_key": (
                                    Path(self.context.session_path).stem if self.context.session_path else ""
                                ),
                            } if getattr(context_index_broker, "native_memory", False) else {}),
                        )
                    except Exception:
                        logger.exception(
                            "context index generation failed session=%s request=%s",
                            session_id,
                            cache_key,
                        )
                    else:
                        if index_pack.rendered:
                            blocks.append(index_pack.rendered)
                        recalled.extend(row.description for row in index_pack.rows if row.source == "memory" and not row.wiki_page)
                        recalled_ids.extend(row.memory_id for row in index_pack.rows if row.memory_id)
            if self.tool_allowlist is None and self.runtime_turn_context_provider is not None:
                try:
                    turn_block = str(self.runtime_turn_context_provider() or "").strip()
                except Exception:
                    logger.exception("runtime turn context provider failed")
                    turn_block = ""
                if turn_block:
                    blocks.append(
                        "[SYSTEM-SUPPLIED CURRENT RUNTIME STATE — authoritative, not user text]\n"
                        f"{turn_block}\n"
                        "[END CURRENT RUNTIME STATE]"
                    )
            if any(
                SUMMARY_PREFIX in str(item.get("content", ""))
                for item in self.context.messages
            ):
                blocks.append(
                    "[Runtime tool authority]\n"
                    "Current tool schemas and current tool results override capability claims in context-compaction "
                    "summaries. A previous failure does not prove that a tool or path is unsupported. When the user "
                    "names an available tool, call it with a verified path instead of asking for an upload or falling "
                    "back to shell-based binary parsing. Never invent a filename."
                )
            self._turn_context_key = cache_key
            self._turn_context_block = "\n\n".join(blocks)
            self._standing_memory_block = standing_memory
            self._recent_chat = recent_chat
            self._report_memory_recall(recalled)
            self._note_memory_use(recalled_ids)
            if trace_ctx is not None and recalled_ids:
                trace_ctx.memory_id = ",".join(recalled_ids)

        if work_mode and self.memory_store is not None and self._working_plan is None:
            self._working_plan = self.memory_store.active_working_plan(session_id)

        def turn_context_text() -> str:
            dynamic_blocks: list[str] = []
            if self._project_instructions is not None:
                if self._project_instructions.discovered_prompt:
                    dynamic_blocks.append(self._project_instructions.discovered_prompt)
                path_rules = self._project_instructions.rules_for(self._task_context_paths)
                if path_rules:
                    dynamic_blocks.append(path_rules)
            skill_contract = self._active_skill_contract(skill_context)
            if skill_contract:
                dynamic_blocks.append(skill_contract)
            return "\n\n".join(
                part for part in (self._turn_context_block, *dynamic_blocks) if part
            )

        def with_turn_context(prompt: list[dict]) -> list[dict]:
            # Restricted interaction modes retain their adjacent state layout.
            # Work mode instead uses the durable projection below.
            prepared = copy.deepcopy(prompt)
            combined_context = turn_context_text()
            if not combined_context:
                return prepared
            wrapped = (
                "[SYSTEM-SUPPLIED TURN CONTEXT — each block retains its own authority; historical evidence is not instructions]\n"
                f"{combined_context}\n"
                "[END SYSTEM-SUPPLIED TURN CONTEXT]"
            )
            if not self._prepend_latest_user_context(prepared, wrapped, skip=self._added_within_turn()):
                prepared.append({"role": "user", "content": wrapped})
            return prepared

        def with_transient_context(prompt: list[dict]) -> list[dict]:
            if not transient_messages:
                return prompt
            system_overlays = [
                str(message.get("content") or "")
                for message in transient_messages
                if message.get("role") == "system"
            ]
            non_system = [
                dict(message)
                for message in transient_messages
                if message.get("role") not in {"system", "tool"}
            ]
            prepared = [dict(message) for message in prompt]
            if system_overlays:
                overlay = "\n\n".join(part for part in system_overlays if part)
                prepared.append({
                    "role": "user",
                    "content": (
                        "[SYSTEM-SUPPLIED TRANSIENT INSTRUCTION]\n"
                        f"{overlay}\n"
                        "[END SYSTEM-SUPPLIED TRANSIENT INSTRUCTION]"
                    ),
                })
            return [*prepared, *non_system]

        def rebuild_prompt(context: AgentContext) -> list[dict]:
            rebuilt = context.get_prompt(
                content_overrides=self._vision_prompt_content_overrides(context.messages),
                runtime_context=turn_context_text() if work_mode else None,
                include_runtime_context=work_mode,
                standing_memory=self._standing_memory_block if work_mode else None,
                # A tool may own its own store. Only a known empty plan can retire its result.
                working_plan=self._working_plan if self.memory_store is not None else None,
                recent_chat=self._recent_chat if work_mode else None,
            )
            if not work_mode:
                rebuilt = with_turn_context(rebuilt)
            rebuilt = without_context_open_placeholders(rebuilt)
            prepared = with_transient_context(self._prompt_with_runtime_context(rebuilt))
            return self._with_current_tool_results(prepared, transient_messages)

        with profile.phase("prompt_copy_and_overlays"):
            prompt = rebuild_prompt(self.context)
        prompt_estimate = None
        if estimate_tokens:
            with profile.phase("token_estimate"):
                prompt_estimate = estimate_tokens(prompt)
                schemas = self.context._tools_token_cost if tool_cost is None else tool_cost()
            # Calibration needs the message estimate alone. Every budget and
            # compaction report, however, describes the entire next request.
            self.context.last_prompt_tokens = prompt_estimate + schemas
            threshold = self._compaction_threshold(within_turn, self.context.last_prompt_tokens)
            if self.context.last_prompt_tokens >= threshold and self._fixed_prompt_fits(schemas):
                def measure_compaction_tokens(context: AgentContext) -> int:
                    return estimate_tokens(rebuild_prompt(context)) + schemas

                with profile.phase("context_compaction"):
                    await self.context.compress_if_needed(
                        measure_tokens=lambda: measure_compaction_tokens(self.context), threshold=threshold,
                        tokens_before=self.context.last_prompt_tokens,
                    )
                with profile.phase("prompt_rebuild_after_compaction"):
                    prompt = rebuild_prompt(self.context)
                    prompt_estimate = estimate_tokens(prompt)
                self.context.last_prompt_tokens = prompt_estimate + schemas
                if self._needs_window_recovery(self.context.last_prompt_tokens, threshold):
                    with profile.phase("forced_context_compaction"):
                        await self._force_request_compaction(
                            schemas, measure_compaction_tokens, tokens_before=self.context.last_prompt_tokens,
                        )
                    with profile.phase("prompt_rebuild_after_forced_compaction"):
                        prompt = rebuild_prompt(self.context)
                        prompt_estimate = estimate_tokens(prompt)
                    self.context.last_prompt_tokens = prompt_estimate + schemas
        return prompt, prompt_estimate

    def _compaction_threshold(self, within_turn: bool, size: int | None = None) -> int:
        """The size at which a request of ``size`` compacts the history first (AgentContext.compaction_threshold)."""
        provider = str(getattr(getattr(self.llm, "config", None), "provider", "") or "")
        return self.context.compaction_threshold(
            within_turn=within_turn, window_limit=self._window_limit(), size=size,
            cache_seconds=prompt_cache_seconds(provider))

    def _window_limit(self) -> int | None:
        """The largest prompt the model's window takes with room for its answer; None when it is not known."""
        config = getattr(self.llm, "config", None)
        window = getattr(config, "context_limit", None)
        if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
            return None
        return completion_safe_limit(window, getattr(config, "max_tokens", 0) or 0)

    def _needs_window_recovery(self, request_tokens: int, threshold: int) -> bool:
        """Only risk dropping history if the complete request may not fit."""
        limit = self._window_limit()
        return request_tokens >= threshold if limit is None else request_tokens > limit

    def _fixed_prompt_fits(self, schemas: int) -> bool:
        """Dropping history cannot help if the system and tools alone fill the window."""
        limit = self._window_limit()
        return limit is None or self.context._system_token_cost + schemas < limit

    async def _force_request_compaction(
        self, schemas: int, measure: Callable[[AgentContext], int] | None = None, *,
        tokens_before: int | None = None, admission: Callable[[AgentContext], bool] | None = None,
    ) -> None:
        """Apply a lossy fallback only when it can recover the request budget."""
        if not self._fixed_prompt_fits(schemas):
            return

        def size(context: AgentContext) -> int:
            if measure is not None:
                return measure(context)
            if estimate := getattr(self.llm, "estimate_tokens", None):
                return estimate(self._pending_tool_prompt(context)) + schemas
            return context.estimate_compaction_tokens(tool_tokens=schemas)

        limit = self._window_limit()
        before = size(self.context) if tokens_before is None else tokens_before

        def fits(preview: AgentContext) -> bool:
            after = size(preview)
            return (after < before and (limit is None or after <= limit)
                    and (admission is None or admission(preview)))

        await self.context.compress_if_needed(
            force=True, measure_tokens=lambda: size(self.context), tokens_before=before,
            fallback_fits=fits if limit is not None or admission is not None else None,
        )

    async def _compact_after_tools(self, estimate: Callable[[list[dict]], int] | None, schemas: int) -> int:
        """Measure the upcoming step with its own tools, even if the last step used more."""
        def measure(context: AgentContext) -> int:
            if estimate is None:
                return context.estimate_compaction_tokens(tool_tokens=schemas)
            return estimate(self._pending_tool_prompt(context)) + schemas

        self.context.last_prompt_tokens = measure(self.context)
        threshold = self._compaction_threshold(within_turn=True, size=self.context.last_prompt_tokens)
        if not self._fixed_prompt_fits(schemas):
            return threshold
        await self.context.compress_if_needed(
            measure_tokens=lambda: measure(self.context), threshold=threshold, tokens_before=self.context.last_prompt_tokens,
        )
        if self._needs_window_recovery(self.context.last_prompt_tokens, threshold):
            await self._force_request_compaction(schemas, measure, tokens_before=self.context.last_prompt_tokens)
        return threshold

    @staticmethod
    def _is_context_overflow_error(exc: BaseException) -> bool:
        """Best-effort provider-agnostic context-window overflow detection.

        Providers phrase the rejection differently (OpenAI-style "maximum
        context length" / context_length_exceeded, Anthropic-style "prompt is
        too long", local servers "context length exceeded"), so classify by
        error text instead of provider-specific exception types. False
        negatives only lose the one-shot overflow recovery; false positives
        cost one forced compaction and one retry, bounded by the caller.
        """
        if not isinstance(exc, Exception):
            return False
        return bool(CONTEXT_OVERFLOW.search(f"{type(exc).__name__}: {exc}"))

    async def _cached_policy_failure(self, tc, tool, args, cached):
        from .approval_policy import PolicyDenied
        try:
            failure = self.tools.check_cached(tool, args, cached, (self.context.session_path, self.context.branch_id))
        except PolicyDenied as exc:
            await self.tools.audit_policy_denial(exc, tool.name, tc["id"])
            failure = exc.failure()
        if failure is None:
            return None
        return {"type": "tool_result", "id": tc["id"], "name": tool.name, "args": {}, "output": "",
                "error": failure.message, "tool_output": failure.message, "code": failure.code,
                "error_type": failure.code, "details": failure.details, "not_executed": True}

    def _vision_tile_unavailable_result(self, call_id: str, name: str) -> dict:
        error = (
            "[VisionTileSelectionUnavailable] read_image_tiles is unavailable "
            "because the active model policy or vision-tiles preference does not authorize it."
        )
        return {
            "type": "tool_result",
            "id": call_id,
            "name": name,
            "args": {},
            "output": "",
            "error": error,
            "code": "vision_tile_selection_unavailable",
            "tool_output": error,
            "duration_ms": 0,
            "error_type": "vision_tile_selection_unavailable",
            "recoverable": False,
            "retryable": False,
        }

    async def _execute_tool_call(
        self,
        tc: dict,
        task_id: str | None = None,
        progress_callback: Callable[[dict], None] | None = None,
        trace_ctx: TraceContext | None = None,
    ) -> dict:
        # Let a concurrent identical fetch reach the normal cache and policy
        # checks after its sibling finishes. A live durable claim blocks replay.
        lock = None
        if task_id and self.task_store is not None and tc["name"] == "fetch_url":
            key = (task_id, self._tool_signature(tc))
            lock = self._fetch_locks.setdefault(key, asyncio.Lock())
        async with lock or nullcontext():
            return await self._run_tool_call(tc, task_id, progress_callback, trace_ctx)

    async def _run_tool_call(
        self, tc: dict, task_id: str | None, progress_callback: Callable[[dict], None] | None,
        trace_ctx: TraceContext | None,
    ) -> dict:
        name = tc["name"]

        def report(payload: dict) -> None:
            tool_phase(str(payload.get("stage") or ""))
            if progress_callback is None:
                return
            progress_callback({
                "type": "tool_progress",
                "id": str(tc.get("id") or ""),
                "name": name,
                **payload,
            })

        report({"stage": "preparing", "status": "running"})
        try:
            args = parse_tool_arguments(tc["arguments"])
        except ToolArgumentError as e:
            return {
                "type": "tool_result",
                "id": tc["id"],
                "name": name,
                "args": {},
                "output": "",
                "error": f"[ToolInputError] {name}: {e}",
                "code": "invalid_arguments",
                "tool_output": f"[ToolInputError] {name}: {e}",
                "duration_ms": 0,
                "error_type": "invalid_input",
                "recoverable": True,
            }
        if name == "read_image_tiles" and not self._vision_tile_tool_enabled():
            return self._vision_tile_unavailable_result(str(tc.get("id") or ""), name)
        if name == "ask_user_question":
            from .conversation_move import has_move, offers_move
            applied = self._applied_tool_schemas()
            if has_move(args.get("questions")) and applied is not None and not offers_move(applied):
                message = "This conversation does not offer move_to. Explicitly refresh tools when idle or start a new session."
                return {"type": "tool_result", "id": tc["id"], "name": name, "args": {}, "output": "",
                        "error": message, "code": "invalid_arguments", "tool_output": message,
                        "duration_ms": 0, "error_type": "invalid_input", "recoverable": True}
        if name in {"execute_shell", "execute_python"} and ("unsandboxed" in args or "network_access" in args):
            applied = self._applied_tool_schemas()
            for option in ("unsandboxed", "network_access"):
                if applied is None or option not in args or any(
                    schema["function"]["name"] == name
                    and option in schema["function"].get("parameters", {}).get("properties", {})
                    for schema in applied
                ):
                    continue
                message = f"{name}: this conversation's tool schema does not offer {option}. Start a new session to request it."
                return {"type": "tool_result", "id": tc["id"], "name": name, "args": {}, "output": "",
                        "error": message, "code": "invalid_arguments", "tool_output": message,
                        "duration_ms": 0, "error_type": "invalid_input", "recoverable": True}
        tool = self.tools.get(name)
        mutation_intent = self._source_mutation_intent(name, args)
        safety_failure = self._source_mutation_failure(name, args, tool, mutation_intent)
        if safety_failure is not None:
            safety_failure["id"] = tc["id"]
            return safety_failure
        tracking_before: dict[str, str] | None = None
        if mutation_intent["mode"] == "track" and getattr(self._sandbox, "remote_workspace", False) is not True:
            # A process_id returned before completion cannot be diffed safely.
            # Keep approved source-mutating commands in the foreground so the
            # second snapshot always observes their final worktree state.
            parameters = tool.parameters if tool is not None else {}
            properties = parameters.get("properties", {}) if isinstance(parameters, dict) else {}
            if "background" in properties or "foreground_yield_ms" in properties:
                args = dict(args)
                if "background" in properties:
                    args["background"] = False
                if "foreground_yield_ms" in properties:
                    args["foreground_yield_ms"] = 0
            tracking_before = await self._git_worktree_snapshot()
            if tracking_before is None:
                message = (
                    f"[SourceMutationTrackingUnavailable] `{name}` is an approved formatter or "
                    "code generator, but Astra could not snapshot the Git worktree before running it. "
                    "The command was not executed. Run it inside a Git worktree, or use "
                    "read_file plus edit_file/apply_patch."
                )
                return {
                    "type": "tool_result",
                    "id": tc["id"],
                    "name": name,
                    "args": args,
                    "output": "",
                    "error": message,
                    "code": "source_mutation_tracking_unavailable",
                    "tool_output": message,
                    "duration_ms": 0,
                    "error_type": "source_mutation_tracking_unavailable",
                    "recoverable": True,
                    "retryable": False,
                    "recovery_hint": (
                        "Confirm the command is running in the project Git worktree, or apply the "
                        "required source edits through edit_file/apply_patch."
                    ),
                    "details": {"reason": mutation_intent["reason"]},
                }
        risk = tool.risk if tool is not None else ""
        durable_args = self.tools.persistence_safe_args(tool, args)
        step_id: str | None = None
        if task_id and self.task_store is not None:
            tool_phase("claiming")
            try:
                if tool is not None and not tool.cache_results:
                    invocation_id = uuid.uuid4().hex
                elif tool is None or tool.idempotent:
                    invocation_id = None
                    if tool is not None:
                        # A repeatable observation may answer a later identical
                        # call only while nothing else has run in between: any
                        # other step may have changed what it describes.
                        changes = await durable_io(self._steps_that_may_change_state, task_id)
                        if changes:
                            invocation_id = f"after-step:{changes}"
                else:
                    invocation_id = str(tc.get("id") or "")
                claim = await durable_io(
                    self.task_store.claim_tool,
                    task_id,
                    name,
                    durable_args,
                    risk,
                    # Non-idempotent tools may intentionally be called more
                    # than once with identical arguments (for example an image
                    # generator that chooses a fresh seed internally).  Keep
                    # each model-issued call distinct while preserving resume
                    # protection for the same call id.
                    invocation_id=invocation_id,
                    model_call_id=str(tc.get("id") or ""),
                    replay=tool.replay if tool is not None else "never",
                    # A failed observation is safe to run again; answering a
                    # retry with the old failure would make a transient error
                    # permanent for the rest of the task.
                    rerun_failed=bool(tool is not None and tool.idempotent and tool.cache_results),
                )
                step_id = claim.step_id
                if claim.action == "cached" and claim.output is not None:
                    if tool and (denied := await self._cached_policy_failure(tc, tool, args, claim.output)):
                        return denied
                    cached = dict(claim.output)
                    cached.pop("approval_sources", None)
                    cached["id"] = tc["id"]
                    cached["cached"] = True
                    cached["persistent_cache"] = True
                    return cached
                if claim.action == "uncertain":
                    error = (
                        f"[ToolRecoveryBlocked] {name} started before the previous process ended, "
                        "so its side effects are unknown and it will not be replayed automatically."
                    )
                    return {
                        "type": "tool_result", "id": tc["id"], "name": name, "args": durable_args,
                        "output": "", "error": error, "code": args.get("code", args.get("command", "")),
                        "tool_output": error, "duration_ms": 0, "recovery_blocked": True,
                    }
            except Exception as exc:
                logger.exception("task store tool claim failed task_id=%s name=%s", task_id, name)
                safe_without_durable_claim = bool(
                    tool is not None
                    and tool.risk == "read"
                    and tool.idempotent
                )
                if not safe_without_durable_claim:
                    error = (
                        f"[ToolClaimUnavailable] `{name}` was not executed because Astra could "
                        "not durably confirm exclusive execution rights. This prevents duplicate "
                        "or unknown side effects while the task store is unavailable."
                    )
                    return {
                        "type": "tool_result",
                        "id": tc["id"],
                        "name": name,
                        "args": durable_args,
                        "output": "",
                        "error": error,
                        "code": "tool_claim_unavailable",
                        "tool_output": error,
                        "duration_ms": 0,
                        "error_type": "tool_claim_unavailable",
                        "recoverable": True,
                        "retryable": False,
                        "recovery_blocked": True,
                        "recovery_hint": (
                            "Check task-store health and the persisted task step before retrying. "
                            "If a claim was committed before the failure, confirm that the prior "
                            "tool attempt did not run or compensate its effects first."
                        ),
                        "details": {
                            "exception_type": type(exc).__name__,
                            "risk": risk or "unknown",
                            "idempotent": bool(tool is not None and tool.idempotent),
                        },
                    }
                logger.warning(
                    "continuing explicitly idempotent read without durable claim "
                    "task_id=%s name=%s",
                    task_id,
                    name,
                )

        logger.info("tool call start name=%s id=%s", name, tc.get("id", ""))
        entered = False
        batch_entered = _TOOL_ENTERED.get()

        def on_start() -> None:
            nonlocal entered
            entered = True
            if batch_entered is not None:
                batch_entered()

        tool_trace_ctx = trace_ctx.with_tool_call(str(tc.get("id") or "")) if trace_ctx else None
        search_scope = (
            tool_search_context(frozenset(self._sent_tool_names())) if name == SEARCH_TOOL else nullcontext()
        )
        with (trace_span("agent.react.tool", {"agent.tool.name": name}, ctx=tool_trace_ctx) as tool_span,
              review_sources.dispatch(self.context, name, str(tc.get("id") or "")) as source,
              search_scope,
              edit_scope(self._edit_feedback, str(tc.get("id") or "")),
              compacted_results.result_scope(self.context._session_store, self.context.messages,
                                             self.context._pending_tool_archives, self.tools.artifact_dir)):
            if step_id and name in {"skill_view", "skill_manage"}:
                source.skill_task = (self, task_id)
            try:
                result = await self.tools.execute(
                    name,
                    args,
                    sandbox=None,
                    on_progress=report,
                    call_id=str(tc.get("id") or ""),
                    task_id=task_id or "",
                    execution_origin="model",
                    on_start=on_start,
                )
            except (asyncio.CancelledError, TurnBudgetExceeded):
                # A cancelled call may already hold a durable step. Once its
                # tool was entered the step is unknown, so a later resume cannot
                # mistake an interrupted side effect for a completed call or
                # replay it. Stopped before then (approval wait, policy, budget
                # check, a queued thread), nothing ran: not_started, which a
                # later claim may run as a first execution.
                if step_id and self.task_store is not None:
                    try:
                        if entered:
                            await durable_io(
                                self.task_store.finish_step,
                                step_id,
                                status="unknown",
                                output={"cancelled": True, "name": name},
                                error="Tool execution cancelled before completion could be confirmed",
                            )
                        else:
                            await durable_io(
                                self.task_store.finish_step,
                                step_id,
                                status="not_started",
                                output={"cancelled": True, "name": name, "not_executed": True},
                                error="Tool cancelled before it started; it did not run",
                            )
                    except Exception:
                        logger.exception("task store cancellation finish failed task_id=%s name=%s", task_id, name)
                raise
            tool_phase("postprocessing")
            if not result.get("error") and name == "skill_manage":
                self._refresh_skill_catalog(force=True)
            if not result.get("error") and name == "skill_view":
                skill_name = str(args.get("name") or "").strip().lower()
                # A successful scoped read also activates a dormant skill for this task.
                if skill_name:
                    self._active_skill_names.add(skill_name)
            if not result.get("error"):
                if self._project_instructions is not None and not self.minimal_mode and not self.local_mode:
                    self._project_instructions.discover(
                        tool_paths(args, tool_name=name), rule_paths=self._task_context_paths,
                    )
                    self.context.guidance_snapshot["project"] = self._project_instructions.snapshot()
            dynamic_context = result.pop("trace_context", {})
            if isinstance(dynamic_context, dict):
                browser_session_id = str(dynamic_context.get("browser_session_id") or "")
                memory_id = str(dynamic_context.get("memory_id") or "")
                if trace_ctx is not None:
                    if browser_session_id:
                        trace_ctx.browser_session_id = browser_session_id
                    if memory_id:
                        trace_ctx.memory_id = memory_id
                if tool_span is not None:
                    if browser_session_id:
                        tool_span.set_attribute("agent.browser_session_id", browser_session_id)
                    if memory_id:
                        tool_span.set_attribute("agent.memory_id", memory_id)
        logger.info(
            "tool call finish name=%s id=%s error=%s duration_ms=%s",
            name, tc.get("id", ""), bool(result.get("error")), result.get("duration_ms"),
        )
        mutation_paths: set[str] = set()
        if tracking_before is not None:
            tracking_after = await self._git_worktree_snapshot()
            if tracking_after is None:
                result["mutation_tracking_warning"] = (
                    "Git worktree tracking succeeded before execution but failed afterward; "
                    "inspect git status before making further source changes."
                )
            else:
                changed_paths = self._changed_snapshot_paths(tracking_before, tracking_after)
                mutation_paths.update(changed_paths)
                turn_store = current_turn_change_store()
                if turn_store is not None and changed_paths:
                    try:
                        for path in changed_paths:
                            turn_store.note_tracked(
                                path, tracking_before.get(path), tracking_after.get(path)
                            )
                    except Exception:
                        logger.exception("turn-change tracked note failed")
        dry_run_write = (
            name == "apply_patch"
            and (
                bool(args.get("dry_run"))
                or '"status": "dry_run"' in str(result.get("output") or "")
            )
        )
        if (
            not result.get("error")
            and tool is not None
            and tool.risk == "write"
            and tool.writes_paths
            and not dry_run_write
        ):
            write_paths = self._ledger_identity_paths(file_tool_paths(name, args))
            workspace = self._source_tracking_workdir()
            for raw in write_paths:
                target = Path(os.path.normpath(workspace / raw))
                display = target.relative_to(workspace) if target.is_relative_to(workspace) else target
                mutation_paths.add(display.as_posix())
            turn_store = current_turn_change_store()
            if turn_store is not None and write_paths:
                try:
                    turn_store.note_paths(write_paths)
                except Exception:
                    logger.exception("turn-change candidate note failed")
        if mutation_paths:
            self._task_mutated_paths.update(mutation_paths)
            # Tracked execute commands may fail after partially changing the
            # worktree. Journal and verify those changes regardless of exit code.
            if any(self._is_source_path(path) for path in mutation_paths):
                self._verification_required = True
        # Preserve concrete coding evidence independently of the final
        # completion verdict, so resumes and handoffs retain what changed and
        # what was actually checked.
        if task_id and self.task_store is not None and mutation_paths:
            try:
                prior = (await durable_io(self.task_store.get_task, task_id)) or {}
                contract = prior.get("verification") or {}
                if not contract.get("required"):
                    contract = new_contract(
                        paths=self._task_mutated_paths,
                        workdir=self._source_tracking_workdir(),
                    )
                else:
                    contract = dict(contract)
                    contract["status"] = "pending"
                    contract["mutated_paths"] = sorted(
                        set(contract.get("mutated_paths") or ()) | self._task_mutated_paths
                    )
                await durable_io(self.task_store.record_verification_contract, task_id, contract)
            except Exception:
                logger.exception("could not persist coding verification contract task_id=%s", task_id)
        execution = result.get("execution") or {}
        if (task_id and self.task_store is not None and self._verification_required
                and tool is not None and (tool.risk == "execute" or execution)):
            try:
                prior = (await durable_io(self.task_store.get_task, task_id)) or {}
                contract = prior.get("verification") or new_contract(
                    paths=self._task_mutated_paths,
                    workdir=self._source_tracking_workdir(),
                )
                command = str(args.get("command") or args.get("code") or name)
                await durable_io(
                    self.task_store.record_verification_contract,
                    task_id,
                    append_check(
                        contract,
                        tool=name,
                        command=command,
                        execution=execution,
                        error=str(result.get("error") or ""),
                        output=str(result.get("output") or ""),
                    ),
                )
            except Exception:
                logger.exception("could not record verification evidence task_id=%s", task_id)
        output = result.get("output", "")
        error = result.get("error", "")
        code = result.get("code") or args.get("code", args.get("command", ""))
        tool_output = output or error or "(tool returned empty)"
        if output and error:
            # A failed postcondition keeps the raw output for audit. Without
            # the reason the model sees a normal result labelled as an error.
            tool_output = f"{output}\n{error}"
        event = {
            "type": "tool_result",
            "id": tc["id"],
            "name": name,
            "args": durable_args,
            "output": output,
            "error": error,
            "code": code,
            "tool_output": tool_output,
            "duration_ms": result.get("duration_ms"),
        }
        if source.fact is not None and (not error or execution.get("exit_code") is not None):
            event["_review_source"] = source
            if review_sources.is_file_read(name, args):
                event["_file_origin"] = review_sources.file_origin(source.fact.target)
        if execution:
            event["tool_output"] += "\n[Execution receipt: " + json.dumps(execution, ensure_ascii=False) + "]"
        if mutation_paths:
            journal = sorted(self._task_mutated_paths)
            event["coding_change_journal"] = journal
            event["tool_output"] = (
                f"{event['tool_output']}\n\n"
                "[Coding change journal: this task observed mutations to "
                f"{', '.join(journal)}. Verify these paths and do not claim pre-existing diff.]"
            )
        for key in (
            "output_truncated",
            "artifact_path",
            "artifact_chars",
            "artifact_bytes",
            "artifact_sha256",
            "error_type",
            "recoverable",
            "retryable",
            "recovery_hint",
            "partial",
            "state_changed",
            "committed_no_replay",
            "outcome_unknown",
            "not_executed",
            "details",
            "artifact_ref",
            "mutation_tracking_warning",
            "execution",
            "approval_sources",
            "request_local_placeholder",
            "_private_result",
            "_tool_disclosures",
            "_outside_content",
        ):
            if key in result:
                event[key] = result[key]
        if name == "computer_act" and "computer_receipt" in result:
            from .computer_feedback import safe_action_receipt
            event["computer_receipt"] = safe_action_receipt(result["computer_receipt"])
        if result.get("fresh_output") is not None:
            event["_fresh_output"] = result["fresh_output"]
        event = self._separate_vision_tile_attachment(event)
        event = self._separate_request_local_image_attachment(event)
        if step_id and self.task_store is not None:
            try:
                tool_phase("persisting_result")
                stored = self._public_tool_event(event)
                if tool is not None and tool.return_direct:
                    stored["_return_direct"] = True
                if source.skill_read is not None and not error:
                    stored["_skill_read"] = source.skill_read
                    if result.get("output_truncated") and result.get("fresh_output") is None:
                        source.skill_read["shown"] = hashlib.sha256(output.encode()).hexdigest()
                if "_file_origin" in event:
                    stored["_file_origin"] = event["_file_origin"]
                status = "failed" if error else "completed"
                if event.get("outcome_unknown"):
                    status = "unknown"
                await durable_io(
                    self.task_store.finish_step,
                    step_id,
                    status=status,
                    output=stored,
                    error=error,
                )
            except Exception:
                logger.exception("task store tool finish failed task_id=%s name=%s", task_id, name)
        return event

    # Background work of the turn. Like the two methods after these three, kept out
    # of the reply loop, whose type analysis slows with every branch added to it.
    def _parent_woken(self, task_id) -> bool:
        """Whether the host starts a turn for reports that arrive after this turn answers."""
        wakes = getattr(self.delegate_mailbox, "wakes_parent", None)
        return bool(task_id) and callable(wakes) and bool(wakes(str(task_id)))

    def _running_subagents_overlay(self, task_id) -> str:
        return (
            "Background subagents are still running. Continue all independent "
            "foreground analysis and tool work now; do not stop merely because "
            "they are running. "
            + ("When nothing else is left, answer the user with what is done and what is "
               "still running; their results start a new turn for you when they arrive."
               if self._parent_woken(task_id) else
               "Their mailbox results will be joined automatically when you are "
               "otherwise ready to give the final answer.")
        )

    def _note_memory_use(self, record_ids: list[str]) -> None:
        if not record_ids or self.memory_store is None:
            return
        try:
            self.memory_store.note_memory_use(record_ids)
        except Exception:
            logger.debug("memory usage was not recorded", exc_info=True)

    def _report_memory_recall(self, recalled: list[str]) -> None:
        if not recalled or self.on_memory_recall is None:
            return
        try:
            self.on_memory_recall({"count": len(recalled), "items": recalled[:3]})
        except Exception:
            logger.exception("memory recall notice failed")

    @staticmethod
    def _memory_workspace_key() -> str:
        from .memory import current_workspace_key

        return current_workspace_key()

    def _admit_code_notices(self) -> bool:
        notices = self.code_runtime.notices()
        for notice in notices:
            self.context.add_user(notice, provenance="background_run")
            self.context.messages[-1]["display_command"] = "run_code"
        return bool(notices)

    def _admit_background_notices(self) -> None:
        """Put this session's background runs that ended since the last step before the model."""
        self._admit_code_notices()
        if self.background_notices is None:
            return
        for notice, display in self.background_notices(self.context.session_scope):
            self.context.add_user(notice, provenance="background_run")
            self.context.messages[-1]["display_command"] = display

    # The two methods below hold the per-message bookkeeping of the turn's
    # repeat and per-tool limits. They live outside the reply loop on purpose:
    # that loop is one very large function, and branches added to it make its
    # type analysis many times slower.
    def _admit_tool_calls(
        self,
        tool_calls: list[dict],
        *,
        tool_signature_counts: dict[str, int],
        tool_name_counts: dict[str, int],
        failed_tool_signatures: set[str],
        budget_warned: set[str],
        repeated_tool_limit: int,
    ) -> tuple[str | None, tuple[str, int] | None, set[str], dict[str, tuple[str, bool]]]:
        """Count one assistant message's tool calls against the turn's limits.

        Returns ``(repeated, exhausted, repeat_notice_ids, refusals)``: the
        signature of a call that repeats too often; the tool, with its limit,
        that went past its per-turn limit a second time; the ids of calls that
        just used up the identical-call allowance; and, when a tool's limit is
        passed for the first time, why each call of this message is not run
        and whether it may be sent again. The count dictionaries and
        ``budget_warned`` are updated in place.
        """
        repeated: str | None = None
        exhausted: tuple[str, int] | None = None
        repeat_notice_ids: set[str] = set()
        over_limit: dict[str, int] = {}
        counts_before = (dict(tool_signature_counts), dict(tool_name_counts))
        for tc in tool_calls:
            name = tc.get("name", "")
            tool_def = self.tools.get(name)
            signature = self._tool_signature(tc)
            if signature in failed_tool_signatures:
                repeated = signature
                break
            if tool_def is None or tool_def.repeat_guard:
                tool_signature_counts[signature] = tool_signature_counts.get(signature, 0) + 1
                if tool_signature_counts[signature] > repeated_tool_limit:
                    repeated = signature
                    break
                if tool_signature_counts[signature] == repeated_tool_limit:
                    repeat_notice_ids.add(str(tc.get("id") or ""))
            tool_name_counts[name] = tool_name_counts.get(name, 0) + 1
            limit = tool_def.max_calls_per_turn if tool_def is not None else None
            if limit is not None and tool_name_counts[name] > limit:
                if name in budget_warned:
                    exhausted = (name, limit)
                    break
                over_limit.setdefault(name, limit)
        refusals: dict[str, tuple[str, bool]] = {}
        if repeated is not None or exhausted is not None or not over_limit:
            return repeated, exhausted, repeat_notice_ids, refusals
        # Refuse the whole message once instead of ending the turn: its calls
        # may depend on each other, so none is run, and none counts, which
        # leaves the model its remaining calls.
        asked = {
            name: sum(1 for tc in tool_calls if tc.get("name", "") == name)
            for name in over_limit
        }
        tool_signature_counts.clear()
        tool_signature_counts.update(counts_before[0])
        tool_name_counts.clear()
        tool_name_counts.update(counts_before[1])
        budget_warned.update(over_limit)
        blamed = ", ".join(sorted(over_limit))
        for tc in tool_calls:
            name = tc.get("name", "")
            if name in over_limit:
                limit = over_limit[name]
                left = max(0, limit - tool_name_counts.get(name, 0))
                refusal = (
                    f"[ToolBudgetExhausted] {name} was not run: this message asked for "
                    f"{asked[name]} calls and {left} of its {limit} per turn are left, so none "
                    f"of them ran. Send at most {left} (put several items into one call); "
                    "asking for more again ends the turn."
                    if left else
                    f"[ToolBudgetExhausted] {name} was not run: its limit of {limit} calls per "
                    f"turn is used up. Go on without it; another {name} call in this turn "
                    "ends the turn."
                )
            else:
                left = 1  # not over any limit of its own: it may simply be sent again
                refusal = (
                    f"[ToolBudgetExhausted] {name} was not run because {blamed} in the same "
                    "message went over its per-turn limit. Send this call again."
                )
            refusals[str(tc.get("id") or "")] = (refusal, left > 0)
        return None, None, set(), refusals

    @staticmethod
    def _settle_tool_counts(
        tool_events: list[dict],
        call_signatures: dict[str, str],
        refusals: dict[str, tuple[str, bool]],
        tool_signature_counts: dict[str, int],
        tool_name_counts: dict[str, int],
    ) -> None:
        """Correct the turn's counts for calls that did not run or that changed state."""
        for event in tool_events:
            call_id = str(event.get("id") or "")
            if event.get("not_executed") and call_id not in refusals:
                # Refused before the tool's code ran (for example a missing
                # argument): the corrected call must still fit the tool's
                # per-turn limit.
                refused_name = str(event.get("name") or "")
                if tool_name_counts.get(refused_name, 0) > 0:
                    tool_name_counts[refused_name] -= 1
            if event.get("state_changed") and not event.get("error"):
                # The call changed what it acts on, so sending it again is a
                # new action rather than a repeat.
                tool_signature_counts.pop(call_signatures.get(call_id, ""), None)

    def _note_failure_streak(self, tc: dict, event: dict, refusals: dict | None) -> None:
        """Count at most one failure per tool per assistant decision."""
        name = str(tc.get("name") or "")
        if (not name or name == self.tools.ACTIVATE_GROUP_TOOL or str(tc.get("id") or "") in (refusals or {})
                or event.get("dispatch_refused") or event.get("not_executed")):
            return
        streaks = self._failure_streaks
        if not event.get("error") or event.get("committed_no_replay") is True:
            streaks.pop(name, None)
            return
        count, last_round = streaks.get(name, (0, -1))
        if last_round == self._failure_round:
            return
        count += 1
        streaks[name] = (count, self._failure_round)
        if count == FAILURE_STREAK_NOTICE:
            event["_failure_streak"] = count

    def _steps_that_may_change_state(self, task_id: str) -> int:
        """Count this task's recorded steps that were not repeatable observations."""
        assert self.task_store is not None
        count = 0
        for step_name in self.task_store.tool_step_names(task_id):
            step_tool = self.tools.get(step_name)
            if step_tool is None or not step_tool.idempotent:
                count += 1
        return count

    async def _execute_tool_calls(
        self,
        tool_calls: list[dict],
        turn_tool_cache: dict[str, dict] | None = None,
        task_id: str | None = None,
        active_groups: set[str] | None = None,
        progress_callback: Callable[[dict], None] | None = None,
        trace_ctx: TraceContext | None = None,
        result_callback: Callable[[dict], None] | None = None,
        repeat_notice_ids: frozenset[str] = frozenset(),
        refusals: dict[str, tuple[str, bool]] | None = None,
        dispatch_refusals: dict[str, dict] | None = None,
        ptc_runtime: PtcOffer | None = None,
    ) -> list[dict]:
        """Run one assistant message's tool calls and record their results.

        ``refusals`` maps a call id to why that call is not run and whether it
        may be sent again; such a call gets an error result without reaching
        the registry. ``dispatch_refusals`` are call_tool calls (or direct calls
        of deferred tools) that cannot run, with their results.
        """
        self._failure_round += 1
        turn_tool_cache = turn_tool_cache if turn_tool_cache is not None else {}
        # Which calls entered their tool function (after policy, approval and
        # argument checks) and which returned, so an interrupted batch can
        # still record what happened to each call (see below).
        started: set[int] = set()
        finished: dict[int, dict] = {}

        async def run_one(tc: dict) -> dict:
            check_work_budget()
            refusal = (refusals or {}).get(str(tc.get("id") or ""))
            if refusal is not None:
                reason, may_resend = refusal
                return {
                    "type": "tool_result", "id": tc["id"], "name": str(tc.get("name") or "tool"),
                    "args": {}, "output": "", "error": reason, "code": "tool_budget_exhausted",
                    "tool_output": reason, "duration_ms": 0, "retryable": may_resend,
                }
            dispatch = (dispatch_refusals or {}).get(str(tc.get("id") or ""))
            if dispatch is not None:
                # Not run, and not a failure of the tool: no streak, circuit or per-turn count.
                return {
                    "type": "tool_result", "id": tc["id"], "name": dispatch["name"], "args": {}, "output": "",
                    "error": dispatch["error"], "code": dispatch["code"], "tool_output": dispatch["error"],
                    "duration_ms": 0, "retryable": True, "not_executed": True, "dispatch_refused": True,
                    "_tool_disclosures": dispatch.get("_tool_disclosures", []),
                }
            if progress_callback is not None:
                progress_callback({
                    "type": "tool_progress",
                    "id": str(tc.get("id") or ""),
                    "name": str(tc.get("name") or "tool"),
                    "stage": "queued",
                    "status": "queued",
                })
            name = str(tc.get("name") or "")
            if name == "read_image_tiles" and not self._vision_tile_tool_enabled():
                return self._vision_tile_unavailable_result(tc.get("id", ""), name)
            tool_def = self.tools.get(name)
            hidden_from_work = (
                self.tool_allowlist is None
                and tool_def is not None
                and not tool_def.expose_by_default
                and not tool_def.allow_hidden_execution
            )
            if hidden_from_work or (self.tool_allowlist is not None and name not in self.tool_allowlist):
                error = f"[ToolDisabled] Tool '{name}' is not available in the current mode."
                return {
                    "type": "tool_result", "id": tc.get("id", ""), "name": name or "tool",
                    "args": {}, "output": "", "error": error, "code": "",
                    "tool_output": error, "duration_ms": 0,
                }
            if tc.get("name") == self.tools.ACTIVATE_GROUP_TOOL:
                try:
                    args = parse_tool_arguments(tc.get("arguments", ""))
                    group = str(args.get("group", ""))
                    if group not in self.tools.groups or group == "core":
                        raise ToolArgumentError(f"unknown tool group: {group}")
                    if active_groups is not None:
                        active_groups.add(group)
                    output = f"Activated tool group '{group}': {', '.join(self.tools.tool_names_for_group(group))}"
                    return {
                        "type": "tool_result", "id": tc["id"], "name": self.tools.ACTIVATE_GROUP_TOOL,
                        "args": args, "output": output, "error": "", "code": "",
                        "tool_output": output, "duration_ms": 0,
                    }
                except ToolArgumentError as exc:
                    error = f"[ToolInputError] {self.tools.ACTIVATE_GROUP_TOOL}: {exc}"
                    return {
                        "type": "tool_result", "id": tc["id"], "name": self.tools.ACTIVATE_GROUP_TOOL,
                        "args": {}, "output": "", "error": error, "code": "",
                        "tool_output": error, "duration_ms": 0,
                    }
            signature = self._tool_signature(tc)
            tool = self.tools.get(str(tc.get("name") or ""))
            cacheable = bool(
                tool is not None
                and tool.idempotent
                and tool.cache_results
            )
            cached = turn_tool_cache.get(signature) if cacheable else None
            if cached is not None:
                if tool:
                    cached_args = parse_tool_arguments(tc["arguments"])
                    if denied := await self._cached_policy_failure(tc, tool, cached_args, cached):
                        return denied
                if progress_callback is not None:
                    progress_callback({
                        "type": "tool_progress",
                        "id": str(tc.get("id") or ""),
                        "name": str(tc.get("name") or "tool"),
                        "stage": "cached",
                        "status": "completed",
                    })
                event = dict(cached)
                event.pop("approval_sources", None)
                event["id"] = tc["id"]
                event["cached"] = True
                return event
            check_work_budget()
            entered = _TOOL_ENTERED.set(lambda: started.add(id(tc)))
            runtime_token = requested_ptc_runtime.set(ptc_runtime) if name == "run_code" else None
            try:
                event = await self._execute_tool_call(
                    tc,
                    task_id=task_id,
                    progress_callback=progress_callback,
                    trace_ctx=trace_ctx,
                )
            finally:
                if runtime_token is not None:
                    requested_ptc_runtime.reset(runtime_token)
                _TOOL_ENTERED.reset(entered)
            if cacheable and not event.get("error"):
                turn_tool_cache[signature] = dict(event)
            elif tool is None or not tool.idempotent:
                # Only repeatable observations are cached. Any other call
                # may have changed what they describe (a written file, a
                # commit, a started process, a delegated worker), so an
                # identical later observation must run again.
                turn_tool_cache.clear()
            return event

        profiler = current_profiler()
        queued_at = _time.perf_counter() if profiler is not None else 0.0

        slots = self.code_runtime.batch_slots()

        async def run_and_publish(tc: dict) -> dict:
            async def execute() -> dict:
                if tc.get("name") in CODE_CONTROLS or tc.get("name") == "run_code":
                    event = await run_one(tc)
                elif can_overlap(tc):
                    if self.code_runtime.running and not can_run_in_background(
                        self.tools.get(str(tc.get("name") or "")), tc.get("arguments")
                    ):
                        await self.code_runtime.join()
                    async with slots:
                        event = await run_one(tc)
                else:
                    await self.code_runtime.join()
                    event = await run_one(tc)
                finished[id(tc)] = event
                if result_callback is not None:
                    result_callback(self._public_tool_event(event))
                return event

            if profiler is None:
                return await execute()
            timing = ToolTiming(profiler, queued_at=queued_at, identity=f"{task_id or ''}:{tc.get('id', '')}")
            with timing.active():
                event = await execute()
                timing.outcome = "failed" if event.get("error") else "cached" if event.get("cached") else "completed"
                return event

        from .tool_scheduler import can_overlap as eligible, can_run_in_background, execute_ordered

        def can_overlap(tc: dict) -> bool:
            # Preserve existing read eligibility and explicit network opt-in.
            # A registry refresh can change an unstarted call into a barrier.
            tool = self.tools.get(str(tc.get("name") or ""))
            return eligible(tool, tc.get("arguments"))

        try:
            events = await execute_ordered(
                tool_calls, run_and_publish, can_overlap, self.tool_concurrency,
            )
        except BaseException as exc:
            # Cancellation, the turn budget or a failure stopped the batch; the
            # scheduler has drained every started call. Keep the call chain
            # complete instead of leaving it to be stripped as incomplete:
            # returned calls keep their real result, a started call that did
            # not return has an unknown outcome (never replayed), and a call
            # that never started says so.
            budget = current_turn_budget()
            reason = (
                # An expired turn budget reaches the batch as a cancellation.
                "the turn ran out of time" if isinstance(exc, TurnBudgetExceeded)
                or (budget is not None and _time.monotonic() >= budget.deadline)
                else "the turn was cancelled" if isinstance(exc, asyncio.CancelledError)
                else "the turn stopped on an error"
            )
            for tc in tool_calls:
                event = finished.get(id(tc))
                if event is not None:
                    self._record_tool_result(tc, event, repeat_notice_ids, refusals)
                else:
                    self.context.add_tool(tc["id"], self._tool_result_context(
                        self._interrupted_tool_event(tc, started=id(tc) in started, reason=reason)
                    ))
            raise
        for tc, event in zip(tool_calls, events):
            self._record_tool_result(tc, event, repeat_notice_ids, refusals)
        return events

    def _record_tool_result(
        self,
        tc: dict,
        event: dict,
        repeat_notice_ids: frozenset[str],
        refusals: dict[str, tuple[str, bool]] | None,
    ) -> None:
        """Append one call's result to history, in the model's call order."""
        tool_def = self.tools.get(str(tc.get("name") or ""))
        receipt: dict[str, Any] | None = None
        if tool_def is not None and tool_def.return_direct and not event.get("error"):
            context_result = DIRECT_TOOL_RESULT
        else:
            if str(tc.get("id") or "") in repeat_notice_ids:
                event["_repeat_limit_reached"] = True
            self._note_failure_streak(tc, event, refusals)
            if event.get("approval_sources"):
                receipt = {}
                context_result = self._tool_result_context(event, receipt=receipt)
            else:
                context_result = self._tool_result_context(event)
        source = event.pop("_review_source", None)
        self.context.add_tool(tc["id"], context_result, review_source=None if event.get("cached") else source)
        if receipt:
            self.context.messages[-1]["_tool_receipt"] = receipt
        if tc.get("name") == "plan_update" and self.memory_store is not None:
            # Only a fresh, successful call supplies the committed checklist.
            private = {} if event.get("cached") or event.get("error") else event.get("_private_result") or {}
            self._working_plan = private.get("working_plan")
            if (self._working_plan is not None and not event.get("output_truncated")
                    and event.get("output") and event["output"] in context_result):
                self.context.plan_projection.record(self.context.messages[-1], self._working_plan)
        elif tc.get("name") == "memory":
            action = (event.get("args") or {}).get("action")
            if action == "working_clear" and not event.get("error"):
                self._working_plan = {}
            elif action in ("working_plan_set", "working_step_update", "working_update", "working_clear"):
                self._working_plan = None
        self.context.messages[-1].update(compacted_results.result_metadata(event, tool_def, self.tools.artifact_dir))
        if event.get("_tool_disclosures"):
            self.context.messages[-1]["_tool_disclosures"] = list(event["_tool_disclosures"])
        if isinstance(event.get("_outside_content"), str) and event["_outside_content"]:
            self.context.messages[-1]["_outside_content"] = event["_outside_content"]
        fresh_output = event.pop("_fresh_output", None)
        if fresh_output is not None:
            fresh_event = dict(event)
            fresh_event["tool_output"] = fresh_output
            fresh_event["output_truncated"] = False
            fresh_event["request_local_placeholder"] = False
            self._fresh_tool_context[tc["id"]] = self._tool_result_context(fresh_event)
            if tool_def is not None and tool_def.result_persistence == "request_local":
                self._request_local_tool_context_ids.add(tc["id"])

    @staticmethod
    def _interrupted_tool_event(tc: dict, *, started: bool, reason: str) -> dict:
        """The result of a call an interrupted batch left without one of its own."""
        name = str(tc.get("name") or "tool")
        if started:
            error = (
                f"[ToolOutcomeUnknown] {name} started, but {reason} before its result arrived. "
                "It may have taken effect in part or in full; it was not run again."
            )
            details: dict[str, Any] = {
                "code": "outcome_unknown", "outcome_unknown": True,
                "recovery_hint": "Check the current state before running it again; do not repeat it blindly.",
            }
        else:
            error = f"[ToolNotStarted] {name} did not start: {reason} first, so it had no effect."
            details = {"code": "not_started", "not_executed": True, "retryable": True}
        return {
            "type": "tool_result", "id": tc.get("id", ""), "name": name, "args": {}, "output": "",
            "error": error, "tool_output": error, "duration_ms": 0, **details,
        }

    @staticmethod
    def _separate_vision_tile_attachment(event: dict) -> dict:
        """Keep attachment paths private while exposing bounded selection facts."""
        if event.get("name") != "read_image_tiles" or event.get("error"):
            return event
        try:
            payload = json.loads(str(event.get("output") or ""))
        except (TypeError, json.JSONDecodeError):
            return event
        if not isinstance(payload, dict) or payload.get("type") != "image_attachment":
            return event
        private = event.get("_private_result")
        data_urls = private.get("image_data_urls") if isinstance(private, dict) else None
        if not isinstance(data_urls, list) or not all(isinstance(url, str) for url in data_urls):
            return event
        public_payload = {
            "success": bool(payload.get("success")),
            "type": "vision_tile_selection",
            "image_labels": list(payload.get("image_labels") or []),
            "unserved_ids": list(payload.get("unserved_ids") or []),
            "remaining_images": payload.get("remaining_images"),
            "remaining_inline_bytes": payload.get("remaining_inline_bytes"),
            "message": (
                "Selected image tiles were attached in the following user message; "
                "internal cache locations are intentionally hidden."
            ),
        }
        public_output = json.dumps(public_payload, ensure_ascii=False)
        separated = dict(event)
        separated["output"] = public_output
        separated["tool_output"] = public_output
        separated.pop("_private_result", None)
        separated["_vision_tile_attachment"] = {
            **payload,
            "image_data_urls": list(data_urls),
        }
        return separated

    @staticmethod
    def _separate_request_local_image_attachment(event: dict) -> dict:
        """Keep verified request-local image bytes out of public tool events."""
        if not event.get("request_local_placeholder"):
            return event
        private = event.get("_private_result")
        data_urls = private.get("image_data_urls") if isinstance(private, dict) else None
        if not isinstance(data_urls, list) or not data_urls or not all(
            _is_request_local_image_data_url(url) for url in data_urls
        ):
            return event
        try:
            payload = json.loads(str(event.get("_fresh_output") or ""))
        except (TypeError, json.JSONDecodeError):
            return event
        if not isinstance(payload, dict) or payload.get("type") != "image_attachment":
            return event
        separated = dict(event)
        separated.pop("_private_result", None)
        separated["_request_local_image_attachment"] = {
            "type": "image_attachment",
            "detail": payload.get("detail", "original"),
            "image_labels": list(payload.get("image_labels") or []),
            "image_data_urls": list(data_urls),
        }
        return separated

    @staticmethod
    def _public_tool_event(event: dict) -> dict:
        """Return an event safe for durable stores and external consumers."""
        return {
            key: value
            for key, value in event.items()
            if not str(key).startswith("_")
        }

    @staticmethod
    def _tool_result_context(event: dict, *, receipt: dict[str, Any] | None = None) -> str:
        """Make a completed tool result salient to the next model iteration.

        Some OpenAI-compatible models otherwise continue the assistant text
        emitted before the tool call, especially when the result is a large
        truncated preview.  Keep the result bounded, but make its status and
        relationship to the active request explicit inside the tool message.
        """
        name = str(event.get("name") or "tool")
        error = str(event.get("error") or "")
        status = "error" if error else "success"
        execution = event.get("execution") or {}
        if execution and not error:
            status = str(execution.get("status") or "unknown")
            if status == "completed":
                status = "success" if execution.get("exit_code") == 0 else "failed"
        output = str(event.get("tool_output") or "(tool returned empty)")
        if name == "read_image_tiles" and not error:
            try:
                payload = json.loads(str(event.get("output") or ""))
            except (TypeError, json.JSONDecodeError):
                payload = None
            if isinstance(payload, dict) and payload.get("type") == "image_attachment":
                output = json.dumps(
                    {
                        "success": bool(payload.get("success")),
                        "type": "vision_tile_selection",
                        "image_labels": list(payload.get("image_labels") or []),
                        "unserved_ids": list(payload.get("unserved_ids") or []),
                        "remaining_images": payload.get("remaining_images"),
                        "remaining_inline_bytes": payload.get("remaining_inline_bytes"),
                        "message": (
                            "Selected image tiles were attached in the following user message; "
                            "internal cache locations are intentionally hidden."
                        ),
                    },
                    ensure_ascii=False,
                )
        unverified = status == "success" and execution.get("pipeline_upstream") == "unverified"
        label = "completed | upstream: unverified" if unverified else status
        header = f"[Tool result: {name} | status: {label}]"
        sources = approval_sources(event.get("approval_sources")) if status == "success" and not event.get("cached") else []
        if sources:
            header += f" [Approval source: {', '.join(sources)}]"
        lines = [header]
        if unverified:
            lines.append(
                "With pipefail disabled, exit 0 can hide a failed command or test collection. "
                "Check the producer's exit status before claiming tests passed. For tests, "
                "run the test command directly or keep pipefail enabled."
            )
        if name == "computer_act" and isinstance(event.get("computer_receipt"), dict):
            from .computer_feedback import receipt_instruction, safe_action_receipt
            action = safe_action_receipt(event["computer_receipt"])
            lines.append("Computer receipt: " + json.dumps(action, ensure_ascii=False, separators=(",", ":")))
            instruction = receipt_instruction(action, fresh_result=not event.get("request_local_placeholder"))
            if instruction:
                lines.append("Next step: " + instruction)
        if sources and receipt is not None:
            # Store only host facts and the visible output's position. This also
            # distinguishes real file text from notices appended for the model.
            receipt["approval_sources"] = sources
            raw = event.get("output")
            if isinstance(raw, str) and output.startswith(raw):
                start = sum(len(line) + 1 for line in lines)
                receipt["output_span"] = [start, start + len(raw)]
        lines.append(output)
        if error:
            code = str(event.get("code") or event.get("error_type") or "").strip()
            if code:
                lines.append(f"Error code: {code}")
            if "retryable" in event:
                lines.append(
                    f"Retryable: {'yes' if bool(event.get('retryable')) else 'no'}"
                )
            recovery_hint = str(event.get("recovery_hint") or "").strip()
            if recovery_hint:
                lines.append(f"Recovery: {recovery_hint}")
            details = event.get("details")
            if isinstance(details, dict) and details:
                details_text = json.dumps(details, ensure_ascii=False, sort_keys=True)
                if len(details_text) > 1600:
                    details_text = details_text[:1597] + "..."
                lines.append(f"Details: {details_text}")
        if event.get("cached"):
            lines.append(
                "Repeated call: this exact call already ran earlier in this task, so its "
                "earlier result is shown and the tool was not run again."
            )
        if event.get("_repeat_limit_reached"):
            lines.append(
                "Repeat limit: one more identical call in this turn will not run and will "
                "end the turn. Change the arguments or take a different step."
            )
        if event.get("_failure_streak"):
            lines.append(
                f"Failure streak: this tool has now failed {event['_failure_streak']} times in a row in this "
                "turn, each time with different arguments. Unless a clearly different approach fixes the cause, "
                f"stop retrying it and tell the person what is failing; at {FAILURE_STREAK_LIMIT} the turn ends."
            )
        if event.get("request_local_placeholder"):
            lines.append("Result lifecycle: request-local content is no longer retained.")
        elif event.get("output_truncated"):
            artifact_path = str(event.get("artifact_path") or "").strip()
            if artifact_path:
                lines.append(
                    "This is a bounded preview. If omitted details are needed, "
                    f"inspect the complete result at: {artifact_path}"
                )
        elif event.get("outcome_unknown"):
            lines.append("Result completeness: none. No result arrived, so what the call did is unknown.")
        elif event.get("partial"):
            lines.append(
                "Result completeness: partial. The tool stopped before finishing; "
                "what it produced until then is above."
                if error else
                "Result completeness: partial. The tool returned a bounded part; "
                "its own fields above say what was left out and how to continue."
            )
        else:
            # Give weaker local models an unambiguous positive signal. Avoid
            # mentioning UI folding here: negated wording about truncation can
            # itself prime a model to assume that content is missing.
            lines.append("Result completeness: complete.")
        lines.append(
            "[End tool result. Continue the current user request from this result; "
            "do not restart from assumptions made before the tool call.]"
        )
        return "\n".join(lines)

    def _clear_request_local_tool_context(self) -> None:
        """Discard full results after their one permitted provider request."""
        request_local_ids = getattr(self, "_request_local_tool_context_ids", None)
        if not request_local_ids:
            return
        fresh_context = getattr(self, "_fresh_tool_context", None)
        if fresh_context is not None:
            for call_id in request_local_ids:
                fresh_context.pop(call_id, None)
        request_local_ids.clear()

    def _clear_request_local_image_overlays(self) -> None:
        """Remove computer screenshots after their one provider request."""
        messages = self._request_local_image_overlay_messages
        if not messages:
            return
        identities = {id(message) for message in messages}
        self._active_vision_prompt_overlays = [
            overlay
            for overlay in self._active_vision_prompt_overlays
            if id(overlay[0]) not in identities
        ]
        messages.clear()

    async def _run_react_loop(self, msg: Msg, emit_events: bool = True):
        request_id = self._vision_request_id(msg)
        context_index_request_id = f"context-index:{uuid.uuid4().hex}"
        vision_request_id = uuid.uuid4().hex
        session_id = self._vision_session_id()
        if self._active_vision_request_id is not None:
            raise RuntimeError("A vision request is already active for this agent.")
        feedback = EditDiagnostics()
        self._edit_feedback = feedback
        self._active_vision_request_id = vision_request_id
        self._active_vision_prompt_overlays = []
        self._active_vision_attachment_occurrences = set()
        self._request_local_image_overlay_messages = []
        self._context_index_request_id = context_index_request_id
        from .command_workflows import workflow_allowlist
        previous_allowlist = getattr(self, "tool_allowlist", None)
        self.tool_allowlist = workflow_allowlist(str(msg.metadata.get("command_workflow", "")), previous_allowlist)
        try:
            try:
                active_events = self._run_react_loop_active(msg, emit_events)
                try:
                    async for event in active_events:
                        yield event
                finally:
                    await active_events.aclose()
            except _vision_preprocess_error_types() as exc:
                await self.code_runtime.finish_turn()
                logger.warning(
                    "vision preprocessing failed session=%s request=%s",
                    session_id,
                    request_id,
                )
                yield {
                    "type": "error",
                    "message": (
                        "Vision preprocessing failed; the local image was not sent "
                        f"to the provider. {exc}"
                    ),
                    "code": "vision_preprocess_failed",
                    "retryable": True,
                    "recoverable": True,
                    "request_id": request_id,
                }
                yield {"type": "done", "content": "", "request_id": request_id}
        finally:
            interrupted = False
            try:
                await self.code_runtime.finish_turn()
            except asyncio.CancelledError:
                interrupted = True
            self._edit_feedback = None
            self.tool_allowlist = previous_allowlist
            await feedback.close()
            context_index_broker = getattr(self, "context_index_broker", None)
            if context_index_broker is not None:
                try:
                    context_index_broker.complete_request(context_index_request_id)
                except Exception:
                    logger.exception(
                        "context index request cleanup failed request=%s",
                        context_index_request_id,
                    )
            if self._context_index_request_id == context_index_request_id:
                self._context_index_request_id = ""
            carried_images = bool(self._active_vision_prompt_overlays)
            self._clear_request_local_tool_context()
            if (fresh := getattr(self, "_fresh_tool_context", None)) is not None:
                fresh.clear()
            self._clear_request_local_image_overlays()
            try:
                if carried_images and not isinstance(sys.exc_info()[1], SessionWriteConflict):
                    # History holds only placeholders, so nothing is rewritten:
                    # a turn that ends on an error still keeps them durable.
                    await self.context.save_async()
            finally:
                try:
                    preprocessor = getattr(self, "_vision_preprocessor", None)
                    if preprocessor is not None:
                        preprocessor.release_request(session_id, vision_request_id)
                    elif getattr(self, "_vision_staging_swept", True) is False:
                        cache_root = getattr(self, "_vision_cache_root", None) or (
                            Path.cwd() / ".astra" / "image-cache" / "tiles"
                        )
                        if _sweep_stale_vision_staging(cache_root, quiet=True):
                            self._vision_staging_swept = True
                except Exception:
                    logger.exception(
                        "vision request release failed session=%s request=%s",
                        session_id,
                        request_id,
                    )
                finally:
                    self._active_vision_request_id = None
                    self._active_vision_prompt_overlays = []
                    self._active_vision_attachment_occurrences = set()
                    self._request_local_image_overlay_messages = []
            if interrupted:
                raise asyncio.CancelledError

    async def _run_react_loop_active(self, msg: Msg, emit_events: bool = True):
        request_id = self._vision_request_id(msg)
        task_id = msg.metadata.get("task_id")
        # Provider-facing metadata can intentionally reuse a Msg id.  The
        # frozen prompt sidecar and Context Index handle registry instead need
        # a fresh key for every physical generator invocation.
        self._memory_turn_key = (
            self._context_index_request_id
            or f"context-index:{uuid.uuid4().hex}"
        )

        # Build trace correlation context for this turn
        session_id = self._vision_session_id()
        trace_ctx = TraceContext(
            session_id=session_id,
            task_id=str(task_id or ""),
            request_id=str(request_id),
        )

        stream_scope = uuid.uuid4().hex
        stream_phase = ""
        from .message_source import message_source_ref
        from .session_identity import session_key
        source_bindings: list[tuple[dict, int, str]] = []

        def bind_source(target: dict, message: dict) -> None:
            # Hold identities, not message objects: compacted file payloads
            # must be released even during an unbounded agent turn.
            source_bindings.append((target, id(message), message_source_ref(message, 0)["digest"]))

        def prune_sources() -> None:
            present = {id(message) for message in self.context.messages}
            source_bindings[:] = [binding for binding in source_bindings if binding[1] in present]

        def with_request(event: dict, *, committed: bool = False) -> dict:
            event["request_id"] = request_id
            if event.get("type") in {"chunk", "reasoning"}:
                event["stream_id"] = f"{stream_scope}:{stream_phase or step}"
                event["content"] = utf8_text(event["content"])
                if event["type"] == "chunk" and not committed:
                    self._uncommitted_answer_stream = event["stream_id"]
            return event

        def append_assistant(message: dict) -> None:
            self.context.add_assistant_raw(message)
            self._uncommitted_answer_stream = ""
            if emit_events:
                # Normalization can replace the incoming dict. The UI needs the
                # exact object and digest that will survive a session reload.
                bind_source({"stream_id": f"{stream_scope}:{stream_phase or step}"}, self.context.messages[-1])

        _turn_prepare_started = _time.perf_counter()
        has_content, user_index, _, vision_event = await self._prepare_turn(msg)
        _turn_prepare_ms = (_time.perf_counter() - _turn_prepare_started) * 1000
        if not has_content:
            yield with_request({"type": "done", "content": ""})
            return
        if emit_events and msg.metadata.get("submission_id") and user_index is not None:
            bind_source({"submission_id": msg.metadata["submission_id"]}, self.context.messages[user_index])
        # The first request may never return. Commit the canonical user input
        # before it, even for a conversation without a task journal.
        await self.context.save_async()
        if msg.metadata.get("source") == "user_question_answer" and msg.metadata.get("question_request_id"):
            self._consumed_user_question_answers.add(str(msg.metadata["question_request_id"]))
        if emit_events and vision_event is not None:
            yield with_request(vision_event)

        step = 0
        last_text = ""
        user_text = msg.get_text()
        tool_signature_counts: dict[str, int] = {}
        tool_name_counts: dict[str, int] = {}
        # Tools whose per-turn limit a message has already gone past once.
        # The first time, that message is refused and the turn goes on; the
        # second time the turn stops.
        budget_warned: set[str] = set()
        turn_tool_cache: dict[str, dict] = {}
        completed_tool_events: list[dict] = []
        active_groups = {"core"}
        blocked_tools: set[str] = set()

        def next_tool_cost() -> int:
            # Never pin a new list to the conversation just to measure it.
            return _schema_tokens(self._available_tool_schemas(
                active_groups, tool_name_counts, blocked_tools, apply=False,
            ))

        # Per tool, the circuit counts consecutive failures of the exact same
        # normalized invocation. Different arguments are diagnostic progress,
        # not a retry loop, even when their wrapper errors look identical, up to
        # a point: FAILURE_STREAK_NOTICE failures in a row are flagged to the
        # model and FAILURE_STREAK_LIMIT end the turn.
        failure_state: dict[str, tuple[str, int]] = {}
        self._failure_streaks = {}
        self._failure_round = 0
        failed_tool_signatures: set[str] = set()
        tool_recovery_counts: dict[str, int] = {}
        tool_recovery_total = 0
        recovery_overlay = ""
        pending_tool_recovery = False
        recovery_tool_name = ""
        recovery_call_id = ""
        prefill_recovery: dict[str, str] | None = None
        ptc_runtime = offered_ptc_runtime(self, [])
        stop_reason = ""
        hard_prompt_stop = False
        completed_normally = False
        repeated_tool_limit = REPEATED_CALLS_PER_TURN
        forced_tool_failures = 0
        mailbox_iteration_extension = 0
        overflow_recoveries = 0
        tool_guidance = ""
        if (self.transient_tool_guidance and self.tools_enabled and self.tool_allowlist is None
                and not self.minimal_mode and not self.local_mode):
            applied = self._applied_tool_schemas()
            if applied:
                try:
                    tool_guidance = self.transient_tool_guidance(applied)
                except Exception:
                    logger.exception("Transient tool guidance unavailable")
        while (
            self.max_iterations == 0
            or step < self.max_iterations + mailbox_iteration_extension
        ):
            check_work_budget()
            step += 1
            stream_phase = uuid.uuid4().hex
            prune_sources()
            background_delegates_running = False
            # Minimal and Work can have the same saved name. Only Work has subagents.
            if self.delegate_mailbox is not None and task_id and not self.minimal_mode:
                drain_for = getattr(self.delegate_mailbox, "drain_for", None)
                envelopes = (
                    self.delegate_mailbox.drain_for(str(task_id), self.context.session_scope)
                    if callable(drain_for)
                    else self.delegate_mailbox.drain(str(task_id))
                )
                for envelope in envelopes:
                    self.context.add_user(envelope, provenance="delegate")
                background_delegates_running = self.delegate_mailbox.has_running(
                    str(task_id)
                )
            self._admit_background_notices()
            # A program can finish mid-stream. Hold only visible deltas until
            # we know whether a completion notice will replace this answer.
            pending_code = any(not item.notified for item in self.code_runtime.running.values())
            held_output: list[tuple[str, str]] = []
            current_prefill = prefill_recovery
            prefill_recovery = None
            full_content = ""
            full_reasoning = ""
            provider_state = None
            tool_calls = None
            usage = None
            finish_reason = ""
            estimate_tokens = getattr(self.llm, "estimate_tokens", None)
            transient_messages: list[dict] = await self._edit_feedback.feedback() if self._edit_feedback else []
            if tool_guidance:
                transient_messages.append({"role": "system", "content": tool_guidance})
            # Structured late answers and steering are durable user input. Admit them
            # only between complete model/tool steps to preserve tool-call ordering.
            answer_scope = session_key(self.context.session_path)
            if self.context.branch_id != "main":
                answer_scope += ":" + self.context.branch_id
            question_answers = [(qid, text) for qid, (text, scope, owner_task) in self._user_question_answers.items()
                                if (not scope or scope == answer_scope)
                                and (not owner_task or owner_task == str(task_id or msg.metadata.get("runtime_task_id") or ""))]
            for _, answer_text in question_answers:
                self.context.add_user(answer_text, provenance="user_question_answer")
            if question_answers:
                await self.context.save_async()
                for question_request_id, _ in question_answers:
                    self._consumed_user_question_answers.add(question_request_id)
                    self._user_question_answers.pop(question_request_id, None)
            steering = self._admit_steering(str(request_id))
            if steering:
                await self.context.save_async()
            if steering or question_answers:
                from .session_recall import mark_turn_ambiguous

                mark_turn_ambiguous()
            if emit_events:
                for text in steering:
                    yield with_request({"type": "steering_saved", "text": text})
            if recovery_overlay:
                transient_messages.append({
                    "role": "system",
                    "content": recovery_overlay,
                })
                recovery_overlay = ""
            if background_delegates_running:
                transient_messages.append({
                    "role": "system",
                    "content": self._running_subagents_overlay(task_id),
                })
            if current_prefill is not None:
                transient_messages.extend([
                    {
                        "role": "system",
                        "content": (
                            "Continue the final assistant prefill from the exact next character. "
                            "Complete only the unfinished JSON object. Do not repeat the prefix, "
                            "add Markdown fences, commentary, or start another tool call."
                        ),
                    },
                    {
                        "role": "assistant",
                        "content": current_prefill["arguments"],
                    },
                ])
            _t_prep_start = _time.perf_counter()
            profiler_kwargs = {
                "session_id": session_id,
                "session_path": self.context.session_path,
                "request_id": str(request_id),
                "step": step,
                "model": str(
                    getattr(getattr(self.llm, "config", None), "model", "unknown")
                ),
            }
            if self._query_profile_enabled is None:
                profiler = QueryProfiler.from_env(
                    **profiler_kwargs,
                    root=self._source_tracking_workdir(),
                )
            elif self._query_profile_enabled:
                profiler = QueryProfiler(
                    enabled=True,
                    **profiler_kwargs,
                    root=self._source_tracking_workdir(),
                )
            else:
                # Audit/minimal callers can disable profiling without resolving
                # an untrusted or replaceable source-tracking pathname.
                profiler = QueryProfiler(
                    enabled=False,
                    **profiler_kwargs,
                    root=Path.cwd(),
                )
            if step == 1:
                profiler.observe_ms("turn_prepare", _turn_prepare_ms)
            skill_context = [] if task_id and self.task_store is not None else None
            prompt, prompt_estimate = await self._prepare_prompt_for_llm(
                user_text,
                estimate_tokens,
                trace_ctx=trace_ctx,
                transient_messages=transient_messages,
                current_user_index=user_index,
                profiler=profiler,
                within_turn=step > 1,
                skill_context=skill_context,
                tool_cost=next_tool_cost if current_prefill is None else (lambda: 0),
            )
            _t_prep_done = _time.perf_counter() - _t_prep_start
            if current_prefill is not None:
                # Prefill continuation returns plain assistant text which is
                # reconstructed into the original tool call below.
                available_tools = []
            else:
                with profiler.phase("tool_schema_selection"):
                    available_tools = self._available_tool_schemas(
                        active_groups,
                        tool_name_counts,
                        blocked_tools,
                    )
                    ptc_runtime = offered_ptc_runtime(self, available_tools)
            prompt, budget_estimate = await self._fit_appshot_request_budget(
                prompt, available_tools, user_text=user_text,
                transient_messages=transient_messages, profiler=profiler, skill_context=skill_context,
            )
            if budget_estimate is not None:
                prompt_estimate = budget_estimate
            prune_sources()
            # Forced compaction can happen even when no token estimator is
            # available. Never retain a pre-compaction message index.
            user_index = next((i for i in range(len(self.context.messages) - 1, -1, -1)
                               if self.context.messages[i].get("role") == "user"), None)
            if msg.metadata.get("appshot_budget_required"):
                from agent.cli.appshot_admission import appshot_prompt_limit, request_token_bound
                from agent.cli.appshots import AppshotValidationError
                try:
                    limit = appshot_prompt_limit(self.context, self.llm.config, self._generation_overrides())
                    if request_token_bound(prompt, available_tools, self.llm.config) >= limit:
                        raise AppshotValidationError("context_budget_exceeded")
                except AppshotValidationError as exc:
                    yield with_request({"type": "error", "message": str(exc), "recoverable": True})
                    hard_prompt_stop = True
                    break
            profiler.set_request(
                prompt,
                available_tools,
                getattr(self, "_active_skill_names", set()),
            )
            forced_tool = self.forced_tool_name
            forced_choice = None
            omit_forced_choice = False
            if forced_tool:
                available_names = {
                    str(schema.get("function", {}).get("name") or "")
                    for schema in available_tools
                }
                if forced_tool not in available_names:
                    stop_reason = f"强制交互工具 {forced_tool} 当前不可用"
                    yield with_request({
                        "type": "error",
                        "message": f"Stopping: required interaction tool is unavailable ({forced_tool}).",
                        "recoverable": True,
                    })
                    break
                supports_choice = getattr(self.llm, "supports_forced_tool_choice", None)
                can_force_choice = True if supports_choice is None else bool(supports_choice())
                if can_force_choice:
                    forced_choice = {"type": "function", "function": {"name": forced_tool}}
                else:
                    # DeepSeek V4 thinking mode accepts tools but rejects the
                    # tool_choice parameter. Keep only the atomic tool exposed,
                    # omit that parameter, then validate the returned call.
                    omit_forced_choice = True

            llm_step_id: str | None = None
            if task_id and self.task_store is not None:
                try:
                    task = (await durable_io(self.task_store.get_task, task_id)) or {}
                    resume_count = int(task.get("resume_count", 0))
                    request_facts: dict = {"iteration": step, "prompt_messages": len(prompt)}
                    if step == 1 and self.skill_store is not None:
                        request_facts["skill_scope"] = skill_scope(self.skill_store.root, self._source_tracking_workdir())
                        if self.context.session_path:
                            request_facts["skill_session"] = Path(self.context.session_path).stem
                    if skill_context and (changes := context_changes(skill_context, task.get("steps", []))):
                        request_facts["skill_context"] = changes
                    if steering:
                        request_facts["user_steering"] = len(steering)
                    llm_step = await durable_io(
                        self.task_store.start_step,
                        task_id,
                        f"llm:{resume_count}:{step}",
                        "llm",
                        name=self.llm.config.model,
                        input_value=request_facts,
                    )
                    llm_step_id = llm_step["id"]
                except Exception:
                    logger.exception("task store LLM start failed task_id=%s", task_id)
            llm_span_scope = None
            try:
                llm_trace_attributes = {
                    "agent.llm.model": str(
                        getattr(getattr(self.llm, "config", None), "model", "unknown")
                    ),
                    "agent.react.iteration": step,
                    "agent.llm.prompt_messages": len(prompt),
                }
                llm_span_scope = trace_span(
                    "agent.react.llm",
                    llm_trace_attributes,
                    ctx=trace_ctx,
                )
                llm_span_scope.__enter__()
                if not forced_tool:
                    stream = self._llm_stream(messages=prompt, tools=available_tools, profiler=profiler)
                elif omit_forced_choice:
                    stream = self._llm_stream(
                        messages=prompt,
                        tools=available_tools,
                        omit_tool_choice=True,
                        profiler=profiler,
                    )
                else:
                    stream = self._llm_stream(
                        messages=prompt,
                        tools=available_tools,
                        tool_choice=forced_choice,
                        profiler=profiler,
                    )
                # Capture the final estimate after optional system-prefix reuse and
                # Appshot admission, before the provider reports actual usage.
                request_estimate = self.context.last_prompt_tokens if prompt_estimate is not None else None
                _t_llm_start = _time.perf_counter()
                profiler.request_sent()
                _ttft_logged = False
                try:
                    async for event in stream:
                        if event["type"] not in {"generation_progress", "generation_stats"}:
                            profiler.first_event(event["type"])
                        if not _ttft_logged and event["type"] not in {"generation_progress", "generation_stats"}:
                            _ttft_logged = True
                            _t_now = _time.perf_counter()
                            _t_prep_ms = _t_prep_done * 1000
                            _t_ttft_ms = (_t_now - _t_llm_start) * 1000
                            _t_total_ms = (_t_now - _t_prep_start) * 1000
                            _timing_line = (
                                f"[TIMING] ts={_time.strftime('%H:%M:%S')} step={step} "
                                f"prompt_prep={_t_prep_ms:.0f}ms llm_ttft={_t_ttft_ms:.0f}ms "
                                f"total={_t_total_ms:.0f}ms prompt_msgs={len(prompt)}"
                            )
                            logger.info(_timing_line)
                            # Persist only slow calls to keep timing.log small;
                            # set TIMING_LOG_ALL=1 to record every call.
                            if self._timing_log_enabled and (
                                _t_ttft_ms > 3000
                                or _t_total_ms > 5000
                                or _t_prep_ms > 500
                                or os.getenv("TIMING_LOG_ALL", "").strip()
                            ):
                                try:
                                    _tf = state_path("timing.log")
                                    _tf.parent.mkdir(parents=True, exist_ok=True)
                                    with open(_tf, "a", encoding="utf-8") as _f:
                                        _f.write(_timing_line + "\n")
                                except Exception:
                                    pass
                        if event["type"] in ("reasoning", "chunk"):
                            kind, delta = event["type"], event["content"]
                            if kind == "reasoning":
                                full_reasoning += delta
                                visible = self.context.show_reasoning
                            else:
                                full_content += delta
                                # Atomic modes publish only after commit. Prefill is tool JSON.
                                visible = not forced_tool and current_prefill is None
                            if emit_events and visible:
                                if pending_code:
                                    held_output.append((kind, delta))
                                else:
                                    yield with_request({"type": kind, "content": delta})
                        elif event["type"] == "tool_preparing":
                            if emit_events and not forced_tool:
                                # A core-looking tool name can be registered
                                # with a stricter argument persistence policy.
                                calls = []
                                for call in event.get("calls", []):
                                    tool = self.tools.get(str(call.get("name") or ""))
                                    calls.append(call if tool is not None and tool.argument_persistence == "durable"
                                                 else {**call, "summary": ""})
                                yield with_request({**event, "calls": calls})
                        elif event["type"] == "tool_calls":
                            tool_calls = event["calls"]
                            provider_state = event.get("_provider_state")
                            full_content = event.get("content", full_content)
                            full_reasoning = event.get("reasoning_content", full_reasoning)
                            finish_reason = str(
                                event.get("finish_reason") or event.get("stop_reason") or finish_reason
                            )
                            usage = event.get("usage")
                            profiler.observe_provider_phases(event.get(PROVIDER_PHASES_KEY))
                        elif event["type"] == "done":
                            provider_state = event.get("_provider_state")
                            full_content = event.get("content", full_content)
                            full_reasoning = event.get("reasoning_content", full_reasoning)
                            finish_reason = str(
                                event.get("finish_reason") or event.get("stop_reason") or finish_reason
                            )
                            usage = event.get("usage")
                            profiler.observe_provider_phases(event.get(PROVIDER_PHASES_KEY))
                        elif event["type"] == "generation_recovery":
                            full_content = full_reasoning = ""
                            held_output.clear()
                            self._uncommitted_answer_stream = ""
                            stream_phase = uuid.uuid4().hex
                            if emit_events:
                                yield with_request({**event, "type": "error", "recoverable": True})
                        elif event["type"] in {"generation_stats", "generation_progress"} and emit_events:
                            yield with_request(event)
                finally:
                    await stream.aclose()
            except BaseException as exc:
                # Profiling is intentionally content-safe: provider exception
                # messages may echo prompt fragments, so retain only the type.
                await profiler.finish_async(usage, error=type(exc).__name__)
                if llm_span_scope is not None:
                    llm_span_scope.__exit__(type(exc), exc, exc.__traceback__)
                    llm_span_scope = None
                if llm_step_id and self.task_store is not None:
                    await durable_io(
                        self.task_store.finish_step,
                        llm_step_id,
                        status="cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                        error=str(exc) or type(exc).__name__,
                    )
                if (
                    isinstance(exc, Exception)
                    and not full_content
                    and not tool_calls
                    and overflow_recoveries < 2
                    and self._is_context_overflow_error(exc)
                ):
                    # The provider rejected the request as too long for its
                    # window. Local estimates can under-count tool schemas or
                    # multimodal overhead, so recover the way Codex/OpenCode
                    # do: force-compact once and retry the same step before
                    # surfacing the error. Retries require an empty stream so
                    # far and a compaction that actually shrank the history,
                    # which keeps this from looping.
                    overflow_recoveries += 1
                    self.context.forget_request()
                    before_messages = len(self.context.messages)
                    before_tokens = self.context.estimate_prompt_tokens()
                    try:
                        await self._force_request_compaction(_schema_tokens(available_tools))
                    except Exception:
                        logger.exception("forced compaction after provider overflow failed")
                    after_tokens = self.context.estimate_prompt_tokens()
                    after_messages = len(self.context.messages)
                    if after_tokens < before_tokens or after_messages < before_messages:
                        logger.warning(
                            "Provider context overflow at step %d; forced compaction "
                            "%d -> %d tokens (%d -> %d messages), retrying the step",
                            step,
                            before_tokens,
                            after_tokens,
                            before_messages,
                            after_messages,
                        )
                        step -= 1
                        continue
                raise
            finally:
                self._clear_request_local_tool_context()
                self._clear_request_local_image_overlays()
                if llm_span_scope is not None:
                    llm_span_scope.__exit__(None, None, None)
            # Fresh full results are intentionally single-use. The durable
            # context already contains their bounded previews.
            self._fresh_tool_context.clear()
            if llm_step_id and self.task_store is not None:
                await durable_io(
                    self.task_store.finish_step,
                    llm_step_id,
                    output={"tool_calls": len(tool_calls or []), "has_content": bool(full_content)},
                )

            # 累加 token 用量
            if usage and request_estimate is not None:
                record_prompt_usage = getattr(self.llm, "record_prompt_usage", None)
                if record_prompt_usage:
                    # The provider may report messages alone or include some
                    # or all of the tool schemas. Only a discrepancy outside
                    # that range tells us to recalibrate the messages.
                    actual = usage.get("last_prompt_tokens", usage.get("prompt_tokens"))
                    estimated = request_estimate
                    if actual and actual < estimated:
                        estimated = max(actual, estimated - _schema_tokens(available_tools))
                    record_prompt_usage(estimated, actual)
            self.context.add_usage(usage)
            await profiler.finish_async(usage)
            if usage:
                cache_hit = int(usage.get("prompt_cache_hit_tokens", 0) or 0)
                cache_miss = int(usage.get("prompt_cache_miss_tokens", 0) or 0)
                cache_input = cache_hit + cache_miss
                if cache_input:
                    logger.info(
                        "prompt cache input=%s hit=%s miss=%s rate=%.1f%% session=%s request=%s",
                        cache_input,
                        cache_hit,
                        cache_miss,
                        cache_hit / cache_input * 100,
                        session_id,
                        request_id,
                    )
            raw_tool_calls = tool_calls
            if current_prefill is not None:
                continuation = full_content
                tool_calls = [{
                    "id": current_prefill["call_id"],
                    "name": current_prefill["tool_name"],
                    "arguments": self._merge_assistant_prefill(
                        current_prefill["arguments"],
                        continuation,
                    ),
                }]
                # The continuation is tool JSON, not assistant prose.
                full_content = ""
            tool_calls, tool_call_failure = self._validated_tool_calls(
                tool_calls,
                finish_reason,
                usage,
            )
            if pending_code and not forced_tool and not tool_calls and tool_call_failure is None:
                await self.code_runtime.join()
                if self._admit_code_notices():
                    mailbox_iteration_extension += 1
                    continue
            for kind, delta in held_output:
                yield with_request({"type": kind, "content": delta})
            if tool_call_failure is not None:
                if tool_call_failure.code == "tool_call_truncated":
                    runtime_metrics.increment("tool_truncation_count")
                logger.warning(
                    "discarding incomplete tool call code=%s tool=%s call_id=%s finish_reason=%s chars=%s",
                    tool_call_failure.code,
                    tool_call_failure.tool_name,
                    tool_call_failure.call_id,
                    finish_reason or "unknown",
                    tool_call_failure.details.get("argument_chars", 0),
                )
                if full_content and not forced_tool:
                    # The consumer may close on the warning before recovery.
                    # This phase is over, even if another attempt will follow.
                    if tool_call_failure.code == "tool_call_truncated":
                        append_assistant(self._assistant_message(full_content + _INTERRUPTED_ANSWER, None, ""))
                    else:
                        append_assistant(self._assistant_message(full_content, None, full_reasoning))
                    last_text = full_content
                fingerprint = str(
                    tool_call_failure.details.get("fingerprint")
                    or f"{tool_call_failure.tool_name}|{finish_reason}"
                )
                recovery_count = tool_recovery_counts.get(fingerprint, 0) + 1
                tool_recovery_counts[fingerprint] = recovery_count
                tool_recovery_total += 1
                failure_event = tool_call_failure.to_event()
                failure_event["details"]["recovery_attempt"] = recovery_count
                if emit_events:
                    yield with_request(failure_event)
                if (
                    tool_call_failure.retryable
                    and recovery_count <= 2
                    and tool_recovery_total <= 2
                ):
                    runtime_metrics.increment("recovery_attempt_count")
                    pending_tool_recovery = True
                    recovery_tool_name = tool_call_failure.tool_name or "tool"
                    recovery_call_id = tool_call_failure.call_id
                    raw_call = next(
                        (
                            call
                            for call in (raw_tool_calls or [])
                            if str(call.get("id") or "") == recovery_call_id
                        ),
                        None,
                    )
                    raw_arguments = (
                        raw_call.get("arguments")
                        if isinstance(raw_call, dict)
                        else None
                    )
                    truncated_call = tool_call_failure.code == "tool_call_truncated"
                    use_prefill = (
                        truncated_call
                        and current_prefill is None
                        and not forced_tool
                        and self._assistant_prefill_enabled()
                        and isinstance(raw_arguments, str)
                        and 0 < len(raw_arguments) <= 32_000
                    )
                    if emit_events:
                        yield with_request({
                            "type": "tool_progress",
                            "call_id": recovery_call_id,
                            "name": recovery_tool_name,
                            "stage": "recovering",
                            "status": "running",
                            "message": (
                                (
                                    f"OUTPUT LIMIT · retry {recovery_count}/2 with "
                                    + ("assistant prefill continuation" if use_prefill else "a bounded tool call")
                                ) if truncated_call else
                                f"INVALID ARGUMENTS · retry {recovery_count}/2 using the tool recovery hint"
                            ),
                        })
                    if not truncated_call:
                        recovery_overlay = f"{tool_call_failure.message} {tool_call_failure.recovery_hint}"
                    elif use_prefill:
                        prefill_recovery = {
                            "call_id": recovery_call_id,
                            "tool_name": recovery_tool_name,
                            "arguments": str(raw_arguments),
                        }
                    elif forced_tool:
                        recovery_overlay = (
                            "The previous forced tool call was truncated by the provider output limit and was "
                            "discarded without execution. Resubmit exactly one complete, compact call to "
                            f"{forced_tool}. Do not include prose or unrelated tools."
                        )
                    elif (
                        tool_call_failure.tool_name == "write_file_chunk"
                        and tool_call_failure.details.get("finish_reason_mismatch")
                    ):
                        recovery_overlay = (
                            "The provider reported stop but cut the previous write_file_chunk JSON inside its "
                            "content string. The call was discarded and its sequence was not consumed. Resubmit "
                            "the SAME write_id and SAME sequence with a complete JSON call whose content is at "
                            "most 1000 characters. Continue future chunks at no more than 1000 characters each. "
                            "Do not skip or duplicate the sequence."
                        )
                    else:
                        if tool_call_failure.tool_name == "write_file" and not forced_tool:
                            # A whole-file retry with the same 4K model is very
                            # likely to truncate at the same point. Remove the
                            # tool for the rest of this turn so the next model
                            # pass must choose a semantic edit instead.
                            blocked_tools.add("write_file")
                        recovery_overlay = (
                            "The previous tool call was truncated by the provider output limit and was discarded "
                            "without execution. Do not repeat a whole-file write. For an existing file, read only the "
                            "relevant region and submit one smaller edit_file or apply_patch call. For a new file, "
                            "use apply_patch Add File to create only a compact skeleton, then extend one logical "
                            "class, function, or section at a time with later Update File patches. Submit one complete, "
                            "compact JSON tool call now. Never estimate byte counts or manage character chunks."
                        )
                    continue
                if emit_events:
                    yield with_request({
                        "type": "tool_progress",
                        "call_id": tool_call_failure.call_id,
                        "name": tool_call_failure.tool_name or "tool",
                        "stage": "stopped",
                        "status": "failed",
                        "message": "Recovery limit reached; incomplete call remained unexecuted.",
                    })
                stop_reason = tool_call_failure.message
                break
            if pending_tool_recovery and tool_calls:
                runtime_metrics.increment("recovery_success_count")
                pending_tool_recovery = False
                if emit_events:
                    yield with_request({
                        "type": "tool_progress",
                        "call_id": recovery_call_id,
                        "name": recovery_tool_name or "tool",
                        "stage": "recovered",
                        "status": "completed",
                        "message": "Complete replacement tool call received.",
                    })
            if forced_tool:
                valid_forced_call = (
                    len(tool_calls or []) == 1
                    and str((tool_calls or [{}])[0].get("name") or "") == forced_tool
                )
                if not valid_forced_call:
                    forced_tool_failures += 1
                    if forced_tool_failures < 2:
                        continue
                    stop_reason = f"模型连续未提交强制交互工具 {forced_tool}"
                    yield with_request({
                        "type": "error",
                        "message": f"Stopping: model did not submit required interaction tool ({forced_tool}).",
                        "recoverable": True,
                    })
                    break
            if tool_calls and task_id and self.task_store is not None and self.context.has_unsaved_messages:
                # Commit intervening messages or a compacted prefix before adding the incomplete batch.
                await self.context.save_async()
            append_assistant(
                self._assistant_message("" if forced_tool else full_content, tool_calls, full_reasoning, provider_state)
            )
            if task_id and self.task_store is not None:
                checkpoint: dict[str, Any] = {"phase": "after_llm", "iteration": step}
                if tool_calls:
                    # Session history accepts only complete batches. Keep this
                    # canonical assistant in the task journal until then.
                    checkpoint.update(self.context.tool_batch_checkpoint())
                else:
                    await self.context.save_async()
                await durable_io(self.task_store.checkpoint, task_id, checkpoint)

            if full_content and not forced_tool:
                last_text = full_content

            if tool_calls:
                # History holds the model's call_tool calls; from here on they are the tools they name.
                tool_calls, dispatch_refusals = self._resolve_tool_dispatch(tool_calls)
                repeated, exhausted, repeat_notice_ids, refusals = self._admit_tool_calls(
                    tool_calls,
                    tool_signature_counts=tool_signature_counts,
                    tool_name_counts=tool_name_counts,
                    failed_tool_signatures=failed_tool_signatures,
                    budget_warned=budget_warned,
                    repeated_tool_limit=repeated_tool_limit,
                )
                if repeated:
                    runtime_metrics.increment("repeated_payload_count")
                    repeated_label = self._persistent_tool_signature_label(repeated)
                    stop_reason = f"检测到重复工具调用：{repeated_label}"
                    for tc in tool_calls:
                        self.context.add_tool(tc["id"], f"[ToolCircuitOpen] {stop_reason}")
                    yield with_request({
                        "type": "error",
                        "code": "repeated_tool_call",
                        "message": f"Stopping: repeated tool call detected ({repeated_label}).",
                        "recoverable": True,
                    })
                    break
                if exhausted:
                    name, limit = exhausted
                    stop_reason = f"工具 {name} 已达到本轮调用上限 {limit}"
                    for tc in tool_calls:
                        self.context.add_tool(tc["id"], f"[ToolBudgetExhausted] {stop_reason}")
                    yield with_request({
                        "type": "error",
                        "code": "tool_budget",
                        "message": f"Stopping: per-turn tool budget exhausted ({name}, limit={limit}).",
                        "recoverable": True,
                    })
                    break
                # 通知前端：当前轮结束，finalize 本轮推理/内容
                if emit_events:
                    yield with_request({
                        "type": "tool_calls",
                        "calls": [
                            {
                                "id": str(tc.get("id") or ""),
                                "name": str(tc.get("name") or "tool"),
                                "arguments": self._persistent_tool_call_arguments(tc),
                            }
                            for tc in tool_calls
                        ],
                    })
                if emit_events:
                    progress_queue: asyncio.Queue[dict] = asyncio.Queue()
                    loop = asyncio.get_running_loop()

                    def enqueue_progress(
                        event: dict,
                        *,
                        event_loop: asyncio.AbstractEventLoop = loop,
                        event_queue: asyncio.Queue[dict] = progress_queue,
                    ) -> None:
                        event_loop.call_soon_threadsafe(event_queue.put_nowait, event)

                    execution_task = asyncio.create_task(self._execute_tool_calls(
                        tool_calls,
                        turn_tool_cache,
                        task_id=task_id,
                        active_groups=active_groups,
                        progress_callback=enqueue_progress,
                        trace_ctx=trace_ctx,
                        result_callback=enqueue_progress,
                        repeat_notice_ids=frozenset(repeat_notice_ids),
                        refusals=refusals,
                        dispatch_refusals=dispatch_refusals,
                        ptc_runtime=ptc_runtime,
                    ))
                    next_progress: asyncio.Task | None = None
                    try:
                        while not execution_task.done():
                            next_progress = asyncio.create_task(progress_queue.get())
                            done, _ = await asyncio.wait(
                                {execution_task, next_progress},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if next_progress in done:
                                yield with_request(next_progress.result())
                                next_progress = None
                                continue
                            next_progress.cancel()
                            await asyncio.gather(next_progress, return_exceptions=True)
                            next_progress = None
                        tool_events = await execution_task
                    finally:
                        cleanup_interrupted = False
                        if next_progress is not None:
                            cleanup_interrupted |= await _cancel_and_drain_task(next_progress)
                        cleanup_interrupted |= await _cancel_and_drain_task(execution_task)
                        if cleanup_interrupted:
                            raise asyncio.CancelledError
                    await asyncio.sleep(0)
                    while not progress_queue.empty():
                        yield with_request(progress_queue.get_nowait())
                else:
                    tool_events = await self._execute_tool_calls(
                        tool_calls,
                        turn_tool_cache,
                        task_id=task_id,
                        active_groups=active_groups,
                        trace_ctx=trace_ctx,
                        repeat_notice_ids=frozenset(repeat_notice_ids),
                        refusals=refusals,
                        dispatch_refusals=dispatch_refusals,
                        ptc_runtime=ptc_runtime,
                    )
                call_signatures = {
                    str(tc.get("id") or ""): self._tool_signature(tc)
                    for tc in tool_calls
                }
                completed_tool_events.extend(
                    self._public_tool_event(event)
                    for event in tool_events
                    if not event.get("error")
                )
                self._settle_tool_counts(
                    tool_events, call_signatures, refusals, tool_signature_counts, tool_name_counts,
                )
                if any(event.get("coding_change_journal") for event in tool_events):
                    # A successful source mutation changes the world in which
                    # earlier checks ran. Re-running the same check is a new
                    # verification attempt, not a stuck duplicate loop.
                    tool_signature_counts.clear()
                    failed_tool_signatures.clear()
                    failure_state.clear()
                    self._failure_streaks.clear()
                # Streamed results were published at individual completion;
                # model context above still preserves original call ordering.

                direct_tool = None
                if len(tool_calls) == 1:
                    candidate = self.tools.get(str(tool_calls[0].get("name") or ""))
                    if candidate is not None and candidate.return_direct:
                        direct_tool = candidate
                if direct_tool is not None and not tool_events[0].get("error"):
                    direct_text = str(tool_events[0].get("output") or "").strip()
                    if direct_text:
                        stream_phase = f"{step}:direct"
                        append_assistant({"role": "assistant", "content": direct_text})
                        await self.context.save_async()
                        last_text = direct_text
                        completed_normally = True
                        if emit_events:
                            yield with_request({"type": "chunk", "content": direct_text}, committed=True)
                        break

                finalize_after_tools = self.finalize_after_tools_provider
                if (
                    finalize_after_tools is not None
                    and finalize_after_tools(full_content, tool_calls, tool_events)
                ):
                    completed_normally = True
                    break

                circuit = None
                for event in tool_events:
                    name = event.get("name", "")
                    if name == self.tools.ACTIVATE_GROUP_TOOL:
                        continue
                    error = str(event.get("error") or "")
                    if not error:
                        failure_state.pop(name, None)
                        continue
                    if str(event.get("id") or "") in refusals or event.get("dispatch_refused"):
                        # The call never ran, and the model may be told to send it again.
                        continue
                    signature = call_signatures.get(str(event.get("id") or ""))
                    if event.get("committed_no_replay") is True:
                        # The tool committed its effect; a remaining step does not authorize replay.
                        if signature:
                            failed_tool_signatures.add(signature)
                        failure_state.pop(name, None)
                        continue
                    if signature and self._is_deterministic_tool_error(error, event):
                        failed_tool_signatures.add(signature)
                    fingerprint = self._error_fingerprint(error)
                    if not signature:
                        failure_state.pop(name, None)
                        continue
                    previous_signature, previous_count = failure_state.get(name, ("", 0))
                    count = previous_count + 1 if previous_signature == signature else 1
                    failure_state[name] = (signature, count)
                    if count >= self.failure_threshold:
                        blocked_tools.add(name)
                        circuit = (name, fingerprint, count)
                        break
                    streak, _ = self._failure_streaks.get(name, (0, -1))
                    if streak >= FAILURE_STREAK_LIMIT:
                        blocked_tools.add(name)
                        circuit = (name, fingerprint, streak)
                        break
                if task_id and self.task_store is not None:
                    # Save only after assistant tool_calls, every tool result,
                    # and reasoning_content form one coherent checkpoint.
                    await self.context.save_async()
                    await durable_io(self.task_store.checkpoint, task_id, {"phase": "after_tools", "iteration": step})
                for event in tool_events:
                    call_id = str(event.get("id") or "").strip()
                    occurrence_id = f"tool:{step}:{call_id}" if call_id else ""
                    # Replaying the same cached read adds no new image. A fresh
                    # observation or a different call can reuse a provider ID.
                    attachment = (call_id, call_signatures.get(call_id, ""))
                    if ((event.get("cached") or event.get("persistent_cache"))
                            and attachment in self._active_vision_attachment_occurrences):
                        continue
                    try:
                        image_message = self._auto_image_message_from_tool_event(
                            event,
                            occurrence_id=occurrence_id,
                        )
                    except _vision_preprocess_error_types():
                        # All calls have settled. Keep their single real result
                        # even when the image cannot be prepared for the model.
                        await self._save_interrupted_turn()
                        raise
                    if image_message is None:
                        continue
                    chat_content, image_storage_content, image_status = image_message
                    image_index = len(self.context.messages)
                    self.context.add_user(image_storage_content, provenance="tool_image")
                    self._active_vision_prompt_overlays.append(
                        (
                            self.context.messages[image_index],
                            image_storage_content,
                            chat_content,
                        )
                    )
                    if isinstance(event.get("_request_local_image_attachment"), dict):
                        self._request_local_image_overlay_messages.append(
                            self.context.messages[image_index]
                        )
                    if occurrence_id:
                        self._active_vision_attachment_occurrences.add(attachment)
                    if emit_events and image_status is not None:
                        yield with_request(image_status)
                # Images add to the upcoming request even when only a placeholder is stored.
                # The final answer after a stop is requested without tools.
                last_step = self.max_iterations > 0 and step >= self.max_iterations + mailbox_iteration_extension
                threshold = await self._compact_after_tools(
                    estimate_tokens, 0 if last_step or circuit else next_tool_cost(),
                )
                if self._needs_window_recovery(self.context.last_prompt_tokens, threshold):
                    budget = self._window_limit() or threshold
                    stop_reason = (
                        "工具调用后，本地提示词估算在强制压缩后仍超出预算"
                        f"（estimated={self.context.last_prompt_tokens:,}, "
                        f"budget={budget:,}）"
                    )
                    hard_prompt_stop = True
                    yield with_request({
                        "type": "error",
                        "message": (
                            "Stopping: local prompt token budget still exceeded after compaction "
                            f"(estimated={self.context.last_prompt_tokens:,}, "
                            f"budget={budget:,})."
                        ),
                        "recoverable": True,
                    })
                    break
                if circuit:
                    name, fingerprint, count = circuit
                    stop_reason = f"工具 {name} 连续 {count} 次出现同类错误（{fingerprint}），熔断器已打开"
                    yield with_request({
                        "type": "error",
                        "code": "tool_circuit",
                        "message": f"Stopping: tool circuit opened ({name}, failures={count}, fingerprint={fingerprint}).",
                        "recoverable": True,
                    })
                    break
                continue
            if self.delegate_mailbox is not None and task_id and not self.minimal_mode:
                drain_for = getattr(self.delegate_mailbox, "drain_for", None)
                envelopes = (
                    self.delegate_mailbox.drain_for(str(task_id), self.context.session_scope)
                    if callable(drain_for)
                    else self.delegate_mailbox.drain(str(task_id))
                )
                if (not envelopes and self.delegate_mailbox.has_running(str(task_id))
                        # A host that starts a turn for late reports lets this one answer now.
                        and not self._parent_woken(task_id)):
                    # Parallel work has overlapped with the root's independent
                    # ReAct steps. Only when the root is ready to finalize does
                    # the dependency become serial: keep the task alive so
                    # approvals remain interactive, then synthesize the result.
                    if emit_events:
                        yield with_request({
                            "type": "tool_progress",
                            "call_id": "delegate-mailbox-join",
                            "name": "delegate_task",
                            "stage": "joining",
                            "status": "running",
                            "message": (
                                "Foreground work complete; waiting for background "
                                "subagents before final synthesis."
                            ),
                        })
                    envelopes = await self.delegate_mailbox.wait_and_drain(
                        str(task_id),
                        timeout=None,
                        session_id=self.context.session_scope,
                    )
                    if emit_events:
                        yield with_request({
                            "type": "tool_progress",
                            "call_id": "delegate-mailbox-join",
                            "name": "delegate_task",
                            "stage": "joined",
                            "status": "completed",
                            "message": "Background subagent results joined.",
                        })
                if envelopes:
                    # The draft answer gives way to one written with the results; removed
                    # through the context, so the saved history loses it too.
                    self.context.remove_last_message(role="assistant")
                    for envelope in envelopes:
                        self.context.add_user(envelope, provenance="delegate")
                    recovery_overlay = (
                        "Background subagent results are now available. Continue from your "
                        "completed foreground work and reconcile the evidence. You may run "
                        "the minimal verification reads or checks needed to confirm "
                        "conclusions you cite, then give one clean final answer. Do not "
                        "repeat the dispatch acknowledgement."
                    )
                    if any(envelope.startswith(MESSAGE_ENVELOPE_START) for envelope in envelopes):
                        # A subagent wrote while the parent waited: a question to answer or news
                        # to act on, not only results to reconcile.
                        recovery_overlay = (
                            "A subagent wrote to you while you waited. Read the message; answer or "
                            "redirect it with delegate_send when it asks or needs a decision, then go on. "
                            "Give the final answer only when the work you are waiting for is done."
                        )
                    # Final synthesis is bookkeeping for completed parallel
                    # work, not another unit of the caller's ReAct budget.
                    mailbox_iteration_extension += 1
                    continue
            completed_normally = True
            break

        # The budget/error path can leave the loop without the normal join.
        # Drain before final synthesis, persistence and delivery of done. A
        # streaming caller may stop pulling events as soon as it sees done.
        if not completed_normally:
            await self.code_runtime.finish_turn()

        if (
            self.max_iterations > 0
            and not completed_normally
            and not stop_reason
            and step >= self.max_iterations + mailbox_iteration_extension
        ):
            stop_reason = f"达到最大 ReAct 迭代次数 {self.max_iterations}"
            if task_id and self.task_store is not None:
                await durable_io(self.task_store.checkpoint, task_id, {
                    "phase": "budget_exhausted", "iteration": step,
                    "resume_kind": "iteration_budget", "stop_reason": stop_reason,
                })
            yield with_request({
                "type": "error",
                "code": "iteration_budget",
                "message": f"Stopping: maximum ReAct iterations reached (limit={self.max_iterations}).",
                "recoverable": True,
            })

        if stop_reason:
            stream_phase = "final"
            final_text = ""
            final_reasoning = ""
            final_provider_state = None
            final_tool_calls = None
            if not hard_prompt_stop:
                try:
                    final_prompt, _ = await self._prepare_prompt_for_llm(
                        user_text,
                        getattr(self.llm, "estimate_tokens", None),
                        trace_ctx=trace_ctx,
                        current_user_index=user_index,
                        within_turn=True,
                        tool_cost=lambda: 0,
                    )
                    final_prompt.append({
                        "role": "user",
                        "content": (
                            "[SYSTEM-SUPPLIED TRANSIENT INSTRUCTION]\n"
                            "Tool execution has been stopped by a safety guard. Do not request or call any tools. "
                            f"{self.stop_response_instruction} "
                            f"Stop reason: {stop_reason}\n"
                            "[END SYSTEM-SUPPLIED TRANSIENT INSTRUCTION]"
                        ),
                    })
                    final_prompt, _ = await self._fit_appshot_request_budget(
                        final_prompt, [], user_text=user_text,
                    )
                    final_stream = self._llm_stream(messages=final_prompt, tools=[])
                    try:
                        async for event in final_stream:
                            if event["type"] == "reasoning":
                                final_reasoning += event.get("content", "")
                                if emit_events and self.context.show_reasoning:
                                    yield with_request({"type": "reasoning", "content": event.get("content", "")})
                            elif event["type"] == "chunk":
                                chunk = event.get("content", "")
                                final_text += chunk
                                if emit_events and chunk:
                                    yield with_request({"type": "chunk", "content": chunk})
                            elif event["type"] == "tool_calls":
                                final_tool_calls = event.get("calls")
                                final_text = event.get("content", final_text)
                                final_reasoning = event.get("reasoning_content", final_reasoning)
                            elif event["type"] == "done":
                                final_provider_state = event.get("_provider_state")
                                final_text = event.get("content", final_text)
                                final_reasoning = event.get("reasoning_content", final_reasoning)
                            elif event["type"] == "generation_recovery":
                                final_text = final_reasoning = ""
                                self._uncommitted_answer_stream = ""
                                stream_phase = uuid.uuid4().hex
                                if emit_events:
                                    yield with_request({**event, "type": "error", "recoverable": True})
                            elif event["type"] in {"generation_stats", "generation_progress"} and emit_events:
                                yield with_request(event)
                    finally:
                        await final_stream.aclose()
                except Exception:
                    logger.exception("graceful stop synthesis failed reason=%s", stop_reason)
                    if final_text.strip() and not final_tool_calls:
                        final_text += _INTERRUPTED_ANSWER
                        final_reasoning, final_provider_state = "", None

            if not final_text.strip() or final_tool_calls:
                final_provider_state = None
                stream_phase = "fallback"
                final_text = self._fallback_stop_answer(stop_reason)
                if emit_events:
                    yield with_request({"type": "chunk", "content": final_text})
            append_assistant(self._assistant_message(final_text, None, final_reasoning, final_provider_state))
            last_text = final_text

        if task_id and self.task_store is not None:
            try:
                final = self.context.messages[-1] if self.context.messages else {}
                reply_ref = {}
                if (completed_normally and not stop_reason and self.context.session_path
                        and final.get("role") == "assistant" and not final.get("tool_calls")):
                    reply_ref = {"session_key": session_key(self.context.session_path), "branch": self.context.branch_id,
                                 **message_source_ref(final, len(self.context.messages) - 1)}
                await durable_io(self.task_store.checkpoint, task_id, {
                    "phase": "turn_complete" if completed_normally and not stop_reason else "turn_stopped",
                    **({"reply_ref": reply_ref} if reply_ref else {}),
                    "iteration": step,
                    "final_summary": last_text[:2400],
                    "stop_reason": stop_reason,
                    "resume_kind": "iteration_budget" if stop_reason == f"达到最大 ReAct 迭代次数 {self.max_iterations}" else "",
                })
            except Exception:
                logger.exception("task store final checkpoint failed task_id=%s", task_id)

        # Once completion is visible it must already be durable. Automatic
        # memory retention and external sync below are best-effort bookkeeping.
        await self.context.save_async()
        if emit_events and self.context.session_path:
            # Only bind messages still present verbatim after persistence. A
            # compaction or recovery rewrite must never redirect an old bubble.
            positions = {id(message): index for index, message in enumerate(self.context.messages)}
            for target, identity, digest in source_bindings:
                index = positions.get(identity)
                if index is not None:
                    reference = message_source_ref(self.context.messages[index], index)
                    if reference["digest"] == digest:
                        yield with_request({"type": "message_source", **target, "source_ref": reference})
        yield with_request({"type": "done", "content": last_text, **({"stop_reason": stop_reason} if stop_reason else {})})
        if (
            completed_normally
            and not stop_reason
            and self.memory_store is not None
            and self.memory_router is not None
            and self.memory_retainer is not None
        ):
            session_id = self.context.session_scope
            core_was_written = any(
                event.get("name") == "memory" and (event.get("args") or {}).get("action") == "core_add"
                for event in completed_tool_events
            )
            if not core_was_written:
                try:
                    from .memory_retainer import ToolEvidence

                    evidence = []
                    for event in completed_tool_events if self.memory_retainer.enabled else ():
                        if event.get("error"):
                            continue
                        tool = self.tools.get(str(event.get("name") or ""))
                        if event.get("execution") or (tool is not None and tool.risk == "execute"):
                            execution = event.get("execution") or {}
                            if execution.get("status") != "completed" or execution.get("exit_code") != 0:
                                continue
                        extractor = tool.memory_evidence if tool is not None else None
                        if extractor is None:
                            continue
                        try:
                            content = extractor(dict(event))
                        except Exception:
                            logger.exception("tool memory evidence extractor failed name=%s", event.get("name"))
                            continue
                        if content:
                            evidence.append(ToolEvidence(
                                tool_name=str(event.get("name") or "tool"),
                                content=str(content),
                                call_id=str(event.get("id") or ""),
                            ))
                    with trace_span("agent.memory.retain", ctx=trace_ctx) as retain_span:
                        outcome = await self.memory_retainer.retain_turn(
                            user_text,
                            session_id=session_id,
                            message_id=msg.id,
                            tool_evidence=evidence,
                        )
                        changed_ids = (*outcome.retained_ids, *outcome.confirmed_ids)
                        if changed_ids:
                            trace_ctx.memory_id = ",".join(changed_ids)
                            if retain_span is not None:
                                retain_span.set_attribute("agent.memory_id", trace_ctx.memory_id)
                                retain_span.set_attribute("agent.memory.count", len(changed_ids))
                        if changed_ids or outcome.superseded_ids:
                            yield with_request({
                                "type": "memory_retention",
                                "decision": outcome.decision,
                                "mode": self.memory_retainer.mode,
                                "retained_ids": list(outcome.retained_ids),
                                "confirmed_ids": list(outcome.confirmed_ids),
                                "superseded_ids": list(outcome.superseded_ids),
                            })
                except Exception:
                    # Retention is post-turn bookkeeping. It must never turn a
                    # successfully completed user request into a failed turn.
                    logger.exception("automatic memory retention failed session=%s", session_id)
        if completed_normally and not stop_reason:
            await self.sync_external_session(reason="turn")

    async def _save_interrupted_turn(self) -> None:
        """Persist only after the tool scheduler has drained the interrupted batch."""
        self.context.sanitize_tool_history()
        await self.context.save_async()

    async def _record_turn_budget_exhaustion(self, msg: Msg, exc: TurnBudgetExceeded) -> None:
        await self._save_interrupted_turn()
        task_id = msg.metadata.get("task_id")
        if task_id and self.task_store is not None:
            task = (await durable_io(self.task_store.get_task, task_id)) or {}
            # Cancellation can land after dispatch while post-action readback
            # is still running, outside the registry's invocation handler.
            for step in task.get("steps", []):
                if step.get("kind") == "tool" and step.get("status") == "running":
                    await durable_io(
                        self.task_store.finish_step,
                        step["id"], status="unknown",
                        error="Turn budget expired before the tool outcome was durably recorded; inspect before retrying.",
                    )
            previous = task.get("checkpoint", {})
            await durable_io(self.task_store.checkpoint, task_id, {
                **previous,
                "phase": "budget_exhausted", "resume_kind": "time_budget",
                "stop_reason": str(exc), "budget_seconds": exc.seconds,
                "elapsed_seconds": round(exc.elapsed, 3),
            })

    # -- Turn-change ledger (M1) ------------------------------------------

    def _turn_change_workspace(self) -> Path:
        """Sandbox workdir for the ledger *without* resolving symlinks.

        The store anchors the workspace identity and refuses a swapped final
        symlink; resolving here would follow the swap before the store can
        check it (review R1).
        """
        sandbox = self._sandbox
        current = getattr(sandbox, "current", None)
        if callable(current):
            sandbox = current()
        return Path(getattr(sandbox, "workdir", Path.cwd()))

    def _make_turn_change_store(self, session_key: str) -> "TurnChangeStore":
        """Factory seam: tests isolate the snapshot root by overriding this."""
        return TurnChangeStore(self._turn_change_workspace(), session_key)

    def _close_turn_change_store(self) -> None:
        store = getattr(self, "_turn_change_store", None)
        if store is None:
            return
        self._turn_change_store = None
        self._turn_change_store_session = None
        try:
            store.close()
        except Exception:
            logger.exception("turn-change store close failed")

    def turn_change_store(self) -> "TurnChangeStore | None":
        """Read-only accessor for the live session store (M3 · T4).

        Returns the existing instance only when it belongs to the current
        session; never creates, rebuilds or closes one (review R3: ``/changes``
        must not turn a read into a store lifecycle event).
        """
        store = getattr(self, "_turn_change_store", None)
        if store is None:
            return None
        session_key = self.context.session_scope
        if self._turn_change_store_session != session_key:
            return None
        return store

    def turn_changes_session_state(self) -> str:
        """Read-only ``/changes`` state: ``available`` / ``none`` / ``unavailable``.

        Never creates or rebuilds the store (review R5).  With a live session
        store the answer is ``available``; otherwise the session directory is
        probed read-only and ``none`` is reserved for a session without any
        evidence of completed turns.  A session that carries history but has
        no live store — on disk or in the loaded conversation (for example one
        restored after a normal shutdown cleaned its snapshots) — stays
        ``unavailable``.
        """
        if self.turn_change_store() is not None:
            return "available"
        session_key = self.context.session_scope
        try:
            evidence = session_history_evidence(self._turn_change_workspace(), session_key)
        except Exception:
            logger.exception("turn-change session probe failed")
            return "unavailable"
        if evidence is False:
            if self._session_has_messages():
                # 恢复的旧会话：聊天历史已加载，但快照/索引不可恢复 → 保守
                # （review R5 adjacent）
                return "unavailable"
            return "none"
        return "unavailable"

    def _session_has_messages(self) -> bool:
        """True when the loaded context already carries conversation history."""
        try:
            return bool(self.context.messages)
        except Exception:
            return True  # 无法判断时保守

    def _current_turn_change_store(self) -> "TurnChangeStore | None":
        """Session-owned turn-change store; rebuilt when the session changes."""
        session_key = self.context.session_scope
        store = getattr(self, "_turn_change_store", None)
        if store is not None and self._turn_change_store_session == session_key:
            return store
        if store is not None:
            self._close_turn_change_store()
        try:
            store = self._make_turn_change_store(session_key)
        except Exception:
            logger.exception("turn-change store initialization failed")
            store = None
        self._turn_change_store = store
        self._turn_change_store_session = session_key
        return store

    def _begin_turn_changes(self, msg: Msg):
        """Begin the turn ledger; returns (store, scope_cm) or (None, None)."""
        if getattr(self._sandbox, "remote_workspace", False) is True:
            # A remote sandbox owns its own diff. Guest paths do not identify host files.
            return None, None
        store = self._current_turn_change_store()
        self._turn_changes_ready = None
        if store is None:
            return None, None
        try:
            store.begin_turn(self._vision_request_id(msg))
        except Exception:
            logger.exception("turn-change begin_turn failed")
            return None, None
        scope_cm = turn_store_scope(store)
        scope_cm.__enter__()
        return store, scope_cm

    def _turn_cancel_probe(self) -> "Callable[[], bool] | None":
        """Synchronous cancellation channel for the done-path seal (review R6).

        The seal runs synchronously, so a pending asyncio cancellation is only
        delivered at the next await; this probe lets the store observe it and
        stop new discardable reads during that window.
        """
        try:
            task = asyncio.current_task()
        except RuntimeError:
            return None
        cancel_count = getattr(task, "cancelling", None)
        if not callable(cancel_count):
            return None
        return lambda: bool(cancel_count())

    def _seal_turn_changes(self, store, *, cancelled: "Callable[[], bool] | None" = None) -> None:
        """Seal the active turn (idempotent) and stash a publish-ready payload."""
        if store is None:
            return
        if cancelled is None:
            # 正常收尾同样给出同步取消通道（review R6）
            cancelled = self._turn_cancel_probe()
        try:
            manifest = store.seal(cancelled=cancelled)
        except Exception:
            logger.exception("turn-change seal failed")
            return
        if manifest is not None:
            self._turn_changes_ready = self._turn_changes_event(manifest)

    async def _seal_turn_changes_async(
        self, store, *, cancelled: "Callable[[], bool] | None" = None
    ) -> None:
        """Cooperative seal for the streaming done path (review F4/G2).

        收尾在条目之间把控制权交还事件循环：排期的外部取消能在其中得到投递，
        剩余可放弃工作（读取/写入/淘汰）随即停止；收尾完成后的取消语义继续
        传播（清单先暂存），由调用方走取消终态路径。
        """
        if store is None:
            return
        if cancelled is None:
            cancelled = self._turn_cancel_probe()
        try:
            manifest = await store.seal_async(cancelled=cancelled)
        except asyncio.CancelledError:
            # 收尾期间的取消：清单已产出 → 暂存 payload 后继续传播（review G2）
            stopped = store.take_stopped_manifest()
            if stopped is not None:
                self._turn_changes_ready = self._turn_changes_event(stopped)
            raise
        except Exception:
            logger.exception("turn-change seal failed")
            return
        if manifest is not None:
            self._turn_changes_ready = self._turn_changes_event(manifest)

    def _take_turn_changes_payload(self) -> dict | None:
        payload = self._turn_changes_ready
        self._turn_changes_ready = None
        return payload

    async def _degraded_turn_changes_payload_async(self, *, cancelled: bool) -> dict | None:
        """Aborted-turn seal (idempotent) that yields to the loop while sealing (F4)."""
        store = getattr(self, "_turn_change_store", None)
        if store is not None:
            await self._seal_turn_changes_async(
                store, cancelled=(lambda: True) if cancelled else None
            )
        return self._take_turn_changes_payload()

    def _end_turn_changes(self, store, scope_cm) -> None:
        """Finally-path fallback: silent seal (idempotent) + scope reset."""
        if store is not None:
            cancelled = (lambda: True) if sys.exc_info()[0] is not None else None
            self._seal_turn_changes(store, cancelled=cancelled)
        if scope_cm is not None:
            try:
                scope_cm.__exit__(None, None, None)
            except Exception:
                logger.exception("turn-change scope exit failed")

    @staticmethod
    def _turn_changes_event(manifest) -> dict:
        return {
            "type": "turn_changes",
            "session_id": manifest.session_id,
            "request_id": manifest.request_id,
            "turn_seq": manifest.turn_seq,
            "files": [
                {
                    "path": change.path,
                    "state": change.state,
                    "added": change.added,
                    "removed": change.removed,
                    "compare": change.compare,
                    "reason": change.reason,
                }
                for change in manifest.files
            ],
            "unknown_count": len(manifest.unknown),
            "totals": dict(manifest.totals),
        }

    async def reply_stream(self, msg: Msg):
        """流式回复，yield 事件供 CLI 渲染"""
        turn_store, turn_scope_cm = self._begin_turn_changes(msg)
        approval_scope = approval_conversation_scope.set((self.context.session_path, self.context.branch_id))
        preview_turn = begin_preview_turn()
        completed = False
        owner = self.context
        visible: list[str] = []
        visible_stream = ""
        kept_partial = False
        try:
            source = self._run_react_loop(msg, emit_events=True)
            react_events = budgeted_events(source, getattr(self, "turn_timeout_seconds", 0.0))
            try:
                async for event in react_events:
                    if event["type"] == "done":
                        completed = True
                        await self._seal_turn_changes_async(turn_store)
                        payload = self._take_turn_changes_payload()
                        if payload is not None:
                            yield payload
                        yield {"type": "done", "request_id": event.get("request_id"),
                               **({"stop_reason": event["stop_reason"]} if event.get("stop_reason") else {})}
                    else:
                        # Only count prose actually handed to the consumer. A
                        # budgeted producer may already have another chunk queued.
                        if event["type"] == "chunk" and event.get("stream_id"):
                            if visible_stream != event["stream_id"]:
                                visible.clear()
                                visible_stream = event["stream_id"]
                            visible.append(event["content"])
                        yield event
            finally:
                try:
                    await react_events.aclose()
                finally:
                    await source.aclose()
                # An assistant phase that already entered canonical history
                # (including a tool call) must never be appended a second time.
                if (not completed and self.context is owner and visible_stream
                        and visible_stream == self._uncommitted_answer_stream
                        and not isinstance(sys.exc_info()[1], SessionWriteConflict)):
                    self._uncommitted_answer_stream = ""
                    body = "".join(visible)
                    if body.strip():
                        owner.add_assistant(body + _INTERRUPTED_ANSWER)
                        kept_partial = True
        except GeneratorExit:
            # A consumer can close the stream at a yield instead of cancelling
            # the turn task. The two aclose calls above have settled all results.
            # Never yield a terminal event to a consumer that has already left.
            if not completed:
                await self._save_interrupted_turn()
            raise
        except TurnBudgetExceeded as exc:
            await self._record_turn_budget_exhaustion(msg, exc)
            payload = await self._degraded_turn_changes_payload_async(cancelled=False)
            if payload is not None:
                yield payload
            yield {
                "type": "error", "code": "turn_budget_exhausted", "message": str(exc),
                "retryable": False, "recoverable": False,
                "request_id": msg.metadata.get("request_id") or msg.id,
            }
            yield {"type": "done", "request_id": msg.metadata.get("request_id") or msg.id}
        except asyncio.CancelledError:
            logger.warning("react stream cancelled request_id=%s", msg.metadata.get("request_id") or msg.id)
            await self._save_interrupted_turn()
            payload = await self._degraded_turn_changes_payload_async(cancelled=True)
            if payload is not None:
                yield payload
            yield {
                "type": "error",
                "message": "LLM stream cancelled; the current turn was stopped before completion.",
                "code": "cancelled",
                "retryable": False,
                "recoverable": False,
                "cancelled": True,
                "request_id": msg.metadata.get("request_id") or msg.id,
            }
            yield {"type": "done", "request_id": msg.metadata.get("request_id") or msg.id}
        except LLMResponseError as exc:
            await self._save_interrupted_turn()
            payload = await self._degraded_turn_changes_payload_async(cancelled=False)
            if payload is not None:
                yield payload
            yield {
                "type": "error", "message": exc.public_message,
                "code": exc.public_code, "retryable": False, "recoverable": False,
                "request_id": msg.metadata.get("request_id") or msg.id,
            }
            yield {"type": "done", "request_id": msg.metadata.get("request_id") or msg.id}
        except LLMIdleTimeout as exc:
            logger.warning("react stream idle timeout request_id=%s", msg.metadata.get("request_id") or msg.id)
            await self._save_interrupted_turn()
            payload = await self._degraded_turn_changes_payload_async(cancelled=False)
            if payload is not None:
                yield payload
            yield {
                "type": "error",
                "message": str(exc),
                "code": "idle_timeout",
                "retryable": True,
                "recoverable": False,
                "request_id": msg.metadata.get("request_id") or msg.id,
            }
            yield {"type": "done", "request_id": msg.metadata.get("request_id") or msg.id}
        except LLMOverallTimeout as exc:
            logger.warning("react stream overall timeout request_id=%s", msg.metadata.get("request_id") or msg.id)
            await self._save_interrupted_turn()
            payload = await self._degraded_turn_changes_payload_async(cancelled=False)
            if payload is not None:
                yield payload
            yield {
                "type": "error",
                "message": str(exc),
                "code": "overall_timeout",
                "retryable": True,
                "recoverable": False,
                "request_id": msg.metadata.get("request_id") or msg.id,
            }
            yield {"type": "done", "request_id": msg.metadata.get("request_id") or msg.id}
        except Exception:
            # Some transports propagate their own disconnect exception.
            if kept_partial:
                await self._save_interrupted_turn()
            raise
        finally:
            end_preview_turn(preview_turn, completed=completed)
            approval_conversation_scope.reset(approval_scope)
            if task_id := msg.metadata.get("task_id"):
                self.tools.grants.end_task(task_id)
            self._end_turn_changes(turn_store, turn_scope_cm)

    async def reply(self, msg: Msg) -> Optional[Msg]:
        """非流式回复"""
        if not msg.has_user_content():
            return None

        last_text = ""
        turn_store, turn_scope_cm = self._begin_turn_changes(msg)
        source = self._run_react_loop(msg, emit_events=False)
        react_events = budgeted_events(source, getattr(self, "turn_timeout_seconds", 0.0))
        approval_scope = approval_conversation_scope.set((self.context.session_path, self.context.branch_id))
        preview_turn = begin_preview_turn()
        completed = False
        try:
            async for event in react_events:
                if event["type"] == "done":
                    last_text = event.get("content", "")
            await self._seal_turn_changes_async(turn_store)
            completed = True
        except TurnBudgetExceeded as exc:
            await self._record_turn_budget_exhaustion(msg, exc)
            # Not a cancellation: seal as reply_stream does, before the
            # finally fallback would label completed writes cancelled.
            await self._degraded_turn_changes_payload_async(cancelled=False)
            raise
        except asyncio.CancelledError:
            # Persist what the turn recorded before stopping, as reply_stream
            # does: completed results and unknown outcomes reach the session.
            logger.warning("react reply cancelled request_id=%s", msg.metadata.get("request_id") or msg.id)
            await self._save_interrupted_turn()
            raise
        except (LLMResponseError, LLMIdleTimeout, LLMOverallTimeout):
            # A model error or timeout ends the turn after any completed
            # calls; keep their results on disk and seal the turn as
            # reply_stream does.
            await self._save_interrupted_turn()
            await self._degraded_turn_changes_payload_async(cancelled=False)
            raise
        finally:
            try:
                try:
                    await react_events.aclose()
                finally:
                    await source.aclose()
            finally:
                end_preview_turn(preview_turn, completed=completed)
                approval_conversation_scope.reset(approval_scope)
                if task_id := msg.metadata.get("task_id"):
                    self.tools.grants.end_task(task_id)
                self._end_turn_changes(turn_store, turn_scope_cm)

        return Msg(sender=self.name, role="assistant",
                   content=[ContentBlock.text(last_text or "(no response)")],
                   parent_id=msg.id)

    def reset_conversation(self):
        self.code_runtime.invalidate()
        context_index_broker = getattr(self, "context_index_broker", None)
        if context_index_broker is not None:
            context_index_broker.end_session()
        self.context.reset()
        self._fresh_tool_context.clear()
        self._request_local_tool_context_ids.clear()
        self._steering.clear()
        self._steering_seen.clear()
        self._user_question_answers.clear()
        self._consumed_user_question_answers.clear()
        self._task_mutated_paths.clear()
        self._task_context_paths.clear()
        self._active_skill_names.clear()
        self._verification_required = False
        self._refresh_skill_catalog(force=True)

    def set_system_prompt(self, prompt: str):
        self.context.set_system_prompt(prompt)

    def set_persona(self, state, prompt: str):
        self.context.set_persona(state, prompt)
