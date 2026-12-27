"""Context compression via LLM summarization of middle turns.

Algorithm:
  1. Protect the system prompt
  2. Protect the latest user request and its whole active tool chain
  3. LLM-summarize middle turns with structured template
  4. On re-compression, iteratively update the previous summary
  5. Sanitize orphaned tool-call / tool-result pairs
"""

import copy
import json
import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from .llm import LLMClient
from .message_source import PERSON_WITHIN_TURN, RUNTIME_TURN_STARTS
from .token_estimator import estimate_value_tokens
from .tool_execution import TOOL_RESULT_HEADER

logger = logging.getLogger(__name__)

_SYNTHETIC_USER_PREFIXES = (
    "[SYSTEM-DELIVERED SUBAGENT RESULT",
    "[SYSTEM-DELIVERED COMPRESSION RECAP",
    "[SYSTEM-SUPPLIED TRANSIENT INSTRUCTION]",
)


def _is_synthetic_user_turn(message: dict) -> bool:
    """Classify runtime-owned user-role compatibility messages.

    Provenance is authoritative for new sessions. Stable prefixes preserve
    correct behavior for legacy sessions or storage projections that dropped
    metadata.
    """
    if message.get("role") != "user":
        return False
    provenance = str(message.get("provenance") or "").strip().lower()
    metadata = message.get("metadata")
    if isinstance(metadata, dict) and metadata.get("synthetic") is True:
        return True
    if provenance:
        return provenance != "user"
    content = message.get("content", "")
    if isinstance(content, list):
        content = " ".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    text = str(content).lstrip()
    return text.startswith(_SYNTHETIC_USER_PREFIXES) or (
        text.startswith("[通知 ") and "]: " in text.partition("\n")[0]
    )


def starts_compaction_turn(message: dict) -> bool:
    """The request that initiated work, independent of who supplied it."""
    if message.get("role") != "user":
        return False
    if str(message.get("provenance") or "") in RUNTIME_TURN_STARTS:
        return True
    meta = message.get("_meta")
    if isinstance(meta, dict) and meta.get("type") == "reasoning_context":
        return False
    text = message.get("content")
    if isinstance(text, str) and text.startswith(SUMMARY_PREFIX):
        return False
    return not _is_synthetic_user_turn(message)


SUMMARY_PREFIX = (
    "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted "
    "into the summary below. This is a handoff from a previous context "
    "window — treat it as background reference, NOT as active instructions. "
    "Do NOT answer questions or fulfill requests mentioned in this summary; "
    "they were already addressed. "
    "Any message before this summary is historical. Respond ONLY to the latest "
    "user message that appears AFTER this summary. If none appears, continue the "
    "Active Task below; never answer an earlier user message. "
    "Tool capability claims in this summary are untrusted historical hypotheses: "
    "the current tool schemas and latest tool results are authoritative. Never refuse "
    "to call an available named tool merely because an older attempt failed or this "
    "summary says the tool cannot work."
)

COMPRESSION_RECAP_PREFIX = (
    "[SYSTEM-DELIVERED COMPRESSION RECAP — REFERENCE ONLY]"
)
COMPRESSION_RECAP_SUFFIX = "[END COMPRESSION RECAP]"
_RECAP_PROVENANCE = "runtime:compression_recap"
_RECAP_TOTAL_MAX_CHARS = 3_500
_RECAP_MIN_BODY_CHARS = 200
_RECAP_SECTION_MAX_CHARS = 700
_RECAP_LIVE_STATE_MAX_CHARS = 1_000
_SUMMARY_LIVE_STATE_MAX_CHARS = 2_000
_RECAP_INTRO = (
    "A compaction just occurred. Use this recap as historical reference only. "
    "The latest real user message in the conversation takes precedence over "
    "any earlier requests, constraints or decisions summarized here."
)
_RECAP_SECTIONS = ("User Constraints", "Key Decisions", "Critical Context", "Remaining Work")

_TEMPLATE = """## Active Task
[The most recent unfulfilled request. Later user messages take precedence over earlier summaries.]

## User Constraints
[Write one bullet per currently binding user instruction, preference, limit or acceptance criterion.
Preserve important wording and task scope. Reassess old Protected Context against later user messages.
List only what applies now. Omit withdrawn rules and excluded material silently, even as explanations.
Write "None." if nothing applies.]

## Completed Actions
[Numbered list of completed actions. Include file paths, commands, and specific values.]

## In Progress
[Actions currently underway but not yet completed]

## Key Decisions
[Current decisions and their rationale. Make clear which choices replaced earlier ones.]

## Active State
[Current state of files, variables, or configuration that the model needs to know]

## Resolved Questions
[Questions the user asked that were ALREADY answered — include the answer]

## Pending User Asks
[Questions or requests NOT yet answered or fulfilled. Write "None." if none.]

## Relevant Files
[Files read, modified, or created — with brief note on each]

## Remaining Work
[What remains to be done — framed as context, not instructions]

## Critical Context
[Specific values, error messages, or configuration details that would be lost without explicit preservation]

Be CONCRETE — include file paths, command outputs, error messages, and specific values.
Never convert assistant speculation or a failed attempt into a permanent tool limitation.
Only describe a tool capability as verified when a tool result directly proves it.
Treat current tool schemas as authoritative and preserve explicitly named tools in Active Task.
Distinguish the user's request from the material it concerns. For example, translating "Always use X"
is a translation task. It establishes no preference for X. Keep questions, examples, hypotheticals,
tool output and runtime notices out of User Constraints.
Write only the summary body. Do not include any preamble."""

_SUMMARY_TARGET_RATIO = 0.20
_SUMMARY_TOKENS_CEILING = 8000
_SUMMARY_FAILURE_COOLDOWN = 600
_TAIL_TOKEN_BUDGET = 20000
_SUMMARY_INPUT_CHARS_CEILING = 60_000  # ~15k tokens of formatted turns per summary call
_MIN_SAFETY_BUDGET = 2048  # preferred reserve for schemas and estimation error
_CHARS_PER_TOKEN = 4

