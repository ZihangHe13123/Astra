import asyncio
from datetime import UTC, datetime
from functools import partial
import sqlite3
from types import SimpleNamespace

import pytest

from agent.cli.context_index_commands import execute_context_index_command
from agent.runtime.context_index import broker as broker_module
from agent.runtime.context_index import sqlite_reader
from agent.runtime.context_index.activity_source import ActivityRecommendationReader
from agent.runtime.context_index.activity_source import _is_deadline as activity_deadline
from agent.runtime.context_index.memory_search import search_observer
from agent.runtime.context_index.record_source import RecordSource
from agent.runtime.context_index.session_source import SessionRecommendationSource
from agent.runtime.context_index.session_source import _is_deadline as session_deadline
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.memory import MemoryStore
from agent.runtime.tools import memory as memory_tools
from agent.runtime.tools.registry import ToolRegistry


def test_preexpired_stage_has_the_same_category_as_an_actual_sqlite_interrupt(monkeypatch):
    clock = [1.0]
    monkeypatch.setattr(sqlite_reader.time, "perf_counter", lambda: clock[0])
    connection = sqlite3.connect(":memory:")
    try:
        budget = sqlite_reader.ReadBudget(connection, 10)
        clock[0] = 2.0
        with pytest.raises(sqlite3.DatabaseError) as caught:
            with budget.stage("event"):
                pytest.fail("expired stage executed")
        assert activity_deadline(caught.value)
        assert session_deadline(caught.value)
        assert budget.stages[0].error_category == "deadline"
    finally:
        connection.close()


@pytest.fixture
def records(tmp_path):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    # Give SQLite enough work to invoke its real progress handler.
    for index in range(128):
        store.add_record(kind="observation", content=f"Synthetic inventory label {index}.")
    target = store.add_record(kind="observation", content="The porcelain saucer is on the shelf.")
    return store, target


@pytest.mark.parametrize("interrupt", [False, True])
def test_broker_reports_record_deadline_and_preserves_the_healthy_hit(records, tmp_path, monkeypatch, interrupt):
    store, target = records
    if interrupt:
        monkeypatch.setattr(broker_module, "RecordSource", partial(RecordSource, deadline_ms=0))
    broker = broker_module.ContextIndexBroker(
        "session", 900, SessionRecommendationSource(tmp_path / "sessions.db"),
        ActivityRecommendationReader(tmp_path / "activity.db"), source_deadline_seconds=5,
    )
    pack = asyncio.run(broker.build("porcelain saucer", "request", "current", WorkspaceIdentity("repo", "", "repo"),
                                    datetime.now(UTC), frozenset(), memory_path=store.path))
    trace = broker.last_trace
    assert trace is not None
    why, err = execute_context_index_command(SimpleNamespace(context_index_broker=broker), ["why"])
    assert not err
    if interrupt:
        assert trace.source_errors == {"memory": "deadline"}
        assert "Source memory: error (deadline)" in why and not pack.rows
    else:
        assert not trace.source_errors and "Source memory: available" in why
        assert [(row.memory_id, row.channels) for row in pack.rows] == [(target.record_id, ("memory-lexical",))]


def test_active_search_preserves_the_timed_out_message_for_a_sqlite_interrupt(records, monkeypatch):
    store, _ = records
    registry = ToolRegistry()
    memory_tools.register_memory_tools(registry, store, session_id=lambda: "session", workspace_key=lambda: "repo")
    # The explicit lexical path reaches SQLite even with a zero read budget.
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "lexical")
    monkeypatch.setattr(memory_tools, "_SEARCH_READ_MS", 0)
    seen = []
    token = search_observer.set(lambda lookup, verified: seen.append(lookup.lexical.status))
    try:
        response = asyncio.run(registry.execute("memory", {"action": "search", "query": "porcelain saucer"}))
    finally:
        search_observer.reset(token)
    assert seen == ["timeout"]
    assert response["code"] == "memory_unavailable" and response["retryable"]
    assert "The search of saved memories timed out. An unfinished search leaves matches unknown." in response["error"]
