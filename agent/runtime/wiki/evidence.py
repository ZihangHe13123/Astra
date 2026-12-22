"""Select the evidence for one claim without reading its text or any storage."""

from collections.abc import Iterable
from dataclasses import dataclass

from .common import GRADES, local_day


@dataclass(frozen=True)
class EvidenceRef:
    grade: str
    ts: float | None
    ref: str


def evidence_day(ts: float | None) -> str:
    """An absent, invalid or unrepresentable Unix timestamp has no local day."""
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
        try:
            return local_day(ts)
        except (OverflowError, OSError, ValueError):
            pass
    return ""


def select_evidence(refs: Iterable[EvidenceRef]) -> EvidenceRef | None:
    """Choose from sources already checked for validity, visibility and withdrawal.

    Keep the highest grade even if none of its references has a reliable time.
    Break equal-time ties by stable source ID, independent of traversal order.
    """
    candidates = (
        EvidenceRef(r.grade, r.ts if evidence_day(r.ts) else None, r.ref)
        for r in refs if r.grade in GRADES and isinstance(r.ref, str) and r.ref.strip()
    )
    return min(candidates, key=lambda r: (-GRADES.index(r.grade), -(r.ts or 0), r.ref), default=None)
