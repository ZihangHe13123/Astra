"""All retrieval paths share the same explicit HTTP embedding destination."""
import asyncio
from contextlib import closing
from datetime import UTC, datetime
import json
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from agent.runtime.context_index import embedder, semantic_indexer
from agent.runtime.context_index.factory import create_context_index_broker
from agent.runtime.context_index.query_embedding import QueryEmbedding
from agent.runtime.context_index.semantic_index import rebuild_source
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.session_recall import SessionRecall
from agent.runtime.tools import session_recall
from tests.test_memory_search import _setup


REMOTE = "https://embed.example.invalid/v1"
ALLOW = "ASTRA_EMBEDDING_ALLOWED_EXTERNAL_URL"


@pytest.fixture
def http(tmp_path, monkeypatch):
    sent = []

    def capture(request):
        texts = json.loads(request.content)["input"]
        sent.extend(texts)
        return httpx.Response(200, json={"data": [
            {"index": i, "embedding": [1.0, 0.0]} for i in range(len(texts))
        ]})

    monkeypatch.setenv("ASTRA_EMBEDDING_BACKEND", "llamacpp")
    monkeypatch.setenv("ASTRA_EMBEDDING_BASE_URL", REMOTE)
    monkeypatch.delenv(ALLOW, raising=False)
    monkeypatch.setenv(embedder.ENV_SWITCH, "on")
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_VECTORS_DB", str(tmp_path / "vectors.db"))
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_SESSIONS_DB", str(tmp_path / "sessions.db"))
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_SOURCE_MS", "2000")
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "off")
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "hybrid")
    monkeypatch.delenv("ASTRA_SESSION_SEARCH_MODE", raising=False)
    inner = embedder._HttpBackend()
    inner.load()
    inner.client.close()
    with httpx.Client(transport=httpx.MockTransport(capture), trust_env=False) as client:
        inner.client = client
        ready = embedder.Embedder(inner)
        monkeypatch.setattr(embedder, "_instance", ready)
        yield SimpleNamespace(inner=inner, ready=ready, sent=sent)


@pytest.mark.parametrize("url", ["http://localhost:8088/v1", "http://127.0.0.1/v1", "http://[::1]:8088/v1"])
def test_local_embeddings_need_no_external_permission(http, url):
    http.inner.url = url
    assert QueryEmbedding("marble clock").get() == (1.0, 0.0)
    assert http.sent == ["marble clock"]


def test_warm_client_checks_destination_at_send_time_and_limits_diagnostics(http, monkeypatch, caplog):
    with caplog.at_level("WARNING", logger=embedder.__name__):
        monkeypatch.setenv(ALLOW, "true")
        assert QueryEmbedding("private query").result() == (None, "external_endpoint")
        monkeypatch.setenv(ALLOW, REMOTE + "/")
        assert http.ready.encode(["allowed"]) == [(1.0, 0.0)]
        http.inner.url = REMOTE + "2"
        assert http.ready.encode(["different path"]) is None
        http.inner.url = "https://other.example.invalid/v1"
        assert http.ready.encode(["different host"]) is None
        http.inner.url = REMOTE
        monkeypatch.delenv(ALLOW)
        assert http.ready.encode(["after revocation"]) is None
    assert http.sent == ["allowed"]
    assert ALLOW in caplog.text
    assert "private query" not in caplog.text and "example.invalid" not in caplog.text


@pytest.mark.parametrize("approved", [False, True])
def test_search_and_automatic_recommendations_share_one_destination_policy(
    tmp_path, monkeypatch, http, approved,
):
    store, registry = _setup(tmp_path)
    memory = "The porcelain clock is blue."
    store.add_record(kind="preference", content=memory)
    with closing(SessionRecall(tmp_path / "sessions.db")) as sr:
        sr.init_db()
        sid = sr.get_or_create_session("old", workspace_key="repo-a")
        sr.log_message(sid, "user", "The garden has several trees.", timestamp=time.time()-60)
        monkeypatch.setattr(session_recall, "_SR", sr)
        session_recall.register_session_recall_tools(registry)
        # Seed a real index without routing any source text to the HTTP transport.
        local = SimpleNamespace(encode=lambda texts: [[1.0, 0.0] for _ in texts])
        for source, path in (("memory", store.path), ("session", sr.db_path)):
            rebuild_source(path, tmp_path / "vectors.db", source, backend=local)
        if approved:
            monkeypatch.setenv(ALLOW, REMOTE)
        result = asyncio.run(registry.execute("memory", {"action": "search", "query": "porcelain clock"}))
        assert not result["error"] and memory in result["output"]
        assert http.sent == (["porcelain clock"] if approved else [])
        http.sent.clear()
        result = asyncio.run(registry.execute("session_search", {"source_type": "astra", "query": "green apples"}))
        assert not result["error"]
        assert http.sent == (["green apples"] if approved else [])
        http.sent.clear()
        broker = create_context_index_broker(SimpleNamespace(mode="session", char_budget=900), tmp_path)
        pack = asyncio.run(broker.build("porcelain clock", "one", "current", WorkspaceIdentity("repo-a", "", "repo"),
                                        datetime.now(UTC), frozenset(), memory_path=store.path))
        assert memory in pack.rendered
        assert http.sent == (["porcelain clock"] if approved else [])
        if not approved:
            assert broker.last_trace.semantic_errors["memory"] == "external_endpoint"


@pytest.mark.parametrize("approved", [False, True])
def test_background_indexing_does_not_transmit_records_without_permission(tmp_path, monkeypatch, http, approved):
    class OneCycle(threading.Event):
        def wait(self, timeout=None):
            return True

    monkeypatch.setattr(semantic_indexer, "_threads", {})
    monkeypatch.setattr(semantic_indexer, "_stop", OneCycle())
    vectors = tmp_path / "vectors.db"
    vectors.touch()
    if approved:
        monkeypatch.setenv(ALLOW, REMOTE)
    store, _ = _setup(tmp_path)
    memory, page, old = "A maple desk.", "A steel bed.", "A cedar door."
    store.add_record(kind="observation", content=memory)
    store.record_store.add(kind="page", content=page)
    with closing(SessionRecall(tmp_path / "sessions.db")) as sr:
        sr.init_db()
        sid = sr.get_or_create_session("old")
        sr.log_message(sid, "user", old, timestamp=time.time()-60)
        thread = semantic_indexer.start_background(sr.db_path, store.path, vectors)
        if thread is not None:
            thread.join(5)
            assert not thread.is_alive()
    assert sorted(http.sent) == (sorted([memory, page, old]) if approved else [])


def test_unapproved_warmup_and_direct_indexing_cannot_send(http, tmp_path, monkeypatch):
    vectors = tmp_path / "vectors.db"
    vectors.touch()
    thread = embedder.start_warm()
    assert thread is not None
    thread.join(5)
    assert not thread.is_alive()
    assert not http.sent
    store, _ = _setup(tmp_path)
    store.add_record(kind="observation", content="A private archived record.")
    with pytest.raises(RuntimeError):
        rebuild_source(store.path, vectors, "memory")
    assert not http.sent
    monkeypatch.setenv(ALLOW, REMOTE)
    assert rebuild_source(store.path, vectors, "memory")["encoded"] == 1
    assert http.sent == ["A private archived record."]
