"""Opaque identity that distinguishes equal session names in different namespaces."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path


# The colon is outside the interactive name grammar. A retained archive keeps
# its original ID and messages but can never be reopened as a new local chat.
RETAINED_PREFIX = "astra-retained:"


def retained_sql(has_source_key: bool = True) -> str:
    """Retired archives stay searchable by hand. Automatic readers join sessions as s."""
    return f"(s.source_session_key IS NOT NULL AND s.source_session_key GLOB '{RETAINED_PREFIX}*')" if has_source_key else "0"


def session_key(path: str | Path | None) -> str:
    if not path:
        return ""
    return hashlib.sha256(os.path.normcase(str(Path(path).resolve())).encode()).hexdigest()
