"""ToolRegistry — 工具注册、定义、执行"""

import asyncio
import contextvars
import copy
import hashlib
import inspect
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from collections.abc import Set as AbstractSet
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .. import approval_policy, review_sources
from ..approval_time import TimedApprovalDecision, TimedApprovalRequest
from ..approval_inbox import ApprovalError
from ..bounded_artifacts import positive_int_env
from ..hooks import HookRegistry, HookReject
from ..metrics import runtime_metrics
from ..tool_failure import ToolFailure
from ..tool_execution import ExecutionFailure, ExecutionResult, OutsideContentResult, PartialResult, StateChanged
from ..tracing import trace_span
from ..utf8_text import utf8_text, utf8_values
from ..workspace_artifacts import ignore_runtime_files
from .consequence import draft_approval_choices, exact_text, needs_exact_arguments, shell_may_send_credentials
from .disclosure import CODE_CONTROLS, CORE_TOOLS, DISPATCH_TOOLS, LATER_CORE, SEARCH_TOOL, DisclosureResult, catalog, disclosure_mode
from .grants import DECISIONS, GrantLedger, granted_keys, request_keys, rule_key
from .policy import VALID_RISKS, ToolPolicy, evaluate_for_dispatch, legacy_ask_denied, policy_call_scope
from .access_scope import tool_access_scope

if TYPE_CHECKING:
    from ..native_preview import PreviewStore

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict[str, Any]], None]
ApprovalHandler = Callable[[dict[str, Any]], Awaitable[str]]
ApprovalTier = Literal["manual", "auto", "yolo"]
ApprovalAuditHandler = Callable[[dict[str, Any]], None | Awaitable[None]]
ApprovalSnapshotBuilder = Callable[[dict[str, Any], "ToolDef", dict[str, Any]], object | None]
PermissionCleanup = Callable[[], None]
ApprovalFormatter = Callable[[dict], dict[str, str]]
CompletionFinalizer = Callable[
    [dict[str, Any], dict[str, Any], str],
    None | Awaitable[None],
]

# Inherited by nested calls and by the worker thread of a synchronous handler.
# Check at actual entry, after any approval wait or queueing delay.
ptc_scope_current: contextvars.ContextVar[Callable[[], bool] | None] = contextvars.ContextVar(
    "ptc_scope_current", default=None
)


class PermissionArguments(dict[str, Any]):
    """Only backend preparation may provide a reduced, display-safe argument set."""

    display_arguments: dict[str, Any] | None = None
    host_execution: Any = None
    native_elevation: Any = None
    native_directory: Any = None
    native_network: Any = None
    read_intent: Any = None
    shell_review: object | None = None
    verify_execution: Callable[[], None] | None = None


class ToolPreparationError(Exception):
    """A validation failure discovered while preparing an exact permission request."""

    def __init__(self, failure: ToolFailure):
        super().__init__(failure.message)
        self.failure = failure


_APPROVAL_DESCRIPTOR_FIELDS = (
    "approval_title",
    "approval_summary",
    "approval_effect",
    "approval_boundary",
    "approval_question",
)
_MAX_APPROVAL_JUSTIFICATION_CHARS = 2_000
_approval_snapshot: contextvars.ContextVar[tuple[str, object] | None] = contextvars.ContextVar(
    "approval_snapshot", default=None,
)
approval_conversation_scope: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "approval_conversation_scope", default=None,
)


def current_approval_snapshot(request_id: str) -> object | None:
    snapshot = _approval_snapshot.get()
    return snapshot[1] if snapshot is not None and snapshot[0] == request_id else None

_OMISSION_MARKER = "\n\n... [middle omitted] ...\n\n"
# An output over the inline limit reaches the next model request whole and every later one as a
# preview. That swap changes the conversation at the result, so the provider reads everything from
# there on again at the uncached price. Up to this many times the limit the preview saves less than
# half of the output, which seldom pays for that re-read; such an output stays whole instead.
_WHOLE_RESULT_FACTOR = 2
_REQUEST_LOCAL_RESULT_PLACEHOLDER = (
    "[Request-local tool result omitted after its one permitted model request.]"
)


async def _run_sync_tool(fn: Callable[..., Any], kwargs: dict[str, Any], entered: Callable[[], None],
                         before_entry: Callable[[], ToolFailure | None] | None = None) -> Any:
    """Run a synchronous tool in a worker thread; ``entered`` fires once ``fn`` is entered.

    The worker thread and the loop settle under one lock whether the function
    was entered. If the caller gives up first (cancellation or a timeout while
    the call still waits for a thread), the worker returns without calling it,
    so a call that never ran is never reported as started.
    """
    loop = asyncio.get_running_loop()
    lock = threading.Lock()
    state = {"entered": False, "abandoned": False}

    def run() -> Any:
        with lock:
            if state["abandoned"]:
                return None
            if before_entry is not None and (failure := before_entry()) is not None:
                return failure
            state["entered"] = True
        loop.call_soon_threadsafe(entered)
        return fn(**kwargs)

    try:
        result = await asyncio.to_thread(run)
    except BaseException:
        with lock:
            ran = state["entered"]
            state["abandoned"] = not ran
        if ran:
            entered()
        raise
    if state["entered"]:
        entered()
    return result


def approval_justification_schema() -> dict[str, dict[str, str]]:
    """Return the public schema for an optional agent-authored explanation."""

    return {
        "reason": {
            "type": "string",
            "description": (
                "Optional one-sentence, user-facing explanation of why this exact operation is "
                "needed when this call may need approval. Prefer a concise, declarative "
                "statement (for example: 'I need to run the project memory tests to verify "
                "that the change did not break existing behavior.'). Do not include command "
                "output, metadata, approval "
                "instructions, or a second operation. This does not grant permission or "
                "change the requested target or scope."
            ),
        }
    }


def _normalize_approval_justification(value: Any) -> tuple[str, str | None]:
    if value is None:
        return "", None
    if not isinstance(value, str):
        return "", "approval reason must be a string"
    # Approval copy is untrusted model text. Keep it single-line and strip
    # control characters so a provider cannot forge terminal/UI structure.
    text = "".join(
        char if char == "\t" or ord(char) >= 32 else " "
        for char in value
    )
    text = " ".join(text.split())
    return text[:_MAX_APPROVAL_JUSTIFICATION_CHARS].strip(), None


def _bounded_head_tail(text: str, max_chars: int, head_ratio: float = 0.7) -> str:
    """Return a deterministic code-point-safe head/tail slice within ``max_chars``."""

    budget = max(0, int(max_chars))
    if len(text) <= budget:
        return text
    if budget <= len(_OMISSION_MARKER):
        return _OMISSION_MARKER[:budget]
    retained = budget - len(_OMISSION_MARKER)
    head_chars = max(1, min(retained, int(retained * head_ratio)))
    tail_chars = retained - head_chars
    tail = text[-tail_chars:] if tail_chars else ""
    return text[:head_chars] + _OMISSION_MARKER + tail


@dataclass
class ToolDef:
    name: str
    description: str
    parameters: dict
    fn: Callable
    sandboxed: bool = False
    timeout: float | None = 30.0
    # Automatic retries within one invocation require explicit idempotency.
    max_retries: int = 0
    retry_delay: float = 0.2
    risk: str = "read"
    approval: str = "never"
    # Whether a write tool changes the file its ``path``/``file_path`` names. A tool that only
    # reads it (sending the file elsewhere) says False, so the file is not journaled as changed.
    writes_paths: bool = True
    # Compatibility only. Use postcondition to verify a tool's result.
    output_schema: dict | None = None
    idempotent: bool = False
    # Explicit scheduling capability; network risk alone says nothing about
    # whether an operation is safe to overlap with another tool call.
    parallel_safe: bool = False
    # Astra's own search and page reader. Another tool can take their names, so the approval records go by this.
    public_web_read: bool = False
    # Cross-process recovery contract. ``safe`` permits re-executing an
    # interrupted (unknown) durable step; ``never`` requires manual recovery.
    # This is deliberately separate from same-process retry/idempotency.
    replay: str = "never"
    # Compatibility only. ReAct uses idempotent and cache_results for same-turn reuse without a TTL.
    cache_ttl: float | None = None
    # Compatibility only. Cancellation follows the task, and the handler owns resource cleanup.
    cancellable: bool = True
    max_calls_per_turn: int | None = None
    repeat_guard: bool = True
    group: str = "core"
    max_inline_chars: int | None = None
    expose_by_default: bool = True
    # Compatibility aliases may execute while absent from default schemas.
    # This never overrides explicit mode allowlists or authorization policy.
    allow_hidden_execution: bool = False
    # A successful direct tool result is also the assistant's final response.
    # This is used by atomic interaction modes where visible prose and local
    # state changes must commit together instead of requiring a second LLM pass.
    return_direct: bool = False
    # Opt-in extractor for a small, durable, verified fact from a successful
    # tool event. Raw tool output is never retained automatically.
    memory_evidence: Callable[[dict], str | None] | None = None
    # Optional correlation metadata extractor. Values are kept out of the
    # model-visible output and attached to the enclosing ReAct trace span.
    trace_context: Callable[[dict, dict], dict[str, str]] | None = None
    # Optional postcondition verifier: receives (args, result) and returns
    # (passed: bool, detail: str). A failed or crashed verifier turns the
    # execution into a tool error while preserving the raw output for audit.
    postcondition: Callable[[dict, dict], tuple[bool, str]] | None = None
    # Finalize a handler-owned transaction after postconditions/after hooks but
    # before the authoritative result is observed or returned. The call ID is
    # the same hidden ID supplied to opted-in tool handlers.
    completion_finalizer: CompletionFinalizer | None = None
    # Optional preflight for call-specific permissions such as an exact host
    # path. It returns a small, frontend-safe approval request or None.
    permission_check: Callable[
        [dict],
        dict[str, Any] | None | Awaitable[dict[str, Any] | None],
    ] | None = None
    # Apply a one-shot or process-scoped approval. A one-shot grant returns a
    # cleanup callback which is always run after the original call finishes.
    permission_grant: Callable[[dict, dict[str, Any], str], PermissionCleanup | None] | None = None
    # Release request-local authorization preparation on success, denial,
    # pause, unknown outcome, cancellation, and every exceptional exit.
    permission_finalizer: Callable[[dict], None | Awaitable[None]] | None = None
    # When true, ``permission_check`` is the sole interactive authorization
    # prompt for this call. Policy modes and YOLO may not satisfy, broaden, or
    # suppress the exact resource scope; explicit deny rules still win.
    permission_authoritative: bool = False
    # A backend classifier may require a fresh human answer for this exact call.
    # A None result preserves the tool's ordinary policy and resource checks.
    manual_approval_check: Callable[[dict], dict[str, Any] | None | Awaitable[dict[str, Any] | None]] | None = None
    # Explicit opt-in: YOLO supplies an automatic once decision, while exact
    # preflight, grant validation, cleanup, and finalization still run.
    # A mixed-mode tool can opt in for particular backend-classified requests.
    permission_yolo_auto_grant: bool | Callable[[dict[str, Any]], bool] = False
    # The tool's grant handler keeps its own session boundary (Computer Use: per CU session and app) and
    # receives "session" itself. Every other tool only ever receives "once"; task, session and standing
    # grants are kept by the registry's GrantLedger, per conversation.
    owns_session_grants: bool = False
    # Backend-generated, user-facing description. This may explain the call,
    # but it cannot change the authoritative tool/risk/scope fields.
    approval_formatter: ApprovalFormatter | None = None
    # Whether ``reason`` is reserved as optional model-authored approval copy
    # instead of being forwarded as a normal tool argument.
    approval_justification: bool = False
    # False means results must never satisfy either the in-turn cache or a
    # later durable TaskStore claim.
    cache_results: bool = True
    # ``request_local`` makes the full successful result available to exactly
    # the next model request while durable context and stores receive only a
    # content-free placeholder. It also bypasses result-artifact persistence.
    result_persistence: str = "durable"
    # ``request_local`` routes durable task/events and observational hooks
    # through the argument redactor (or a content-free fallback). Runtime policy
    # and the tool function still receive the original validated arguments.
    argument_persistence: str = "durable"
    # For request-local arguments, transform a deep copy for durable stores
    # instead of replacing the whole shape with a placeholder. Keeps the
    # structure readable (and un-imitatable by models) while hiding sensitive
    # fields such as credentials. Ordinary fields may remain intact.
    # When None, the historical placeholder shape
    # is used as a safe fallback.
    argument_redactor: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # Optional semantic validation after transforms/JSON-schema checks and
    # before policy/approval decisions. Raise TypeError/ValueError with a bounded
    # model-facing reason when structural schema alone cannot express a rule.
    argument_validator: Callable[[dict[str, Any]], None] | None = None
    # Opt in to enforcement of enum/const/range/collection-size keywords.
    # Existing tools retain their historical structural-schema behavior.
    strict_schema: bool = False
    # Resolve and bind an execution target before its permission checks.
    # The returned cleanup releases only this invocation's binding.
    bind_execution: Callable[[], Awaitable[Callable[[], None]]] | None = None
    # Registered owners identify private file or log reads that can complete without a card.
    private_read_check: Callable[[dict], bool] | None = None
    policy_targets: Callable[[dict], list[tuple[str, bool]]] | None = None
    checks_network_hops: bool | Callable[[dict], bool] = False
    # Context-specific discovery. The handler still checks authority at execution.
    discover_when: Callable[[], bool] | None = None
    # A later turn of the same full-mode conversation can need this tool, e.g. a wakeup.
    keep_in_full: bool = False
    unexpected_argument_hints: dict[str, str] | None = None
    # Only the built-in shell can select the bounded argv path for this invocation.
    shell_query: Callable[[dict], bool] | None = None
    # Explicit opt-in for tool calls which may outlive a yielded run_code call.
    # General read risk includes interactive control and delegation tools.
    ptc_observation: bool = False
    # A known name may still be requested through call_tool after discovery became unavailable.
    hidden_reason: str = ""
    # Trusted text from a successful public response, distinct from web-rule reporting.
    public_web_text: Callable[[str], tuple[str, ...]] | None = None

    @property
    def discoverable(self) -> bool:
        return self.discover_when is None or self.discover_when()


