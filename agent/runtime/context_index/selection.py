"""Astra-native score fusion, reciprocal-rank fallback, and MMR selection."""

from __future__ import annotations

import os
from dataclasses import replace
from math import isfinite

from .models import RecommendationCandidate, SourceResult
from .lexical import LexicalQuery
from .query import QueryPlan, text_features
from .ranking import _normalized
from .retrieval_config import Fusion, RetrievalConfig, resolve_retrieval_config

_RRF_K = 60
_POOL_LIMIT = 40


def score_fusion_enabled() -> bool:
    return resolve_retrieval_config(None, os.environ).fusion == "score"


def _number(option: str, default: float) -> float:
    try:
        value = float(os.getenv("ASTRA_CONTEXT_INDEX_" + option, str(default)))
    except ValueError:
        return default
    return value if isfinite(value) else default


def fusion_settings() -> tuple[bool, float, float]:
    """Return score-fusion enablement, alpha, and threshold for the current call."""
    config = resolve_retrieval_config(None, os.environ)
    return config.fusion == "score", config.fusion_alpha, config.fusion_threshold


def fusion_path(config: RetrievalConfig, *sources: SourceResult | None) -> Fusion:
    if config.fusion == "score" and any(source is not None and source.vector_scores is not None for source in sources):
        return "score"
    return "rrf"


def _key(candidate: RecommendationCandidate) -> tuple[str, str, int]:
    return candidate.locator.kind, candidate.locator.primary, candidate.locator.secondary


def _order(candidate: RecommendationCandidate) -> tuple:
    rank = candidate.native_query_rank
    return (rank if isfinite(rank) else float("inf"), -candidate.timestamp, _key(candidate))


def merge_source_hits(source: str, lexical: SourceResult, semantic: SourceResult) -> SourceResult:
    """Keep each channel's native rank before giving the candidates to fusion."""
    ranked = tuple(replace(item, channel_ranks=item.channel_ranks or ((source + "-lexical", rank),))
                   for rank, item in enumerate(lexical.relevance, 1))
    return replace(lexical, relevance=ranked + semantic.relevance, vector_scores=semantic.vector_scores)


def fuse_candidates(candidates: tuple[RecommendationCandidate, ...]) -> tuple[RecommendationCandidate, ...]:
    merged: dict[tuple, RecommendationCandidate] = {}
    for item in candidates:
        key = _key(item)
        previous = merged.get(key)
        if previous is None:
            merged[key] = item
            continue
        if previous.revision and item.revision and previous.revision != item.revision:
            continue  # A concurrent edit must not give two versions a shared vote.
        ranks: dict[str, int] = {}
        for name, rank in (*previous.channel_ranks, *item.channel_ranks):
            if rank > 0:
                ranks[name] = min(ranks.get(name, rank), rank)
        merged[key] = replace(previous, channel_ranks=tuple(sorted(ranks.items())))
    return tuple(sorted(merged.values(), key=lambda c: (-rrf_score(c), _key(c))))


def rrf_score(candidate: RecommendationCandidate) -> float:
    ranks: dict[str, int] = {}
    for name, rank in candidate.channel_ranks[:12]:
        if 0 < rank <= 1000:
            ranks[name] = min(ranks.get(name, rank), rank)
    return sum(1 / (_RRF_K + rank) for rank in ranks.values())


def _snapshot_cosine(item: RecommendationCandidate, result: SourceResult) -> float | None:
    if result.vector_scores is None or item.locator.kind not in {"session_message", "memory_record", "activity_summary"}:
        return None
    key = str(item.locator.secondary) if item.locator.kind == "session_message" else item.locator.primary
    hit = result.vector_scores.get(key)
    return hit[1] if hit is not None and hit[0] == item.revision else None


