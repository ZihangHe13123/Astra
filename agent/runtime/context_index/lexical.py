"""Bounded literal-target matching and overlap-aware query coverage.

SQL scores term masks before source limits; fusion uses the same coverage units.
Overlapping CJK grams share query character positions, rather than independent
votes. This is a lexical heuristic, not named-entity recognition or semantics.
"""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, replace
from math import log1p

from .query import QueryPlan, retrieval_terms, substring_pattern

_CJK = re.compile(r"[\u3400-\u9fff]")
_ASCII = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
# Fold ASCII and replace every non-word byte with a separator in one pass.
_WORD_BYTES = bytes(b if b in b"abcdefghijklmnopqrstuvwxyz0123456789_" else 32 for b in bytes(range(256)).lower())
_REQUEST_WORDS = frozenset({
    "a", "an", "are", "as", "at", "be", "by", "can", "could", "do", "does",
    "have", "help", "in", "is", "it", "of", "on", "or", "please", "should",
    "to", "using", "was", "were", "when", "where", "which", "who", "why", "would", "you",
})
_DESTINATION_ITEM = r"(?:`[^`\r\n]*`|\"[^\"\r\n]*\"|'[^'\r\n]*'|[a-z0-9_.:-]+(?:[/\\][a-z0-9_.:-]+)*)"
_DESTINATION_SEPARATOR = r"\s*(?:以及|和|及|、|[,，&]|\b(?:and|or)\b)\s*"
# Complete earlier list items before the current token or path segment. A
# following instruction (e.g. "再检查 NUS" / "then inspect NUS") breaks this
# grammar, so its subject remains a retrieval target. Lookback stays bounded.
_DESTINATION_PREFIX = (
    r"\s*(?:" + _DESTINATION_ITEM + _DESTINATION_SEPARATOR
    + r")*(?:[`\"'][^`\"']*|(?:[a-z0-9_.:-]+[/\\])*)$"
)
_OUTPUT_DESTINATION = re.compile(
    r"(?:写入|写进|写到|更新进|更新到|保存到|保存为|整理成|汇总到|记录到|同步到)" + _DESTINATION_PREFIX
    + r"|\b(?:write|save|update|record|summarize|export)\b[^。！？;\n]{0,60}"
    r"\b(?:to|into|as)\s+(?:the\s+)?" + _DESTINATION_PREFIX, re.I,
)


@dataclass(frozen=True)
class PairIndex:
    """A CJK character-pair FTS5 table complete up to ``through`` (internal names)."""

    table: str
    rows: str
    column: str
    through: int


def _is_pair(term: str) -> bool:
    return len(term) == 2 and all(_CJK.match(character) for character in term)


def _coverage_text(text: str) -> str:
    return str(text)[:6000].lower()


