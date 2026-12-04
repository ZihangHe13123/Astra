"""One warm encoding per recommendation request, shared across source workers."""
from __future__ import annotations

from contextvars import ContextVar
import os
import threading
import time
from collections.abc import Sequence

from . import embedder

_slots = threading.BoundedSemaphore(2)
current_embedding: ContextVar["QueryEmbedding | None"] = ContextVar("context_index_embedding", default=None)

QUERY_INSTRUCTION = (
    "Given a message a user sent to their personal assistant, retrieve the user's own memories and earlier "
    "conversation messages that help respond to it"
)


def query_encoding_input(query: str) -> str:
    if os.getenv("ASTRA_CONTEXT_INDEX_QUERY_INSTRUCTION") == "on":
        return f"Instruct: {QUERY_INSTRUCTION}\nQuery:{query}"
    return query


def encode_search_query(backend: embedder.Embedder, query: str, deadline: float) -> Sequence[float] | None:
    """Wait for a shared slot, releasing it only after the worker's encode returns."""
    remaining = deadline - time.perf_counter()
    if remaining <= 0 or not _slots.acquire(timeout=remaining):
        raise TimeoutError
    try:
        if time.perf_counter() >= deadline:
            raise TimeoutError
        rows = backend.encode([query_encoding_input(query)])
        return rows[0] if rows else None
    finally:
        _slots.release()


class QueryEmbedding:
    def __init__(self, query: str, budget_seconds: float = 0.2) -> None:
        self.query = query
        self._deadline = time.monotonic() + budget_seconds
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._started = False
        self._value: Sequence[float] | None = None

    def get(self) -> Sequence[float] | None:
        with self._lock:
            owner = not self._started
            self._started = True
        if owner:
            acquired = _slots.acquire(blocking=False)
            try:
                backend = embedder.ready_embedder()
                if acquired and backend is not None:
                    rows = backend.encode([self.query])
                    self._value = rows[0] if rows else None
            except Exception:
                self._value = None
            finally:
                if acquired:
                    _slots.release()
                self._done.set()
        else:
            self._done.wait(max(0.0, self._deadline - time.monotonic()))
        return self._value if self._done.is_set() else None
