"""Explicit search through the real tool, archived records and shared encoder."""

import asyncio
from datetime import UTC, datetime, timedelta
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agent.runtime.context_index import embedder, semantic_reader
from agent.runtime.context_index.activity_source import ActivityRecommendationReader
from agent.runtime.context_index.broker import ContextIndexBroker
from agent.runtime.context_index.memory_search import search_observer
from agent.runtime.context_index.query_embedding import query_encoding_input
from agent.runtime.context_index.semantic_index import rebuild_source
from agent.runtime.context_index.session_source import SessionRecommendationSource, content_fingerprint
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.tools import memory as memory_tools
from agent.runtime.tools.registry import ToolRegistry

from tests.test_memory_search import _setup

QUERY = "porcelain cup"
CONTENT = "The porcelain cup is on the shelf."
WORDS_ONLY = "This search used only words because the vector search was unavailable."
NEVER_INDEXED = "Memory search matches words here, not meaning"


class Encoder:
    def __init__(self):
        self.vectors = {}
        self.calls = []

    def encode(self, texts):
        self.calls.extend(texts)
        return [self.vectors.get(text, (1.0, 0.0)) for text in texts]


@pytest.fixture
def archive(tmp_path, monkeypatch):
    store, registry = _setup(tmp_path)
    vectors = tmp_path / "vectors.db"
    encoder = Encoder()
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_VECTORS_DB", str(vectors))
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_EMBEDDING", "on")
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "hybrid")
    monkeypatch.setattr(embedder, "_instance", encoder)
    monkeypatch.setattr(embedder, "get_embedder", lambda *a, **k: pytest.fail("Unexpected model start"))
    monkeypatch.setattr(embedder, "_default_backend", lambda: pytest.fail("Unexpected second backend"))
    return SimpleNamespace(store=store, registry=registry, vectors=vectors, encoder=encoder)


def index(archive):
    count = rebuild_source(archive.store.path, archive.vectors, "memory", backend=archive.encoder)["encoded"]
    archive.encoder.calls.clear()
    return count


async def search(registry, query=QUERY):
    traces = []
    token = search_observer.set(lambda lookup, verified: traces.append((lookup, verified)))
    try:
        response = await registry.execute("memory", {"action": "search", "query": query})
    finally:
        search_observer.reset(token)
    assert len(traces) == 1
    return response, *traces[0]


@pytest.mark.parametrize("mode", [None, "hybrid", "", "LEXICAL", " lexical ", "other"])
def test_default_search_uses_b_for_unset_or_unrecognized_mode(archive, monkeypatch, mode):
    record = add(archive)
    assert index(archive) == 1
    if mode is None:
        monkeypatch.delenv("ASTRA_MEMORY_SEARCH_MODE")
    else:
        monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", mode)
    response, lookup, _ = asyncio.run(search(archive.registry, "ceramic drinkware"))
    assert not response["error"] and record.record_id[:8] in response["output"]
    assert lookup.settings.mode == "hybrid" and lookup.settings.relaxation == "r1"
    ranking = lookup.settings.ranking
    assert (ranking.fusion, ranking.minimum_similarity, ranking.fusion_alpha, ranking.fusion_threshold) == (
        "rrf", 0.75, 0.7, 0.0,
    )
    assert lookup.fusion == "rrf" and lookup.vector is not None and lookup.vector.status == "available"
    assert archive.encoder.calls == ["ceramic drinkware"]


@pytest.mark.parametrize("off", ["off", "0", "false", "no", "", " OFF "])
def test_disabled_embeddings_have_the_same_output_as_explicit_lexical(archive, monkeypatch, off):
    record = add(archive)
    assert index(archive) == 1
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "lexical")
    expected = {}
    for query in (QUERY, "amber lantern"):
        response, lookup, _ = asyncio.run(search(archive.registry, query))
        assert not response["error"] and lookup.settings.mode == "lexical" and lookup.vector is None
        expected[query] = response["output"]
    assert record.record_id[:8] in expected[QUERY]
    assert expected["amber lantern"] == (
        "No saved memory mentions 'amber lantern'. Try other words, or session_search for earlier conversations."
    )
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "hybrid")
    monkeypatch.setenv(embedder.ENV_SWITCH, off)
    for query, text in expected.items():
        response, lookup, _ = asyncio.run(search(archive.registry, query))
        assert not response["error"] and response["output"] == text
        assert lookup.settings.mode == "lexical" and lookup.vector is None
    assert archive.encoder.calls == []