@dataclass(frozen=True)
class LexicalQuery:
    terms: tuple[str, ...]
    anchors: tuple[str, ...]
    # Each mask identifies grams covering a query position; weight merges
    # identical masks. An ASCII word contributes three character units.
    positions: tuple[tuple[int, int], ...]
    semantic_anchors: tuple[str, ...] = ()
    idf_positions: tuple[tuple[int, float], ...] = ()

    @classmethod
    def from_text(cls, text: str, *, word_split: bool = True, use_switches: bool = False,
                  english_stopwords: bool = False) -> LexicalQuery:
        """``word_split=False`` keeps character trigrams for sources without a pair index."""
        raw = unicodedata.normalize("NFKC", str(text)[:900])
        normalized = raw.casefold()
        mixed = bool(_CJK.search(raw))
        english = english_stopwords or (use_switches and os.getenv("ASTRA_CONTEXT_INDEX_STOPWORDS") == "english")
        mixed_anchors = mixed and (not use_switches or os.getenv("ASTRA_CONTEXT_INDEX_MIXED_ANCHORS") != "identifiers")
        anchor_words = []
        semantic_words = []
        literals = list(re.finditer(r"`[^`]+`|\"[^\"]+\"|'[^']+'", raw))
        for match in _ASCII.finditer(raw):
            word = match.group().strip(".-")
            term = word.casefold()
            if len(term) < 2 or not re.search(r"[a-z]", term) or term in _REQUEST_WORDS:
                continue
            if not retrieval_terms(term, english_stopwords=english):
                continue
            # An output artifact is not necessarily mentioned by the history
            # being summarized (e.g. "把今天的经验更新进 skill").
            if _OUTPUT_DESTINATION.search(raw[max(0, match.start() - 90):match.start()]):
                continue
            # Lexical search retains its precision heuristics. Semantic search
            # must not make a normal English word mandatory just because the
            # rest of the query is Chinese (e.g. "之前修复的 bug").
            identifier = "_" in term or "." in term or bool(
                re.search(r"[A-Za-z].*[A-Z]|[a-z].*\d|\d.*[a-z]", word))
            literal = any(span.start() < match.start() and match.end() < span.end() for span in literals)
            if identifier or literal:
                semantic_words.append(term)
            if mixed_anchors or identifier or literal:
                anchor_words.append(term)
        anchors = tuple(dict.fromkeys(anchor_words))[:12]
        # Preserve explicit targets even after a long Chinese query reaches
        # the gram cap. The total SQL term budget is still twelve.
        terms = tuple(dict.fromkeys((*anchors, *retrieval_terms(
            raw, word_split=word_split, english_stopwords=english,
        ))))[:12]
        characters: dict[int, int] = {}
        positions: Counter[int] = Counter()
        for index, term in enumerate(terms):
            bit = 1 << index
            if _CJK.match(term):
                start = normalized.find(term)
                for offset in range(start, start + len(term)):
                    characters[offset] = characters.get(offset, 0) | bit
            else:
                positions[bit] += 3
        positions.update(characters.values())
        return cls(terms, anchors, tuple(sorted(positions.items())),
                   tuple(dict.fromkeys(semantic_words))[:12])

    @property
    def minimum(self) -> int:
        return min(2, len(self.terms))

    def mixed_prefilters(
        self, connection: sqlite3.Connection, table: str, row_id: str, minimum: int,
    ) -> tuple[str, tuple[str, str] | None]:
        """Return a required whole-row MATCH and an optional per-term index."""
        long_terms = [term for term in self.terms if len(term) >= 3]
        if not long_terms:
            return "", None
        # A row can qualify on short terms alone unless it needs an indexed
        # target or there are too few short terms to meet minimum coverage.
        required = self.anchor_fts_query()
        if not required and len(self.terms) - len(long_terms) < minimum:
            required = " OR ".join(f'"{term}"' for term in long_terms)
        if table == "activity_events":  # Multiple fields, no per-term shortcut.
            return required, None
        if self.anchors and not required:
            return "", None
        # An external-content FTS table reports the source row count even
        # when incomplete. The optional docsize table counts indexed rows.
        index = table + "_fts"
        sizes = index + "_docsize"
        schema = dict(connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE (type='table' AND name IN (?, ?, 'recall_meta')) "
            "OR (type='trigger' AND tbl_name=?)", (index, sizes, table),
        ))
        ddl = schema.get(index, "").lower()
        if "trigram" not in ddl or "case_sensitive" in ddl or sizes not in schema:
            return "", None
        counts = connection.execute(f"SELECT (SELECT count(*) FROM {sizes}), (SELECT count(*) FROM {table})")
        indexed, total = counts.fetchone()
        if indexed != total:
            return "", None
        if table == "messages" and "recall_meta" not in schema:
            # Legacy archives can still narrow a required target, but must
            # not use postings to skip individual literal checks.
            return required, None
        # Missing update triggers can leave the row count unchanged.
        if not all(table + suffix in schema for suffix in ("_ai", "_ad", "_au")):
            return "", None
        if table == "messages" and connection.execute(
            "SELECT 1 FROM recall_meta WHERE key='fts_stale' AND value='1'"
        ).fetchone():
            return "", None
        return required, None if self.anchors else (row_id, index)

    def mask_sql(self, column: str, *, trigram: tuple[str, str] | None = None) -> tuple[str, tuple[str, ...]]:
        """Column names are internal expressions, never user input."""
        checks, params = [], []
        for i, term in enumerate(self.terms):
            skip = ""
            if trigram and len(term) >= 3:
                # A trigram hit can fold more Unicode characters than LIKE.
                # Only skip misses. CASE evaluates the literal check lazily.
                row_id, table = trigram
                skip = f"WHEN {row_id} NOT IN (SELECT rowid FROM {table}(?)) THEN 0 "
                params.append(f'"{term}"')
            checks.append(f"(CASE {skip}WHEN {column} LIKE ? ESCAPE '\\' THEN {1 << i} ELSE 0 END)")
            params.append(substring_pattern(term))
        return " + ".join(checks) or "0", tuple(params)

    def count_sql(self, mask: str) -> str:
        return " + ".join(f"(({mask} & {1 << i}) != 0)" for i in range(len(self.terms))) or "0"

    def coverage_sql(self, mask: str) -> str:
        positions = self.idf_positions or self.positions
        return " + ".join(f"(({mask} & {bits}) != 0) * {weight}" for bits, weight in positions) or "0"

    def with_idf(
        self, connection: sqlite3.Connection, rows: str, column: str,
        where: str = "1", parameters: tuple[object, ...] = (),
    ) -> LexicalQuery:
        """Count term occurrences in the source's eligible population using its LIKE mask."""
        if not self.terms:
            return self
        counts = ", ".join(f"count(CASE WHEN {column} LIKE ? ESCAPE '\\' THEN 1 END)" for _ in self.terms)
        n, *frequencies = connection.execute(
            f"SELECT count(*), {counts} FROM {rows} WHERE {where}",
            (*(substring_pattern(term) for term in self.terms), *parameters),
        ).fetchone()
        idf = [log1p((n - df + 0.5) / (df + 0.5)) for df in frequencies]
        positions = []
        for bits, units in self.positions:
            covering = [weight for index, weight in enumerate(idf) if bits & (1 << index)]
            positions.append((bits, units * sum(covering) / len(covering)))
        weight_sum = sum(weight for _, weight in positions)
        return replace(self, idf_positions=tuple((bits, weight / weight_sum) for bits, weight in positions))

    def anchor_sql(self, column: str) -> tuple[str, tuple[str, ...]]:
        # GLOB is literal for identifier underscores; padding supplies word
        # boundaries at the start/end. "nus" must not match "sinus" or "nus2".
        return (
            " OR ".join(f"(' ' || lower({column}) || ' ') GLOB ?" for _ in self.anchors) or "1",
            tuple(f"*[^a-z0-9_]{term}[^a-z0-9_]*" for term in self.anchors),
        )

    def anchor_fts_query(self) -> str:
        """Lossless trigram prefilter only when every allowed target is indexed."""
        if not self.anchors or any(len(term) < 3 for term in self.anchors):
            return ""
        return " OR ".join(f'"{term}"' for term in self.anchors)

    def indexed_masks_sql(
        self, table: str, pairs: PairIndex | None = None, *, minimum: int | None = None,
    ) -> tuple[str, tuple[object, ...]]:
        """Exact term masks from a trigram index; table is an internal name.

        Each posting is visited once per query term. Short terms cannot use
        trigram MATCH and must keep the literal scan path instead, unless a
        two-character CJK term has a pair index: its postings up to the
        watermark, plus a literal check of the rows written after it. In
        particular, do not truncate the posting lists before coverage or time
        filtering.
        """
        if not self.terms or any(len(term) < 3 and not (pairs and _is_pair(term)) for term in self.terms):
            return "", ()
        # A short target list is selective; repeating a broad OR of many
        # targets in every posting lookup adds work without useful pruning.
        anchors = self.anchor_fts_query() if len(self.anchors) <= 2 else ""
        postings: list[str] = []
        params: list[object] = []
        for i, term in enumerate(self.terms):
            if len(term) >= 3:
                postings.append(f"SELECT rowid AS id, {1 << i} AS bit FROM {table}(?)")
                params.append(f'"{term}" AND ({anchors})' if anchors else f'"{term}"')
            elif pairs is not None:
                # Targets are applied by the caller's row filter instead.
                postings.append(
                    f"SELECT rowid AS id, {1 << i} AS bit FROM {pairs.table}(?) WHERE rowid <= ? "
                    f"UNION ALL SELECT id, {1 << i} AS bit FROM {pairs.rows} "
                    f"WHERE id > ? AND {pairs.column} LIKE ? ESCAPE '\\'"
                )
                params.extend((f'"{term}"', pairs.through, pairs.through, substring_pattern(term)))
        return (
            "query_masks AS MATERIALIZED (SELECT id, sum(bit) AS query_match_mask FROM ("
            + " UNION ALL ".join(postings) + ") GROUP BY id HAVING count(*) >= ?)",
            (*params, self.minimum if minimum is None else minimum),
        )

    def bind_anchor_sql(self, connection: sqlite3.Connection, column: str) -> str:
        """Match literal identifiers at ASCII word boundaries."""
        if not self.anchors:
            return "1"
        if any("." in term or "-" in term for term in self.anchors):
            # Internal punctuation is literal in identifiers like a.b or ci-cd.
            pattern = re.compile(r"\b(?:" + "|".join(map(re.escape, self.anchors)) + r")\b", re.I | re.ASCII)

            def matches(value: str | None) -> int:
                return int(pattern.search(str(value or "")) is not None)
        else:
            needles = tuple(b" " + term.encode().lower() + b" " for term in self.anchors)

            def matches(value: str | None) -> int:
                text = b" " + str(value or "").encode().translate(_WORD_BYTES) + b" "
                return int(any(needle in text for needle in needles))

        connection.create_function(
            "context_index_anchors", 1, matches, deterministic=True,
        )
        return f"context_index_anchors({column})"

    def matches_anchors(self, text: str, *, semantic: bool = False) -> bool:
        normalized = str(text)[:6000].lower()
        anchors = self.semantic_anchors if semantic else self.anchors
        return not anchors or any(
            re.search(r"(?<![a-z0-9_])" + re.escape(term) + r"(?![a-z0-9_])", normalized)
            for term in anchors
        )

    def coverage(self, text: str) -> float:
        normalized = _coverage_text(text)
        mask = sum(1 << i for i, term in enumerate(self.terms) if term in normalized)
        if self.idf_positions:
            return sum(weight for bits, weight in self.idf_positions if mask & bits)
        return self._coverage_ratio(sum(weight for bits, weight in self.positions if mask & bits))

    def _coverage_ratio(self, matched_weight: int) -> float:
        return matched_weight / max(1, sum(weight for _, weight in self.positions))