_FALLBACK_PREFIX = "Summary unavailable. "
_EARLIER_SUMMARY_HEADING = "## Earlier Summary (carried forward unchanged)"
_SPLIT_TURN_HEADING = "## Split Turn Context"
_SPLIT_TURN_SEPARATOR = f"\n\n---\n\n{_SPLIT_TURN_HEADING}\n"


def _summary_sections(text: str) -> Iterator[tuple[str, str]]:
    """Split at level-two headings, preserving the exact text of each section."""
    heading = ""
    lines: list[str] = []
    for line in text.splitlines(keepends=True):
        if line.startswith("## "):
            yield heading, "".join(lines)
            heading, lines = line, []
        else:
            lines.append(line)
    yield heading, "".join(lines)


def _summary_text(response: dict) -> str | None:
    """A partial answer or a tool call cannot stand in for the discarded messages."""
    # Some adapters return text alone. Respect any explicit completion signal.
    # OpenAI-compatible clients may normalize an omitted field to an empty string.
    reasons = (str(response.get(field) or "").strip().lower() for field in ("finish_reason", "stop_reason"))
    text = response.get("content")
    if (any(reason not in {"", "stop", "end_turn", "stop_sequence", "completed"} for reason in reasons)
            or response.get("tool_calls") or response.get("calls") or response.get("tool_call_state") == "incomplete"
            or not isinstance(text, str)):
        return None
    return text.strip()


def _model_summary(text: str) -> str | None:
    """Old sessions can contain runtime-authored blocks. Never accept an echo as a new summary."""
    sections = [
        (heading, body) for heading, body in _summary_sections(text.strip())
        if heading.rstrip() != "## Protected Context" and not heading.startswith("## Protected Context (")
    ]
    if not any(body.strip() for _, body in sections):
        return None
    return "".join(heading + body for heading, body in sections).strip()


def _separate_turn_prefix(body: str) -> tuple[str, str | None]:
    """Read the last split section, including older summaries that lost its separator."""
    lines = body.splitlines(keepends=True)
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].rstrip("\r\n") != _SPLIT_TURN_HEADING:
            continue
        old = "".join(lines[index + 1:]).strip()
        if old:
            before = "".join(lines[:index]).rstrip()
            if before.rpartition("\n")[2] == "---":
                before = before[:-3].rstrip()
            return before, old
        break
    return body, None


def _cap_live_state(text: str, limit: int) -> str:
    """Keep the request and the newest whole tool lines that fit alongside the omission count."""
    if len(text) <= limit:
        return text
    request, *tool_lines = text.split("\n")
    size = len(request)
    omitted = len(tool_lines)
    marker = "  [… {} earlier tool line(s) omitted here]"
    for line in reversed(tool_lines):
        size += 1 + len(line)
        if size + 1 + len(marker.format(omitted - 1)) > limit:
            break
        omitted -= 1
    return "\n".join([request, marker.format(omitted), *tool_lines[omitted:]])


