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


def _identity(m: dict) -> str:
    canonical = json.dumps(
        [msg_key(m), timestamp(m), m.get("provenance"), m.get("tool_calls")], sort_keys=True, separators=(",", ":")
    )
    return sha256(canonical.encode()).hexdigest()


def private_notice(m: dict) -> bool:
    meta = m.get("metadata")
    return bool((isinstance(meta, dict) and meta.get("private")) or m.get("_request_local_result"))


@dataclass
class Entry:
    seq: int
    msg: dict
    generated: bool = False
    undone: bool = False
    cleared: bool = False
    fingerprint: str = ""
    # An owner first observed in a rewritten suffix still requires an independent archive match.
    needs_owner_proof: bool = False
    repeated_reply: bool = False

    @property
    def compaction_summary(self) -> bool:
        return self.generated and body(self.msg).startswith((SUMMARY_PREFIX, "[上下文摘要]"))


@dataclass
class Turn:
    kind: str
    start: Entry
    messages: list[Entry] = field(default_factory=list)
    interrupted: bool = False

    @property
    def ts(self):
        return timestamp(self.start.msg)


def turns(entries: list[Entry]) -> tuple[list[Turn], int]:
    result = []
    current = None
    prev = {}
    outbound = 0
    for e in entries:
        if e.undone:
            continue
        m = e.msg
        role = m.get("role")
        if e.generated:
            # A discarded wake is still a boundary. Otherwise the assistant's
            # next append, even after a restart, could be attributed to its caller.
            if (
                current is not None
                and role == "user"
                and (
                    kind(m) == "delivery"
                    or private_notice(m)
                    or e.needs_owner_proof
                    or (isinstance(m.get("metadata"), dict) and m["metadata"].get("source") == "scheduled_job")
                )
            ):
                current.interrupted = True
                current = None
                prev = {}
            continue
        if role == "user":
            source = kind(m)
            within_tool_step = (
                prev.get("role") == "tool"
                or (prev.get("role") == "assistant" and prev.get("tool_calls"))
                or (prev.get("provenance") == m.get("provenance") == "tool_image")
            )
            meta = m.get("metadata")
            scheduled = isinstance(meta, dict) and meta.get("source") == "scheduled_job"
            # A new wake starts its own task even when the last tool has no final
            # answer. Its disclosure rules also cover the reply that follows.
            separate = source == "delivery" and (
                m.get("provenance") in {"background_completion", "peer_message"} or private_notice(m)
            )
            if source == "owner" or current is None or not within_tool_step or scheduled or separate:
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


def _pending_calls(old: list[Entry], updated: list[dict]) -> set[str] | None:
    """Verify the old tool step, including its arguments, before adopting new results."""
    if not old or old[-1].generated or not old[-1].msg.get("tool_calls"):
        return None
    history, _ = turns(old)
    if not history or history[-1].kind != "owner" or history[-1].interrupted:
        return None
    turn = history[-1]
    calls = old[-1].msg["tool_calls"]
    ids = {c["id"] for c in calls if isinstance(c, dict) and isinstance(c.get("id"), str) and c["id"]}
    if len(ids) != len(calls) or turn.messages[-1] is not old[-1]:
        return None
    for entry, raw in zip(turn.messages, updated[len(old) - len(turn.messages) : len(old)]):
        if entry.fingerprint.partition(":")[0] != _identity(raw):
            return None
        if raw.get("role") == "user" and (private_notice(raw) or kind(raw) != "owner"):
            return None
    turn.start.needs_owner_proof = True
    return ids


def _align_retained(old, before, current, after, updated, previous_end, restore):
    """Resolve repeated text before checking order or linking a compacted task.

    Only replace a FIFO match when all retained copies have distinct, exact
    identities. New entries and their independent archive checks are unchanged.
    """
    duplicates = {k for k, n in Counter(before).items() if n > 1 and k[0] in {"user", "assistant", "tool"}}
    positions = defaultdict(list)
    for i, (key, entry) in enumerate(zip(after, current)):
        if entry.seq <= previous_end and key in duplicates:
            positions[key].append(i)
    if not positions:
        return
    original = defaultdict(dict)
    for key, entry in zip(before, old):
        if key in positions:
            identity = entry.fingerprint.partition(":")[0]
            if not identity and restore:
                identity = restore().get(entry.seq)
            copies = original[key]
            copies[identity] = entry if identity and identity not in copies else None
    for key, indices in positions.items():
        matches = [original[key].get(_identity(updated[i])) for i in indices]
        if len({entry.seq for entry in matches if entry is not None}) == len(indices):
            for i, entry in zip(indices, matches):
                current[i] = entry