def add(archive, text=CONTENT, **kwargs):
    return archive.store.add_record(kind="observation", content=text, **kwargs)


def test_incremental_index_retimes_only_offsetless_memories(archive, monkeypatch):
    monkeypatch.setenv("AGENT_TIMEZONE", "UTC")
    stamp = "2024-03-06T00:30:00"
    local = add(archive, valid_from=stamp, last_confirmed_at=stamp)
    absolute = add(archive, "A glass on the desk.", valid_from=stamp + "Z", last_confirmed_at=stamp + "Z")
    assert index(archive) == 2

    monkeypatch.setenv("AGENT_TIMEZONE", "Pacific/Honolulu")
    assert index(archive) == 1
    result, lookup, _ = asyncio.run(search(archive.registry, "2024-03-06 ceramic drinkware"))
    assert not lookup.lexical.result.relevance
    # In Honolulu only the offsetless memory is from 03-06, so it comes first.
    assert -1 < result["output"].find(local.record_id[:8]) < result["output"].find(absolute.record_id[:8])
    assert index(archive) == 0


def test_a_partial_match_from_the_named_day_is_listed_before_a_full_match_from_another(archive, monkeypatch):
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "lexical")
    then = "2024-03-06T10:00:00+00:00"
    partial = add(archive, "The porcelain vase is chipped.", valid_from=then, last_confirmed_at=then)
    full = add(archive)
    result, _, _ = asyncio.run(search(archive.registry, "2024-03-06 porcelain cup"))
    assert -1 < result["output"].find(partial.record_id[:8]) < result["output"].find(full.record_id[:8])


def other_registry(archive, *, workspace="repo-a", hindsight=None):
    registry = ToolRegistry()
    memory_tools.register_memory_tools(
        registry, archive.store, session_id=lambda: "current", workspace_key=lambda: workspace,
        external=(lambda: hindsight) if hindsight else None,
    )
    return registry


def broker_for(archive):
    home = archive.store.path.parent
    sessions = home / "sessions.db"
    return ContextIndexBroker(
        "session", 900, SessionRecommendationSource(sessions),
        ActivityRecommendationReader(home / "activity.db"), source_deadline_seconds=1.0,
        semantic_reader=semantic_reader.SemanticReader(sessions, archive.vectors),
    )


async def broker_search(archive, query, active=frozenset()):
    broker = broker_for(archive)
    pack = await broker.build(query, "broker", "current", WorkspaceIdentity("repo-a", "", "repo-a"),
                              datetime.now(UTC), active, memory_path=archive.store.path)
    assert broker.last_trace is not None
    return pack, broker.last_trace


