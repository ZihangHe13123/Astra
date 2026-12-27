"""The small set of facts that can leave an outside tool stream. No task text, tool output or provider IDs."""

from __future__ import annotations

import re
import time
from collections.abc import Callable

CATEGORIES = frozenset({"read", "write", "edit", "delete", "move", "search", "command", "fetch", "tool", "agent"})
PHASE = {"requested": 0, "started": 1, "launched": 1, "returned": 2, "failed": 2, "denied": 3}
MAX_CALLS = 8192
_NAME = re.compile(r"[\w][\w .()+-]{0,89}\.[a-zA-Z0-9]{1,10}")
_PRIVATE = re.compile(r"secret|password|passwd|credential|token|api.?key|private.?key|^id_(rsa|ed25519)|"
                      r"^env\.|\.(key|pem|pfx|p12|env|kdbx)$|[a-z0-9]{32}|"
                      r"(?<![a-z0-9])(?:sk-|gh[opusr]_|github_pat_)[a-z0-9_-]{16,}|"
                      r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)


def filename(value: object) -> str:
    """Only structured local paths. Never interpret a command, a title or a URL as a path."""
    if not isinstance(value, str) or len(value) > 4096 or "://" in value or any(c in value for c in "?#\r\n\0"):
        return ""
    name = value.replace("\\", "/").rpartition("/")[2]
    return name if _NAME.fullmatch(name) and ".." not in name and not _PRIVATE.search(name) else ""


class Progress:
    """Provider IDs are used only in memory and numbered separately for each run."""

    def __init__(self, emit: Callable[..., None]):
        self.emit = emit
        self.calls: dict[str, int] = {}
        self.phases: dict[int, str] = {}

    def step(self, key: object, status: str, category: str, *, path: object = None, child: int = 0) -> None:
        if not isinstance(key, str) or not key or len(key) > 512 or status not in PHASE:
            return
        if key not in self.calls and len(self.calls) >= MAX_CALLS:
            return
        call = self.calls.setdefault(key, len(self.calls) + 1)
        prior = self.phases.get(call)
        if prior and PHASE[prior] >= PHASE[status]:
            return
        self.phases[call] = status
        name = filename(path) if category in {"read", "write", "edit", "delete", "move"} else ""
        self.emit(type="step", call=call, category=category if category in CATEGORIES else "tool",
                  status=status, at=time.time(), **({"file": name} if name else {}), **({"child": child} if child else {}))
