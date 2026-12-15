"""Turn text, tool boundaries and the short evidence IDs shown to the digest model."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
import re

from agent.channels.approvals import hide_credentials
from agent.runtime.context_index.session_source import content_fingerprint
from agent.runtime.tools.registry import _REQUEST_LOCAL_RESULT_PLACEHOLDER

from .common import InputError, compact
from .history import DELIVERED, Entry, History, body, kind, timestamp

SKIP = {
    "mail",
    "calendar",
    "activity_search",
    "context_inspect",
    "context_open",
    "session_search",
    "memory",
    "memory_inspect",
    "memory_correct",
    "memory_forget",
    "skill_view",
    "skills_list",
    "tool_search",
}
WEB = {
    "search_web",
    "web_extract",
    "fetch_url",
    "search_status",
    "extract_url",
    "search_images",
    "read_search_images",
    "conclave",
}
SHELL = {"bash", "execute_shell", "execute_python"}
ARG_WORDS = re.compile(r"""[^\s'"\x60;|&()<>=,:]+""")


def tool_class(name: str) -> str:
    if name in SKIP or name.startswith(("computer_", "hindsight_")):
        return "skip"
    if name in SHELL:
        return "shell"
    if name == "read_file":
        return "file"
    if name in WEB or name.startswith("browser_"):
        return "web"
    if name == "run_code" or name.startswith("mcp__"):
        return "external"
    # A background_run tool result is local. A message with that provenance is a delivery.
    return "other"


def _path_secret(word: str) -> bool:
    # Imported on use: the data commands import the launcher, and importing the backend must not load it.
    from agent.cli.data_commands import _credential

    return _credential(Path(word.replace("\\", "/")))


def credential_argument(value: object) -> bool:
    if isinstance(value, str):
        return any(_path_secret(match[0].rstrip("*?[]{}")) for match in ARG_WORDS.finditer(value))
    if isinstance(value, dict):
        return any(credential_argument(item) for item in value.values())
    if isinstance(value, list):
        return any(credential_argument(item) for item in value)
    return False


def clip(text: str, head: int, tail: int = 0, *, limit: int | None = None) -> str:
    if len(text) <= (head + tail if limit is None else limit):
        return text
    return text[:head] + f"[… {len(text) - head - tail} chars omitted …]" + (text[-tail:] if tail else "")


def redact(text: str, counts: Counter | None = None) -> str:
    # The pass after clipping can encounter markers already masked by the full-text pass.
    changes = Counter()
    safe = hide_credentials(text, counts=changes)
    if counts is not None and safe != text:
        counts.update(changes)
    return safe


def _args(value):
    try:
        return json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return value


@dataclass
class Call:
    key: str
    short: str
    name: str
    args: object
    tag: str
    ts: float | None
    omit: bool = False
    argument: str = ""
    result: str = ""
    has_result: bool = False
    blocked_path: bool = False


def tool_call(entry, raw, index):
    fn = raw.get("function") or {}
    name = str(fn.get("name") or raw.get("name") or "unknown").strip()
    args = _args(fn.get("arguments", raw.get("arguments", {})))
    if name == "call_tool" and isinstance(args, dict) and isinstance(args.get("name"), str):
        name, args = args["name"].strip(), _args(args.get("arguments", {}))
    tag = tool_class(name)
    if not isinstance(args, dict) and tag != "skip":
        tag = "other"
    return Call(
        str(raw.get("id") or ""),
        f"t{entry.seq}.{index}",
        name,
        args,
        tag,
        timestamp(entry.msg),
        blocked_path=raw.get("_wiki_blocked_path") is True,
    )


def cleaning_stats():
    return {n: Counter() for n in ("skipped", "credential", "truncated", "external", "unknown", "redactions")}


def _blocked_path(c: Call) -> bool:
    path = c.args.get("path") if isinstance(c.args, dict) else ""
    return c.blocked_path or (c.name == "read_file" and _path_secret(str(path or ""))) or credential_argument(c.args)


def continuation_entry(entry: Entry) -> dict:
    """Structural state needed to classify new messages in an already digested open turn."""
    m = entry.msg
    saved = {"role": m["role"], "timestamp": timestamp(m)}
    if m["role"] == "user":
        source = kind(m)
        if source == "delivery":
            saved["provenance"] = m.get("provenance") or "delegate"
        elif m.get("provenance") == "user_question_answer":
            saved["provenance"] = "user_question_answer"
        elif source == "runtime":
            saved["_meta"] = True
            if isinstance(m.get("metadata"), dict) and m["metadata"].get("source") == "scheduled_job":
                saved["metadata"] = {"source": "scheduled_job"}
    if m.get("tool_calls"):
        calls = [tool_call(entry, raw, i) for i, raw in enumerate(m["tool_calls"], 1)]
        saved["tool_calls"] = [
            {
                "id": c.key,
                "name": c.name,
                "arguments": {} if isinstance(c.args, dict) else [],
                "_wiki_blocked_path": _blocked_path(c),
            }
            for c in calls
        ]
    if m.get("tool_call_id"):
        saved["tool_call_id"] = m["tool_call_id"]
    return saved


def prepare_call(c: Call, result: Entry | None, stats: dict) -> None:
    text = body(result.msg) if result else ""
    args = c.args if isinstance(c.args, dict) else {}
    command = str(args.get("command") or args.get("code") or "")
    path = str(args.get("path") or "")
    sensitive = _blocked_path(c)
    unwrapped = text.partition("\n")[2] if text.startswith("[Tool result:") else text
    private = result and (
        result.cleared
        or result.msg.get("_request_local_result") is True
        or unwrapped.strip() == _REQUEST_LOCAL_RESULT_PLACEHOLDER
    )
    if sensitive or private or c.tag == "skip":
        c.omit = True
        stats["credential" if sensitive else "skipped"][c.name] += 1
        return
    if c.tag in {"external", "web"}:
        stats["external"][c.name] += 1
    if c.tag == "other":
        stats["unknown"][c.name] += 1
    counts = stats["redactions"]
    safe_text = redact(text, counts)
    first, _, rest = safe_text.partition("\n")
    header = first if first.startswith("[Tool result:") else ""
    output = rest if header else safe_text
    if c.tag == "shell":
        arg = redact(command, counts)
        cleaned_arg = clip(arg, 300)
        cleaned = clip(output, 400, 400)
    elif c.tag == "file":
        arg = cleaned_arg = path
        cleaned = clip(output, 600)
    elif c.tag == "web":
        arg = cleaned_arg = str(args.get("url") or args.get("query") or "")
        cleaned = clip(output, 1500)
    else:
        arg = redact(compact(c.args), counts)
        cleaned_arg, cleaned = clip(arg, 200), clip(output, 600)
    if cleaned_arg != arg or cleaned != output:
        stats["truncated"][c.name] += 1
    if header and c.tag == "shell":
        cleaned = header + ("\n" + cleaned if cleaned else "")
    c.argument = redact(cleaned_arg, counts)
    c.result = redact(cleaned, counts)
    c.has_result = result is not None


@dataclass
class Evidence:
    short: str
    grade: str
    ts: float | None
    ref: str | None
    excerpt: str


@dataclass
class Block:
    text: str
    ids: list[str] = field(default_factory=list)


@dataclass
class CleanTurn:
    kind: str
    ts: float
    blocks: list[Block]

    @property
    def text(self):
        return "\n".join(b.text for b in self.blocks)


@dataclass
class CleanSession:
    turns: list[CleanTurn]
    evidence: dict[str, Evidence]
    stats: dict
    mapping: dict


def _mapping(history: History, archived, exclude_seqs):
    user_rows = defaultdict(list)
    assistants = []
    for row in archived:
        rid, role, text, ts = row
        if role == "user":
            user_rows[content_fingerprint(text)].append((ts, rid))
        elif role == "assistant":
            assistants.append((ts, rid, " ".join(text.casefold().split())))
    assistants.sort()
    users = []
    matches = {}
    for turn in history.turns:
        for e in turn.messages:
            if e.seq in exclude_seqs:
                continue
            ts, text = timestamp(e.msg), body(e.msg)
            if ts is None:
                ts = turn.ts
            if ts is None or not text:
                continue
            if e.msg["role"] == "assistant":
                needle = " ".join(text.casefold().split())
                match = next(
                    (rid for at, rid, s in assistants if ts - 120 <= at <= ts + 21600 and needle and needle in s), None
                )
                if match is not None:
                    matches[e.seq] = match
            if e.msg["role"] == "user" and (
                (e == turn.start and turn.kind == "owner")
                or (e != turn.start and e.msg.get("provenance") == "user_question_answer")
            ):
                users.append((ts, e.seq, content_fingerprint(text)))
    used = set()
    for ts, seq, fp in sorted(users):
        nearest = min(
            ((abs(ts - at), at, rid) for at, rid in user_rows[fp] if abs(ts - at) <= 3600 and rid not in used),
            default=None,
        )
        if nearest:
            matches[seq] = nearest[2]
            used.add(nearest[2])
    return matches


def _dated(e: Entry) -> str:
    ts = timestamp(e.msg)
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts is not None else "undated"


def clean_session(
    key: str, history: History, archived, *, exclude_seqs: frozenset[int] = frozenset(), mapping=None
) -> CleanSession:
    if mapping is None:
        mapping = _mapping(history, archived, exclude_seqs)
    stats = cleaning_stats()
    counts = {"owner": {"total": 0, "matched": 0}, "final": {"total": 0, "matched": 0}}
    refs = {}
    cleaned = []
    for turn in history.turns:
        calls_at = defaultdict(list)
        by_id = {}
        result_at = {}
        for e in turn.messages:
            if e.msg["role"] == "assistant":
                for i, raw in enumerate(e.msg.get("tool_calls") or [], 1):
                    c = tool_call(e, raw, i)
                    calls_at[e.seq].append(c)
                    if c.key:
                        by_id[c.key] = c
            elif e.msg["role"] == "tool":
                c = by_id.get(e.msg.get("tool_call_id"))
                if c is not None:
                    result_at[e.seq] = c
                    prepare_call(c, e, stats)
        for batch in calls_at.values():
            for c in batch:
                if not c.has_result and not c.omit:
                    prepare_call(c, None, stats)
        calls_with_receipts = {c.key for c in result_at.values()}
        blocks = []
        final_answer = None
        for e in turn.messages:
            if e.seq in exclude_seqs:
                continue
            start = len(blocks)
            m, text = e.msg, body(e.msg)
            role, ts = m["role"], timestamp(m)
            if ts is None:
                ts = turn.ts
            if role == "tool":
                c = result_at.get(e.seq)
                if c is None:
                    continue
                if c.omit:
                    blocks.append(Block(f"[tool {c.name}: not included]"))
                else:
                    external = c.tag in {"external", "web"}
                    refs[c.short] = Evidence(
                        c.short,
                        "external" if external else "verified",
                        c.ts if c.ts is not None else turn.ts,
                        f"tool:{key}:{c.key}",
                        c.result[:200],
                    )
                    blocks.append(Block(f"[{c.short} {c.name}{' external' if external else ''}] {c.result}", [c.short]))
                continue
            if role == "user":
                if e == turn.start:
                    source = turn.kind
                elif m.get("provenance") == "user_question_answer":
                    source = "owner"
                elif kind(m) == "delivery":
                    source = "delivery"
                else:
                    continue
                if source == "runtime":
                    blocks.append(Block("[runtime turn]"))
                    continue
                if source == "delivery":
                    short = f"t{e.seq}"
                    name = m.get("provenance") if m.get("provenance") in DELIVERED else "delivery"
                    safe_text = redact(text, stats["redactions"])
                    safe = redact(clip(safe_text, 1500), stats["redactions"])
                    stats["external"][name] += 1
                    if len(safe_text) > 1500:
                        stats["truncated"][name] += 1
                    refs[short] = Evidence(
                        short, "external", ts, f"delivery:{key}:{content_fingerprint(text)[:16]}", safe[:200]
                    )
                    blocks.append(Block(f"[{short} {name} external] {safe}", [short]))
                    continue
                if turn.kind == "owner":
                    counts["owner"]["total"] += 1
                    counts["owner"]["matched"] += int(e.seq in mapping)
            if role in ("user", "assistant") and text:
                short = ("u" if role == "user" else "a") + str(e.seq)
                grade = "verified" if role == "user" else "assistant"
                ref = f"archive:{mapping[e.seq]}" if e.seq in mapping else None
                safe_text = redact(text, stats["redactions"])
                safe = redact(clip(safe_text, 4000, 1000, limit=6000), stats["redactions"])
                refs[short] = Evidence(short, grade, ts, ref, safe[:200])
                blocks.append(Block(f"[{short} {_dated(e)}] {safe}", [short]))
                if role == "assistant":
                    final_answer = e.seq
            if e.seq in calls_at:
                batch = calls_at[e.seq]
                visible = [c for c in batch if not c.omit]
                if visible:
                    desc = " ; ".join(f"{c.short + ' ' if c.has_result else ''}{c.name}: {c.argument}" for c in visible)
                    blocks.append(Block(f"[calls {_dated(e)}] {desc}", [c.short for c in visible if c.has_result]))
                blocks.extend(
                    Block(f"[tool {c.name}: not included]")
                    for c in batch
                    if c.omit and c.key not in calls_with_receipts
                )
                # A long turn may split between messages. Keep an assistant's words and calls together.
                emitted = blocks[start:]
                if len(emitted) > 1:
                    blocks[start:] = [Block("\n".join(b.text for b in emitted), [i for b in emitted for i in b.ids])]
        if turn.kind == "owner" and final_answer is not None:
            counts["final"]["total"] += 1
            counts["final"]["matched"] += int(final_answer in mapping)
        assert turn.ts is not None
        cleaned.append(CleanTurn(turn.kind, turn.ts, blocks))
    return CleanSession(cleaned, refs, stats, counts)


@dataclass
class Part:
    text: str
    ids: set[str]


def session_header(title: str, source: str, project: str, *, counts=None) -> str:
    return hide_credentials(f"Session: {title}\nSource: {source}\nProject: {project or 'none'}", counts=counts)


def parts(session: CleanSession, title: str, source: str, project: str, limit=40_000) -> list[Part]:
    if not session.turns:
        return []
    header = session_header(title, source, project)

    def pack(total: int):
        result: list[Part] = []
        lines = ""
        ids: set[str] = set()

        def capacity():
            return limit - len(f"{header}\nPart {len(result) + 1} of {total}\n\n")

        def flush():
            nonlocal lines, ids
            if lines:
                result.append(Part(f"{header}\nPart {len(result) + 1} of {total}\n\n{lines}", ids))
                lines, ids = "", set()

        for turn in session.turns:
            if not turn.blocks:
                continue
            text = turn.text
            if lines and len(lines) + 2 + len(text) > capacity():
                flush()
            if len(text) <= capacity():
                lines += ("\n\n" if lines else "") + text
                ids.update(i for b in turn.blocks for i in b.ids)
            else:
                for b in turn.blocks:
                    if lines and len(lines) + 1 + len(b.text) > capacity():
                        flush()
                    if len(b.text) > capacity():
                        raise InputError("One message exceeds the part character limit.")
                    lines += ("\n" if lines else "") + b.text
                    ids.update(b.ids)
        flush()
        return result

    total = 1
    while True:
        packed = pack(total)
        if len(packed) == total or not packed:
            return packed
        total = len(packed)
