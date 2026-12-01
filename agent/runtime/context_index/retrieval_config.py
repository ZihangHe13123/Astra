"""Resolve Context Index retrieval settings from a request plan and overrides."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from math import isfinite, isnan
from typing import Literal

from .query import QueryPlan

Fusion = Literal["rrf", "score"]

_MINIMUM_SIMILARITY = "ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY"
_FUSION = "ASTRA_CONTEXT_INDEX_FUSION"
_FUSION_ALPHA = "ASTRA_CONTEXT_INDEX_FUSION_ALPHA"
_FUSION_THRESHOLD = "ASTRA_CONTEXT_INDEX_FUSION_THRESHOLD"


@dataclass(frozen=True)
class RetrievalConfig:
    tier: Literal["default", "time_anchored"]
    minimum_similarity: float
    fusion: Fusion
    fusion_alpha: float
    fusion_threshold: float
    overrides: tuple[str, ...] = ()


_DEFAULT = RetrievalConfig("default", 0.60, "score", 0.8, 0.55)
_TIME_ANCHORED = RetrievalConfig("time_anchored", 0.75, "rrf", 0.7, 0.0)


def _resolve(defaults: RetrievalConfig, environ: Mapping[str, str]) -> RetrievalConfig:
    overrides: list[str] = []

    def number(name: str, fallback: float, *, similarity: bool = False) -> float:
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

    minimum = number(_MINIMUM_SIMILARITY, defaults.minimum_similarity, similarity=True)
    fusion = defaults.fusion
    raw_fusion = environ.get(_FUSION)
    if raw_fusion in ("rrf", "score"):
        fusion = "score" if raw_fusion == "score" else "rrf"
        overrides.append(_FUSION)
    alpha = number(_FUSION_ALPHA, defaults.fusion_alpha)
    threshold = number(_FUSION_THRESHOLD, defaults.fusion_threshold)
    return RetrievalConfig(defaults.tier, minimum, fusion, alpha, threshold, tuple(overrides))


def resolve_retrieval_config(plan: QueryPlan | None, environ: Mapping[str, str]) -> RetrievalConfig:
    """Apply explicit overrides to the tier selected by the request's plan."""
    return _resolve(_TIME_ANCHORED if plan is not None and plan.include_recent else _DEFAULT, environ)


def retrieval_config_metadata(environ: Mapping[str, str]) -> dict[str, dict[str, object]]:
    return {tier.tier: asdict(_resolve(tier, environ)) for tier in (_DEFAULT, _TIME_ANCHORED)}


@dataclass(frozen=True)
class RetrievalStrategy:
    config: RetrievalConfig
    selection_path: Fusion = "rrf"

    def metadata(self) -> dict[str, object]:
        return {**asdict(self.config), "selection_path": self.selection_path}
