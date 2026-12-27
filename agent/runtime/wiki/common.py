"""Common types and serialization for session digests and wiki pages."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import json
from pathlib import Path

GRADES = ("assistant", "external", "verified")
SECTIONS = ("current", "history", "open")
PAGE_TYPES = ("project", "topic", "environment")
PAGE_SCOPES = ("project", "global")
ARCHIVE_SKEW = 3600  # The journal and Recall timestamp the same input independently.


class InputError(ValueError):
    """Invalid input for wiki consolidation."""


def child(root: Path, *parts: str) -> Path:
    path = root.joinpath(*parts)
    if not path.resolve().is_relative_to(root.resolve()):
        raise InputError("A session path escapes its directory.")
    return path


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def compact(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def input_identity(session: str, workspace: str, root: str, branch: str, receipts: dict[int, str]) -> str:
    fields = [session, workspace, root, branch, sorted(receipts.items())]
    return sha256(compact(fields).encode()).hexdigest()


@dataclass(frozen=True)
class Window:
    until: date
    days: int

    def __post_init__(self):
        if self.days < 1:
            raise InputError("Window must contain at least one calendar day.")

    @property
    def dates(self) -> list[str]:
        return [(self.until - timedelta(days=i)).isoformat() for i in reversed(range(self.days))]

    def contains(self, ts: float) -> bool:
        start = datetime.combine(self.until - timedelta(days=self.days - 1), time.min)
        end = datetime.combine(self.until + timedelta(days=1), time.min)
        return start.timestamp() <= ts < end.timestamp()


def local_day(ts: float) -> str:
    return datetime.fromtimestamp(ts).date().isoformat()