@pytest.mark.parametrize(("failure", "status", "reason"), [
    ("cold", "cold", ""),
    ("busy", "busy", ""),
    ("missing", "absent", ""),
    ("encode_error", "error", "encode_error"),
    ("encode_timeout", "timeout", "timeout"),
    ("no_numpy", "error", "dependency_unavailable"),
    ("read_error", "error", "database_error"),
    ("read_timeout", "timeout", "timeout"),
    ("external_endpoint", "error", "external_endpoint"),
])
def test_vector_failure_preserves_lexical_output_and_explains_an_empty_search(
    archive, monkeypatch, failure, status, reason, request,
):
    record = add(archive, "The porcelain saucer is on the shelf.")
    assert index(archive) == 1
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "lexical")
    lexical, lookup, _ = asyncio.run(search(archive.registry))
    assert record.record_id[:8] in lexical["output"] and lookup.relaxed is not None
    assert lookup.vector is None and not archive.encoder.calls
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "hybrid")
    if failure == "cold":
        monkeypatch.setattr(embedder, "_instance", None)
    elif failure == "busy":
        client = embedder.Embedder(archive.encoder)
        client._encode_lock.acquire()
        request.addfinalizer(client._encode_lock.release)
        monkeypatch.setattr(embedder, "_instance", client)
    elif failure == "missing":
        archive.vectors.unlink()
    elif failure == "encode_error":
        def broken(texts):
            raise RuntimeError("encode failed")
        monkeypatch.setattr(archive.encoder, "encode", broken)
    elif failure == "encode_timeout":
        monkeypatch.setattr(memory_tools, "_SEARCH_READ_MS", 180)
        monkeypatch.setattr(archive.encoder, "encode", lambda texts: time.sleep(0.24))
    elif failure == "no_numpy":
        monkeypatch.setitem(sys.modules, "numpy", None)
    elif failure == "read_error":
        archive.vectors.write_bytes(b"Not an SQLite vector archive.")
    elif failure == "read_timeout":
        monkeypatch.setattr(memory_tools, "_SEARCH_READ_MS", 180)
        monkeypatch.setattr(semantic_reader, "read_snapshot", lambda *a, **k: time.sleep(0.24))
    else:
        http = embedder._HttpBackend()
        http.url = "https://embeddings.example.invalid/v1"
        wrapped = embedder.Embedder(http)
        monkeypatch.setattr(wrapped, "encode", lambda *a: pytest.fail("Search sent query to an external endpoint"))
        monkeypatch.setattr(embedder, "_instance", wrapped)
    response, lookup, _ = asyncio.run(search(archive.registry))
    assert response["output"] == lexical["output"] and not response["error"]
    assert lookup.vector is not None and lookup.vector.status == status
    assert lookup.vector.result.error_category == reason
    assert lookup.relaxed is not None and lookup.fusion is None
    absent, _, _ = asyncio.run(search(archive.registry, "amber lantern"))
    assert "No saved memory mentions" in absent["output"]
    # Without an index nothing failed: the note says how to search, not that something is broken.
    note, other = (NEVER_INDEXED, WORDS_ONLY) if failure == "missing" else (WORDS_ONLY, NEVER_INDEXED)
    assert note in absent["output"] and other not in absent["output"] and not absent["error"]
    if failure == "no_numpy":
        assert "NumPy" in absent["output"]
        assert any(stage.error_category == reason for stage in lookup.vector.result.stages)


def test_a_computer_without_an_embedding_model_is_not_told_that_something_failed(archive, monkeypatch):
    add(archive, "The porcelain saucer is on the shelf.")
    monkeypatch.setattr(embedder, "_instance", None)
    found, lookup, _ = asyncio.run(search(archive.registry))
    assert "porcelain saucer" in found["output"] and lookup.vector is not None and lookup.vector.status == "absent"
    empty, _, _ = asyncio.run(search(archive.registry, "amber lantern"))
    assert NEVER_INDEXED in empty["output"] and "unavailable" not in empty["output"]


def test_successful_empty_vector_search_still_scores_and_shows_unindexed_lexical_matches(archive, monkeypatch):
    add(archive, "An older stool is beside the desk.")
    assert index(archive) == 1
    for query in (QUERY, "amber lantern"):
        archive.encoder.vectors[query] = (0.0, 1.0)
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_FUSION", "score")
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_FUSION_THRESHOLD", "0.55")
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_FUSION", "rrf")
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_MEMORY_MIN_SIMILARITY", "0.99")
    new = add(archive)
    response, lookup, _ = asyncio.run(search(archive.registry))
    assert new.record_id[:8] in response["output"] and WORDS_ONLY not in response["output"]
    assert lookup.vector is not None and lookup.vector.status == "available"
    assert lookup.vector.result.relevance == () and lookup.fusion == "score"
    assert lookup.settings.ranking.minimum_similarity == 0.75
    assert sum(row.candidate.identity == new.record_id for row in lookup.ranked) == 1
    empty, lookup, _ = asyncio.run(search(archive.registry, "amber lantern"))
    assert lookup.fusion == "score" and "No saved memory mentions" in empty["output"]
    assert WORDS_ONLY not in empty["output"]