def score_candidate(
    item: RecommendationCandidate, result: SourceResult | None, lexical: LexicalQuery | None,
    config: RetrievalConfig, path: Fusion,
) -> tuple[float, bool]:
    """Return relevance and whether the candidate clears the fusion threshold."""
    coverage = lexical.coverage(item.private_text or item.description) if lexical is not None else 0.0
    if path == "score":
        cosine = _snapshot_cosine(item, result) if result is not None else None
        alpha = config.fusion_alpha
        score = alpha * cosine + (1 - alpha) * coverage if cosine is not None else coverage
        passed = score >= config.fusion_threshold
    else:
        score = rrf_score(item) * 60 + 0.30 * coverage
        passed = True
    tier = max(0, min(2, item.workspace_tier))
    utility = max(-0.1, min(0.1, item.utility)) if isfinite(item.utility) else 0.0
    return score + 0.12 * (2 - tier) + utility, passed


def score_pool(
    session_result: SourceResult,
    activity_result: SourceResult,
    plan: QueryPlan | None = None,
    memory_result: SourceResult | None = None,
    config: RetrievalConfig | None = None,
) -> tuple[tuple[RecommendationCandidate, float], ...]:
    """Rank the eligible candidates before truncating the shared pool."""
    if plan is not None and not plan.should_recall:
        return ()
    config = config or resolve_retrieval_config(plan, os.environ)
    lexical = LexicalQuery.from_text(plan.query, use_switches=True) if plan else None
    sources = {"session": session_result, "activity": activity_result, "memory": memory_result}
    path = fusion_path(config, *sources.values())
    pages = memory_result.pages if memory_result is not None else None
    sources["page"] = pages
    page_path = fusion_path(config, pages)
    lexicals = {name: result.lexical if result and result.lexical is not None else lexical
                for name, result in sources.items()}
    lexicals["habit"] = lexicals["activity"]
    minimum_coverage = _number("LEXICAL_MIN_COVERAGE", 0.0)
    recent = plan is None or plan.include_recent
    # A named topic that matched nothing in a multi-day window is a question to
    # abstain on, not one to fill with whatever else happened then.
    if (plan is not None and recent and plan.intent == "temporal" and lexical is not None and lexical.terms
            and (not plan.time_end or plan.time_end - plan.time_start > 86400)
            and not any(plan.contains(item.timestamp)
                        for result in (session_result, activity_result, memory_result) if result is not None
                        for item in result.relevance)):
        recent = False
    pool: list[RecommendationCandidate] = []
    for source_name, result in sources.items():
        if result is None:
            continue
        channels = [("lexical", result.relevance)]
        if recent and source_name != "page":
            channels.append(("recent", result.recency))
        for channel, values in channels:
            if lexical is not None and lexical.anchors:
                values = tuple(item for item in values
                               if lexical.matches_anchors(item.private_text or item.description))
            values = sorted(values, key=_order)
            if plan is not None:
                values.sort(key=lambda item: not plan.contains(item.timestamp))
            for rank, item in enumerate(values[:40], 1):
                if item.source != ("memory" if source_name == "page" else source_name):
                    continue
                if not item.description.strip() or not isfinite(item.timestamp):
                    continue
                if plan is not None and (item.available_at > plan.cutoff or not (
                        plan.contains if channel == "recent" else plan.allows)(item.timestamp)):
                    continue
                if channel == "recent" and item.workspace_tier >= 2 and (plan is None or plan.intent == "resume"):
                    continue
                ranks = (
                    item.channel_ranks
                    if channel == "lexical" and item.channel_ranks
                    else ((f"{source_name}-{channel}", rank),)
                )
                weighted = lexicals[source_name]
                if channel == "lexical" and minimum_coverage > 0 and weighted is not None and (
                        weighted.coverage(item.private_text or item.description) < minimum_coverage):
                    ranks = tuple((channel_name, rank) for channel_name, rank in ranks if not channel_name.endswith("-lexical"))
                    if not ranks:
                        continue
                pool.append(replace(item, channel_ranks=ranks, reason="recent" if channel == "recent" else "related"))
        habit = result.habit
        if habit is not None and habit.source == "habit" and habit.support_days >= 3:
            if plan is not None and plan.intent == "preference" and plan.contains(habit.timestamp):
                if (text_features(plan.query) & text_features(habit.description)
                        and (lexical is None or lexical.matches_anchors(habit.description))):
                    pool.append(replace(habit, channel_ranks=(("habit", 1),), reason="inferred"))
    candidates = []
    for item in fuse_candidates(tuple(pool)):
        domain = "page" if item.source == "memory" and item.topic_key == "page" else item.source
        value, passed = score_candidate(item, sources.get(domain), lexicals[domain], config,
                                        page_path if domain == "page" else path)
        # The period already relates its own records to the question.
        if passed or (plan is not None and plan.dated_topic and plan.contains(item.timestamp)):
            candidates.append((item, value))
    return tuple(sorted(candidates, key=lambda pair: (-pair[1], _key(pair[0]))))


