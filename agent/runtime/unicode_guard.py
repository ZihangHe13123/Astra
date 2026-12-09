"""Code-point diagnostics for command input and protected file text.

The shared table contains the fully qualified Emoji 16.0 sequences from
emoji-zwj-sequences.txt and emoji-variation-sequences.txt, plus complete keycaps.
It is distributed under the Unicode license alongside the data.
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import regex

_SUSPECT = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069"
                      "\u00ad\u180e\u200b-\u200d\u2060-\u2064\ufeff"
                      "\ufe00-\ufe0f\U000e0000-\U000e007f\U000e0100-\U000e01ef]")
_GRAPHEME = regex.compile(r"\X")


@lru_cache(maxsize=1)
def emoji_sequences() -> frozenset[str]:
    packaged = Path(__file__).resolve().parents[1] / "_data/approval-emoji-16.json"
    source = Path(__file__).resolve().parents[2] / "ui-core/src/data/approval-emoji-16.json"
    rows = json.loads((packaged if packaged.is_file() else source).read_text(encoding="ascii"))
    return frozenset("".join(chr(int(c, 16)) for c in row.split()) for row in rows)


@dataclass(frozen=True)
class UnicodeHit:
    category: str
    codepoint: int
    offset: int
    count: int


def _category(cp: int) -> str:
    if 0xE0000 <= cp <= 0xE007F:
        return "Unicode 标签（也用于地区旗帜）"
    if 0xFE00 <= cp <= 0xFE0F or cp >= 0xE0100:
        return "需核对的变体选择符"
    if cp in (0x061C, 0x200E, 0x200F) or 0x202A <= cp <= 0x202E or 0x2066 <= cp <= 0x2069:
        return "双向控制符"
    return "零宽或格式字符"


def find_hidden_unicode(text: str, *, file_bom: bool = False) -> list[UnicodeHit]:
    """Group equal code points, recording first code-point offset and count."""
    if not _SUSPECT.search(text):
        return []
    counts: Counter[int] = Counter()
    first: dict[int, int] = {}
    supported = emoji_sequences()
    for cluster in _GRAPHEME.finditer(text):
        value = cluster[0]
        if value in supported:
            continue
        for match in _SUSPECT.finditer(value):
            cp = ord(match[0])
            offset = cluster.start() + match.start()
            if file_bom and cp == 0xFEFF and offset == 0:
                continue
            # A valid presentation pair/keycap can precede a malformed joiner.
            idx = match.start()
            if cp in (0xFE0E, 0xFE0F) and idx and (
                value[idx - 1:idx + 1] in supported or value[idx - 1:idx + 2] in supported
            ):
                continue
            first.setdefault(cp, offset)
            counts[cp] += 1
    return [UnicodeHit(_category(cp), cp, first[cp], count) for cp, count in counts.items()]


_SENSITIVE_TEXT = re.compile(r"password|passwd|secret|token|credential|api[_ -]?key|private[ _-]?key|"
                             r"bearer |密钥|口令|密码|私钥|[a-z0-9+/_=-]{32,}", re.IGNORECASE)


def sensitive_approval_text(text: str) -> bool:
    from agent.channels.approvals import hide_credentials

    return bool(_SENSITIVE_TEXT.search(text)) or hide_credentials(text) != text


def guarded_excerpt(line: str, *, limit: int = 120) -> str:
    """Bound an optional display excerpt after redaction, without copying control characters."""
    from agent.channels.approval_display import visible_approval_text

    if sensitive_approval_text(line):
        return "〔敏感内容已隐去〕"
    clipped = line[:limit]
    if len(clipped) < len(line):
        clipped += "…"
    return visible_approval_text(clipped.replace("\\", "\\\\"))


def render_hidden_unicode_preview(text: str, limit: int = 1500, *, sensitive: bool = False,
                                  hits: list[UnicodeHit] | None = None, file_bom: bool = False) -> str:
    hits = find_hidden_unicode(text, file_bom=file_bom) if hits is None else hits
    if not hits:
        return ""
    first = hits[0]
    pos = first.offset
    marker = f"⟨U+{first.codepoint:04X} {unicodedata.bidirectional(chr(first.codepoint)) or 'FORMAT'}⟩"

    def nearby(part: str) -> str:
        # Preserve the shape of nearby syntax, never copy identifiers, values
        # or display controls into the durable card or channel history.
        return re.sub(r"[^ (){}\[\],.=/:'\"+-]+", "••", part)

    context = marker if sensitive else (
        nearby(text[max(0, pos - 16):pos]) + marker + nearby(text[pos + 1:pos + 17])
    )
    total = sum(hit.count for hit in hits)
    summary = f"{first.category} U+{first.codepoint:04X}，偏移 {pos}，共 {total} 处，{context}"
    for hit in hits[1:]:
        detail = f"；{hit.category} U+{hit.codepoint:04X}，偏移 {hit.offset}，{hit.count} 处"
        if len(summary) + len(detail) > limit:
            break
        summary += detail
    return summary