def _replacement_tail(
    current: list[Entry],
    old: list[Entry],
    previous_keys: list[tuple],
    category: str,
    repeated: set[int],
    updated: list[dict],
) -> None:
    """Identify a new, contiguous owner suffix. Never promote an arbitrary change to history.

    Entries retain their original sequence and fingerprint. The archive reader must still
    prove every new owner before sending the turn or retaining its unfinished tool chain.
    """
    retained = {e.seq: i for i, e in enumerate(old)}
    last, offset = -1, 0
    for i, entry in enumerate(current):
        if entry.seq in retained:
            index = retained[entry.seq]
            if index <= last:
                return
            last, offset = index, i + 1
        elif category == "compaction" and body(entry.msg).startswith((SUMMARY_PREFIX, "[上下文摘要]")):
            offset = i + 1
    old_keys = set(previous_keys)
    pending = None
    if (
        category == "other"
        and offset == len(old)
        and offset < len(current)
        and current[offset].msg.get("role") == "tool"
    ):
        pending = _pending_calls(old, updated)
    active = pending is not None
    for entry in current[offset:]:
        message = entry.msg
        role = message.get("role")
        meta = message.get("metadata")
        if (
            (msg_key(message) in old_keys and entry.seq not in repeated)
            or body(message).lstrip().startswith(REPLACE_MARKERS)
            or "_meta" in message
            or (isinstance(meta, dict) and (meta.get("source") or meta.get("synthetic") or meta.get("private")))
        ):
            active = False
            continue
        if role == "user":
            if message.get("provenance") == "tool_image":
                continue
            pending = None
            active = kind(message) == "owner" and timestamp(message) is not None and bool(body(message).strip())
            entry.needs_owner_proof = active
        elif pending is not None:
            key = message.get("tool_call_id")
            if role == "tool" and isinstance(key, str) and key in pending:
                pending.remove(key)
            elif role != "assistant" or pending or message.get("tool_calls"):
                active = False
        elif role not in {"assistant", "tool"}:
            active = False
        if active:
            entry.generated = False
            entry.repeated_reply = role == "assistant" and entry.seq in repeated
            if role == "assistant" and not message.get("tool_calls"):
                active = False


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

    def __init__(self, *, checkpoint=None, restore=None):
        state = checkpoint or {}
        self.restore = restore
        self.sequence = state.get("sequence", 0)
        self.counts = Counter(state.get("counts", {}))
        # A retained result may still refer to an opening compressed out of
        # this branch. Only events already present before that rewrite qualify.
        self.compacted: dict[int, int] = {}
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
        identity = _identity(m)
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
            prior = self.current
            previous_end = self.sequence
            recover = category == "compaction" or (category == "other" and bool(before) and prefix == len(before))
            repeated = set()
            self.current = []
            for i, (k, m) in enumerate(zip(after, new)):
                # msg_key deliberately ignores timestamps. Distinguish a newly
                # recorded occurrence without changing any persisted fingerprints.
                possible_repeat = (
                    recover
                    and i >= prefix
                    and k in pool
                    and m.get("role") in {"user", "assistant"}
                    and not m.get("tool_calls")
                    and timestamp(m) is not None
                    and _identity(m) not in self.counts
                )
                if pool[k] and not possible_repeat:
                    self.current.append(pool[k].popleft())
                else:
                    entry = self.register(m, generated=category != "prefix_append")
                    if possible_repeat:
                        repeated.add(entry.seq)
                    self.current.append(entry)
            if category == "compaction":
                _align_retained(prior, before, self.current, after, new, previous_end, self.restore)
                kept = {entry.seq for entry in self.current}
                before_order = [entry.seq for entry in prior if entry.seq in kept]
                if before_order == [entry.seq for entry in self.current if entry.seq <= previous_end]:
                    for i, entry in enumerate(prior):
                        if entry.seq in kept or entry.msg.get("role") != "user":
                            continue
                        # Removal must not hide a changed delivery or one moved before its owner.
                        if entry.msg.get("provenance") == "background_completion" and (
                            entry.msg != self.final[i] or any(e.seq < entry.seq for e in prior[i + 1 :])
                        ):
                            continue
                        self.compacted[entry.seq] = previous_end
            if recover:
                _replacement_tail(self.current, prior, before, category, repeated, new)
            self.keys, self.final = after, list(new)

    def checkpoint(self, summarize):
        history, _ = turns(self.records)
        tail = []
        if history:
            last = history[-1]
            end = last.messages[-1].msg
            if not last.interrupted and (end["role"] != "assistant" or end.get("tool_calls")):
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