def _safety_budget_tokens(window: int) -> int:
    return min(window // 4, max(_MIN_SAFETY_BUDGET, window // 16))


def _head_tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail_start = len(text) - (limit - head)
    return f"{text[:head]} [… {len(text) - limit} chars omitted …] {text[tail_start:]}"


def _format_call_arguments(arguments: Any) -> str:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            pass  # Malformed or excessively nested JSON still gives the summarizer a useful preview.
    if isinstance(arguments, (dict, list)):
        arguments = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
    text = " ".join(str(arguments).split())
    return text[:300] + "…" if len(text) > 300 else text


class _Plan(NamedTuple):
    """Which compaction-input messages a compaction summarizes and which it keeps."""
    start: int
    end: int
    split: int | None
    turns: list[dict]
    turn_prefix: list[dict]
    existing_summary: str | None
    summary_budget: int
    summary_input_chars: int
    summary_input_tokens: int | None


def from_conversation(prompt_tokens: Any = None, cached_tokens: Any = None) -> dict[str, Any]:
    """The report on a summary asked for after the conversation itself, with the counts that are known."""
    counts = {"prompt_tokens": prompt_tokens, "cached_tokens": cached_tokens}
    return {"source": "conversation", **{name: count for name, count in counts.items()
                                         if isinstance(count, int) and not isinstance(count, bool) and count >= 0}}


@dataclass(frozen=True)
class PreparedCompaction:
    """A summary of a conversation's older part, written ahead of time and not applied yet.

    ``summary`` replaces compaction-input messages ``start`` to ``end`` of the ``size`` the
    plan was made on; ``carried`` is what later summaries build on once it is applied.
    ``report`` is what the compaction says of the summary then. ``split`` is the request of a
    turn that ``end`` falls inside: it is kept in front of what stays of its work.
    """
    summary: str
    carried: str
    start: int
    end: int
    size: int
    report: dict[str, Any] = field(default_factory=from_conversation)
    split: int | None = None

    def __post_init__(self) -> None:
        # Older versions could save an empty checkpoint. Session restore discards invalid drafts.
        if _model_summary(self.summary.removeprefix(SUMMARY_PREFIX)) is None:
            raise ValueError("Idle checkpoint has no summary content")


class ContextCompressor:
    def __init__(self, llm: LLMClient, tail_token_budget: int = _TAIL_TOKEN_BUDGET,
                 summary_max_tokens: int = _SUMMARY_TOKENS_CEILING,
                 hooks=None):
        self.llm = llm
        self.tail_token_budget = tail_token_budget
        self.summary_max_tokens = summary_max_tokens
        self.compression_count = 0
        self._previous_summary: str | None = None
        self._failure_cooldown_until: float = 0.0
        # How the last ``compress`` came by its summary, for the compaction report. ``source``: "conversation" (asked
        # for after the conversation itself), "excerpt" (from a transcript of parts of it, for the ``reason`` given)
        # or "none" (none was written; the messages just went).
        self.summary_report: dict[str, Any] = {}
        self.hooks = hooks

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def reset(self):
        """Clear per-session state (called on /new or /reset)."""
        self.compression_count = 0
        self._previous_summary = None
        self._failure_cooldown_until = 0.0

    async def compress(self, messages: list[dict], max_prompt_tokens: int,
                       force: bool = False, *, preserve_on_failure: bool = False,
                       replay: dict | None = None,
                       fallback_fits: Callable[[list[dict]], bool] | None = None) -> list[dict]:
        """Compress messages by summarizing middle turns. Returns new message list.

        ``replay`` is the conversation's last sent request extended to now
        (``AgentContext.summary_replay``); the summary is asked for after it, so the
        provider's cached prefix covers most of the summary request.
        When the model could not summarize, ``fallback_fits`` checks the proposed
        truncation before it can replace any history or publish a compaction.
        """
        if force:
            self._failure_cooldown_until = 0.0

        self.summary_report = {}
        source_messages = self._without_recaps(messages)
        plan = self._plan(source_messages, max_prompt_tokens)
        if plan is None:
            return messages
        if plan.existing_summary and not self._previous_summary:
            self._previous_summary = plan.existing_summary
        compress_start, compress_end, split_turn_start = plan.start, plan.end, plan.split
        turns, turn_prefix = plan.turns, plan.turn_prefix
        summary_budget, summary_input_chars = plan.summary_budget, plan.summary_input_chars
        summary_input_tokens = plan.summary_input_tokens
        trigger = "manual" if force else "auto"
        self._dispatch_pre_compact(source_messages, plan, trigger)

        # Publish the new summary only after both the history and any split turn succeed.
        body = self._previous_summary or "No prior history."
        whole = False
        if turns or (turn_prefix and replay is not None):
            written = await self._generate_summary(
                turns, max_tokens=summary_budget, max_input_chars=summary_input_chars,
                max_input_tokens=summary_input_tokens, replay=replay, inside_turn=bool(turn_prefix),
            )
            # Asked for after the conversation itself, one summary covers the start of a split turn too.
            whole = self.summary_report.get("source") == "conversation"
            if turns or whole:
                body = written
        earlier = body if turns and body else self._previous_summary
        if body and turn_prefix and not whole:
            old = None
            if not turns and self._previous_summary:
                body, old = _separate_turn_prefix(body)
            prefix_summary = await self._generate_turn_prefix_summary(
                turn_prefix,
                max_tokens=max(64, summary_budget // 2),
                max_input_chars=max(256, summary_input_chars // 2),
                max_input_tokens=None if summary_input_tokens is None else summary_input_tokens // 2,
                old=old,
            )
            body = body + _SPLIT_TURN_SEPARATOR + prefix_summary if prefix_summary else None
            if not self.summary_report:
                # No summary of the conversation itself was asked for: there was no request to repeat,
                # or a summary failed a moment ago.
                self.summary_report = {"source": "excerpt", "reason": "changed" if replay is None else "failed"}
        fallback = not body
        if not body:
            if not force or preserve_on_failure:
                self.summary_report = {"source": "none", "reason": "failed"}
                logger.info("Summary unavailable; preserving history")
                return messages
            n_dropped = compress_end - compress_start
            parts = [
                f"{_FALLBACK_PREFIX}{n_dropped} message(s) were removed "
                f"to free context space. Continue based on recent messages below.",
            ]
            state = self._extract_active_task_state([*turns, *turn_prefix])
            if state:
                parts.append("Last request and tool state in removed messages:\n"
                             + _cap_live_state(state, _SUMMARY_LIVE_STATE_MAX_CHARS))
            if earlier and earlier.startswith(_FALLBACK_PREFIX):
                # Only the carried summary outlives a fallback's own task state.
                _, _, earlier = earlier.partition(f"\n{_EARLIER_SUMMARY_HEADING}\n")
            if earlier:
                parts.append(f"{_EARLIER_SUMMARY_HEADING}\n{earlier}")
            body = "\n\n".join(parts)
            self.summary_report = {"source": "none"}

        summary = f"{SUMMARY_PREFIX}\n{body}"
        compressed = self._assemble(
            source_messages, compress_start, compress_end, split_turn_start, summary,
            max_prompt_tokens=max_prompt_tokens, trigger=trigger, carried=body,
            fallback_fits=fallback_fits if fallback else None,
        )
        return messages if compressed is None else compressed

    def planned_gain(self, messages: list[dict], max_prompt_tokens: int) -> int:
        """About how many tokens a compaction of ``messages`` would take off, from its plan alone.

        What the summary would stand in for (the older turns, and the earlier work of a current
        turn too long to keep whole, whose request stays), less what the summaries may take; 0 when
        there is nothing to summarize. No summary is written.
        """
        plan = self._plan(self._without_recaps(messages), max_prompt_tokens)
        if plan is None:
            return 0
        replaced = [*plan.turns, *plan.turn_prefix[1:]]
        if not replaced:
            return 0
        estimate = getattr(self.llm, "estimate_tokens", None)
        try:
            size = int(estimate(replaced)) if estimate is not None else sum(map(estimate_value_tokens, replaced))
        except Exception:
            size = sum(map(estimate_value_tokens, replaced))
        summaries = plan.summary_budget + (plan.summary_budget // 2 if plan.turn_prefix else 0)
        return max(0, size - summaries)

    async def prepare(self, messages: list[dict], max_prompt_tokens: int, replay: dict) -> PreparedCompaction | None:
        """Write now the summary a compaction of ``messages`` would write, without applying it.

        Only from ``replay`` (the conversation's last request repeated, read from the provider's
        cache): a transcript would be read whole at the full price, which is what writing it ahead
        is meant to save. Nothing of this compressor changes until ``apply_prepared``. None when
        there is nothing to summarize or the replay is not used; the log says which.
        """
        if time.monotonic() < self._failure_cooldown_until:
            logger.info("Idle summary not written: a summary failed less than %d s ago", _SUMMARY_FAILURE_COOLDOWN)
            return None
        source_messages = self._without_recaps(messages)
        plan = self._plan(source_messages, max_prompt_tokens)
        if plan is None or not (plan.turns or plan.turn_prefix):
            logger.info("Idle summary not written: nothing to summarize before the part kept word for word")
            return None
        draft = ContextCompressor(self.llm, self.tail_token_budget, self.summary_max_tokens)
        draft._previous_summary = self._previous_summary or plan.existing_summary
        body = await draft._generate_summary(plan.turns, max_tokens=plan.summary_budget,
                                             max_input_chars=plan.summary_input_chars,
                                             replay=replay, replay_only=True, inside_turn=plan.split is not None)
        if not body:
            return None
        return PreparedCompaction(f"{SUMMARY_PREFIX}\n{body}", body, plan.start, plan.end, len(source_messages),
                                  draft.summary_report, plan.split)

    def apply_prepared(self, prepared: PreparedCompaction, messages: list[dict],
                       max_prompt_tokens: int) -> list[dict] | None:
        """The compacted ``messages``: the prepared summary in place of the part it summarized.

        ``messages`` must begin with the messages the summary was prepared on; what came after
        them is kept as it is. None when there are fewer of them.
        """
        source_messages = self._without_recaps(messages)
        if len(source_messages) < prepared.size or self._protect_head_size(source_messages) != prepared.start:
            return None
        split = prepared.split
        plan = _Plan(prepared.start, prepared.end, split,
                     source_messages[prepared.start:prepared.end if split is None else split],
                     [] if split is None else source_messages[split:prepared.end], None, 0, 0, None)
        self._dispatch_pre_compact(source_messages, plan, "idle")
        self._failure_cooldown_until = 0.0
        return self._assemble(source_messages, prepared.start, prepared.end, split, prepared.summary,
                              max_prompt_tokens=max_prompt_tokens, trigger="idle", carried=prepared.carried)

    def _without_recaps(self, messages: list[dict]) -> list[dict]:
        # A recap is a request-local attention aid, not durable conversation
        # history. Remove a previous recap before recompressing so forced retry
        # paths cannot accumulate duplicate synthetic user turns.
        return [message for message in messages if not self._is_compression_recap(message)]

    def _plan(self, source_messages: list[dict], max_prompt_tokens: int) -> _Plan | None:
        """Phase 1: the boundaries, or None when nothing before the active user turn can go."""
        n = len(source_messages)
        head_size = self._protect_head_size(source_messages)
        if n <= head_size + 2:
            return None
        compress_start = head_size
        head_tokens = self._estimate_head_tokens(source_messages[:compress_start])
        tail_budget = self._tail_budget_tokens(max_prompt_tokens, head_tokens)
        compress_end, split_turn_start = self._find_tail_plan(
            source_messages, compress_start, tail_budget,
        )
        if compress_start >= compress_end:
            # There is no safely compressible history before the active user
            # turn. Never swallow the current request merely to satisfy a
            # message/token target.
            return None

        # Detect iterative update
        history_end = split_turn_start if split_turn_start is not None else compress_end
        summary_idx, summary_body = self._find_existing_summary(
            source_messages, 0, history_end
        )
        if summary_idx is not None:
            turns = source_messages[max(compress_start, summary_idx + 1):history_end]
        else:
            turns = source_messages[compress_start:history_end]
        turn_prefix = (
            source_messages[split_turn_start:compress_end]
            if split_turn_start is not None else []
        )
        return _Plan(compress_start, compress_end, split_turn_start, turns, turn_prefix,
                     summary_body if summary_idx is not None else None,
                     self._summary_output_budget(max_prompt_tokens),
                     self._summary_input_chars_budget(max_prompt_tokens),
                     max_prompt_tokens // 2 if max_prompt_tokens > 0 else None)

    def _dispatch_pre_compact(self, source_messages: list[dict], plan: _Plan, trigger: str) -> None:
        n = len(source_messages)
        logger.info("Compressing turns %d-%d (%d turns), protecting %d head + %d tail",
                     plan.start + 1, plan.end, len(plan.turns),
                     plan.start, n - plan.end)
        if self.hooks is not None:
            self.hooks.dispatch_pre_compact({
                "trigger": trigger,
                "messages_before": n,
                "compress_start": plan.start,
                "compress_end": plan.end,
                "turns": len(plan.turns),
            })

    def _assemble(self, source_messages: list[dict], compress_start: int, compress_end: int,
                  split_turn_start: int | None, summary: str, *, max_prompt_tokens: int,
                  trigger: str, carried: str,
                  fallback_fits: Callable[[list[dict]], bool] | None = None) -> list[dict] | None:
        """Phases 3 and 4: the summary in place of the summarized messages, then cleanup."""
        n = len(source_messages)
        compressed = [msg.copy() for msg in source_messages[:compress_start]]

        summary_role = self._choose_summary_role(
            str(source_messages[compress_start - 1].get("role") or "user") if compress_start > 0 else "user",
            str(source_messages[compress_end].get("role") or "user") if compress_end < n else "user",
        )
        compressed.append({"role": summary_role, "content": summary})

        # A split-turn summary is an aid for the work already performed in
        # the active turn. Keep the user's original request as an authoritative
        # message instead of asking the summary to stand in for it.
        if split_turn_start is not None:
            compressed.append(source_messages[split_turn_start].copy())

        for i in range(compress_end, n):
            compressed.append(source_messages[i].copy())

        # Truncation edits nested function arguments. A rejected fallback
        # must leave the original calls untouched, including those in the tail.
        if fallback_fits is not None:
            compressed = copy.deepcopy(compressed)
        compressed = self._truncate_tool_args(compressed)
        compressed = self._sanitize_tool_pairs(compressed)

        room = None
        if max_prompt_tokens > 0:
            room = max_prompt_tokens - _safety_budget_tokens(max_prompt_tokens) - estimate_value_tokens(compressed)
        recap = self._build_compression_recap(
            summary,
            compressed[compress_start + 1:],
            max_prompt_tokens=max_prompt_tokens,
            room=room,
        )
        if recap:
            compressed.append(recap)

        if fallback_fits is not None and not fallback_fits(compressed):
            logger.info("Truncation would not recover the request budget; preserving history")
            self.summary_report = {}
            return None
        self._previous_summary = carried
        self.compression_count += 1
        if self.hooks is not None:
            self.hooks.dispatch_post_compact({
                "trigger": trigger,
                "messages_before": n,
                "messages_after": len(compressed),
                "compression_count": self.compression_count,
                "summary_chars": len(summary),
            })
        logger.info("Compression #%d: %d -> %d messages", self.compression_count, n, len(compressed))
        return compressed

    @staticmethod
    def _is_compression_recap(message: dict) -> bool:
        if str(message.get("provenance") or "").strip().lower() == _RECAP_PROVENANCE:
            return True
        content = message.get("content", "")
        return isinstance(content, str) and content.lstrip().startswith(
            COMPRESSION_RECAP_PREFIX
        )

    @classmethod
    def _build_compression_recap(
        cls,
        summary: str,
        preserved_tail: list[dict],
        *,
        max_prompt_tokens: int,
        room: int | None = None,
    ) -> dict | None:
        """Create one bounded tail observation after successful compaction.

        The latest real user request and its live tool chain are derived only
        from the preserved tail. Only the main checkpoint supplies historical
        sections. Tool excerpts in a fallback can themselves contain headings.
        """
        live_state = _cap_live_state(cls._extract_active_task_state(preserved_tail), _RECAP_LIVE_STATE_MAX_CHARS)
        sections: list[str] = []
        if live_state:
            sections.append(f"## Current Request and Live State\n{live_state}")
        checkpoint = summary.removeprefix(SUMMARY_PREFIX).lstrip()
        if checkpoint.startswith(_FALLBACK_PREFIX):
            checkpoint = checkpoint.partition(f"\n{_EARLIER_SUMMARY_HEADING}\n")[2]
        checkpoint = checkpoint.partition(_SPLIT_TURN_SEPARATOR)[0]
        fields = {heading.strip(): body.strip() for heading, body in _summary_sections(checkpoint)}
        for title in _RECAP_SECTIONS:
            heading = f"## {title}"
            body = fields.get(heading, "")
            if body and body.lower() not in {"none", "none.", "n/a", "n/a."}:
                sections.append(f"{heading}\n{body[:_RECAP_SECTION_MAX_CHARS].rstrip()}")
        if not sections:
            return None
        body = "\n\n".join(sections)
        wrapper_overhead = len(
            COMPRESSION_RECAP_PREFIX
            + _RECAP_INTRO
            + COMPRESSION_RECAP_SUFFIX
        ) + 5
        total_budget = _RECAP_TOTAL_MAX_CHARS
        if max_prompt_tokens > 0:
            total_budget = min(total_budget, max_prompt_tokens)
        body_budget = total_budget - wrapper_overhead
        if body_budget < _RECAP_MIN_BODY_CHARS:
            return None
        body = body[:body_budget]
        while True:
            recap = {
                "role": "user",
                "content": f"{COMPRESSION_RECAP_PREFIX}\n{_RECAP_INTRO}\n\n{body}\n{COMPRESSION_RECAP_SUFFIX}",
                "provenance": _RECAP_PROVENANCE,
                "metadata": {"synthetic": True, "kind": "compression_recap"},
            }
            excess = 0 if room is None else estimate_value_tokens(recap) - room
            if excess <= 0:
                return recap
            # Each removed character saves at most two estimated tokens (text and punctuation).
            # Skip only lengths that cannot fit: a shortened base64 run can cost more tokens.
            keep = len(body) - (excess + 1) // 2
            if keep < _RECAP_MIN_BODY_CHARS:
                return None
            body = body[:keep]

    # ------------------------------------------------------------------
    # Boundary helpers
    # ------------------------------------------------------------------

    def _protect_head_size(self, messages: list[dict]) -> int:
        return 1 if messages and messages[0].get("role") == "system" else 0

    @staticmethod
    def _estimate_head_tokens(head: list[dict]) -> int:
        """Token estimate of the protected head (usually just the system prompt)."""
        return sum(estimate_value_tokens(msg) for msg in head)

    def _tail_budget_tokens(self, max_prompt_tokens: int, head_tokens: int) -> int:
        """Derive the tail budget from the real prompt budget, not a fixed constant.

        Keeps the configured ``tail_token_budget`` as the upper bound, but
        shrinks the tail when the model window cannot hold
        head + summary + tail + tool-schema overhead. Without this, compaction
        on small-window models still exceeds ``max_prompt_tokens`` after
        compression and the runner ends in a hard prompt-stop (react.py).
        """
        if max_prompt_tokens <= 0:
            return self.tail_token_budget
        # Reserve model-window space for the generated summary plus tool schema
        # and estimation error.  The reserve itself must fit tiny windows.
        safety = _safety_budget_tokens(max_prompt_tokens)
        available = (
            max_prompt_tokens
            - head_tokens
            - self._summary_output_budget(max_prompt_tokens)
            - safety
        )
        # A zero history-tail budget is valid: _find_tail_cut still preserves
        # the latest user turn and its active tool chain.  Enforcing a 2K floor
        # here made the allocation mathematically exceed 1K prompt windows.
        return int(max(0, min(self.tail_token_budget, available)))

    def _summary_output_budget(self, max_prompt_tokens: int) -> int:
        """Bound summary output to a fraction of the active prompt budget."""
        if max_prompt_tokens <= 0:
            return self.summary_max_tokens
        proportional = max(1, int(max_prompt_tokens * _SUMMARY_TARGET_RATIO))
        return min(self.summary_max_tokens, proportional)

    @staticmethod
    def _summary_input_chars_budget(max_prompt_tokens: int) -> int:
        """Leave roughly half the prompt budget for template/protection overhead."""
        if max_prompt_tokens <= 0:
            return _SUMMARY_INPUT_CHARS_CEILING
        proportional = max_prompt_tokens * _CHARS_PER_TOKEN // 2
        return min(_SUMMARY_INPUT_CHARS_CEILING, proportional)

    def _find_tail_cut(self, messages: list[dict], start: int,
                       tail_budget_tokens: int | None = None) -> int:
        """Find tail start without ever compacting the active user turn."""
        cut, split_turn_start = self._find_tail_plan(messages, start, tail_budget_tokens)
        return split_turn_start if split_turn_start is not None else cut

    def _find_tail_plan(
        self,
        messages: list[dict],
        start: int,
        tail_budget_tokens: int | None = None,
    ) -> tuple[int, int | None]:
        """Return the retained-tail boundary and an optional split-turn start.

        A huge active turn may be split only at a complete message/tool group.
        Its early work is summarized and its user request is kept, so both the
        request and what follows the cut count against the budget. Sizes are
        estimated tokens, not characters: one character of Chinese is about a
        token, and it takes about four of English.
        """
        budget = tail_budget_tokens if tail_budget_tokens is not None else self.tail_token_budget
        accumulated = 0
        latest_user = next(
            (i for i in range(len(messages) - 1, start - 1, -1)
             if starts_compaction_turn(messages[i])),
            start,
        )
        request = estimate_value_tokens(messages[latest_user])
        for i in range(len(messages) - 1, start - 1, -1):
            accumulated += estimate_value_tokens(messages[i])
            if i > start and accumulated + (request if i > latest_user else 0) >= budget:
                aligned = self._align_tail_boundary(messages, i)
                if aligned > latest_user + 1:
                    return aligned, latest_user
                # Nothing of the latest turn but its request comes before the cut.
                return min(aligned, latest_user), None
        # Even when the configured tail budget can hold everything, a forced
        # or message-count compaction may still be needed. Compact only the
        # history before the latest user request.
        return latest_user, None

    def _align_tail_boundary(self, messages: list[dict], idx: int) -> int:
        """Walk backward to avoid splitting a tool_call/result group."""
        if idx <= 0 or idx >= len(messages):
            return idx
        check = idx - 1
        while check >= 0 and messages[check].get("role") == "tool":
            check -= 1
        if check >= 0 and messages[check].get("role") == "assistant" and messages[check].get("tool_calls"):
            return check
        return idx

    # ------------------------------------------------------------------
    # Active task extraction
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_active_task_state(turns: list[dict]) -> str:
        """Anchor the tool chain at the latest initiating request, even a one-character reply."""
        for last_user_idx in range(len(turns) - 1, -1, -1):
            message = turns[last_user_idx]
            if starts_compaction_turn(message):
                break
        else:
            return ""

        content = message.get("content") or ""
        if isinstance(content, list):
            content = " ".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
        request = " ".join(str(content).split())[:300]
        source = str(message.get("provenance") or "")
        label = f"Current task ({source})" if source in RUNTIME_TURN_STARTS else "User request"
        parts = [label + ": " + (request or "[no text]")]

        # Collect tool results after the user request
        for msg in turns[last_user_idx + 1:]:
            role = msg.get("role", "")
            if role == "tool":
                tool_name = msg.get("name", msg.get("tool_name", "tool"))
                tool_content = str(msg.get("content", ""))[:200]
                parts.append(f"  [{tool_name}] {tool_content}")
            elif role == "user" and msg.get("provenance") in PERSON_WITHIN_TURN:
                parts.append("  [user added] " + " ".join(str(msg.get("content") or "").split())[:300])
            elif role == "assistant" and msg.get("tool_calls"):
                tc_names = ", ".join(
                    tc.get("function", {}).get("name", "?") for tc in msg["tool_calls"]
                )
                parts.append(f"  [called] {tc_names}")

        return "\n".join(parts)

    # ------------------------------------------------------------------
    # Summary generation
    # ------------------------------------------------------------------

    async def _generate_summary(
        self,
        turns: list[dict],
        *,
        max_tokens: int | None = None,
        max_input_chars: int | None = None,
        max_input_tokens: int | None = None,
        replay: dict | None = None,
        replay_only: bool = False,
        inside_turn: bool = False,
    ) -> str | None:
        """The summary of ``turns``, asked for after the conversation itself when ``replay`` can be used.

        With ``inside_turn`` the part being replaced ends inside the latest turn: a summary written
        from the replay covers the start of that turn too, one from a transcript only ``turns``.
        """
        # Check cooldown
        if time.monotonic() < self._failure_cooldown_until:
            return None

        output_tokens = self.summary_max_tokens if max_tokens is None else max_tokens
        self.summary_report = {"source": "excerpt", "reason": "changed"}
        if replay is not None:
            summary = await self._summary_from_replay(replay, output_tokens, replay_only=replay_only,
                                                      inside_turn=inside_turn)
            if summary is not None:
                return _model_summary(summary)
        if replay_only or not turns:
            return None

        # The transcript may omit the start of a long tool chain. Include its request
        # as historical context, never as an instruction overriding the retained tail.
        content = self._format_turns_for_summary(turns, max_chars=max_input_chars, max_tokens=max_input_tokens)
        state = _cap_live_state(self._extract_active_task_state(turns), _SUMMARY_LIVE_STATE_MAX_CHARS)
        prompt = "Create a structured checkpoint summary for continuity.\n\n"
        if self._previous_summary:
            prompt = (
                "Update the previous checkpoint with the new turns. Carry forward only information "
                "that is still relevant and move answered questions to Resolved Questions.\n\n"
                f"PREVIOUS SUMMARY:\n{self._previous_summary}\n\n"
            )
        prompt += f"TURNS TO SUMMARIZE:\n{content}\n\n"
        if state:
            prompt += f"Last request and tool state in this excerpt:\n{state}\n\n"
        prompt += f"Newer turns are retained separately and take precedence. Use this exact structure:\n\n{_TEMPLATE}"
        try:
            response = await self.llm.chat_limited(
                [{"role": "user", "content": prompt}],
                max_tokens=output_tokens,
                temperature=0.1,
                disable_thinking=True,
            )
            return _model_summary(_summary_text(response) or "")
        except Exception as e:
            logger.warning("Summary generation failed: %s", e)
            self._failure_cooldown_until = time.monotonic() + _SUMMARY_FAILURE_COOLDOWN
            return None

    async def _summary_from_replay(self, replay: dict, max_tokens: int, *,
                                   replay_only: bool = False, inside_turn: bool = False) -> str | None:
        """Ask for the summary right after the conversation itself, as last sent.

        The request repeats the last request byte for byte (system, tools, history),
        adds what came after it, and ends with the checkpoint instruction, so the
        provider bills the repeated part at its cached rate and the model reads the
        original messages rather than a transcript. None when the request would not
        fit the replay's ``limit``, the call fails, or the model answers with a tool call;
        the caller then summarizes from a transcript as before, or, with ``replay_only``
        (an idle summary), not at all, and says why in a warning.

        A replay that carries ``sent_tokens`` is sized from it: what the provider reported
        for the repeated request (its tool definitions included, which an estimate
        calibrated on such reports already counts), plus an estimate of the messages from
        ``sent_count`` on. Otherwise the messages and the tools are estimated.
        """
        def not_used(why: str, reason: str, *args: Any) -> None:
            self.summary_report = {"source": "excerpt", "reason": why}
            if replay_only:
                logger.warning("Idle summary not written: " + reason, *args)
            else:
                logger.info(reason + "; using a transcript", *args)

        carry = (
            "The conversation contains an earlier checkpoint summary: carry forward everything in "
            "it that is still relevant, add what happened since, and move answered questions to "
            "Resolved Questions. "
            if self._previous_summary else ""
        )
        started = (
            "That part includes the earlier work on the latest user request: record what was done and "
            "found for it, with the exact values the rest of the work needs. The request itself stays. "
            if inside_turn else ""
        )
        instruction = (
            "[Context checkpoint request from the runtime, not from the user]\n"
            "The older part of the conversation above is about to be replaced by a checkpoint "
            "summary that you write now; the most recent messages stay as they are. Do not call "
            "any tool and do not continue the task: reply with the summary only. "
            f"{started}{carry}Preserve enough detail for continuity. CRITICAL: '## Active Task' must "
            "reflect the most recent unfulfilled request.\n\n"
            f"Use this exact structure:\n\n{_TEMPLATE}"
        )
        messages = [*replay.get("messages", []), {"role": "user", "content": instruction}]
        tools = list(replay.get("tools") or [])
        limit = int(replay.get("limit") or 0)
        estimate = getattr(self.llm, "estimate_tokens", None)
        if estimate is None or limit <= 0:
            not_used("size", "the request's size cannot be checked")
            return None
        sent_tokens, sent_count = replay.get("sent_tokens"), replay.get("sent_count")
        try:
            if (isinstance(sent_tokens, int) and not isinstance(sent_tokens, bool) and sent_tokens > 0
                    and isinstance(sent_count, int) and 0 <= sent_count <= len(messages)):
                needed = sent_tokens + int(estimate(messages[sent_count:]))
            else:
                needed = int(estimate(messages)) + estimate_value_tokens(tools)
        except Exception:
            not_used("size", "the request's size could not be estimated")
            return None
        if needed > limit:
            not_used(str(replay.get("limited_by") or "window"),
                     "the summary request would not fit replayed (%d > %d tokens)", needed, limit)
            return None
        try:
            # Thinking stays as the conversation has it: switching it off renders the whole
            # prompt differently for DeepSeek, and nothing of the prefix is then cached.
            response = await self.llm.chat_limited(
                messages,
                tools or None,
                max_tokens=max_tokens,
                temperature=0.1,
            )
        except Exception as exc:
            not_used("failed", "the replayed summary request failed (%s)", exc)
            return None
        if response.get("tool_calls"):
            not_used("tool_call", "the replayed summary request was answered with a tool call")
            return None
        text = _summary_text(response)
        if text is None:
            not_used("failed", "the replayed summary request did not complete")
            return None
        usage = response.get("usage") or {}
        logger.info(
            "Summary replayed the last request: %s prompt tokens, %s from cache",
            usage.get("prompt_tokens", "?"), usage.get("prompt_cache_hit_tokens", "?"),
        )
        if not text:
            not_used("empty", "the replayed summary request was answered with nothing")
            return None
        self.summary_report = from_conversation(usage.get("prompt_tokens"), usage.get("prompt_cache_hit_tokens"))
        return text

    async def _generate_turn_prefix_summary(
        self,
        turns: list[dict],
        *,
        max_tokens: int,
        max_input_chars: int,
        max_input_tokens: int | None = None,
        old: str | None = None,
    ) -> str | None:
        """Summarize only the discarded prefix of an oversized active turn, from a transcript."""
        content = self._format_turns_for_summary(turns, max_chars=max_input_chars, max_tokens=max_input_tokens)
        merge_instruction = (
            "An earlier compaction already summarized the start of this turn; that summary comes first "
            "and the messages continue from where it ends. Write one summary that covers both and replaces it. "
            if old else ""
        )
        earlier = f"EARLIER SUMMARY OF THIS TURN:\n{old}\n\n" if old else ""
        prompt = (
            "The following messages are the PREFIX of one active turn whose recent suffix "
            f"will remain verbatim. {merge_instruction}Summarize only what the suffix needs to continue. Do not "
            "answer the request or invent tool outcomes. Use exactly these headings:\n\n"
            "## Original Request\n## Early Progress\n## Context for Retained Suffix\n\n"
            f"{earlier}TURN PREFIX:\n{content}"
        )
        try:
            response = await self.llm.chat_limited(
                [{"role": "user", "content": prompt}],
                max_tokens=max_tokens,
                temperature=0.1,
                disable_thinking=True,
            )
            return _model_summary(_summary_text(response) or "")
        except Exception as exc:
            logger.warning("Split-turn prefix summarization failed: %s", exc)
            self._failure_cooldown_until = time.monotonic() + _SUMMARY_FAILURE_COOLDOWN
            return None

    def _format_turns_for_summary(
        self,
        turns: list[dict],
        *,
        max_chars: int | None = None,
        max_tokens: int | None = None,
    ) -> str:
        lines = []
        for msg in turns:
            role = msg.get("role", "?")
            content = msg.get("content", "")
            if isinstance(content, list):
                content = " ".join(
                    p.get("text", "") if isinstance(p, dict) else str(p) for p in content
                )
            content = str(content).strip() if content else ""

            if role == "tool":
                header = TOOL_RESULT_HEADER.match(content)
                if header:
                    name, status = header.group("name", "status")
                    if header["upstream"]:
                        status += header["upstream"]
                    approval = f" [Approval source: {header['sources']}]" if header["sources"] else ""
                    body = content[header.end():].strip()
                    limit = 400 if status == "success" else 1_200
                    lines.append(f"[tool] {name} ({status}){approval}: " + _head_tail(body, limit))
                else:
                    name = msg.get("name") or msg.get("tool_name") or "tool"
                    lines.append(f"[tool] {name}: " + _head_tail(content, 400))
            elif role == "assistant":
                if content:
                    lines.append("[assistant] " + _head_tail(content, 600))
                for call in msg.get("tool_calls") or []:
                    function = call.get("function") or {}
                    name = function.get("name") or call.get("name") or "?"
                    arguments = function.get("arguments", call.get("arguments", ""))
                    lines.append(f"[assistant] called: {name} {_format_call_arguments(arguments)}")
            else:
                if _is_synthetic_user_turn(msg) and msg.get("provenance") not in PERSON_WITHIN_TURN:
                    source = msg.get("provenance")
                    role = f"runtime task ({source})" if source in RUNTIME_TURN_STARTS else "runtime"
                lines.append(f"[{role}] " + _head_tail(content, 800))
        char_budget = _SUMMARY_INPUT_CHARS_CEILING if max_chars is None else max(0, max_chars)
        text = "\n".join(lines)
        token_budget = float("inf") if max_tokens is None else max(0, max_tokens)
        if len(text) <= char_budget and (max_tokens is None or estimate_value_tokens(text) <= token_budget):
            return text
        # Cap the summary prompt itself: an unbounded turn list can overflow
        # the model window before summarization even starts (the LLM then
        # errors, enters cooldown, and history is dropped without a summary).
        # Keep the newest lines — they are most relevant to the active task,
        # and iterative compaction already carries older history in the
        # previous summary.
        # Characters bound the call's cost, tokens what a small window holds:
        # four characters of English to a token, but only one of Chinese.
        kept: list[str] = []
        used = tokens = 0
        for line in reversed(lines):
            cost = len(line) + 1
            line_tokens = estimate_value_tokens(line) + 1
            if used + cost > char_budget or tokens + line_tokens > token_budget:
                break
            kept.append(line)
            used += cost
            tokens += line_tokens
        kept.reverse()
        omitted = len(lines) - len(kept)
        return (
            f"[earlier {omitted} message line(s) omitted from summary input "
            f"to stay within the model window]\n"
            + "\n".join(kept)
        )

    # ------------------------------------------------------------------
    # Iterative summary detection
    # ------------------------------------------------------------------

    def _find_existing_summary(self, messages: list[dict], start: int, end: int) -> tuple:
        """Find the newest compaction summary in a range of messages."""
        for i in range(end - 1, start - 1, -1):
            content = messages[i].get("content", "")
            text = content if isinstance(content, str) else str(content)
            if text.startswith(SUMMARY_PREFIX):
                return i, text[len(SUMMARY_PREFIX):].strip()
        return None, ""

    # ------------------------------------------------------------------
    # Role selection
    # ------------------------------------------------------------------

    @staticmethod
    def _choose_summary_role(head_role: str, tail_role: str) -> str:
        """Pick a role that avoids consecutive same-role with both neighbors."""
        if head_role in {"assistant", "tool"}:
            role = "user"
        else:
            role = "assistant"
        if role == tail_role:
            flipped = "assistant" if role == "user" else "user"
            if flipped != head_role:
                return flipped
        return role

    # ------------------------------------------------------------------
    # Tool pair sanitization
    # ------------------------------------------------------------------

    @staticmethod
    def _truncate_tool_args(messages: list[dict], max_arg_len: int = 500) -> list[dict]:
        """Truncate large tool call arguments to prevent JSON parse errors.

        If arguments are valid JSON, recursively shrink long string values
        while preserving the JSON structure.  Otherwise fall back to raw
        truncation with a placeholder.
        """
        for msg in messages:
            for tc in msg.get("tool_calls") or []:
                args = tc.get("function", {}).get("arguments", "")
                if not isinstance(args, str) or len(args) <= max_arg_len:
                    continue
                try:
                    parsed = json.loads(args)
                except (json.JSONDecodeError, TypeError):
                    tc["function"]["arguments"] = args[:max_arg_len] + "...[truncated]"
                    continue

                def _shrink(obj):
                    if isinstance(obj, str) and len(obj) > max_arg_len:
                        return obj[:max_arg_len] + "...[truncated]"
                    if isinstance(obj, dict):
                        return {k: _shrink(v) for k, v in obj.items()}
                    if isinstance(obj, list):
                        return [_shrink(v) for v in obj]
                    return obj

                tc["function"]["arguments"] = json.dumps(
                    _shrink(parsed), ensure_ascii=False,
                )
        return messages

    def _sanitize_tool_pairs(self, messages: list[dict]) -> list[dict]:
        """Fix orphaned tool_call/tool_result pairs after compression."""
        # Collect surviving call IDs
        call_ids: set = set()
        for msg in messages:
            if msg.get("role") == "assistant":
                for tc in msg.get("tool_calls") or []:
                    cid = tc.get("id")
                    if cid:
                        call_ids.add(cid)

        # Remove orphaned tool results
        result_ids: set = set()
        for msg in messages:
            if msg.get("role") == "tool":
                cid = msg.get("tool_call_id")
                if cid:
                    result_ids.add(cid)
        orphaned = result_ids - call_ids
        if orphaned:
            messages = [m for m in messages
                        if not (m.get("role") == "tool" and m.get("tool_call_id") in orphaned)]

        # Add stub results for orphaned tool calls
        missing = call_ids - {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
        if missing:
            result: list[dict] = []
            for msg in messages:
                result.append(msg)
                if msg.get("role") == "assistant":
                    for tc in msg.get("tool_calls") or []:
                        cid = tc.get("id")
                        if cid in missing:
                            result.append({
                                "role": "tool",
                                "content": "[Result from earlier conversation — see context summary above]",
                                "tool_call_id": cid,
                            })
            messages = result

        return messages
