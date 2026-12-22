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


def _encode(backend: embedder.Embedder, text: str, *, wait_until: float | None = None) -> Sequence[float] | None:
    # Replay clients implement the original encode-only interface.
    if wait_until is not None and isinstance(backend, embedder.Embedder):
        rows = backend.encode_checked([text], wait_until=wait_until)
    else:
        encode = getattr(backend, "encode_checked", backend.encode)
        rows = encode([text])
    return rows[0] if rows else None


def encode_search_query(backend: embedder.Embedder, query: str, deadline: float, *,
                        wait_until: float | None = None) -> Sequence[float] | None:
    """Wait for a shared slot, releasing it only after the worker's encode returns."""
    remaining = deadline - time.perf_counter()
    if remaining <= 0 or not _slots.acquire(timeout=remaining):
        raise TimeoutError
    try:
        if time.perf_counter() >= deadline:
            raise TimeoutError
        return _encode(backend, query_encoding_input(query), wait_until=wait_until)
    finally:
        _slots.release()


class QueryEmbedding:
    def __init__(self, query: str, budget_seconds: float = 0.2) -> None:
        self.query = query
        self._deadline = time.monotonic() + budget_seconds
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._started = False
        self._result: tuple[Sequence[float] | None, str] = (None, "busy")

    def get(self) -> Sequence[float] | None:
        return self.result()[0]

    def result(self) -> tuple[Sequence[float] | None, str]:
        """Share the vector or its failure across readers, without a global last error."""
        # A snapshot read can outlive its broker request in a worker thread.
        if time.monotonic() >= self._deadline:
            return None, "timeout"
        with self._lock:
            owner = not self._started
            self._started = True
        if not owner:
            if not self._done.wait(max(0.0, self._deadline - time.monotonic())):
                return None, "timeout"
            return self._result
        acquired = _slots.acquire(blocking=False)
        try:
            if acquired:
                backend = embedder.ready_embedder()
                if backend is None:
                    self._result = None, "cold"
                else:
                    vector = _encode(backend, self.query)
                    self._result = vector, "" if vector is not None else "encode_error"
        except embedder.EmbeddingUnavailable as exc:
            self._result = None, exc.reason
        except TimeoutError:
            self._result = None, "timeout"
        except Exception:
            self._result = None, "encode_error"
        finally:
            if acquired:
                _slots.release()
            self._done.set()
        return self._result
