"""Resolve Context Index retrieval settings from a request plan and overrides."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from math import isfinite, isnan
from typing import Literal

from .query import QueryPlan

Fusion = Literal["rrf", "score"]

@dataclass(frozen=True)
class RetrievalConfig:
    tier: Literal["default", "time_anchored", "memory_search", "session_search"]
    minimum_similarity: float
    fusion: Fusion
    fusion_alpha: float
    fusion_threshold: float
    overrides: tuple[str, ...] = ()


_DEFAULT = RetrievalConfig("default", 0.60, "score", 0.8, 0.55)
_TIME_ANCHORED = RetrievalConfig("time_anchored", 0.75, "rrf", 0.7, 0.0)


def apply_retrieval_overrides(
    defaults: RetrievalConfig, environ: Mapping[str, str], *,
    prefix: str = "ASTRA_CONTEXT_INDEX_", minimum_name: str = "MEMORY_MIN_SIMILARITY",
) -> RetrievalConfig:
    overrides: list[str] = []

    def number(option: str, fallback: float, *, similarity: bool = False) -> float:
        name = prefix + option
        raw = environ.get(name)
        if raw is None:
            return fallback
        try:
            value = float(raw)
        except ValueError:
            return fallback
        if similarity:
            if isnan(value):
                return fallback
            value = min(1.0, max(0.3, value))
        elif not isfinite(value):
            return fallback
        overrides.append(name)
        return value

    minimum = number(minimum_name, defaults.minimum_similarity, similarity=True)
    fusion = defaults.fusion
    fusion_name = prefix + "FUSION"
    raw_fusion = environ.get(fusion_name)
    if raw_fusion in ("rrf", "score"):
        fusion = "score" if raw_fusion == "score" else "rrf"
        overrides.append(fusion_name)
    alpha = number("FUSION_ALPHA", defaults.fusion_alpha)
    threshold = number("FUSION_THRESHOLD", defaults.fusion_threshold)
    return RetrievalConfig(defaults.tier, minimum, fusion, alpha, threshold, tuple(overrides))


def resolve_retrieval_config(plan: QueryPlan | None, environ: Mapping[str, str]) -> RetrievalConfig:
    """Apply explicit overrides to the tier selected by the request's plan."""
    # A topic next to a date is as relevant as it is without the date; the window only orders.
    anchored = plan is not None and plan.include_recent and not plan.dated_topic
    defaults = _TIME_ANCHORED if anchored else _DEFAULT
    return apply_retrieval_overrides(defaults, environ)


def retrieval_config_metadata(environ: Mapping[str, str]) -> dict[str, dict[str, object]]:
    return {tier.tier: asdict(apply_retrieval_overrides(tier, environ)) for tier in (_DEFAULT, _TIME_ANCHORED)}


@dataclass(frozen=True)
class RetrievalStrategy:
    config: RetrievalConfig
    selection_path: Fusion = "rrf"

    def metadata(self) -> dict[str, object]:
        return {**asdict(self.config), "selection_path": self.selection_path}
