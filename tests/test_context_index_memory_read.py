import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from functools import partial
import json
import sqlite3
from types import SimpleNamespace

import pytest

from agent.runtime.context_index import broker as broker_module, memory_search, record_source, sqlite_reader
from agent.runtime.context_index.activity_source import ActivityRecommendationReader
from agent.runtime.context_index.lexical import LexicalQuery, time_only_recent
from agent.runtime.context_index.query import plan_query
from agent.runtime.context_index.record_source import RecordSource
from agent.runtime.context_index.session_source import SessionRecommendationSource, content_fingerprint
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.learning_scope import learning_scope
from agent.runtime.memory import MemoryStore
from agent.runtime.tools import memory as memory_tools
from agent.runtime.tools.registry import ToolRegistry
from tests.context_index_memory_read_reference import SqlRecordSource


NOW = datetime.fromisoformat("2026-11-30T20:00:00+08:00")
BEFORE = "2026-11-27T12:00:00+08:00"
FUTURE = "2026-12-02T12:00:00+08:00"
QUERY = "porcelain saucer"


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    workspace = WorkspaceIdentity("local", str(tmp_path), "workshop")
    path = tmp_path / "records.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        # A minimal legacy archive permits SQL NULL in fields that new writers always fill.
        db.execute("""CREATE TABLE memory_records(id TEXT PRIMARY KEY, content TEXT, kind TEXT, status TEXT,
                   created_at TEXT, last_confirmed_at TEXT, valid_from TEXT, valid_until TEXT,
                   metadata_json TEXT, salience REAL)""")
    return path, workspace


def add(path, key, **values):
    row = dict(id=key, content=QUERY, kind="observation", status="active", created_at=BEFORE,
               last_confirmed_at=BEFORE, valid_from=BEFORE, valid_until="", metadata_json="{}", salience=0.5)
    row.update(values)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"INSERT INTO memory_records ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                   tuple(row.values()))


def compare(archive, plan, active=frozenset(), minimum=None):
    path, workspace = archive
    expected = SqlRecordSource(path).recommend(plan, workspace, active, minimum=minimum)
    actual = RecordSource(path).recommend(plan, workspace, active, minimum=minimum)
    assert actual == expected
    return actual


def test_scope_status_and_validity_match_sql(archive):
    path, workspace = archive
    proof = learning_scope(workspace.root)
    for key, metadata in [
        ("project", {"scope": "project", "workspace_key": workspace.key}),
        ("other", {"scope": "project", "workspace_key": "elsewhere"}),
        ("verified", {"learning_verification": {"scope": proof}}),
        ("wrong-proof", {"learning_verification": {"scope": {**proof, "workspace": "elsewhere"}}}),
        ("pin", {"pinned": True}), ("conflict", {"conflict_state": "pending"}),
    ]:
        add(path, key, metadata_json=json.dumps(metadata))
    for key, fields in [
        ("today", {"valid_until": "2026-11-30"}), ("yesterday", {"valid_until": "2026-11-29"}),
        ("naive", {"last_confirmed_at": "2026-11-28T11:12:13"}),
        ("bad-epoch", {"created_at": "unknown", "last_confirmed_at": "?", "valid_from": "?"}),
        ("null-epochs", {"created_at": None, "last_confirmed_at": None, "valid_from": None, "valid_until": None}),
        ("null-meta", {"metadata_json": None}), ("bad-expiry", {"valid_until": "unknown"}),
        ("future", {"created_at": FUTURE}), ("future-confirm", {"last_confirmed_at": FUTURE}),
        ("future-start", {"valid_from": FUTURE}), ("inactive", {"status": "superseded"}),
    ]:
        add(path, key, **fields)
    plan = plan_query(QUERY, NOW)
    result = compare(archive, plan)
    assert {r.identity for r in result.relevance} == {"project", "verified", "today", "naive", "bad-epoch", "null-epochs"}
    assert {r.timestamp for r in result.relevance if r.identity in {"bad-epoch", "null-epochs"}} == {0}
    midnight = datetime.fromisoformat("2026-12-01T00:00:00+08:00").timestamp()
    assert "today" not in {r.identity for r in compare(archive, replace(plan, cutoff=midnight)).relevance}
    stamp = datetime.fromisoformat(BEFORE).timestamp()
    bounded = replace(plan, window_only=True)
    assert {r.identity for r in compare(archive, replace(bounded, time_start=stamp, time_end=stamp+1)).relevance} == {
        "project", "verified", "today"}
    assert all(r.timestamp < stamp for r in compare(archive, replace(bounded, time_end=stamp)).relevance)