@dataclass(frozen=True)
class ToolPrivateResult:
    """A public tool result plus ephemeral data excluded from shaping and hooks."""

    output: str
    private: dict[str, Any]
    failure: ToolFailure | None = None


@dataclass
class _PrivateResultSlot:
    """One execution-attempt side channel inherited by async/thread contexts."""

    payload: dict[str, Any] | None = None

    def capture(self, private: dict[str, Any]) -> None:
        if self.payload is not None:
            raise RuntimeError("A tool execution returned multiple private payloads")
        self.payload = copy.deepcopy(private)

    def retrieve(self) -> dict[str, Any] | None:
        return copy.deepcopy(self.payload)


_PRIVATE_RESULT_SLOT: contextvars.ContextVar[_PrivateResultSlot | None] = (
    contextvars.ContextVar("tool_private_result_slot", default=None)
)


async def _invoke_handler(
    tool: ToolDef,
    bound_args: dict[str, Any],
    *,
    name: str,
    call_id: str,
    before_entry: Callable[[], ToolFailure | None],
    entered: Callable[[], None],
) -> Any:
    """Enter a prepared handler and return only its public result to around hooks."""
    with review_sources.executing(name, call_id):
        if asyncio.iscoroutinefunction(tool.fn):
            if (failure := before_entry()) is not None:
                return failure
            entered()
            result = await tool.fn(**bound_args)
        else:
            # A queued call can still be cancelled or lose its approval before a worker starts.
            result = await _run_sync_tool(tool.fn, bound_args, entered, before_entry)

    if not isinstance(result, ToolPrivateResult):
        return result
    slot = _PRIVATE_RESULT_SLOT.get()
    if slot is None:
        raise RuntimeError("Private tool result side channel is unavailable")
    if result.failure is not None:
        if tool.result_persistence != "request_local":
            raise ValueError("Private diagnostic evidence requires request-local results")
        slot.capture({**result.private, "failure_output": result.output, "failure_code": result.failure.code})
        return result.failure
    slot.capture(result.private)
    return result.output


@dataclass
class _TimeoutFailureSlot:
    """Mutable attempt-local state shared with the task cancelled by wait_for."""

    failure: ToolFailure | None = None


_TIMEOUT_FAILURE_SLOT: contextvars.ContextVar[_TimeoutFailureSlot | None] = (
    contextvars.ContextVar("tool_timeout_failure_slot", default=None)
)


def _set_tool_timeout_failure(failure: ToolFailure) -> None:
    """Record handler-owned uncertainty without changing tool arguments/results."""
    slot = _TIMEOUT_FAILURE_SLOT.get()
    if slot is not None:
        slot.failure = copy.deepcopy(failure)


@dataclass
class _ApprovalTierState:
    tier: ApprovalTier = "manual"
    generation: int = 0


@dataclass(frozen=True)
class _PermissionReuse:
    """A current policy answer can supply a decision without an existing resource grant."""

    decision: str | None = None
    covered_by: str | None = None


# Bound at invocation. A delayed process keeps the originating human turn's sink.
private_output_sink: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "private_output_sink", default=None,
)


class _ReadBuffer:
    """Keep separate return boundaries within a byte budget."""

    def __init__(self, limit: int = 65_536) -> None:
        self._limit = limit
        self._returns: deque[bytes] = deque()
        self._bytes = 0

    def remember(self, text: str) -> None:
        tail = text.encode("utf-8", errors="replace")[-self._limit:]
        if not tail:
            return
        self._returns.append(tail)
        self._bytes += len(tail)
        while self._bytes > self._limit:
            oldest = self._returns.popleft()
            trim = min(len(oldest), self._bytes - self._limit)
            self._bytes -= trim
            if trim < len(oldest):
                self._returns.appendleft(oldest[trim:])

    def windows(self):
        for raw in tuple(self._returns):
            text = raw.decode("utf-8", errors="ignore")
            yield from (text[i:i + 24] for i in range(len(text) - 23))


class _PrivateReadState:
    """Private reads and independently observed public text for one human turn."""

    def __init__(self) -> None:
        self.marked = False
        self.revision = 0
        self._private = _ReadBuffer()
        self._public = _ReadBuffer(1_048_576)

    def remember(self, text: str, *, public: bool = False) -> None:
        if text:
            (self._public if public else self._private).remember(text)
            self.revision += 1

    def shared(self, args: dict[str, Any]) -> set[str]:
        def strings(value: Any):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for key, child in value.items():
                    yield str(key)
                    yield from strings(child)
            elif isinstance(value, (tuple, list)):
                for child in value:
                    yield from strings(child)

        windows = set(self._private.windows())
        if not windows:
            return set()
        windows.difference_update(self._public.windows())
        return {part for value in strings(args) for i in range(len(value) - 23)
                if (part := value[i:i + 24]) in windows}

    def occurs_in(self, args: dict[str, Any], excused: frozenset[str] = frozenset()) -> bool:
        return bool(self.shared(args) - excused)