def idf_enabled() -> bool:
    return os.getenv("ASTRA_CONTEXT_INDEX_LEXICAL_WEIGHTING") == "idf"


def time_only_recent(plan: QueryPlan, lexical: LexicalQuery) -> bool:
    return (os.getenv("ASTRA_CONTEXT_INDEX_TIME_ONLY") == "recent"
            and bool(plan.time_start or plan.time_end) and not lexical.terms)


class LexicalCoverageBatch:
    """Reuse literal term hits across queries while scoring each text independently."""

    def __init__(self, texts: Iterable[str]):
        normalized = [_coverage_text(text) for text in texts]
        # Terms produced by from_text cannot contain NUL. The separator keeps
        # a term from matching across two texts.
        self._text = "\0".join(normalized)
        self._ends: list[int] = []
        offset = 0
        for text in normalized:
            self._ends.append(offset + len(text))
            offset += len(text) + 1
        self._text_count = len(normalized)
        self._postings: dict[str, int] = {}

    def _matching_texts(self, term: str) -> int:
        cached = self._postings.get(term)
        if cached is not None:
            return cached
        matches = 0
        found = self._text.find(term)
        while found >= 0:
            index = bisect_right(self._ends, found)
            # Leave one byte for each text's coverage weight.
            matches |= 1 << (8 * index)
            # Each text contributes at most one match for this term.
            found = self._text.find(term, self._ends[index] + 1)
        self._postings[term] = matches
        return matches

    def maximum_coverage(self, query: LexicalQuery) -> float:
        postings = [(1 << index, self._matching_texts(term)) for index, term in enumerate(query.terms)]
        scores = 0
        for covering_terms, weight in query.positions:
            matched_texts = 0
            for term_bit, texts in postings:
                if covering_terms & term_bit:
                    matched_texts |= texts
            # Each covered position is counted once per text. from_text
            # allows at most 12 terms of up to 3 units each, so no score
            # carries into the next text's byte.
            scores += weight * matched_texts
        return query._coverage_ratio(max(scores.to_bytes(self._text_count, "little"), default=0))
