"""Small, model-safe loaded-runtime identity; never reads environment/config."""

import hashlib
import os
import time
import uuid
from pathlib import Path

from .execution_limits import execution_limits

_ROOT = Path(__file__).resolve().parents[2]


def _source_digests() -> dict[str, str]:
    """Hash relative names and contents once, including new and removed modules."""
    source = hashlib.sha256()
    sandbox = hashlib.sha256()
    for directory in ("agent/runtime", "agent/cli", "agent/sandbox"):
        for path in sorted((_ROOT / directory).rglob("*.py")):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                content = hashlib.sha256(path.read_bytes()).digest()
            except OSError:
                content = b"<unavailable>"
            entry = path.relative_to(_ROOT).as_posix().encode("utf-8", "surrogateescape") + b"\0" + content
            source.update(entry)
            if directory == "agent/sandbox":
                sandbox.update(entry)
    return {"source_sha256": source.hexdigest(), "sandbox_source_sha256": sandbox.hexdigest()}


# Freeze at import/startup, not at /doctor invocation after files have changed.
_LOADED = {
    "pid": os.getpid(),
    "run_id": uuid.uuid4().hex,
    "loaded_at": time.time(),
    **_source_digests(),
}


def runtime_identity(*, compare_disk: bool = False) -> dict:
    result = {**_LOADED, "execution_limits": execution_limits()}
    if compare_disk:
        current = _source_digests()
        for name in ("source", "sandbox_source"):
            key = f"{name}_sha256"
            result[f"disk_{key}"] = current[key]
            result[f"{name}_changed"] = current[key] != _LOADED[key]
    return result
