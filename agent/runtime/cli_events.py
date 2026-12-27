"""Drain CLI stdout and stderr concurrently without ever spooling tool payloads to disk."""

from __future__ import annotations

import json
import os
import selectors
import subprocess
from collections.abc import Callable, Iterator


def keep_tail(buffer: bytearray, chunk: bytes) -> None:
    buffer.extend(chunk[-8192:])
    del buffer[:-8192]


def startup_error(tail: bytearray) -> str:
    """Only for failures before any tool activity. Keep existing masking for credentials in diagnostics."""
    from agent.runtime.activity_store import _redact_text

    return _redact_text(tail.decode("utf-8", "replace").strip())[-1500:]


def events(proc: subprocess.Popen, diagnostics: bytearray, *, limit: int = 2 * 1024 * 1024,
           incomplete: Callable[[], None] | None = None, stderr_tail: bytearray | None = None) -> Iterator[dict]:
    """Skip oversized, malformed and partial events. Children holding pipes cannot keep a finished CLI alive."""
    assert proc.stdout is not None and proc.stderr is not None
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        selector.register(proc.stderr, selectors.EVENT_READ)
        partial = bytearray()
        oversized = False
        remaining = 4 * 1024 * 1024  # more than both pipe buffers at exit
        while selector.get_map() and remaining > 0:
            ended = proc.poll() is not None
            ready = selector.select(0 if ended else 0.25)
            if ended and not ready:
                break
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                if ended:
                    remaining -= len(chunk)
                if key.fileobj is proc.stderr:
                    diagnostics.extend(chunk[:8192 - len(diagnostics)])
                    if stderr_tail is not None:
                        keep_tail(stderr_tail, chunk)
                    continue
                for line in chunk.splitlines(keepends=True):
                    if len(partial) + len(line) > limit:
                        oversized = True
                    if not oversized:
                        partial.extend(line)
                    if not line.endswith(b"\n"):
                        continue
                    try:
                        event = None if oversized else json.loads(partial)
                    except (ValueError, RecursionError):
                        event = None
                    if isinstance(event, dict):
                        yield event
                    elif incomplete and (oversized or partial.strip()):
                        incomplete()
                    partial.clear()
                    oversized = False
        if incomplete and (oversized or partial.strip()):
            incomplete()
