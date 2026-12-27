"""Segment matching shared by project guidance and file search."""

from __future__ import annotations

import fnmatch
from collections.abc import Sequence


def match_segments(parts: Sequence[str], segments: Sequence[str], *, case_sensitive: bool = False) -> bool:
    match = fnmatch.fnmatchcase if case_sensitive else fnmatch.fnmatch
    # Track reachable path positions so several ** segments do not multiply
    # recursive calls. A double star can also consume no segments at all.
    positions = {0}
    for segment in segments:
        if segment == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {i + 1 for i in positions if i < len(parts) and match(parts[i], segment)}
            if not positions:
                return False
    return len(parts) in positions