def test_search_encodes_the_exact_tool_input_and_context_index_still_hides_it(archive, monkeypatch):
    record = add(archive)
    assert index(archive) == 1
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_QUERY_INSTRUCTION", "on")
    query = f"  {CONTENT}  "
    response, lookup, _ = asyncio.run(search(archive.registry, query))
    assert record.record_id[:8] in response["output"]
    assert archive.encoder.calls == [query_encoding_input(query)]
    assert [item.candidate.channel_ranks for item in lookup.ranked] == [
        (("memory-lexical", 1), ("memory-vector", 1)),
    ]
    pack, trace = asyncio.run(broker_search(archive, CONTENT))
    assert [row.channels for row in pack.rows] == [("memory-lexical",)]
    assert trace.semantic_status["memory"] == "available"
    pack, _ = asyncio.run(broker_search(archive, CONTENT, frozenset({content_fingerprint(CONTENT)})))
    assert not pack.rows


def test_search_does_not_apply_mmr_or_the_context_index_limit(archive):
    records = [add(archive, f"A porcelain cup is on the shelf, position {i}.") for i in range(9)]
    assert index(archive) == 9
    response, lookup, verified = asyncio.run(search(archive.registry))
    assert len(lookup.ranked) == 9
    assert len(verified.records) == 8 and response["output"].count("\n- #") == 8
    assert {r.record_id for r in verified.records} <= {r.record_id for r in records}


def test_cross_project_and_expired_records_are_filtered_in_both_lanes(archive):
    local = add(archive)
    foreign, _ = archive.store.remember(kind="observation", scope="project", workspace_key="repo-b",
                                        summary="Porcelain cup in the locked cabinet")
    expired = add(archive, "Porcelain cup left at a café.", valid_until="2000-01-01T12:00:00Z")
    assert index(archive) == 3
    response, lookup, _ = asyncio.run(search(archive.registry))
    assert local.record_id[:8] in response["output"] and not response["error"]
    assert lookup.vector is not None and lookup.vector.status == "available"
    for lane in (lookup.strict, lookup.vector):
        assert {item.identity for item in lane.result.relevance} == {local.record_id}
    foreign_response, _, _ = asyncio.run(search(other_registry(archive, workspace="repo-b")))
    assert foreign.record_id[:8] in foreign_response["output"]
    assert expired.record_id[:8] not in foreign_response["output"]


def test_vector_only_keeps_identifiers_and_quoted_anchors(archive):
    allowed = add(archive, "收货用 RX-407，mahogany 木盒放前台，玻璃杯另放。")
    same_quote = add(archive, "收货用 SX-304，mahogany 木盒拆开再放。")
    same_id = add(archive, "收货用 RX-407，纸箱放前台，玻璃杯另放。")
    assert index(archive) == 3
    for query, other in (("RX-407 morning 交接细节", same_id), ('"mahogany" morning 交接细节', same_quote)):
        response, lookup, _ = asyncio.run(search(archive.registry, query))
        assert allowed.record_id[:8] in response["output"]
        assert lookup.vector is not None
        assert {item.identity for item in lookup.vector.result.relevance} == {allowed.record_id, other.record_id}


def test_r1_relaxes_in_the_lexical_lane_and_r2_waits_for_an_empty_fusion(archive, monkeypatch):
    relaxed = add(archive, "The porcelain saucer is on the shelf.")
    semantic = add(archive, "A bowl made of glazed clay is stored in the kitchen.")
    archive.encoder.vectors[relaxed.content] = (0.0, 1.0)
    assert index(archive) == 2
    r1, first, _ = asyncio.run(search(archive.registry))
    assert first.relaxed is not None and relaxed.record_id[:8] in r1["output"]
    assert semantic.record_id[:8] in r1["output"]
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_RELAXATION", "r2")
    r2, second, _ = asyncio.run(search(archive.registry))
    assert second.relaxed is None and relaxed.record_id[:8] not in r2["output"]
    assert semantic.record_id[:8] in r2["output"]
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MIN_SIMILARITY", "0.99")
    archive.encoder.vectors[QUERY] = (0.71, 0.71)
    empty_fusion, second, _ = asyncio.run(search(archive.registry))
    assert second.relaxed is not None and relaxed.record_id[:8] in empty_fusion["output"]
    assert semantic.record_id[:8] not in empty_fusion["output"]