@pytest.mark.parametrize("idf", [False, True])
@pytest.mark.parametrize("with_active", [False, True])
def test_relaxation_idf_population_and_final_active_exclusion(archive, monkeypatch, idf, with_active):
    path, workspace = archive
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_LEXICAL_WEIGHTING", "idf" if idf else "coverage")
    for key, text in (("both", QUERY), ("one", "porcelain"), ("live", QUERY + " blue"), ("unrelated", "teak")):
        add(path, key, content=text)
    add(path, "pin", content="saucer", metadata_json='{"pinned": true}')
    active = frozenset({content_fingerprint(QUERY + " blue")}) if with_active else frozenset()
    new, old = RecordSource(path), SqlRecordSource(path)
    for minimum in (None, 1):
        actual = new.recommend(plan_query(QUERY, NOW), workspace, active, minimum=minimum)
        assert actual == old.recommend(plan_query(QUERY, NOW), workspace, active, minimum=minimum)
        assert bool(actual.lexical and actual.lexical.idf_positions) == idf
        assert {r.identity for r in actual.relevance} == (
            {"both"} | ({"one"} if minimum else set()) | (set() if with_active else {"live"}))


def test_recent_cutoff_and_ties_precede_active_exclusion(archive, monkeypatch):
    path, _ = archive
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_TIME_ONLY", "recent")
    for i in reversed(range(48)):
        add(path, f"r{i:02}", content="active text" if i < 33 else "visible")
    plan = replace(plan_query(QUERY, NOW), query="", time_start=datetime.fromisoformat(BEFORE).timestamp())
    assert time_only_recent(plan, LexicalQuery.from_text(plan.query, use_switches=True))
    result = compare(archive, plan, frozenset({content_fingerprint("active text")}))
    assert [row.identity for row in result.recency] == [f"r{i:02}" for i in range(33, 40)]
    assert not result.relevance


def test_lexical_limit_precedes_active_exclusion(archive):
    path, _ = archive
    for i in range(44):
        add(path, f"r{i:02}", content=QUERY if i < 38 else f"{QUERY} blue")
    result = compare(archive, plan_query(QUERY, NOW), frozenset({content_fingerprint(QUERY)}))
    assert [r.identity for r in result.relevance] == ["r38", "r39"]


def test_eligibility_and_candidates_share_one_snapshot(archive, monkeypatch):
    path, workspace = archive
    add(path, "cup")
    valid = record_source._eligible_metadata
    def edit_after_aggregate(*args, **kwargs):
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("UPDATE memory_records SET content='gone' WHERE id='cup'")
        return valid(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(record_source, "_eligible_metadata", edit_after_aggregate)
        result = RecordSource(path).recommend(plan_query(QUERY, NOW), workspace, frozenset())
    assert [r.private_text for r in result.relevance] == [QUERY]
    assert not compare(archive, plan_query(QUERY, NOW)).relevance


@pytest.mark.parametrize("entry", ["broker", "search"])
def test_eligibility_loop_and_sqlite_interrupt_have_identical_output(tmp_path, monkeypatch, entry):
    store = MemoryStore(tmp_path / "memory.db", core_dir=tmp_path / "core")
    store.add_record(kind="observation", content=QUERY)
    with closing(sqlite3.connect(store.path)) as db, db:
        columns = [r[1] for r in db.execute("PRAGMA table_info(memory_records)")]
        copied = ", ".join("id || n" if col == "id" else col for col in columns)
        db.execute(f"""WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < 600)
                   INSERT INTO memory_records SELECT {copied} FROM memory_records, seq""")
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "lexical")
    registry = ToolRegistry()
    memory_tools.register_memory_tools(registry, store, session_id=lambda: "local", workspace_key=lambda: "workspace")
    def run():
        if entry == "search":
            response = asyncio.run(registry.execute("memory", {"action": "search", "query": QUERY}))
            return {key: value for key, value in response.items() if key != "duration_ms"}
        broker = broker_module.ContextIndexBroker(
            "session", 900, SessionRecommendationSource(tmp_path / "sessions.db"),
            ActivityRecommendationReader(tmp_path / "activity.db"), source_deadline_seconds=5,
        )
        pack = asyncio.run(broker.build(QUERY, "request", "local", WorkspaceIdentity("workspace", "", "workshop"),
                                        datetime.now().astimezone(), frozenset(), memory_path=store.path))
        return broker.last_trace.source_errors, pack.rows

    with monkeypatch.context() as patch:
        patch.setattr(broker_module, "RecordSource", partial(SqlRecordSource, deadline_ms=0))
        patch.setattr(memory_tools, "_SEARCH_READ_MS", 0)
        patch.setattr(memory_search, "RecordSource", SqlRecordSource)
        expected = run()
    if entry == "broker":
        assert expected == ({"memory": "deadline"}, ())
    else:
        assert expected["code"] == "memory_unavailable" and "timed out" in expected["error"]
    clock = [1.0]
    processed = []
    valid = record_source._eligible_metadata
    def expire_during_loop(*args, **kwargs):
        processed.append(None)
        if len(processed) == 100:
            clock[0] += 10
        return valid(*args, **kwargs)

    monkeypatch.setattr(sqlite_reader, "time", SimpleNamespace(perf_counter=lambda: clock[0]))
    monkeypatch.setattr(record_source, "_eligible_metadata", expire_during_loop)
    assert run() == expected
    assert len(processed) == 256