def rank_pages(result: SourceResult, plan: QueryPlan, config: RetrievalConfig) -> SourceResult:
    """Apply the same scoring rules within the independent page channels."""
    absent = SourceResult("absent")
    ranked = [item for item, _ in score_pool(absent, absent, plan, SourceResult("absent", pages=result), config)]
    return replace(result, relevance=tuple(sorted(ranked, key=lambda item: not plan.contains(item.timestamp))[:3]))


class SelectedRows(tuple[RecommendationCandidate, ...]):
    """Tuple of selected candidates with the fold count for this build."""

    folded_by_page: int

    def __new__(cls, rows: list[RecommendationCandidate], folded_by_page: int):
        result = super().__new__(cls, rows)
        result.folded_by_page = folded_by_page
        return result


def select_rows(
    session_result: SourceResult,
    activity_result: SourceResult,
    plan: QueryPlan | None = None,
    memory_result: SourceResult | None = None,
    config: RetrievalConfig | None = None,
) -> tuple[RecommendationCandidate, ...]:
    """Select complementary records across all eligible sources."""
    ranked = score_pool(session_result, activity_result, plan, memory_result, config)[:_POOL_LIMIT]
    candidates = [item for item, _ in ranked]
    relevance = {_key(item): value for item, value in ranked}
    features = {_key(item): text_features(item.private_text or item.description) for item in candidates}
    chosen: list[RecommendationCandidate] = []
    seen: set[str] = set()
    cited: set[int] = set()
    folded = 0
    limit = min(6, max(0, plan.max_items)) if plan else 4

    def half_match(item: RecommendationCandidate) -> str:
        if plan is None or not plan.dated_topic:
            return ""
        return "topic" if not plan.contains(item.timestamp) else "period" if item.reason == "recent" else ""

    def turn(item: RecommendationCandidate) -> int:
        """Records matching both the topic and the period go first. Then the two kinds that
        match only one take turns: which of them the question is about is not known here."""
        half = half_match(item)
        return 1 + sum(half_match(other) == half for other in chosen) if half else 0

    while candidates and len(chosen) < limit:

        def score(item: RecommendationCandidate) -> tuple:
            words = features[_key(item)]
            redundancy = max(
                (len(words & features[_key(other)]) / max(1, len(words | features[_key(other)])) for other in chosen),
                default=0.0,
            )
            return (turn(item), -(relevance[_key(item)] - 0.65 * redundancy), _key(item))

        item = min(candidates, key=score)
        candidates.remove(item)
        normalized = _normalized(item.description)
        words = features[_key(item)]
        if normalized in seen or any(
            len(words & features[_key(other)]) / max(1, len(words | features[_key(other)])) >= 0.88 for other in chosen
        ):
            continue
        if item.locator.kind == "session_message" and item.locator.secondary in cited:
            folded += 1
            continue
        seen.add(normalized)
        if item.source == "memory" and item.topic_key == "page":
            cited.update(item.cited_messages)
        chosen.append(replace(item, slot=f"R{len(chosen) + 1}"))
    return SelectedRows(chosen, folded)
