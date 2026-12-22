"""Which conversation messages count as original evidence for a saved skill.

Retrieved history and learning or skill tools never count as new proof; only real
user turns and tool observations do. This module never executes a command or calls
a model.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json

from .learning_scope import learning_scope, scope_key

_NON_EVIDENCE = frozenset({
    "context_inspect", "context_open", "session_search",
    "session_recall", "memory", "memory_search", "memory_fetch", "activity_search",
    "activity_read", "skills_list", "skill_view", "skill_manage", "learning",
    "learning_search", "project_verifier_init", "conclave", "delegate", "skill_review_snapshot", "skill_review_apply",
    "run_code", "process_read",  # Inner tools / process_poll provide authoritative outcomes.
})


def is_evidence_tool(name: str) -> bool:
    return bool(name) and name not in _NON_EVIDENCE and not name.startswith(
        ("learning_", "session_", "activity_", "context_", "memory_")
    )


def _user_source(message: dict) -> bool:
    from .context_compressor import _is_synthetic_user_turn

    return message.get("role") == "user" and not _is_synthetic_user_turn(message)


def _tool_names(message: dict) -> dict[str, str]:
    return {str(call.get("id", "")): str((call.get("function") or {}).get("name", ""))
            for call in message.get("tool_calls") or [] if isinstance(call, dict)}


def evidence_messages(messages: list[dict]) -> list[dict]:
    """Keep original user/tool sources; never count retrieved text as new proof."""

    names: dict[str, str] = {}
    result = []
    for message in messages:
        if message.get("tool_calls"):
            names.update(_tool_names(message))
        if _user_source(message):
            result.append(message)
        elif message.get("role") == "tool":
            name = str(message.get("name") or names.get(str(message.get("tool_call_id", "")), ""))
            # Legacy transcripts have no tool name; keep them as provenance only.
            if not name or is_evidence_tool(name):
                result.append(message)
    return result


def _receipt(scope: str, message: dict) -> str:
    # Storage and disclosure metadata can be attached after add_tool.
    # Bind only the canonical source fields and their original learning scope.
    source = [message.get(key) for key in ("role", "content", "tool_call_id", "timestamp", "provenance")]
    payload = json.dumps([scope, source], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SkillEvidence:
    """Host-only proof for the three most recent excerpts, outside model history."""

    receipts: tuple[str, ...] = ()

    @classmethod
    def restore(cls, value: object) -> SkillEvidence:
        if not isinstance(value, list) or len(value) > 3 or not all(
            isinstance(item, str) and len(item) == 64 for item in value
        ):
            return cls()
        return cls(tuple(value))

    def append(self, workspace: str, messages: list[dict]) -> SkillEvidence:
        # Only live additions issue receipts. Loading, moving, editing or
        # summarizing an existing transcript must never certify its contents.
        message = messages[-1]
        if not isinstance(message.get("content"), str):
            return self
        if message["role"] == "tool":
            # Resolve the actual call even when a cached result has no dispatch.
            i = len(messages) - 2
            while i >= 0 and messages[i].get("role") == "tool":
                i -= 1
            if i < 0 or messages[i].get("role") != "assistant":
                return self
            if not is_evidence_tool(_tool_names(messages[i]).get(message["tool_call_id"], "")):
                return self
        elif not _user_source(message):
            return self
        try:
            receipt = _receipt(scope_key(learning_scope(workspace)), message)
        except (OSError, RuntimeError, ValueError):
            return self
        return SkillEvidence((*self.receipts[-2:], receipt))

    def select(self, scope: str, messages: list[dict]) -> list[dict]:
        if not self.receipts:
            return []
        recent = [m for m in evidence_messages(messages) if isinstance(m.get("content"), str)][-3:]
        return [m for m in recent if _receipt(scope, m) in self.receipts]