class ToolRegistry:
    ACTIVATE_GROUP_TOOL = "activate_tool_group"

    _project_hooks_loaded: bool = False

    def __init__(
        self,
        policy: ToolPolicy | None = None,
        artifact_dir: str | Path | None = None,
        max_inline_chars: int | None = None,
        hooks: HookRegistry | None = None,
    ):
        self._tools: dict[str, ToolDef] = {}
        self._tool_owners: dict[str, str] = {}
        self._schema_revision = 0
        self.policy = policy or ToolPolicy.from_env()
        self.hooks = hooks or HookRegistry()
        self.approval_handler: ApprovalHandler | None = None
        self.interactive_guard_handler: ApprovalHandler | None = None
        self.approval_audit_handler: ApprovalAuditHandler | None = None
        self.approval_snapshot_builder: ApprovalSnapshotBuilder | None = None
        self.local_check_counter: Callable[[str], None] | None = None
        self.web_read_counter: Callable[[str, float, bool], None] | None = None
        # Resolved filesystem policy of the registered file tools; runtime
        # bookkeeping uses it to resolve tool-reported paths to the stable
        # identity the capture chain records (M2 review P2).
        self.filesystem_policy: Any | None = None
        self.safety_config_paths: set[Path] = set()
        # YOLO is a transient bypass. It must not create durable grants,
        # otherwise turning it off would not restore the approval boundary.
        self._approval_tier_state = _ApprovalTierState()
        from agent.cli.model_preferences import model_settings_path
        self.installation_rules = approval_policy.installation(model_settings_path().absolute())
        self.safety_config_paths.add(self.installation_rules.path)
        if self.installation_rules.presence is not None:
            self.safety_config_paths.add(self.installation_rules.presence)
        self._private_reads: dict[tuple[str, str] | None, _PrivateReadState] = {}
        self._parent_approval_scope: tuple[str, str] | None = None
        self.approval_owner = self
        # Resource-scoped session grants shared by independently registered
        # tool families (for example browser_open and fetch_url on one origin).
        self.approved_permission_scopes: set[str] = set()
        # Task, session and standing ("always") grants, per conversation (tools/grants.py).
        self.grants = GrantLedger()
        self.native_previews: PreviewStore | None = None
        # Set by an interactive backend: whether the person approved this kind of request often enough,
        # and never refused it, for the card to offer "always".
        self.rule_advisor: Callable[[str], bool] | None = None
        self.grant_result_handler: Callable[[str, str], Awaitable[None]] | None = None
        self.hooks.on_session_end(self._clear_session_approvals)
        self.max_inline_chars = max_inline_chars or positive_int_env("TOOL_MAX_INLINE_CHARS", 12_000)
        self.max_fresh_chars = positive_int_env("TOOL_MAX_FRESH_RESULT_CHARS", 100_000)
        configured_dir = os.getenv("TOOL_RESULT_DIR", "").strip()
        self._configured_dir = Path(artifact_dir or configured_dir or ".astra/tool-results").expanduser().absolute()
        self.artifact_dir = self._configured_dir.resolve()
        # Every default schema is sent on every request, so the manifest is
        # tunable without code changes: AGENT_TOOL_EXPOSE adds opt-in tools and
        # AGENT_TOOL_HIDE removes default ones (hide wins when both name a tool).
        self._exposed_tool_names = self._tool_names_env("AGENT_TOOL_EXPOSE")
        self._hidden_tool_names = self._tool_names_env("AGENT_TOOL_HIDE")
        # ``deferred`` sends only the core set plus tool_search and call_tool (tools/disclosure.py); a
        # conversation kind may keep a few more tools at hand (add_core_tools).
        self.disclosure = disclosure_mode()
        self._extra_core: set[str] = set()
        self.conversation_core: frozenset[str] | None = None

    def set_approval_handler(self, handler: ApprovalHandler | None) -> None:
        """Attach an interactive approval broker supplied by a frontend."""
        if self.approval_handler is not handler:
            self._approval_tier_state.generation += 1
        self.approval_handler = handler

    def set_approval_audit_handler(self, handler: ApprovalAuditHandler | None) -> None:
        self.approval_audit_handler = handler

    async def _count_local_check(self, reason: str) -> None:
        if self.local_check_counter and self.approval_tier == "auto":
            try:
                await asyncio.to_thread(self.local_check_counter, reason)
            except Exception:
                logger.warning("Could not record local check count")

    async def _audit_approval(self, event: dict[str, Any]) -> None:
        if self.approval_audit_handler is None:
            return
        try:
            result = self.approval_audit_handler(dict(event))
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("approval audit handler failed")

    def _clear_session_approvals(self, session_id: str, reason: str) -> None:
        del session_id, reason
        self._approval_tier_state.generation += 1
        self.approved_permission_scopes.clear()
        self.grants.end_session()

    @staticmethod
    def _safe_argument_summary(args: dict) -> dict[str, str]:
        summary: dict[str, str] = {}
        for key, value in args.items():
            lowered = str(key).lower()
            if any(marker in lowered for marker in ("secret", "token", "password", "api_key")):
                summary[str(key)] = "<redacted>"
                continue
            text = str(value)
            if lowered in {"content", "code", "patch"} and len(text) > 240:
                summary[str(key)] = f"<{len(text)} chars preserved>"
            else:
                summary[str(key)] = text if len(text) <= 240 else text[:237] + "..."
        return summary

    @staticmethod
    def _safe_approval_descriptor(formatter: ApprovalFormatter | None, args: dict) -> dict[str, str]:
        if formatter is None:
            return {}
        try:
            raw = formatter(args)
        except Exception:
            logger.exception("approval formatter failed")
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            key: str(raw[key])[:4_000]
            for key in _APPROVAL_DESCRIPTOR_FIELDS
            if key in raw and str(raw[key]).strip()
        }

    @property
    def yolo(self) -> bool:
        return self.approval_tier == "yolo"

    @yolo.setter
    def yolo(self, enabled: bool) -> None:
        self.approval_tier = "yolo" if enabled else "manual"

    @property
    def approval_tier(self) -> ApprovalTier:
        return self._approval_tier_state.tier

    @approval_tier.setter
    def approval_tier(self, tier: ApprovalTier) -> None:
        if self._approval_tier_state.tier != tier:
            self._approval_tier_state.tier = tier
            self._approval_tier_state.generation += 1

    @property
    def approval_generation(self) -> int:
        return self._approval_tier_state.generation

    def clear_private_reads(self, scope: tuple[str, str]) -> None:
        self._private_reads.pop(scope, None)

    def worker_result_sink(self) -> Callable[[str], None]:
        scope = self._parent_approval_scope or approval_conversation_scope.get()
        turn = self._private_reads.setdefault(scope, _PrivateReadState())

        def remember(text: str) -> None:
            if turn.marked:
                turn.remember(text)
        return remember

    def share_session_with(self, parent: "ToolRegistry", *, workspace: bool = False) -> None:
        """Rebound tools keep the parent's policy, grants and audit sink.

        The owner alone clears session approvals. Rebinding workspace tools
        adds file cleanup and project rules, so give them a local hook list.
        """
        self.approval_owner = parent.approval_owner
        self.safety_config_paths = parent.safety_config_paths
        self.policy = parent.policy
        self.installation_rules = parent.installation_rules
        self.hooks = parent.hooks.child() if workspace else parent.hooks
        self.interactive_guard_handler = parent.interactive_guard_handler
        self.approval_handler = parent.approval_handler
        self.approval_snapshot_builder = parent.approval_snapshot_builder
        self.local_check_counter = parent.local_check_counter
        self.web_read_counter = parent.web_read_counter
        self.approval_audit_handler = parent.approval_audit_handler
        # Delegates observe the parent's live switch, including revocation.
        self._approval_tier_state = parent._approval_tier_state
        self._private_reads = parent._private_reads
        # Keep the spawning conversation when the delegate runs with its own transcript.
        self._parent_approval_scope = parent._parent_approval_scope or approval_conversation_scope.get()
        self.approved_permission_scopes = parent.approved_permission_scopes
        self.grants = parent.grants
        self.rule_advisor = parent.rule_advisor
        self.grant_result_handler = parent.grant_result_handler
        self.artifact_dir = parent.artifact_dir
        self._configured_dir = parent._configured_dir
        self.max_inline_chars = parent.max_inline_chars
        self.max_fresh_chars = parent.max_fresh_chars

    async def _request_approval(
        self,
        *,
        request_id: str,
        call_id: str,
        tool: ToolDef,
        args: dict,
        reason: str,
        approval_sources: list[str],
        task_id: str = "",
        agent_reason: str = "",
        request: dict[str, Any] | None = None,
        bypass_yolo: bool = True,
        choices: list[str] | None = None,
        grant_key: str = "",
        shell_review: object | None = None,
        private_egress: bool = False,
        private_read: bool = False,
        private_check: Callable[[], bool] | None = None,
        on_decision_source: Callable[[str], None] | None = None,
    ) -> str | ApprovalError | None:
        if self.yolo and bypass_yolo:
            approval_sources.append("yolo")
            return "once"
        active_call = approval_policy.current()
        guarded = bool(request and request.get("guard_summary"))
        descriptor = {} if guarded else self._safe_approval_descriptor(tool.approval_formatter, args)
        handler = self.approval_handler
        if handler is None and request and request.get("kind") in {"host_execution", "browser_write", "private_web"}:
            handler = self.interactive_guard_handler
        if handler is None and request and request.get("human_only") and (guarded or request.get("kind") == "script_ui_control"):
            handler = self.interactive_guard_handler
        if (handler is None and request and request.get("kind") in {"native_directory", "native_network"}
                and tool.name in {"execute_shell", "execute_python"}):
            handler = self.interactive_guard_handler
        if handler is None and request and (request.get("kind"), tool.name) in {
            ("native_local_read", "native_local_http"), ("native_public_read", "native_public_http"),
        }:
            handler = self.interactive_guard_handler
        if guarded or request and request.get("kind") == "native_network":
            agent_reason = ""  # May quote the sensitive arguments omitted from this card.
        snapshot = None
        if self.approval_handler is not None and self.approval_snapshot_builder is not None:
            try:
                review_request = request or {}
                if review_request.get("kind") == "mcp_side_effect":
                    # The exact list belongs to the local card, never the reviewer.
                    review_request = {k: v for k, v in review_request.items()
                                      if k not in {"exact_arguments", "arguments_complete", "body_required"}}
                snapshot = self.approval_snapshot_builder({
                    "request_id": request_id, "call_id": call_id, "tool_name": tool.name, "risk": tool.risk,
                    "kind": "tool_policy", **descriptor, **review_request,
                    "_private_egress": private_egress,
                    "_private_check": private_check,
                    "_installation_check": (lambda: active_call.check(args)) if active_call is not None else None,
                    "_private_read_conversation": private_read,
                    "_review_workspace": getattr(self.filesystem_policy, "workspace", None),
                    "_review_scope": self._parent_approval_scope or approval_conversation_scope.get(),
                    "_review_task_id": task_id,
                    "_shell_review": shell_review,
                    "_readonly_intent": active_call.read_intent if active_call else None,
                }, tool, args)
            except Exception as exc:
                logger.warning("approval shadow snapshot failed error_type=%s", type(exc).__name__)
        payload = {
            "request_id": request_id,
            "call_id": call_id,
            "tool_name": tool.name,
            "risk": tool.risk,
            "kind": "tool_policy",
            "reason": reason,
            "arguments": self._safe_argument_summary(
                self.persistence_safe_args(tool, args)
            ),
            "verifier": (
                getattr(tool.postcondition, "__name__", "configured")
                if tool.postcondition is not None
                else ""
            ),
            **descriptor,
            **(request or {}),
        }
        payload.pop("_review_floor", None)
        payload.pop("_review_preview", None)
        # Only the hint leaves this boundary. The channel still receives the usual
        # bounded, redacted preview, even when the evidence occurs beyond its cut.
        command = args.get("command")
        if tool.name in {"execute_shell", "bash"} and isinstance(command, str) and shell_may_send_credentials(command):
            payload["credential_outbound"] = True
        payload["reason_source"] = "agent" if agent_reason else "backend"
        if choices:
            payload["choices"] = list(choices)
        if grant_key:
            payload["grant_key"] = grant_key
            payload["grant_label"] = self._grant_label(tool, payload)
        # Validate the answer against the offer we sent, not mutable client state.
        offered = tuple(str(choice) for choice in payload.get("choices") or ("once", "session", "deny"))
        has_draft = "draft" in payload
        requires_human = bool(payload.get("human_only"))
        # Set after request descriptors: only the registered permission boundary
        # can opt a pending request into live YOLO, never tool/model arguments.
        payload["yolo_bypass_allowed"] = bypass_yolo
        if agent_reason:
            payload["agent_reason"] = agent_reason
        asked_at = time.time()
        audit_event = {
            "type": "approval_asked",
            "request_id": request_id,
            "call_id": call_id,
            "tool_name": tool.name,
            "risk": tool.risk,
            "kind": str(payload.get("kind") or "tool_policy"),
            "reason": reason,
            "reason_source": payload["reason_source"],
        }
        if agent_reason:
            audit_event["agent_reason"] = agent_reason
        try:
            await self._audit_approval(audit_event)
            if handler is None:
                await self._audit_approval({
                    "type": "approval_decided",
                    "request_id": request_id,
                    "call_id": call_id,
                    "tool_name": tool.name,
                    "decision": "unavailable",
                    "duration_ms": 0,
                })
                return None
            # Carry the prepared snapshot outside the card's display and persistence contracts.
            token = _approval_snapshot.set((str(payload["request_id"]), snapshot) if snapshot is not None else None)
            try:
                if self.approval_handler is None and payload["kind"] == "host_execution":
                    # Only the in-process terminal needs the original text, never the audit or the broker.
                    field = "code" if tool.name == "execute_python" else "command"
                    payload = {**payload, "full_input": args.get(field)}
                answer = await handler(payload)
            finally:
                _approval_snapshot.reset(token)
            if active_call is not None:
                active_call.check(args)
            if isinstance(request, TimedApprovalRequest) and not request.record_decision_time(answer):
                answer = "deny"
            raw_decision = str(answer).strip().lower()
            if (requires_human and isinstance(answer, TimedApprovalDecision)
                    and answer.source in {"auto_model", "auto_rule", "policy", "yolo", "auto_deny", "timer"}):
                raw_decision = "deny"
            if raw_decision in offered and raw_decision in DECISIONS:
                if on_decision_source is not None and isinstance(answer, TimedApprovalDecision):
                    on_decision_source(answer.source)
                decision = raw_decision
            elif not has_draft and not requires_human and raw_decision in {"task", "session", "always"} and "once" in offered:
                # A frontend may not broaden what the card offered: the exact call at most.
                decision = "once"
            else:
                decision = "deny"
        except ApprovalError as exc:
            if active_call is not None:
                active_call.check(args)
            if exc.code != "approval_already_closed":
                await self._audit_approval({
                    "type": "approval_decided", "request_id": request_id, "call_id": call_id, "tool_name": tool.name,
                    "decision": {"approval_timeout": "timed_out", "auto_review_denied": "auto_denied"}.get(exc.code, "error"),
                    "error_type": exc.code,
                    "source": "timer" if exc.code == "approval_timeout" else "backend",
                    "duration_ms": int((time.time() - asked_at) * 1000),
                })
            return exc
        except BaseException as exc:
            await self._audit_approval({
                "type": "approval_decided",
                "request_id": request_id,
                "call_id": call_id,
                "tool_name": tool.name,
                "decision": "cancelled" if isinstance(exc, asyncio.CancelledError) else "error",
                "duration_ms": int((time.time() - asked_at) * 1000),
                "error_type": type(exc).__name__,
            })
            raise
        if decision != "deny":
            if isinstance(answer, TimedApprovalDecision):
                approval_sources.append(answer.receipt_source)
            else:
                approval_sources.append("human" if handler is self.interactive_guard_handler else "unknown")
        await self._audit_approval({
            "type": "approval_decided",
            "request_id": request_id,
            "call_id": call_id,
            "tool_name": tool.name,
            "decision": decision,
            "duration_ms": int((time.time() - asked_at) * 1000),
        })
        return decision

    @staticmethod
    def _grant_label(tool: ToolDef, payload: dict[str, Any]) -> str:
        """How a standing rule made from this request reads in the person's list."""
        title = str(payload.get("approval_title") or payload.get("operation") or tool.name)
        target = str(payload.get("session_scope_label") or payload.get("target") or "")
        if payload.get("kind") == "host_execution":
            from agent.channels.approval_display import visible_approval_text
            from agent.channels.approvals import hide_credentials

            # Python's target is already its directory. Shell targets are
            # commands or prefixes, so identify their project separately.
            target = visible_approval_text(hide_credentials(target))
            if directory := payload.get("approval_workdir"):
                where = visible_approval_text(hide_credentials(str(directory)))
                title = f"{title} · {_bounded_head_tail(where, 180)}"
        return f"{title}：{target}"[:300] if target else title[:300]

    @staticmethod
    async def _exact_approval(tool: ToolDef, args: dict) -> tuple[bool, dict[str, Any] | None]:
        if tool.manual_approval_check is not None:
            request = tool.manual_approval_check(args)
            if inspect.isawaitable(request):
                request = await request
            if request is not None:
                # The registry, not a model argument or frontend, selects this boundary.
                return True, {**request, "human_only": True, "choices": ["once", "deny"]}
        if tool.permission_authoritative and tool.permission_check is not None:
            result = tool.permission_check(args)
            return True, await result if inspect.isawaitable(result) else result
        return False, None

    @staticmethod
    def _yolo_eligible(tool: ToolDef, request: dict, authoritative: bool) -> bool:
        if "draft" in request or request.get("human_only") is True:
            return False
        if not authoritative:
            return True
        opt_in = tool.permission_yolo_auto_grant
        return opt_in(request) is True if callable(opt_in) else opt_in

    def _permission_reuse(
        self, name: str, request: dict[str, Any], task_id: str, *,
        auto_grant: bool, consequential: bool, owns_session_grants: bool,
        separate_decision: bool, interactive_decision: str | None, decision_source: str,
    ) -> _PermissionReuse:
        """Resolve an existing permission without requesting, issuing or recording a grant."""
        if auto_grant:
            return _PermissionReuse("once", "YOLO automatic")
        # A model or rule approved the policy request only. Review the resource independently.
        if decision_source in ("auto_model", "auto_rule"):
            return _PermissionReuse()
        if not (consequential or owns_session_grants):
            covered = self.grants.covering(request_keys(name, request), task_id)
            if covered:
                return _PermissionReuse("once", covered)
        # A same-call answer cannot replace a dedicated permission or disclose a draft.
        if separate_decision or not interactive_decision:
            return _PermissionReuse()
        if consequential and interactive_decision != "deny":
            return _PermissionReuse("once")
        return _PermissionReuse(interactive_decision)

    def _approval_choices(self, tool: ToolDef, request: dict[str, Any] | None, task_id: str, *,
                          consequential: bool, rule: str, hook_ask: bool = False) -> list[str]:
        """What the card offers. A consequential request, or one a hook insists on, is decided per call."""
        declared = request.get("choices") if isinstance(request, dict) else None
        if request is not None and ("draft" in request or needs_exact_arguments(request)):
            return draft_approval_choices({**request, "risk": tool.risk})
        if tool.owns_session_grants:
            known = [choice for choice in (declared or ("once", "session", "deny"))
                     if choice in {"once", "session", "deny"}]
            return known or ["once", "deny"]
        if consequential or hook_ask:
            return ["once", "deny"]
        if declared:
            known = [choice for choice in declared if choice in {"once", "session", "deny"}]
            if "session" not in known:
                return known or ["once", "deny"]
        choices = ["once", *(["task"] if task_id else []), "session"]
        if rule and self.rule_advisor is not None:
            try:
                if self.rule_advisor(rule):
                    choices.append("always")
            except Exception:
                logger.exception("approval rule advisor failed")
        return [*choices, "deny"]

    @staticmethod
    def _tool_names_env(name: str) -> frozenset[str]:
        return frozenset(item.strip() for item in os.getenv(name, "").split(",") if item.strip())

    def _apply_exposure_overrides(self, tool: ToolDef) -> ToolDef:
        if tool.expose_by_default and tool.name in self._hidden_tool_names:
            return replace(tool, expose_by_default=False)
        if (
            not tool.expose_by_default
            and tool.name in self._exposed_tool_names
            and tool.name not in self._hidden_tool_names
        ):
            return replace(tool, expose_by_default=True)
        return tool

    @classmethod
    def _fixed_property(cls, schema: Any, key: str) -> tuple[bool, Any]:
        """Return the ``const`` an alternative pins ``key`` to, looking through allOf."""
        if not isinstance(schema, dict):
            return False, None
        properties = schema.get("properties")
        if isinstance(properties, dict) and isinstance(properties.get(key), dict) and "const" in properties[key]:
            return True, properties[key]["const"]
        members = schema.get("allOf")
        for member in members if isinstance(members, list) else []:
            found, fixed = cls._fixed_property(member, key)
            if found:
                return True, fixed
        return False, None

    @classmethod
    def _required_names(cls, schema: Any) -> list[str]:
        if not isinstance(schema, dict):
            return []
        required = schema.get("required")
        names = [str(item) for item in required] if isinstance(required, list) else []
        members = schema.get("allOf")
        for member in members if isinstance(members, list) else []:
            if isinstance(member, dict) and "properties" in member:
                names.extend(name for name in cls._required_names(member) if name not in names)
        return names

    @classmethod
    def _alternative_hint(
        cls,
        variants: list[Any],
        value: Any,
        path: str,
        matches: int,
        *,
        strict: bool,
    ) -> str:
        """Explain a failed anyOf/oneOf with the nearest alternative's own errors."""
        if matches > 1:
            return f": it fits {matches} alternatives at once; remove the fields that belong to another form"
        candidates = [variant for variant in variants if isinstance(variant, dict)]
        if candidates and all(set(variant) <= {"type", "required"} for variant in candidates):
            groups = [" + ".join(cls._required_names(variant)) for variant in candidates]
            if all(groups):
                return f": {path} needs one of: {' | '.join(groups)}"
        forms = ""
        if isinstance(value, dict):
            # A property every alternative pins with ``const`` names the form
            # the caller meant, so only those alternatives are worth explaining.
            for key in value:
                fixed = [cls._fixed_property(variant, key) for variant in candidates]
                if not fixed or not all(found for found, _ in fixed):
                    continue
                chosen = [
                    variant for variant, (_, pinned) in zip(candidates, fixed)
                    if pinned == value[key]
                ]
                if not chosen:
                    allowed = sorted({str(pinned) for _, pinned in fixed})
                    return f": {path}.{key} must be one of {', '.join(allowed)}"
                candidates = chosen
                if len(chosen) > 1:
                    groups = []
                    for variant in chosen:
                        names = [name for name in cls._required_names(variant) if name != key]
                        group = " + ".join(names) if names else "no other field"
                        if group not in groups:
                            groups.append(group)
                    if len(groups) > 1:
                        forms = f" ({key}={value[key]!r} takes exactly one of: {' | '.join(groups)})"
                break
        nearest: list[str] | None = None
        for variant in candidates:
            errors = cls._schema_errors(variant, value, path, strict=strict)
            if errors and (nearest is None or len(errors) < len(nearest)):
                nearest = errors
        if not nearest:
            return forms
        return ": " + "; ".join(nearest[:3]) + forms

    @classmethod
    def _schema_errors(
        cls,
        schema: dict[str, Any] | None,
        value: Any,
        path: str = "$",
        *,
        strict: bool = False,
    ) -> list[str]:
        """Validate the JSON-schema subset used by local and MCP tools."""
        if not isinstance(schema, dict):
            return []

        for keyword in ("allOf",):
            variants = schema.get(keyword)
            if isinstance(variants, list):
                errors = []
                for variant in variants:
                    errors.extend(cls._schema_errors(variant, value, path, strict=strict))
                if errors:
                    return errors
        for keyword in ("anyOf", "oneOf"):
            variants = schema.get(keyword)
            if isinstance(variants, list) and variants:
                matches = sum(
                    not cls._schema_errors(variant, value, path, strict=strict)
                    for variant in variants
                )
                if (keyword == "anyOf" and matches < 1) or (keyword == "oneOf" and matches != 1):
                    return [
                        f"{path} does not match {keyword}"
                        + cls._alternative_hint(variants, value, path, matches, strict=strict)
                    ]

        expected = schema.get("type")
        expected_types = [expected] if isinstance(expected, str) else expected
        if isinstance(expected_types, list) and expected_types:
            type_checks = {
                "object": lambda item: isinstance(item, dict),
                "array": lambda item: isinstance(item, list),
                "string": lambda item: isinstance(item, str),
                "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
                "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
                "boolean": lambda item: isinstance(item, bool),
                "null": lambda item: item is None,
            }
            known = [item for item in expected_types if item in type_checks]
            if known and not any(type_checks[item](value) for item in known):
                return [f"{path} must be {' or '.join(known)}"]

        if strict and "const" in schema and value != schema["const"]:
            return [f"{path} must equal {schema['const']!r}"]
        choices = schema.get("enum")
        if strict and isinstance(choices, list) and value not in choices:
            return [f"{path} must be one of {choices!r}"]

        errors: list[str] = []
        if isinstance(value, dict):
            required = schema.get("required", [])
            if isinstance(required, list):
                errors.extend(
                    f"{path}.{key} is required"
                    for key in required
                    if key not in value
                )
            properties = schema.get("properties", {})
            if isinstance(properties, dict):
                for key, item in value.items():
                    if key in properties:
                        errors.extend(
                            cls._schema_errors(properties[key], item, f"{path}.{key}", strict=strict)
                        )
                    elif schema.get("additionalProperties") is False:
                        errors.append(f"{path}.{key} is not allowed")
        elif isinstance(value, list):
            minimum_items = schema.get("minItems") if strict else None
            maximum_items = schema.get("maxItems") if strict else None
            if (
                isinstance(minimum_items, int)
                and isinstance(maximum_items, int)
                and not minimum_items <= len(value) <= maximum_items
            ):
                errors.append(
                    f"{path} must contain between {minimum_items} and {maximum_items} items"
                )
            else:
                if isinstance(minimum_items, int) and len(value) < minimum_items:
                    errors.append(f"{path} must contain at least {minimum_items} items")
                if isinstance(maximum_items, int) and len(value) > maximum_items:
                    errors.append(f"{path} must contain at most {maximum_items} items")
            if strict and schema.get("uniqueItems") is True:
                try:
                    normalized = [json.dumps(item, sort_keys=True, ensure_ascii=False) for item in value]
                except (TypeError, ValueError):
                    normalized = [repr(item) for item in value]
                if len(normalized) != len(set(normalized)):
                    errors.append(f"{path} contains duplicate items")
            item_schema = schema.get("items")
            if isinstance(item_schema, dict):
                for index, item in enumerate(value):
                    errors.extend(
                        cls._schema_errors(item_schema, item, f"{path}[{index}]", strict=strict)
                    )
        elif isinstance(value, str):
            minimum_length = schema.get("minLength") if strict else None
            maximum_length = schema.get("maxLength") if strict else None
            if isinstance(minimum_length, int) and len(value) < minimum_length:
                errors.append(f"{path} must contain at least {minimum_length} characters")
            if isinstance(maximum_length, int) and len(value) > maximum_length:
                errors.append(f"{path} must contain at most {maximum_length} characters")
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            minimum = schema.get("minimum") if strict else None
            maximum = schema.get("maximum") if strict else None
            if isinstance(minimum, (int, float)) and value < minimum:
                errors.append(f"{path} must be at least {minimum}")
            if isinstance(maximum, (int, float)) and value > maximum:
                errors.append(f"{path} must be at most {maximum}")
        return errors

    def _validate_arguments(
        self,
        name: str,
        tool: ToolDef,
        args: dict[str, Any],
        params: Mapping[str, inspect.Parameter],
    ) -> dict[str, Any] | None:
        """Check the transformed arguments before a decision hook or approval can run."""

        def invalid(message: str, **fields: Any) -> dict[str, Any]:
            return {
                "output": "",
                "error": f"[ToolInputError] {name}: {message}",
                **fields,
                "code": "invalid_arguments",
                "error_type": "invalid_input",
                "recoverable": True,
            }

        public = {
            key: param for key, param in params.items()
            if not key.startswith("_")
            and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        missing = [key for key, param in public.items() if param.default is inspect.Parameter.empty and key not in args]
        accepts_kwargs = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())
        extra = [] if accepts_kwargs else [key for key in args if key not in public]
        if missing or extra:
            parts = []
            if missing:
                parts.append(f"missing required: {', '.join(missing)}")
            if extra:
                parts.append(f"unexpected: {', '.join(extra)}")
            error = invalid("; ".join(parts))
            declared_hints = tool.unexpected_argument_hints or {}
            hints = [declared_hints[key] for key in extra if key in declared_hints]
            if hints:
                fields = ", ".join(tool.parameters.get("properties", {}))
                if fields:
                    hints.insert(0, f"Use the accepted {name} fields: {fields}.")
                error["recovery_hint"] = " ".join(hints)
            return error

        # Approval copy was removed before hooks. Keep the model-facing schema intact.
        schema = tool.parameters
        if tool.approval_justification:
            schema = {**schema, "required": [key for key in schema.get("required", []) if key != "reason"]}
        errors = self._schema_errors(schema, args, strict=tool.strict_schema)
        if errors:
            return {
                **invalid("; ".join(errors[:5])),
                "details": {"schema_errors": errors[:20]},
                "retryable": False,
                "recovery_hint": (
                    "Correct the listed fields against this tool's current schema, then call it once "
                    "with the corrected arguments. Do not repeat the unchanged call."
                ),
            }

        if tool.argument_validator is not None:
            try:
                tool.argument_validator(dict(args))
            except (TypeError, ValueError) as exc:
                return invalid(str(exc)[:2_000], risk=tool.risk)
        return None

    @staticmethod
    def _validate_definition(tool: ToolDef) -> None:
        if type(tool.max_retries) is not int or tool.max_retries < 0:
            raise ValueError(f"max_retries must be a non-negative integer for tool '{tool.name}'")
        if tool.max_retries and tool.idempotent is not True:
            raise ValueError(f"max_retries requires an explicitly idempotent tool: '{tool.name}'")
        if tool.parallel_safe and (not tool.idempotent or tool.risk not in {"read", "network"}):
            raise ValueError("parallel_safe requires an idempotent read/network tool")
        if tool.ptc_observation and tool.risk != "read":
            raise ValueError("ptc_observation requires a read tool")
        if tool.risk not in VALID_RISKS:
            raise ValueError(f"Invalid risk '{tool.risk}' for tool '{tool.name}'")
        if tool.replay not in {"never", "safe"}:
            raise ValueError(f"Invalid replay policy '{tool.replay}' for tool '{tool.name}'")
        if tool.max_calls_per_turn is not None and tool.max_calls_per_turn < 1:
            raise ValueError(f"max_calls_per_turn must be positive for tool '{tool.name}'")
        if tool.name == ToolRegistry.ACTIVATE_GROUP_TOOL:
            raise ValueError(f"Tool name is reserved: {tool.name}")
        if not re.fullmatch(r"[a-zA-Z0-9_.:-]+", tool.group):
            raise ValueError(f"Invalid group '{tool.group}' for tool '{tool.name}'")
        if tool.max_inline_chars is not None and tool.max_inline_chars < 1:
            raise ValueError(f"max_inline_chars must be positive for tool '{tool.name}'")
        if tool.result_persistence not in {"durable", "request_local"}:
            raise ValueError(
                f"Invalid result persistence '{tool.result_persistence}' for tool '{tool.name}'"
            )
        if tool.argument_persistence not in {"durable", "request_local"}:
            raise ValueError(
                f"Invalid argument persistence '{tool.argument_persistence}' for tool '{tool.name}'"
            )
        if tool.permission_yolo_auto_grant and not tool.permission_authoritative:
            raise ValueError("YOLO exact auto-grants require authoritative permission handlers")
        if (tool.permission_authoritative or tool.manual_approval_check is not None) and (
            tool.permission_check is None or tool.permission_grant is None
        ):
            raise ValueError(
                f"Authoritative permission tool '{tool.name}' requires check and grant handlers"
            )

    @staticmethod
    def persistence_safe_args(tool: ToolDef | None, args: dict[str, Any]) -> dict[str, Any]:
        """Return arguments safe for durable events and observational hooks.

        Request-local tools may declare an ``argument_redactor`` that keeps
        the argument structure readable while hiding sensitive fields (credential
        text, opaque handles). Without a redactor the historical content-free
        placeholder shape is used so no raw values leak.
        """
        if tool is None or tool.argument_persistence == "durable":
            return copy.deepcopy(args)
        if tool.argument_redactor is not None:
            return tool.argument_redactor(copy.deepcopy(args))
        counts = {
            str(key): len(value)
            for key, value in args.items()
            if isinstance(value, (list, tuple, dict))
        }
        return {
            "request_local_placeholder": True,
            "argument_keys": sorted(str(key) for key in args),
            "collection_sizes": counts,
        }

    @staticmethod
    def persistence_safe_result(tool: ToolDef | None, result: dict[str, Any]) -> dict[str, Any]:
        """Return a result safe for durable stores and observational hooks."""
        if tool is None or tool.result_persistence == "durable":
            return copy.deepcopy(result)
        safe_keys = {
            "output",
            "output_truncated",
            "request_local_placeholder",
            "error",
            "code",
            "error_type",
            "recoverable",
            "retryable",
            "recovery_hint",
            "outcome_unknown",
            "partial",
            "duration_ms",
            "risk",
            "verified",
            "verification_detail",
            "execution",
            "approval_sources",
        }
        safe = {
            key: copy.deepcopy(value)
            for key, value in result.items()
            if key in safe_keys
        }
        if tool.name == "computer_act" and "computer_receipt" in result:
            from ..computer_feedback import safe_action_receipt
            safe["computer_receipt"] = safe_action_receipt(result["computer_receipt"])
        return safe

    def register(self, tool: ToolDef, *, owner: str = ""):
        tool = self._apply_exposure_overrides(tool)
        self._ensure_approval_question_required(tool)
        self._validate_definition(tool)
        if tool.name in self._tools:
            raise ValueError(f"Tool already registered: {tool.name}")
        self._tools[tool.name] = tool
        if owner:
            self._tool_owners[tool.name] = owner
        self._schema_revision += 1

    def replace_owned_tools(self, owner: str, tools: list[ToolDef]) -> None:
        """Atomically replace one provider's definitions without touching others."""
        clean_owner = str(owner).strip()
        if not clean_owner:
            raise ValueError("tool owner is required")
        tools = [self._apply_exposure_overrides(tool) for tool in tools]
        names: set[str] = set()
        for tool in tools:
            self._ensure_approval_question_required(tool)
            self._validate_definition(tool)
            if tool.name in names:
                raise ValueError(f"Duplicate tool in replacement: {tool.name}")
            names.add(tool.name)
            existing_owner = self._tool_owners.get(tool.name, "")
            if tool.name in self._tools and existing_owner != clean_owner:
                raise ValueError(f"Tool already registered by another owner: {tool.name}")

        previous = {
            name for name, existing_owner in self._tool_owners.items()
            if existing_owner == clean_owner
        }
        schema_changed = previous != names or any(
            self._schema_signature(self._tools.get(tool.name))
            != self._schema_signature(tool)
            for tool in tools
        )
        for name in previous - names:
            self._tools.pop(name, None)
            self._tool_owners.pop(name, None)
        # Always replace the definitions so provider-specific invocation
        # closures point at the current connection. Only model-visible schema
        # changes invalidate the stable tool-schema cache.
        for tool in tools:
            self._tools[tool.name] = tool
            self._tool_owners[tool.name] = clean_owner
        if schema_changed:
            self._schema_revision += 1

    @staticmethod
    def _ensure_approval_question_required(tool: ToolDef) -> None:
        """Validate that model-authored approval copy is exposed as an optional field."""
        if not tool.approval_justification:
            return
        properties = tool.parameters.get("properties")
        if not isinstance(properties, dict) or not (
            "reason" in properties or "justification" in properties
        ):
            raise ValueError(
                f"Tool '{tool.name}' enables approval_justification but does not expose "
                "the reason property"
            )
        required = tool.parameters.get("required")
        if required is not None and not isinstance(required, list):
            raise ValueError(f"Tool '{tool.name}' has an invalid required schema")

    @staticmethod
    def _schema_signature(tool: ToolDef | None) -> tuple[Any, ...] | None:
        if tool is None:
            return None
        return (
            tool.name,
            tool.description,
            tool.parameters,
            tool.group,
            tool.expose_by_default,
        )

    @property
    def schema_revision(self) -> int:
        return self._schema_revision

    def add_core_tools(self, names: AbstractSet[str]) -> None:
        """Keep these tools in every request of this process's conversations when disclosure is deferred."""
        added = set(names) - self._extra_core
        if added:
            self._extra_core |= added
            self._schema_revision += 1

    def core_names(self) -> frozenset[str]:
        return CORE_TOOLS | frozenset(name for name in self._extra_core
                                      if (tool := self.get(name)) is None or tool.discoverable)

    def undiscoverable_names(self) -> frozenset[str]:
        return frozenset(t.name for t in self._tools.values() if not t.discoverable)

    @staticmethod
    def core_for_legacy_list(sent: AbstractSet[str]) -> frozenset[str]:
        return (CORE_TOOLS - LATER_CORE) | (set(sent) - DISPATCH_TOOLS)

    def is_deferred(self, name: str) -> bool:
        """A default tool whose schema reaches the model only through tool_search."""
        tool = self._tools.get(name)
        return (
            self.disclosure == "deferred"
            and tool is not None
            and tool.expose_by_default
            and name not in DISPATCH_TOOLS
            and name not in CODE_CONTROLS
            and name not in (self.conversation_core if self.conversation_core is not None else self.core_names())
        )

    def deferred_tools(self) -> list[ToolDef]:
        return sorted((tool for tool in self._tools.values()
                       if tool.discoverable and self.is_deferred(tool.name)),
                      key=lambda tool: tool.name)

    def get(self, name: str) -> ToolDef | None:
        return self._tools.get(name)

    @classmethod
    def accepts_empty_arguments(cls, schema: object) -> bool:
        """A blank wire field needs an object schema that actually permits no input."""
        return (
            isinstance(schema, dict)
            and schema.get("type", "object") == "object"
            and not schema.get("minProperties")
            and not cls._schema_errors(schema, {}, strict=True)
        )

    def normalize_empty_call(self, call: dict) -> dict:
        """Some providers send a blank string for a complete no-argument invocation."""
        raw = call.get("arguments")
        name = call.get("name")
        if not isinstance(raw, str) or raw.strip() or not isinstance(name, str):
            return call
        tool = self.get(name)
        if tool is None or not self.accepts_empty_arguments(tool.parameters):
            return call
        # A missing required argument must still invalidate the entire batch
        # before an earlier sibling can run, even with a loose tool schema.
        try:
            inspect.signature(tool.fn).bind()
        except (TypeError, ValueError):
            return call
        return {**call, "arguments": "{}"}

    @property
    def tool_names(self) -> list[str]:
        return list(self._tools.keys())

    def visible_by_default(self, tool: ToolDef) -> bool:
        return tool.expose_by_default and (tool.discoverable or (self.disclosure == "full" and tool.keep_in_full))

    @property
    def groups(self) -> list[str]:
        return sorted({tool.group for tool in self._tools.values() if self.visible_by_default(tool)})

    def tool_names_for_group(self, group: str) -> list[str]:
        return [
            tool.name for tool in self._tools.values()
            if tool.group == group and self.visible_by_default(tool)
        ]

    def to_openai_tools(
        self,
        *,
        names: AbstractSet[str] | None = None,
        groups: AbstractSet[str] | None = None,
    ) -> list[dict]:
        hidden = self.deferred_tools() if self.disclosure == "deferred" and names is None else []
        # Without anything to load, there is nothing for the dispatch pair to stand in for.
        deferred = bool(hidden)
        tools = [
            tool for tool in self._tools.values()
            if (
                (names is not None and tool.name in names)
                or (
                    names is None
                    and self.visible_by_default(tool)
                    and (groups is None or tool.group in groups)
                    # The dispatch pair stands in for the deferred tools, and only then.
                    and (deferred if tool.name in DISPATCH_TOOLS else not self.is_deferred(tool.name))
                )
            )
        ]
        # Locale-independent name order keeps the model-visible tool prefix
        # byte-stable across plugin/MCP/skill registration order, matching
        # dsh's prompt-cache discipline.
        tools.sort(key=lambda tool: tool.name)
        schemas = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in tools
        ]
        if deferred:
            # tool_search names the families it can load: the catalog is part of its schema, so it is
            # frozen with the conversation's tool list.
            lines, families = catalog(hidden)
            for schema in schemas:
                function = schema["function"]
                if function["name"] == SEARCH_TOOL:
                    function["description"] = function["description"] + lines
                    function["parameters"] = copy.deepcopy(function["parameters"])
                    function["parameters"]["properties"]["family"]["enum"] = families
        return schemas

    def activation_tool_schema(self) -> dict | None:
        groups = [group for group in self.groups if group != "core"]
        if not groups:
            return None
        catalog = "; ".join(
            f"{group}: {', '.join(sorted(self.tool_names_for_group(group)))}"
            for group in groups
        )
        return {
            "type": "function",
            "function": {
                "name": self.ACTIVATE_GROUP_TOOL,
                "description": (
                    "Activate one additional tool group when the currently exposed tools are insufficient. "
                    f"Available groups and tools: {catalog}"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"group": {"type": "string", "enum": groups}},
                    "required": ["group"],
                    "additionalProperties": False,
                },
            },
        }

    def describe(self) -> list[dict]:
        return [
            {
                "name": tool.name,
                "risk": tool.risk,
                "approval": tool.approval,
                "idempotent": tool.idempotent,
                "parallel_safe": tool.parallel_safe,
                "replay": tool.replay,
                "max_calls_per_turn": tool.max_calls_per_turn,
                "repeat_guard": tool.repeat_guard,
                "group": tool.group,
                "max_inline_chars": tool.max_inline_chars or self.max_inline_chars,
            }
            for tool in self._tools.values()
            if self.visible_by_default(tool)
        ]

    def _call_policy(self, tool):
        root = getattr(self.filesystem_policy, "workspace", None) or Path.cwd()
        return approval_policy.CallPolicy(self.installation_rules, lambda: self.approval_tier, tool.name, tool.risk,
                                          root, tool.policy_targets, tool.checks_network_hops)

    async def audit_policy_denial(self, exc, tool, call_id):
        await self._audit_approval({"type": "approval_policy_denied", "tool_name": tool, "call_id": call_id,
                                    "rule_id": exc.rule_id, "cause": exc.cause, "tier": self.approval_tier})

    def check_cached(self, tool, args, cached: dict, scope: tuple[str, str]) -> ToolFailure | None:
        policy = self._call_policy(tool)
        policy.ready = True  # A cached executable result has no fresh execution witness.
        file_read = review_sources.is_file_read(tool.name, args)
        with approval_policy.active(policy):
            preflight = getattr(self.filesystem_policy, "network_preflight", None)
            if file_read and preflight is not None and preflight(tool, args):
                policy.tool_rules()
                return ToolFailure("approval_required", "This network read needs a fresh approval.", False)
            policy.check(args, cached_file_origin=(cached.get("_file_origin") or "") if file_read else None)
        if (self.approval_tier == "auto" and not cached.get("error") and
                (file_read or tool.name in approval_policy.EXECUTION or
                 tool.private_read_check is not None and tool.private_read_check(args))):
            # Re-delivery after a new human turn is another automatic disclosure into that turn.
            conversation = self._parent_approval_scope or approval_conversation_scope.get() or scope
            if not conversation[0]:
                return ToolFailure("approval_required", "This cached read needs a conversation-bound approval.", False)
            turn = self._private_reads.setdefault(conversation, _PrivateReadState())
            turn.marked = True
            turn.remember(str(cached.get("_fresh_output") or cached.get("output") or ""))
        return None

    async def execute(
        self,
        name: str,
        args: dict,
        sandbox=None,
        on_progress: ProgressCallback | None = None,
        call_id: str = "",
        task_id: str = "",
        execution_origin: str = "",
        on_start: Callable[[], None] | None = None,
    ) -> dict:
        """Run one tool call through scope, hooks, policy and approval.

        ``on_start`` is called when the tool's own function is entered, after
        every check and approval; a call stopped before then did not run.
        """
        def report(
            stage: str,
            *,
            status: str = "running",
            message: str = "",
            current: float | None = None,
            total: float | None = None,
            percent: float | None = None,
            unit: str = "",
            turns_used: int | None = None,
            max_turns: int | None = None,
            turns_remaining: int | None = None,
        ) -> None:
            if on_progress is None:
                return
            payload: dict[str, Any] = {"stage": stage, "status": status}
            if message:
                payload["message"] = message
            if current is not None:
                payload["current"] = current
            if total is not None:
                payload["total"] = total
            if percent is not None:
                payload["percent"] = percent
            if unit:
                payload["unit"] = unit
            if turns_used is not None:
                payload["turns_used"] = turns_used
            if max_turns is not None:
                payload["max_turns"] = max_turns
            if turns_remaining is not None:
                payload["turns_remaining"] = turns_remaining
            try:
                on_progress(payload)
            except Exception:
                logger.exception("tool progress callback failed name=%s stage=%s", name, stage)

        allowed = tool_access_scope.get()
        if allowed is not None and name not in allowed:
            return {"output": "", "error": f"[ToolScopeDenied] {name} is unavailable to this caller",
                    "code": "caller_scope_denied", "not_executed": True, "recoverable": False}
        tool = self._tools.get(name)
        if not tool:
            visible = sorted(item.name for item in self._tools.values() if item.expose_by_default)
            return {
                "output": "",
                "error": f"Tool '{name}' not found",
                "code": "invalid_arguments",
                "error_type": "invalid_input",
                "not_executed": True,
                "recoverable": True,
                "retryable": False,
                "recovery_hint": (
                    "Choose an exact name from the currently exposed tool schemas; do not invent an API. "
                    + ("Available tools: " + ", ".join(visible[:24]) if visible else "No tools are currently exposed.")
                ),
            }

        # ``reason`` is model-facing approval metadata, not a tool
        # argument. Strip it before hooks, policy checks, and execution so it
        # can never smuggle a second command/path or alter the authorization
        # decision. It is attached to the approval request separately.
        args = dict(args)
        agent_reason = ""
        justification_error = None
        if tool.approval_justification:
            agent_reason, justification_error = _normalize_approval_justification(
                args.pop("reason", args.pop("justification", None))
            )
        if justification_error:
            return {
                "output": "",
                "error": f"[ToolInputError] {name}: {justification_error}",
                "risk": tool.risk,
                "code": "invalid_arguments",
                "error_type": "invalid_input",
                "not_executed": True,
                "recoverable": True,
            }

        # True once the tool's own function has been entered. A failure before
        # that point is a refusal: nothing the tool does can have happened.
        handler_started = False
        count_web = self.web_read_counter if tool.public_web_read and self.approval_tier == "auto" else None
        dispatched_at = time.time() if count_web else 0.0
        guarded_args: dict[str, Any] | None = None
        approved_text: str | None = None
        guard_ready = False
        # When the current timed attempt began, to tell this registry's own
        # deadline from a TimeoutError raised by a shorter wait inside the tool.
        timed_attempt_started: float | None = None
        conversation = self._parent_approval_scope or approval_conversation_scope.get()
        # Hold the original turn object through approval waits and asynchronous completion.
        # A human message detaches it from the shared parent/worker map.
        turn = self._private_reads.setdefault(conversation, _PrivateReadState())
        private_approval: _PrivateReadState | None = None
        # One call can require both policy and resource decisions. The receipt
        # is observational and must never influence approval or grant reuse.
        approval_sources: list[str] = []
        approved_read = None
        approved_file: tuple | None = None

        def mark_lost_reply(result: dict) -> None:
            if not handler_started or tool.risk == "read" or tool.idempotent is True:
                return
            # Some transports, including Code Mode RPC, keep only the error string.
            result["error"] += " The action may have taken effect. Check its state and do not replay it automatically."
            result.update(
                outcome_unknown=True, retryable=False, recoverable=False,
                recovery_hint="Look for evidence of completion before deciding on another action.",
            )

        async def finalize(result: dict) -> dict:
            # Only the tool's registered completion finalizer can attest that this
            # invocation committed work whose identical signature must not be replayed.
            result.pop("committed_no_replay", None)
            if result.get("error") and not handler_started:
                result["not_executed"] = True
            if handler_started and permission_args is not None and permission_args.native_network is not None:
                network = permission_args.native_network
                result["_outside_content"] = "Native HTTPS proxy"
                result["network_access"] = {"origin": network.origin, "requests": network.requests}
            if tool.completion_finalizer is not None:
                try:
                    completion = tool.completion_finalizer(
                        dict(args), result, permission_call_id
                    )
                    if inspect.isawaitable(completion):
                        await completion
                except Exception:
                    result.pop("committed_no_replay", None)
                    logger.exception("tool completion finalizer failed name=%s", name)
                if not handler_started or result.get("committed_no_replay") is not True:
                    result.pop("committed_no_replay", None)
            result.pop("approval_sources", None)
            execution = result.get("execution")
            if (approval_sources and handler_started and not result.get("error")
                    and (not execution or (execution.get("status") == "completed" and execution.get("exit_code") == 0))):
                # Workers bound the serialized JSON from the front. Keep the
                # receipt ahead of a large output without changing that output.
                result = {"approval_sources": list(dict.fromkeys(approval_sources)), **result}
            result = utf8_values(result)
            self.hooks.dispatch_tool_result(
                name,
                self.persistence_safe_args(tool, args),
                self.persistence_safe_result(tool, result),
                tool,
            )
            if private_approval is not None and handler_started:
                private_approval.marked = True
                text = result.get("fresh_output") or result.get("output") or result.get("error") or ""
                private_approval.remember(str(text))
            return result

        async def approval_failure(answer: ApprovalError | str | None, reason: str, detail: str) -> dict:
            if isinstance(answer, ApprovalError):
                code, message, error = answer.code, str(answer), str(answer)
            elif answer is None:
                code, message = "approval_required", reason
                error = f"[ToolApprovalRequired] {reason}" + (f". {detail}" if detail else "")
            else:
                code, message = "approval_denied", f"User denied approval for {name}"
                error = f"[ToolApprovalDenied] {message}"
            report("denied" if code == "approval_denied" else "blocked", status="failed", message=message)
            return await finalize({"output": "", "error": error, "risk": tool.risk, "code": code,
                                   "error_type": code, "recoverable": code == "approval_required"})

        policy_reason = ""
        permission_cleanup: PermissionCleanup | None = None
        permission_args: PermissionArguments | None = None
        permission_call_id = call_id or uuid.uuid4().hex
        # Preflight/permission checks can themselves raise TimeoutError before
        # any timed attempt has started; they have no handler-owned metadata.
        timeout_slot: _TimeoutFailureSlot | None = None
        # Nested calls must not see the caller's temporary paths, even in hooks or cleanup.
        call_policy = self._call_policy(tool)
        lifetime = ExitStack()
        lifetime.enter_context(approval_policy.active(call_policy))
        try:
            try:
                args = self.hooks.dispatch_before_tool(name, args, tool)
            except HookReject as rej:
                report("blocked", status="failed", message=f"Hook rejected: {rej.reason}")
                return await finalize({
                    "output": "",
                    "error": f"[HookReject] {rej.reason}",
                    "risk": tool.risk,
                    "code": "sandbox_denied",
                    "error_type": "hook_rejected",
                    "recoverable": False,
                })
            access = self.filesystem_policy
            preflight = getattr(access, "network_preflight", None)
            network_paths = preflight(tool, args) if preflight is not None else {}
            call_policy.pending_network_paths = frozenset(network_paths)
            call_policy.check(args)
            # Approval and dispatch need the same signature, including runtime-only parameters.
            params = inspect.signature(tool.fn).parameters
            invalid = self._validate_arguments(name, tool, args, params)
            if invalid is not None:
                report("invalid_input", status="failed", message=invalid["error"])
                return await finalize(invalid)

            # Typed hook decisions happen after structural validation. They
            # can tighten policy (ask/deny), but an allow can never bypass it.
            hook_decision = self.hooks.dispatch_tool_decision(name, args, tool)
            if hook_decision.kind == "deny":
                reason = hook_decision.reason or "denied by tool decision hook"
                report("blocked", status="failed", message=reason)
                return await finalize({
                    "output": "",
                    "error": f"[HookDecisionDenied] {reason}",
                    "risk": tool.risk,
                    "code": "sandbox_denied",
                    "error_type": "hook_decision_denied",
                    "recoverable": False,
                })

            async def authorize_validated_call() -> dict | None:
                nonlocal permission_args, permission_cleanup, policy_reason, guarded_args, private_approval, approved_text
                nonlocal approved_read, approved_file
                interactive_decision: str | None = None
                decision_source = ""
                approval_asked = False
                permission_args = PermissionArguments(args)
                permission_args["__permission_call_id"] = permission_call_id
                if execution_origin:
                    permission_args["__execution_origin"] = execution_origin
                if agent_reason:
                    permission_args["__approval_justification"] = agent_reason

                # Authorization happens only after transform hooks and structural argument
                # validation, so malformed/incomplete actions can never trigger an
                # approval prompt.
                report("authorizing")
                checked_revision = -1
                matched = False
                excused: frozenset[str] = frozenset()

                def private_match() -> bool:
                    nonlocal checked_revision, matched
                    if not turn.marked or self._private_reads.get(conversation) is not turn:
                        return False
                    if checked_revision != turn.revision:
                        checked_revision = turn.revision
                        matched = turn.occurs_in(args, excused)
                        if not matched and plan is not None and plan.shell is not None:
                            matched = turn.occurs_in({"scripts": [s.text for s in plan.shell.local_scripts]})
                    return matched

                offered_file = None

                def observe_source(source: str) -> None:
                    nonlocal decision_source, private_approval, approved_read, approved_file
                    decision_source = source
                    if source == "auto_rule":
                        approved_read = permission_args.read_intent if permission_args and "_read_intent" in params else None
                        approved_file = offered_file
                        call_policy.approved_file = offered_file
                    if tool.risk != "network" and source in ("auto_model", "auto_rule"):
                        private_approval = turn
                        if source == "auto_model":
                            turn.marked = True

                approval_id = ""

                async def remember_grant(choice: str, keys: list[str], *, rule: str, label: str) -> str:
                    nonlocal approval_id
                    effective = self.grants.remember(choice, keys, task_id=task_id, rule=rule, label=label, tool=name)
                    # A policy answer can also cover the resource check on this call. Notify once per card.
                    ident, approval_id = approval_id, ""
                    if choice == "always" and ident and self.grant_result_handler is not None:
                        try:
                            await self.grant_result_handler(ident, effective)
                        except Exception:
                            logger.exception("standing approval outcome unavailable request_id=%s", ident)
                    return effective

                async def ask_approval(**options: Any) -> str | ApprovalError | None:
                    nonlocal approval_asked, offered_file
                    nonlocal approval_id
                    approval_id = uuid.uuid4().hex
                    approval_asked = True
                    if self.approval_tier == "auto":
                        from ..auto_review import direct_file_version
                        offered_file = direct_file_version(name, args, call_policy.root)
                    explanation = agent_reason
                    if permission_args is not None and (display_args := permission_args.display_arguments):
                        # Preserve ordinary resource/policy choices for a preview. Only its
                        # paths and effects may appear in the inbox or reviewer input.
                        options["request"] = {**(options.get("request") or {}), "preview": "",
                                              "arguments": display_args,
                                              "_review_preview": True}
                        explanation = ""
                    return await self._request_approval(
                        request_id=approval_id, call_id=call_id, tool=tool, args=args, agent_reason=explanation,
                        task_id=task_id,
                        shell_review=permission_args.shell_review if permission_args is not None else None,
                        private_egress=private_check is not None and private_check(),
                        private_read=private_read,
                        private_check=private_check,
                        on_decision_source=observe_source, approval_sources=approval_sources, **options,
                    )

                policy_decision = evaluate_for_dispatch(self.policy, name, tool.risk, tool.approval, args=args)
                policy_reason = policy_decision.reason
                # A hook can require a fresh review even when policy already asks.
                # Keep its origin for grant reuse and the choices offered below.
                hook_ask = hook_decision.kind == "ask"
                if policy_decision.kind == "allow" and hook_ask:
                    policy_reason = hook_decision.reason or "approval requested by tool decision hook"
                needs_approval = policy_decision.kind == "ask" or hook_ask
                if policy_decision.kind == "deny" or (needs_approval and legacy_ask_denied(policy_reason)):
                    report("blocked", status="failed", message=policy_reason)
                    return await finalize({
                        "output": "",
                        "error": f"[ToolDenied] {policy_reason}",
                        "risk": tool.risk,
                        "code": "sandbox_denied",
                        "error_type": "policy_denied",
                        "recoverable": False,
                    })
                # Chunk and abort operate on local staging files only. On
                # commit the target itself will be approved and rechecked.
                if network_paths and name not in {"write_file_chunk", "abort_file_write"}:
                    # A UNC stat or resolve may already contact the server. Ask
                    # before file previews and automatic version probes, then
                    # repeat the full path policy and all protected-write checks.
                    original = copy.deepcopy(args)
                    for request in network_paths.values():
                        decision = await self._request_approval(
                            request_id=uuid.uuid4().hex, call_id=call_id, task_id=task_id, tool=tool, args=args,
                            reason=request["reason"], request=request, bypass_yolo=False, choices=["once", "deny"],
                            approval_sources=approval_sources,
                        )
                        if decision != "once":
                            return await approval_failure(decision, request["reason"], "")
                    if original != args or access is None or self.filesystem_policy is not access:
                        raise ToolPreparationError(ToolFailure("approval_expired", "Network target changed.", False))
                    guarded_args = original
                    approval_asked = True
                    call_policy.pending_network_paths = frozenset()
                    call_policy.check(args)
                    for request in network_paths.values():
                        lifetime.callback(access.grant_for_call(request))
                authoritative, exact_permission_request = await self._exact_approval(tool, permission_args)
                directory = permission_args.native_directory
                if directory and exact_permission_request is not None:
                    # Keep all the original human-only guards and disclose the added scope on the same card.
                    boundary = directory.request()["approval_summary"]
                    exact_permission_request = {
                        **exact_permission_request,
                        "approval_boundary": f"{boundary} · {exact_permission_request.get('approval_boundary', '')}",
                        "guard_summary": f"{boundary} · {exact_permission_request.get('guard_summary', '')}",
                    }
                plan = permission_args.host_execution
                call_policy.effects = plan.findings.policy_effects if plan is not None else None
                call_policy.read_intent = permission_args.read_intent if "_read_intent" in params else None
                call_policy.ready = True
                call_policy.check(args)
                # Multiple approvals of this one call precede its return. Its own first model
                # vote must not become evidence of an earlier read on a second card.
                private_read = self.approval_tier == "auto" and turn.marked
                network = permission_args.native_network
                can_send = tool.risk == "network" or network is not None
                # Inline Python can send source to the reviewer even if the
                # program itself has no network effects. Keep execution policy separate.
                private_check = private_match if can_send or name == "execute_python" else None
                if plan is not None and plan.shell is not None and plan.shell.local_scripts:
                    private_check = private_match
                if plan is not None and plan.findings.policy_effects.may_use_network():
                    # Even when isolation prevents egress, a separately required review may send the candidate.
                    private_check = private_match
                    can_send = can_send or plan.context.can_reach_host_network
                if (name == "execute_python" and private_read and plan is not None
                        and not plan.findings.policy_effects.names_network() and (shared := turn.shared(args))):
                    from ..shared_text import known_local_text

                    # Later reads must still be checked against the original, frozen exception set.
                    excused = await asyncio.to_thread(known_local_text, args["code"], shared, call_policy.root)
                native_read = (plan is not None and bool(plan.context.native_policy) and not plan.context.host_elevation
                               and not plan.literal_io_only())
                if network is not None:
                    # A process choosing its own request paths is always a human boundary.
                    # No ordinary command grant or Auto decision can create a network lease.
                    guarded_args = copy.deepcopy(args)
                    private_approval = turn

                    def private_url(url):
                        return turn.marked and turn.occurs_in({"url": url})

                    try:
                        answer = await network.approve(
                            guarded_args, ask_approval, exact_permission_request, task_id=task_id,
                            force=needs_approval or private_match(), private=private_url,
                        )
                    except (OSError, ValueError) as exc:
                        raise ToolPreparationError(ToolFailure("approval_expired", str(exc), False)) from exc
                    if not isinstance(answer, str) or answer == "deny":
                        return await approval_failure(answer, "Native network access requires human approval.", "")
                    if not approval_asked and answer in ("task", "session"):
                        approval_sources.append(f"{answer}_grant")
                    return None
                if exact_permission_request and (exact_permission_request.get("guard_summary")
                                                 or exact_permission_request.get("kind") == "script_ui_control"):
                    # Keep the witness in this invocation, independent of the public call ID or reply.
                    guarded_args = {key: copy.deepcopy(permission_args[key]) for key in args}
                if needs_approval:
                    call_scope = policy_call_scope(name, args)
                    policy_keys = request_keys(name, None, call_scope)
                    covered = "" if hook_ask or authoritative else self.grants.covering(policy_keys, task_id)
                    if authoritative:
                        policy_reason = f"{policy_reason}; exact permission is authoritative"
                    elif covered:
                        # Allowed earlier for this task, this conversation or always; still one call at a time.
                        approval_sources.append(f"{covered}_grant")
                        policy_reason = f"{covered} approval"
                        report("approved", message=policy_reason)
                    else:
                        report("awaiting_approval", message=policy_reason)
                        approval_started = time.perf_counter()
                        policy_rule = "" if hook_ask else rule_key(name, None, call_scope)
                        decision = await ask_approval(
                            reason=policy_reason,
                            choices=self._approval_choices(tool, None, task_id, consequential=False, rule=policy_rule,
                                                           hook_ask=hook_ask),
                            grant_key=policy_rule,
                        )
                        runtime_metrics.observe(
                            "approval_wait_ms",
                            (time.perf_counter() - approval_started) * 1000,
                        )
                        if not isinstance(decision, str) or decision == "deny":
                            return await approval_failure(decision, policy_reason, f"Run /permissions allow {name} and retry.")
                        if decision in {"task", "session", "always"}:
                            summary = ", ".join(f"{key}={value}" for key, value in
                                                self._safe_argument_summary(self.persistence_safe_args(tool, args)).items())
                            decision = await remember_grant(
                                decision, policy_keys[:1], rule=policy_rule,
                                label=f"{name}：{summary}"[:300] if summary else name)
                        interactive_decision = decision
                        policy_reason = f"interactive {decision} approval"
                        report("approved", message=policy_reason)

                if tool.permission_check is not None and (
                    authoritative or not self.yolo
                ):
                    permission_request = (
                        exact_permission_request
                        if authoritative
                        else tool.permission_check(permission_args)
                    )
                    if inspect.isawaitable(permission_request):
                        permission_request = await permission_request
                    if permission_request is not None:
                        reason = str(permission_request.get("reason") or f"{name} requires approval")
                        has_draft = "draft" in permission_request
                        if permission_request.get("kind") == "mcp_side_effect" and "exact_arguments" in permission_request:
                            try:
                                approved_text = exact_text(args)
                            except (TypeError, ValueError, RecursionError):
                                approved_text = ""  # No serializable call can match this value.
                        yolo_eligible = self._yolo_eligible(tool, permission_request, authoritative)
                        auto_grant = self.yolo and authoritative and yolo_eligible
                        # Sending, paying, deleting, publishing: decided per call, whatever was allowed before.
                        consequential = has_draft or bool(
                            permission_request.get("human_only") or permission_request.get("consequential")
                        )
                        reuse = self._permission_reuse(
                            name, permission_request, task_id,
                            auto_grant=auto_grant, consequential=consequential,
                            owns_session_grants=tool.owns_session_grants, separate_decision=authoritative or has_draft,
                            interactive_decision=interactive_decision, decision_source=decision_source,
                        )
                        if reuse.covered_by is None:
                            report("awaiting_approval", message=reason)
                        elif auto_grant:
                            approval_sources.append("yolo")
                        else:
                            approval_sources.append(f"{reuse.covered_by}_grant")
                        decision = reuse.decision
                        if decision is None:
                            approval_started = time.perf_counter()
                            permission_rule = "" if consequential or tool.owns_session_grants else \
                                rule_key(name, permission_request)
                            decision = await ask_approval(
                                reason=reason,
                                request=permission_request,
                                bypass_yolo=yolo_eligible,
                                choices=self._approval_choices(tool, permission_request, task_id,
                                                               consequential=consequential, rule=permission_rule),
                                grant_key=permission_rule,
                            )
                            runtime_metrics.observe(
                                "approval_wait_ms",
                                (time.perf_counter() - approval_started) * 1000,
                            )
                        if not isinstance(decision, str) or decision == "deny":
                            return await approval_failure(decision, reason, str(permission_request.get("detail") or "").strip())
                        if tool.permission_grant is None:
                            raise RuntimeError(f"{name} requested approval without a permission grant handler")
                        # The handler applies this call's grant; broader ones are the ledger's, per conversation.
                        permission_cleanup = tool.permission_grant(
                            permission_args if permission_args.native_elevation is not None else args,
                            permission_request, decision if tool.owns_session_grants else "once")
                        if not tool.owns_session_grants and decision in {"task", "session", "always"}:
                            decision = await remember_grant(
                                decision, granted_keys(name, permission_request),
                                rule=rule_key(name, permission_request), label=self._grant_label(tool, permission_request))
                        source = reuse.covered_by or "interactive"
                        report("approved", message=f"{source} {decision} approval")

                if directory is not None:
                    covered = directory.previous(task_id)
                    if exact_permission_request is not None:
                        covered = "once"
                    elif covered:
                        approval_sources.append(f"{covered}_grant")
                    if covered:
                        decision = covered
                    else:
                        request = directory.request()
                        reason = request["approval_summary"]
                        report("awaiting_approval", message=reason)
                        decision = await ask_approval(
                            reason=reason, request=request, bypass_yolo=False,
                            choices=["once", *(["task"] if task_id else []), "session", "deny"],
                        )
                        if not isinstance(decision, str) or decision == "deny":
                            return await approval_failure(decision, reason, "")
                    try:
                        directory.authorize(decision, decision_source, task_id, reused=bool(covered))
                    except (OSError, ValueError) as exc:
                        raise ToolPreparationError(ToolFailure("approval_expired", str(exc), False)) from exc
                owner_read = tool.private_read_check is not None and tool.private_read_check(args)
                if (native_read or owner_read) and (not approval_asked or decision_source in ("auto_model", "auto_rule")):
                    if conversation and conversation[0]:
                        private_approval = turn
                    elif (not self.yolo and (self.approval_tier == "auto" or self.approval_snapshot_builder is not None
                                            or execution_origin)):
                        reason = "无法将此读取的返回关联到当前对话，需单次确认。"
                        decision = await ask_approval(reason=reason, choices=["once", "deny"], bypass_yolo=False,
                                                      request={"kind": "unbound_private_read", "human_only": True})
                        if not isinstance(decision, str) or decision == "deny":
                            return await approval_failure(decision, reason, "")
                        guarded_args = copy.deepcopy(args)

                if (can_send and private_check is not None and self.approval_tier == "auto" and turn.marked
                        and (not approval_asked or decision_source in ("auto_model", "auto_rule") and private_check())):
                    private_read = True
                    reason = "Network operation following an automatically approved tool call"
                    report("awaiting_approval", message=reason)
                    decision = await ask_approval(reason=reason, choices=["once", "deny"])
                    if not isinstance(decision, str) or decision == "deny":
                        return await approval_failure(decision, reason, "")
                    report("approved", message="once approval")
                if can_send and private_check is not None and self.approval_tier == "auto":
                    if not approval_asked:
                        call_policy.private_egress = lambda: turn.marked
                    elif decision_source in ("auto_model", "auto_rule"):
                        call_policy.private_egress = private_check
                return None

            if tool.bind_execution is not None:
                release_execution = await tool.bind_execution()
                if release_execution is not None:
                    lifetime.callback(release_execution)
            if (rejected := await authorize_validated_call()) is not None:
                return rejected
            guard_ready = guarded_args is not None

            with trace_span("agent.tool", {
                "agent.tool.name": name,
                "agent.tool.risk": tool.risk,
                "agent.tool.policy": self.policy.mode,
                "agent.tool.policy_reason": policy_reason,
            }):
                start = time.perf_counter()
                # Extensions can edit a ToolDef after registration. Never let
                # an invocation gain retries or repeat a non-idempotent handler.
                total_attempts = tool.max_retries + 1 if tool.idempotent is True else 1
                for attempt in range(total_attempts):
                    from ..turn_budget import check_work_budget
                    check_work_budget()
                    try:
                        report(
                            "running",
                            current=attempt + 1 if total_attempts > 1 else None,
                            total=total_attempts if total_attempts > 1 else None,
                        )
                        call_args = dict(args)
                        if "_permission_call_id" in params:
                            call_args["_permission_call_id"] = permission_call_id
                        if "_progress" in params:
                            call_args["_progress"] = report
                        if "_task_id" in params:
                            call_args["_task_id"] = task_id
                        def entered() -> None:
                            nonlocal handler_started
                            if handler_started:
                                return
                            handler_started = True
                            if on_start is not None:
                                on_start()

                        def before_entry() -> ToolFailure | None:
                            call_policy.check(args)
                            if (current := ptc_scope_current.get()) is not None and not current():
                                return ToolFailure("approval_expired", "The PTC conversation, permissions or sandbox changed.", False)
                            if call_policy.review_current is not None and not call_policy.review_current():
                                return ToolFailure("approval_expired", "The approval review consent or preferences changed.", False)
                            if approved_file is not None:
                                from ..auto_review import direct_file_version
                                if not approved_file or direct_file_version(name, args, call_policy.root) != approved_file:
                                    return ToolFailure("approval_expired", "The approved file read set changed.", False)
                            if call_policy.private_egress is not None and call_policy.private_egress():
                                return ToolFailure("approval_expired", "A private read changed this network approval.",
                                                   False, "Submit a fresh call for the current conversation.")
                            return None

                        async def invoke_tool(bound_call_args: dict[str, Any] = call_args) -> Any:
                            nonlocal guard_ready
                            check_work_budget()
                            if guarded_args is not None:
                                if not guard_ready or args != guarded_args:
                                    return ToolFailure("approval_expired", "The approved input changed or the approval was consumed.",
                                                       False, "Submit a fresh tool call for the intended action.")
                                guard_ready = False
                            if approved_text is not None:
                                try:
                                    # Freeze what will actually go on the wire, including nested values.
                                    bound_call_args = copy.deepcopy(bound_call_args)
                                    unchanged = exact_text(args) == approved_text == exact_text(bound_call_args)
                                except (TypeError, ValueError, RecursionError):
                                    unchanged = False
                                if not unchanged:
                                    return ToolFailure("approval_expired", "The approved input changed.", False,
                                                       "Submit a fresh tool call for the intended action.")

                            if permission_args is not None and permission_args.verify_execution:
                                try:
                                    await asyncio.to_thread(permission_args.verify_execution)
                                except (OSError, ValueError) as exc:
                                    await self._count_local_check("snapshot_changed")
                                    return ToolFailure("approval_expired", str(exc), False,
                                                       "Submit a fresh call for the current script.")
                            if "_read_intent" in params:
                                bound_call_args["_read_intent"] = approved_read
                            if "_elevation" in params and permission_args is not None:
                                bound_call_args["_elevation"] = permission_args.native_elevation
                            if "_network_permit" in params and permission_args is not None:
                                bound_call_args["_network_permit"] = permission_args.native_network
                            if "_host_receipt" in params:
                                from ..host_execution import Receipt
                                plan = permission_args.host_execution if permission_args is not None else None
                                bound_call_args["_host_receipt"] = Receipt(plan, guarded_args is not None) if plan else None
                            return await _invoke_handler(
                                tool, bound_call_args, name=name, call_id=call_id,
                                before_entry=before_entry, entered=entered,
                            )

                        private_slot = _PrivateResultSlot()
                        sink_token = private_output_sink.set(private_approval.remember if private_approval is not None else None)
                        private_token = _PRIVATE_RESULT_SLOT.set(private_slot)
                        timeout_slot = _TimeoutFailureSlot()
                        timeout_token = _TIMEOUT_FAILURE_SLOT.set(timeout_slot)
                        try:
                            task = self.hooks.dispatch_around_tool(name, args, tool, invoke_tool)
                            if tool.timeout is None:
                                result = await task
                            else:
                                timed_attempt_started = time.perf_counter()
                                result = await asyncio.wait_for(task, timeout=tool.timeout)
                            private_result = private_slot.retrieve()
                        finally:
                            _TIMEOUT_FAILURE_SLOT.reset(timeout_token)
                            _PRIVATE_RESULT_SLOT.reset(private_token)
                            private_output_sink.reset(sink_token)
                        report("finalizing")
                        duration_ms = int((time.perf_counter() - start) * 1000)
                        if isinstance(result, ToolFailure):
                            failure_result = self._shape_tool_failure(
                                name, tool, result, duration_ms=duration_ms, private_result=private_result,
                            )
                            report("failed", status="failed", message=result.message)
                            self.hooks.dispatch_tool_error(
                                name, self.persistence_safe_args(tool, args), result.message, tool
                            )
                            return await finalize(failure_result)

                        success_result = self._shape_returned_value(name, tool, result, duration_ms=duration_ms)
                        self._check_postcondition(name, tool, args, success_result)
                        # Hooks may replace a failed verification with a tool-specific error.
                        try:
                            success_result = self.hooks.dispatch_after_tool(name, args, success_result, tool)
                        except HookReject as rej:
                            return await finalize({
                                "output": "",
                                "error": f"[HookReject] {rej.reason}",
                                "risk": tool.risk,
                                "code": "sandbox_denied",
                                "error_type": "hook_rejected",
                                "recoverable": False,
                            })
                        if tool.trace_context is not None:
                            try:
                                dynamic_context = tool.trace_context(args, success_result)
                                if isinstance(dynamic_context, dict):
                                    success_result["trace_context"] = {
                                        str(key): str(value)
                                        for key, value in dynamic_context.items()
                                        if value is not None and str(value)
                                    }
                            except Exception:
                                logger.exception("trace context extractor crashed name=%s", name)
                        if success_result.get("error"):
                            self.hooks.dispatch_tool_error(
                                name,
                                self.persistence_safe_args(tool, args),
                                str(success_result["error"]),
                                tool,
                            )
                        finalized = await finalize(success_result)
                        if (self.approval_tier == "auto" and tool.public_web_text is not None
                                and handler_started and not finalized.get("error") and isinstance(result, str)):
                            for part in tool.public_web_text(result):
                                turn.remember(part, public=True)
                        if private_result is not None and not finalized.get("error"):
                            finalized["_private_result"] = private_result
                        return finalized
                    except OSError as exc:
                        if attempt + 1 >= total_attempts or tool.idempotent is not True:
                            raise
                        reason = "timeout" if isinstance(exc, TimeoutError) else "transient error"
                        report("retrying", current=attempt + 2, total=total_attempts, message=reason)
                        logger.warning("tool retry name=%s attempt=%s reason=%s", name, attempt + 1, reason)
                        await asyncio.sleep(tool.retry_delay)
                        if tool.idempotent is not True:
                            raise
                return await finalize({"output": "", "error": f"[ToolError] {name}: retry loop exhausted"})
        except approval_policy.PolicyDenied as exc:
            await self.audit_policy_denial(exc, name, call_id)
            report("blocked", status="failed", message=str(exc))
            return await finalize({"output": "", "error": str(exc), "code": "policy_denied", "error_type": "policy_denied",
                                   "details": exc.failure().details, "recoverable": False})
        except ToolPreparationError as exc:
            failure = exc.failure
            if failure.code == "shell_hardline_incomplete":
                from ..shell_parse import ParserBudgetExceeded
                from ..shell_preflight import IncompleteShellScan
                cause = exc.__cause__
                original = cause.__cause__ if cause and cause.__cause__ else cause
                reason = ("hard_budget" if isinstance(original, ParserBudgetExceeded) else
                          "input_structure" if isinstance(original, IncompleteShellScan) else "binding_incomplete")
                await self._count_local_check(reason)
            report("failed", status="failed", message=failure.message)
            return await finalize({
                "output": "", "error": failure.message, "code": failure.code, "error_type": failure.code,
                "recoverable": failure.retryable, "retryable": failure.retryable, "risk": tool.risk,
                "recovery_hint": failure.recovery_hint, "partial": failure.partial, "details": failure.details,
                **self._shape_error(name, failure.message, tool),
            })
        except TimeoutError as timeout_error:
            logger.warning("tool timeout name=%s timeout=%s", name, tool.timeout)
            # The event loop reads its clock in ticks (15.6 ms on Windows) and
            # runs a timer up to one tick before it is due, so its deadline
            # can arrive up to two ticks early by this finer clock.
            early = 2 * time.get_clock_info("monotonic").resolution
            own_deadline = (
                tool.timeout is not None
                and timed_attempt_started is not None
                and time.perf_counter() - timed_attempt_started >= float(tool.timeout) * 0.98 - early
            )
            if own_deadline:
                waited = f"exceeded {tool.timeout}s"
            else:
                # The tool has no limit of its own here, or it gave up on a
                # shorter wait: naming this registry's limit would be wrong.
                inner = str(timeout_error).strip()
                waited = "a wait inside the tool timed out" + (f" ({inner})" if inner else "")
            report("timed_out", status="failed", message=waited)
            error_msg = f"[ToolTimeout] {name}: {waited}"
            timeout_failure = timeout_slot.failure if timeout_slot is not None else None
            if timeout_failure is not None:
                # String-only consumers (including Code Mode RPC) must retain
                # the same observation/no-replay guidance as structured events.
                error_msg += f". {timeout_failure.message} {timeout_failure.recovery_hint}".rstrip()
            self.hooks.dispatch_tool_error(
                name, self.persistence_safe_args(tool, args), error_msg, tool
            )
            timeout_result: dict[str, Any] = {
                "output": "",
                "error": error_msg,
                "code": "overall_timeout",
                "error_type": "overall_timeout",
                "recoverable": bool(tool.idempotent),
                "retryable": False,
                "recovery_hint": (
                    (
                        "This exact invocation already exhausted its tool timeout."
                        if own_deadline else "A wait inside this tool ran out before it finished."
                    )
                    + " Do not repeat it unchanged in the same turn; inspect the service or inputs, "
                    "change approach, or ask the user before retrying."
                ),
            }
            if timeout_failure is not None:
                timeout_result.update({
                    "partial": timeout_failure.partial,
                    "details": copy.deepcopy(timeout_failure.details),
                    "recovery_hint": timeout_failure.recovery_hint or timeout_result["recovery_hint"],
                })
            else:
                mark_lost_reply(timeout_result)
            return await finalize(timeout_result)
        except Exception as e:
            from ..turn_budget import TurnBudgetExceeded
            if isinstance(e, TurnBudgetExceeded):
                raise
            execution = dict(e.execution) if isinstance(e, ExecutionFailure) else None
            shell_exit = (
                handler_started
                and name == "execute_shell"
                and execution is not None
                and execution.get("status") == "completed"
                and (execution.get("exit_code") or 0) > 0
            )
            if not shell_exit:
                logger.exception("tool error name=%s", name)
            failure_message = str(e) if shell_exit else f"{type(e).__name__}: {e}"
            report("failed", status="failed", message=failure_message)
            error_msg = f"[ToolError] {type(e).__name__}: {e}"
            self.hooks.dispatch_tool_error(
                name, self.persistence_safe_args(tool, args), error_msg, tool
            )
            result = {
                "output": "",
                "error": error_msg,
                "code": "execution_failed",
                "error_type": "shell_nonzero_exit" if shell_exit else "execution_failed",
                "recoverable": isinstance(e, (ValueError, OSError, ConnectionError)),
                **self._shape_error(name, error_msg, tool),
            }
            if execution is not None:
                result["execution"] = execution
                # A run stopped at its time limit failed with only part of its output.
                if execution.get("status") == "timed_out":
                    result["partial"] = True
            if shell_exit:
                result["recovery_hint"] = "Inspect the exit code and captured stderr before retrying the command."
            if isinstance(e, ConnectionError):
                mark_lost_reply(result)
            return await finalize(result)
        finally:
            guard_ready = False
            try:
                if permission_cleanup is not None:
                    try:
                        permission_cleanup()
                    except Exception:
                        logger.exception("permission cleanup failed name=%s", name)
                if tool.permission_finalizer is not None and permission_args is not None:
                    try:
                        cleanup = tool.permission_finalizer(permission_args)
                        if inspect.isawaitable(cleanup):
                            await cleanup
                    except Exception:
                        logger.exception("permission finalizer failed name=%s", name)
            finally:
                lifetime.close()
            if count_web is not None:
                # One count per dispatch, including denials. Internal retries do not add calls.
                try:
                    await asyncio.to_thread(count_web, name, dispatched_at, handler_started)
                except Exception:
                    logger.warning("Could not record web read count")

    def _shape_returned_value(
        self, name: str, tool: ToolDef, value: Any, *, duration_ms: int,
    ) -> dict[str, Any]:
        """Keep the original return type's metadata alongside its display text."""
        shaped = self._shape_output(
            name, str(value), tool.max_inline_chars, result_persistence=tool.result_persistence,
        )
        result = {**shaped, "error": "", "duration_ms": duration_ms, "risk": tool.risk}
        if isinstance(value, DisclosureResult):
            result["_tool_disclosures"] = list(value.names)
        if isinstance(value, ExecutionResult):
            result["execution"] = dict(value.execution)
        if isinstance(value, OutsideContentResult) and value.outside_content:
            result["_outside_content"] = value.outside_content
        if isinstance(value, (PartialResult, OutsideContentResult)) and value.partial:
            result["partial"] = True
        if isinstance(value, StateChanged):
            result["state_changed"] = True
        return result

    def _shape_tool_failure(
        self, name: str, tool: ToolDef, failure: ToolFailure, *,
        duration_ms: int, private_result: dict[str, Any] | None,
    ) -> dict[str, Any]:
        result = {
            "output": "",
            "error": failure.message,
            "code": failure.code,
            "error_type": failure.code,
            "recoverable": failure.retryable,
            "retryable": failure.retryable,
            "recovery_hint": failure.recovery_hint,
            "partial": failure.partial,
            "details": dict(failure.details),
            "duration_ms": duration_ms,
            "risk": tool.risk,
        }
        if failure.artifact_ref:
            result["artifact_ref"] = failure.artifact_ref
        # An around hook may have replaced the failure that supplied this evidence.
        if private_result and private_result.get("failure_code") == failure.code:
            result["fresh_output"] = private_result.pop("failure_output")
            private_result.pop("failure_code")
            result["request_local_placeholder"] = True
            result["_private_result"] = private_result
        result.update(self._shape_error(name, failure.message, tool))
        return result

    @staticmethod
    def _check_postcondition(name: str, tool: ToolDef, args: dict, result: dict[str, Any]) -> None:
        """Record verification in place. A verifier's OSError must never trigger a tool retry."""
        if tool.postcondition is None:
            return
        runtime_metrics.increment("postcondition_check_count")
        try:
            passed, detail = tool.postcondition(args, result)
            result["verified"] = passed
            if passed:
                return
            error = f"[ToolPostconditionFailed] {name}: {detail or 'postcondition returned false'}"
            logger.warning("postcondition failed name=%s detail=%s", name, detail)
        except Exception as exc:
            logger.exception("postcondition verifier crashed name=%s", name)
            result["verified"] = None
            detail = f"{type(exc).__name__}: {exc}"
            error = f"[ToolPostconditionError] {name}: {detail}"

        runtime_metrics.increment("postcondition_failure_count")
        if tool.result_persistence == "request_local":
            result.pop("fresh_output", None)
        result.update(
            verification_detail=detail,
            error=error,
            code="postcondition_failed",
            error_type="postcondition_failed",
            recoverable=False,
        )

    def _shape_error(self, tool_name: str, error: str, tool: ToolDef) -> dict:
        """Bound a long error text like a long output, keeping the full text on disk.

        A failed command carries its whole output in the error. Left as it is,
        one failing test run can put a hundred thousand characters into the
        context. The end is weighted, since that is where a summary sits.
        """
        error = utf8_text(error)
        limit = tool.max_inline_chars or self.max_inline_chars
        if len(error) <= limit or tool.result_persistence == "request_local":
            return {}
        safe_name = re.sub(r"[^a-zA-Z0-9_.-]+", "_", tool_name).strip("._") or "tool"
        try:
            artifact_path = self._write_private_artifact(safe_name, error)
        except OSError as exc:
            logger.warning(
                "tool error artifact write failed name=%s dir=%s error=%s",
                tool_name, self.artifact_dir, type(exc).__name__,
            )
            return {}
        size_bytes = len(error.encode("utf-8"))
        notice = (
            f"[Tool error text truncated: {len(error)} chars / {size_bytes} bytes. "
            f"Full text saved to {artifact_path}]\n"
        )
        return {
            "error": notice + _bounded_head_tail(error, limit, head_ratio=0.3),
            "output_truncated": True,
            "artifact_path": str(artifact_path),
            "artifact_chars": len(error),
            "artifact_sha256": hashlib.sha256(error.encode("utf-8")).hexdigest(),
            "artifact_bytes": size_bytes,
        }

    def whole_result_chars(self, override: int | None = None) -> int:
        """The longest text output that is never shortened, for a tool with this inline limit.

        Above the limit it is bounded by what one result may put into a request as fresh text.
        """
        limit = override or self.max_inline_chars
        return max(limit, min(limit * _WHOLE_RESULT_FACTOR, self.max_fresh_chars))

    def _shape_output(
        self,
        tool_name: str,
        output: str,
        override: int | None,
        *,
        result_persistence: str = "durable",
    ) -> dict:
        output = utf8_text(output)
        if result_persistence == "request_local":
            return {
                "output": _REQUEST_LOCAL_RESULT_PLACEHOLDER,
                "output_truncated": False,
                "request_local_placeholder": True,
                "fresh_output": output,
            }
        limit = override or self.max_inline_chars
        if len(output) <= limit:
            return {"output": output, "output_truncated": False}
        opaque_payload = re.match(r"^\s*data:[^;,\s]+(?:;[^,\s]+)*;base64,", output, re.IGNORECASE)
        if not opaque_payload and len(output) <= self.whole_result_chars(override):
            return {"output": output, "output_truncated": False}

        safe_name = re.sub(r"[^a-zA-Z0-9_.-]+", "_", tool_name).strip("._") or "tool"
        try:
            artifact_path = self._write_private_artifact(safe_name, output)
        except OSError as exc:
            # Spill storage is a retention optimization, not part of the tool's
            # business operation.  A full disk or an unavailable artifact
            # directory must never turn an otherwise successful tool call into
            # an execution failure or hide its only copy from the model.
            logger.warning(
                "tool result artifact write failed name=%s dir=%s error=%s",
                tool_name,
                self.artifact_dir,
                type(exc).__name__,
            )
            return {
                "output": output,
                "output_truncated": False,
                "artifact_persist_failed": True,
                "artifact_error_type": type(exc).__name__,
            }
        size_bytes = len(output.encode("utf-8"))
        notice = (
            f"[Tool output truncated: {len(output)} chars / {size_bytes} bytes. "
            f"Full result saved to {artifact_path}]\n"
        )
        # Base64/data-URL payloads are opaque to a text model.  Inlining a
        # 12K slice only consumes attention and can make the next generation
        # ignore the fact that the tool already completed.
        if opaque_payload:
            media_type = output.lstrip()[5:].split(";", 1)[0] or "unknown"
            preview = (
                notice
                + f"[Opaque base64 data URL omitted from text context; media type: {media_type}. "
                "Use the saved artifact or a media-aware tool to inspect it.]"
            )
        else:
            preview = notice + _bounded_head_tail(output, limit)
        shaped = {
            "output": preview,
            "output_truncated": True,
            "artifact_path": str(artifact_path),
            "artifact_chars": len(output),
            "artifact_sha256": hashlib.sha256(output.encode("utf-8")).hexdigest(),
            "artifact_bytes": size_bytes,
        }
        # The durable conversation/UI keeps the small preview, while the next
        # model iteration gets one chance to consume the complete fresh text.
        # Opaque payloads and exceptionally large text remain artifact-backed.
        if not opaque_payload and len(output) <= self.max_fresh_chars:
            shaped["fresh_output"] = output
        return shaped

    def _write_private_artifact(self, safe_name: str, output: str) -> Path:
        """Persist one tool result without overwriting an existing filesystem entry."""

        self.artifact_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        ignore_runtime_files(self.artifact_dir, configured=self._configured_dir)
        try:
            os.chmod(self.artifact_dir, 0o700)
        except OSError:
            # Windows chmod cannot express a private DACL and some mounted
            # filesystems reject mode changes.  Exclusive creation below is
            # still mandatory; platform-specific ACL hardening can layer on it.
            logger.debug("could not tighten tool result directory mode", exc_info=True)

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_BINARY", 0)
        payload = output.encode("utf-8")
        for _attempt in range(3):
            artifact_path = self.artifact_dir / (
                f"{safe_name}-{int(time.time() * 1000)}-{uuid.uuid4().hex[:12]}.txt"
            )
            try:
                descriptor = os.open(artifact_path, flags, 0o600)
            except FileExistsError:
                continue
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(payload)
            except BaseException:
                artifact_path.unlink(missing_ok=True)
                raise
            return artifact_path
        raise FileExistsError("could not allocate a unique tool result artifact")