def test_lexical_error_preserves_verified_vector_hits_or_reports_unavailable(archive, monkeypatch):
    record = add(archive)
    assert index(archive) == 1
    from agent.runtime.context_index.models import SourceResult
    monkeypatch.setattr("agent.runtime.context_index.record_source.RecordSource.recommend",
                        lambda *args, **kwargs: SourceResult("error", error_category="database_error"))
    response, lookup, _ = asyncio.run(search(archive.registry))
    assert not response["error"] and record.record_id[:8] in response["output"]
    assert "The word-based part of this search could not be read." in response["output"]
    assert lookup.lexical.status == "error"
    archive.encoder.vectors[QUERY] = (0.0, 1.0)
    response, _, _ = asyncio.run(search(archive.registry))
    assert response["code"] == "memory_unavailable"
    monkeypatch.setattr(embedder, "_instance", None)
    response, _, _ = asyncio.run(search(archive.registry))
    assert response["code"] == "memory_unavailable"


@pytest.mark.parametrize("mode", ["lexical", "hybrid"])
@pytest.mark.parametrize("change", ["revise", "withdraw", "expire", "corrupt", "corrupt-with-hindsight"])
def test_final_verification_runs_after_hindsight(archive, monkeypatch, mode, change):
    stamp = datetime.now(UTC) + timedelta(seconds=1)

    class Clock(datetime):
        current = stamp

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(memory_tools, "datetime", Clock)
    until = (stamp + timedelta(minutes=1)).isoformat() if change == "expire" else None
    record = add(archive, valid_until=until)
    assert index(archive) == 1
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", mode)

    class Hindsight:
        async def recall(self, query, *, limit):
            assert query == QUERY and limit == 8
            if change == "revise":
                archive.store.revise(record.record_id, content="The porcelain cup moved to the cupboard.")
            elif change == "withdraw":
                assert archive.store.forget_record(record.record_id)
            elif change == "expire":
                Clock.current = stamp + timedelta(minutes=2)
            else:
                archive.store.path.write_bytes(b"Astra memory archive cannot be read.")
            if change == "corrupt-with-hindsight":
                return [SimpleNamespace(content="An independent Hindsight result.", kind="history")]
            return []

    response, lookup, verified = asyncio.run(search(other_registry(archive, hindsight=Hindsight())))
    assert lookup.top(8) and lookup.top(8)[0].identity == record.record_id
    assert record.record_id[:8] not in response["output"] and "cupboard" not in response["output"]
    assert verified.records == ()
    if change.startswith("corrupt"):
        assert (verified.invalid, verified.unread) == (0, 1)
        if change == "corrupt":
            assert response["code"] == "memory_unavailable"
        else:
            assert not response["error"] and "An independent Hindsight result." in response["output"]
            assert "The results above are from Hindsight." in response["output"]
    else:
        assert (verified.invalid, verified.unread) == (1, 0)
        assert "No saved memory mentions" in response["output"] and not response["error"]


