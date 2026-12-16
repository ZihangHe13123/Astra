"""Read canonical branch events, retaining original evidence except for prefix undo."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
from pathlib import Path

from agent.core.msg import APPSHOT_UNTRUSTED_PREFIX
from agent.runtime.context_compressor import SUMMARY_PREFIX, _is_synthetic_user_turn
from agent.runtime.context_index.session_source import content_fingerprint
from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.session_store import SessionStore

from .common import InputError, Window, child

CLEARED = (
    "[Old tool result content cleared",
    "[Result from earlier conversation",
    "[Historical process result compacted",
    "[Completed tool step:",
)
REPLACE_MARKERS = (SUMMARY_PREFIX, "[上下文摘要]", *CLEARED, "[Compacted tool results]", "[Session recovery")
DELIVERED = {"delegate", "background_run", "peer_message", "background_completion"}
DELIVERY_PREFIX = (
    "[SYSTEM-DELIVERED SUBAGENT RESULT",
    "[Background work ended — not a new user message]",
    "[Message from another Astra session on this computer — not from the user]",
)


def body(msg: dict) -> str:
    value = msg.get("content")
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    return "\n".join(
        b["text"]
        for b in value
        if isinstance(b, dict)
        and b.get("type") == "text"
        and isinstance(b.get("text"), str)
        and not b["text"].startswith(APPSHOT_UNTRUSTED_PREFIX)
        and not (isinstance(b.get("metadata"), dict) and "source_path" in b["metadata"])
    )


def msg_key(msg: dict) -> tuple:
    return (
        msg.get("role"),
        msg.get("tool_call_id") or "",
        tuple(c.get("id") for c in msg.get("tool_calls") or [] if isinstance(c, dict)),
        content_fingerprint(body(msg)),
    )


def kind(msg: dict) -> str:
    provenance = msg.get("provenance")
    if provenance in DELIVERED or (not provenance and body(msg).lstrip().startswith(DELIVERY_PREFIX)):
        return "delivery"
    metadata = msg.get("metadata")
    if (
        "_meta" not in msg
        and not (isinstance(metadata, dict) and metadata.get("source") == "scheduled_job")
        and not _is_synthetic_user_turn(msg)
    ):
        return "owner"
    return "runtime"


def timestamp(msg: dict) -> float | None:
    ts = msg.get("timestamp")
    return float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts) else None


@dataclass
class Entry:
    seq: int
    msg: dict
    generated: bool = False
    undone: bool = False
    cleared: bool = False
    fingerprint: str = ""


@dataclass
class Turn:
    kind: str
    start: Entry
    messages: list[Entry] = field(default_factory=list)

    @property
    def ts(self):
        return timestamp(self.start.msg)


def turns(entries: list[Entry]) -> tuple[list[Turn], int]:
    result = []
    current = None
    prev = {}
    outbound = 0
    for e in entries:
        if e.generated or e.undone:
            continue
        m = e.msg
        role = m.get("role")
        if role == "user":
            source = kind(m)
            within_tool_step = prev.get("role") == "tool" or (
                prev.get("role") == "assistant" and prev.get("tool_calls")
            )
            if source == "owner" or current is None or not within_tool_step:
                current = Turn(source, e)
                result.append(current)
            current.messages.append(e)
        elif role == "assistant" and (
            current is None or (prev.get("role") == "assistant" and not prev.get("tool_calls"))
        ):
            outbound += 1
            current = None
        elif current is not None and role in ("assistant", "tool"):
            current.messages.append(e)
            if role == "assistant" and not m.get("tool_calls"):
                current = None
        prev = m
    return result, outbound


def _cleanup(old: list[tuple], new: list[dict]) -> bool:
    i = 0
    for m in new:
        if i < len(old) and msg_key(m) == old[i]:
            i += 1
        elif m.get("role") == "assistant" and "_compacted_tool_results" in m and body(m) == "[Compacted tool results]":
            continue
        elif i < len(old) and old[i][0] == m.get("role") == "tool" and body(m).startswith(CLEARED):
            i += 1
        else:
            return False
    return i == len(old)


def _common_prefix(before: list[tuple], after: list[tuple]) -> int:
    return next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), min(len(before), len(after)))


def classify(
    old: list[Entry], new: list[dict], before: list[tuple], after: list[tuple], *, prefix: int | None = None
) -> str:
    if before == after:
        return "same"
    if not new:
        return "reset"
    if prefix is None:
        prefix = _common_prefix(before, after)
    if prefix == len(new):
        return "prefix"
    if (
        prefix < len(old)
        and set(before[prefix:]).isdisjoint(after)
        and set(after[prefix:]).isdisjoint(before)
        and not any(body(m).startswith(REPLACE_MARKERS) for m in new[prefix:])
    ):
        return "prefix_append"
    remaining = Counter(before)
    fresh = []
    for k, msg in zip(after, new):
        if remaining[k]:
            remaining[k] -= 1
        else:
            fresh.append(body(msg))
    if any(t.startswith((SUMMARY_PREFIX, "[上下文摘要]")) for t in fresh):
        return "compaction"
    if _cleanup(before, new):
        return "cleanup"
    if any(t.startswith("[Session recovery: removed an incomplete") for t in fresh):
        return "recovery"
    return "other"


def empty_reading() -> dict:
    return {
        "replaces": Counter(),
        "prefix_owner_turns": Counter(),
        "other": [],
        "cleared_before_read": 0,
        "tool_archive": 0,
        "undated": 0,
        "outbound": 0,
        "branched": 0,
        "inactive_messages": 0,
    }


def base_file(store: SessionStore):
    return next((p for p in (store.snapshot_path, store.legacy_path) if p.is_file()), None)


def _base(store: SessionStore, *, digest=None):
    path = base_file(store)
    if path is None:
        return []
    raw = path.read_bytes()
    if digest is not None:
        digest.update(raw)
    return json.loads(raw.decode("utf-8")).get("messages", [])


def _inactive_count(store: SessionStore) -> int:
    count = len(_base(store))
    for _, event in store.history_records():
        if event.get("type") == "replace":
            count = len(event["messages"])
        elif event.get("type") == "message" and isinstance(event.get("message"), dict):
            idx = event.get("index", count)
            if not isinstance(idx, int) or idx >= count:
                count += 1
    return count


@dataclass
class History:
    final: list[dict]
    turns: list[Turn]
    stats: dict


class JournalReplay:
    """First observations survive compaction. Resume using message keys, not private message bodies."""

    def __init__(self, *, checkpoint=None):
        state = checkpoint or {}
        self.sequence = state.get("sequence", 0)
        self.counts = Counter(state.get("counts", {}))
        self.records: list[Entry] = []
        self.current: list[Entry] = []
        self.keys: list[tuple] = []
        self.final: list[dict] = []
        self.stats = empty_reading()
        restored = {}
        for seq, message, fingerprint in state.get("tail", []):
            e = Entry(seq, message, fingerprint=fingerprint)
            restored[seq] = e
            self.records.append(e)
        for seq, (role, call, ids, fp) in state.get("current", []):
            e = restored.get(seq) or Entry(seq, {"role": role}, generated=True)
            self.current.append(e)
            self.keys.append((role, call, tuple(ids), fp))
            self.final.append(e.msg)

    def register(self, m, *, generated=False):
        self.sequence += 1
        cleared = m.get("role") == "tool" and body(m).startswith(CLEARED)
        self.stats["cleared_before_read"] += int(cleared and not generated)
        canonical = json.dumps(
            [msg_key(m), timestamp(m), m.get("provenance"), m.get("tool_calls")], sort_keys=True, separators=(",", ":")
        )
        identity = sha256(canonical.encode()).hexdigest()
        self.counts[identity] += 1
        e = Entry(
            self.sequence, m, generated=generated, cleared=cleared, fingerprint=f"{identity}:{self.counts[identity]}"
        )
        self.records.append(e)
        return e

    def base(self, messages):
        self.current = [self.register(m) for m in messages]
        self.keys = [msg_key(m) for m in messages]
        self.final = list(messages)

    def event(self, position, event):
        typ = event.get("type")
        if typ == "tool_archive":
            self.stats["tool_archive"] += 1
        elif typ == "message":
            m, idx = event.get("message"), event.get("index", len(self.current))
            if isinstance(m, dict) and not (isinstance(idx, int) and idx < len(self.current)):
                self.current.append(self.register(m))
                self.keys.append(msg_key(m))
                self.final.append(m)
        elif typ == "replace":
            new = event["messages"]
            before, after = self.keys, [msg_key(m) for m in new]
            prefix = _common_prefix(before, after)
            category = classify(self.current, new, before, after, prefix=prefix)
            self.stats["replaces"][category] += 1
            if category in {"prefix", "prefix_append"}:
                tail = {e.seq for e in self.current[prefix:]}
                active_turns, _ = turns(self.records)
                removed = sum(t.kind == "owner" and t.start.seq in tail for t in active_turns)
                self.stats["prefix_owner_turns"][str(removed) if removed < 2 else "2+"] += 1
                for e in self.current[prefix:]:
                    e.undone = True
            if category == "other":
                self.stats["other"].append(
                    {
                        "offset": position,
                        "old_length": len(before),
                        "new_length": len(after),
                        "first_difference": prefix,
                        "old_role": before[prefix][0] if prefix < len(before) else None,
                        "new_role": after[prefix][0] if prefix < len(after) else None,
                    }
                )
            pool = defaultdict(deque)
            for k, e in zip(before, self.current):
                pool[k].append(e)
            self.current = [
                pool[k].popleft() if pool[k] else self.register(m, generated=category != "prefix_append")
                for k, m in zip(after, new)
            ]
            self.keys, self.final = after, list(new)

    def checkpoint(self, summarize):
        history, _ = turns(self.records)
        tail = []
        if history:
            last = history[-1]
            end = last.messages[-1].msg
            if end["role"] != "assistant" or end.get("tool_calls"):
                # Preserve disclosure classes for a continuing tool step, never its raw arguments or results.
                tail = [[e.seq, summarize(e), e.fingerprint] for e in last.messages]
        return {
            "sequence": self.sequence,
            "counts": dict(self.counts),
            "current": [[e.seq, k] for e, k in zip(self.current, self.keys)],
            "tail": tail,
        }


def read_history(directory: Path, key: str, window: Window, *, checked_child=child) -> History:
    directory = directory.resolve()
    if not key or "/" in key or "\\" in key or key in {".", ".."}:
        raise InputError("Invalid archive key.")
    path = checked_child(directory, key + ".json")
    branches = ConversationBranches(path)
    checked_child(directory, str(branches.manifest_path))
    active, _ = branches.resolve()
    store = SessionStore(path, branch_id=active)
    stats = empty_reading()
    branch_ids = branches._read()["branches"]
    stats["branched"] = int(len(branch_ids) > 1)

    def check_files(s: SessionStore):
        for f in (s.snapshot_path, s.legacy_path, s.jsonl_path):
            checked_child(directory, str(f))

    for branch in branch_ids:
        if branch != active:
            other = SessionStore(path, branch_id=branch)
            check_files(other)
            stats["inactive_messages"] += _inactive_count(other)
    check_files(store)
    replay = JournalReplay()
    replay.stats = stats
    replay.base(_base(store))
    for position, event in store.history_records():
        replay.event(position, event)
    all_turns, stats["outbound"] = turns(replay.records)
    stats["undated"] = sum(t.ts is None for t in all_turns)
    return History(replay.final, [t for t in all_turns if t.ts is not None and window.contains(t.ts)], stats)
