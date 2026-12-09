"""One-use, process-bound transport from the approving backend to its supervisor."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import struct
import tempfile
from contextlib import contextmanager

_MAX_PAYLOAD = 64 * 1024 * 1024


def _tag(key: bytes, payload_hash: bytes, pid: int, channel: bytes = b"") -> str:
    return hmac.digest(key, b"astra-supervisor-v1\0" + struct.pack(">Q", pid) + payload_hash + channel, "sha256").hex()


@contextmanager
def launch_input(spec: dict):
    payload = json.dumps(spec, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    if len(payload) > _MAX_PAYLOAD:
        raise ValueError("Supervisor launch input is too large")
    secret = secrets.token_bytes(32)
    hashed = hashlib.sha256(payload).digest()
    # Inherit an OS-owned temporary handle at stdin. No path or reusable key
    # is put in the working tree, process arguments, environment or manifest.
    with tempfile.TemporaryFile(mode="w+b") as stream:
        stream.write(secret + payload)
        stream.seek(0)
        yield stream, lambda pid, channel=b"": _tag(secret, hashed, pid, channel)


def open_launch(stream, tag: str, pid: int, channel: bytes = b"") -> dict:
    secret = stream.read(32)
    raw = stream.read(_MAX_PAYLOAD + 1)
    if (
        not isinstance(tag, str)
        or len(tag) != 64
        or len(secret) != 32
        or not raw
        or len(raw) > _MAX_PAYLOAD
        or not hmac.compare_digest(_tag(secret, hashlib.sha256(raw).digest(), pid, channel), tag)
    ):
        raise ValueError("Missing, invalid or consumed host supervisor handoff")
    spec = json.loads(raw)
    if not isinstance(spec, dict) or not isinstance(spec.get("parent_pid"), int):
        raise ValueError("Invalid supervisor owner")
    return spec