def test_two_local_lanes_run_in_parallel_with_one_lexical_budget(archive, monkeypatch):
    from agent.runtime.context_index.record_source import RecordSource
    add(archive)
    assert index(archive) == 1
    original = RecordSource.recommend
    encoded = threading.Event()
    reading = threading.Event()
    finish_relaxed = threading.Event()
    budgets = []

    def read_words(self, plan, workspace, active, *, minimum=None):
        budgets.append((minimum, self.deadline_ms))
        if minimum is None:
            reading.set()
            assert encoded.wait(2)
            # Spend a known part of the budget before the relaxed read starts.
            time.sleep(0.1)
        else:
            assert finish_relaxed.wait(5)
        return original(self, plan, workspace, active, minimum=minimum)

    def encode(texts):
        assert reading.wait(2)
        encoded.set()
        return [(1.0, 0.0)]

    monkeypatch.setattr(RecordSource, "recommend", read_words)
    monkeypatch.setattr(archive.encoder, "encode", encode)
    monkeypatch.setattr(memory_tools, "_SEARCH_READ_MS", 1000)

    async def exercise():
        try:
            response, lookup, _ = await search(archive.registry, "cup garden")
            assert lookup.strict.status == "available" and lookup.strict.result.relevance == ()
            assert lookup.relaxed is not None and lookup.relaxed.status == "timeout"
            assert lookup.vector is not None and lookup.vector.status == "available"
            assert "The word-based part of this search could not be read." in response["output"]
            # The relaxed read gets what the strict read left of the same deadline, not a new budget.
            [(strict_minimum, strict_ms), (relaxed_minimum, relaxed_ms)] = budgets
            assert strict_minimum is None and relaxed_minimum == 1
            assert relaxed_ms <= strict_ms - 50
        finally:
            # Let the timed-out reader finish before asyncio.run joins its worker.
            finish_relaxed.set()

    asyncio.run(exercise())


def test_timed_out_searches_hold_the_same_slots_as_context_index(archive, monkeypatch):
    add(archive)
    assert index(archive) == 1
    started = threading.Event()
    let_finish = threading.Event()
    lock = threading.Lock()
    calls = []

    def encode(texts):
        with lock:
            calls.extend(texts)
            if len(calls) == 2:
                started.set()
        assert let_finish.wait(5)
        return [(1.0, 0.0)]

    monkeypatch.setattr(archive.encoder, "encode", encode)
    monkeypatch.setattr(memory_tools, "_SEARCH_READ_MS", 180)

    async def exercise():
        try:
            first = asyncio.create_task(search(archive.registry, QUERY))
            second = asyncio.create_task(search(archive.registry, "shelf cup"))
            assert await asyncio.to_thread(started.wait, 2)
            for response, lookup, _ in await asyncio.gather(first, second):
                assert not response["error"] and lookup.vector is not None and lookup.vector.status == "timeout"
            # Neither expired async caller may release a running thread's slot.
            (pack, broker_trace), (later, lookup, _) = await asyncio.gather(
                broker_search(archive, QUERY), search(archive.registry, "different words"),
            )
            assert pack.rows and broker_trace.semantic_status["memory"] == "busy"
            assert WORDS_ONLY in later["output"] and lookup.vector is not None and lookup.vector.status == "timeout"
            assert sorted(calls) == sorted([QUERY, "shelf cup"])
        finally:
            let_finish.set()

    asyncio.run(exercise())
    response, lookup, _ = asyncio.run(search(archive.registry))
    assert not response["error"] and lookup.vector is not None and lookup.vector.status == "available"


def test_simultaneous_searches_and_broker_keep_separate_queries_and_workspaces(archive):
    first, _ = archive.store.remember(kind="observation", scope="project", workspace_key="repo-a",
                                       summary="Tungsten lamp beside the window")
    second, _ = archive.store.remember(kind="observation", scope="project", workspace_key="repo-b",
                                        summary="Copper lamp on the desk")
    assert index(archive) == 2

    async def exercise():
        return await asyncio.gather(
            search(archive.registry, "tungsten lamp"),
            search(other_registry(archive, workspace="repo-b"), "copper lamp"),
            broker_search(archive, "window lamp"),
        )

    (left, _, left_verify), (right, _, right_verify), (pack, _) = asyncio.run(exercise())
    assert not left["error"] and not right["error"]
    assert [record.record_id for record in left_verify.records] == [first.record_id]
    assert [record.record_id for record in right_verify.records] == [second.record_id]
    assert {row.memory_id for row in pack.rows} == {first.record_id}
    assert archive.encoder.calls.count("tungsten lamp") == archive.encoder.calls.count("copper lamp") == 1
    # Context Index may legitimately skip encoding when the two slots are busy.
    assert set(archive.encoder.calls) <= {"tungsten lamp", "copper lamp", "window lamp"}
