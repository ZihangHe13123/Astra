import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import json
import sqlite3
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from agent.cli import data_commands
from agent.cli.memory_commands import execute_memory_command
from agent.runtime import memory_proposals as proposals
from agent.runtime.context_index.activity_source import ActivityRecommendationReader
from agent.runtime.context_index.broker import ContextIndexBroker
from agent.runtime.context_index.memory_chains import ChainReader
from agent.runtime.context_index.memory_search import verify_records
from agent.runtime.context_index.models import SourceLocator
from agent.runtime.context_index.query import plan_query
from agent.runtime.context_index.record_source import RecordSource, _revision
from agent.runtime.context_index.semantic_index import canonical_items, rebuild_source
from agent.runtime.context_index.semantic_reader import SemanticReader
from agent.runtime.context_index.session_source import SessionRecommendationSource
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.hindsight_provider import HindsightMemoryProvider
from agent.runtime.memory_records import MemoryRecordRepository
from agent.runtime.memory_provider import BuiltinMemoryProvider
from agent.runtime.session_recall import SessionRecall
from agent.runtime.tools import session_recall
from agent.runtime.tools.context_index import register_context_index_tools
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.ui.memory_page import memory_overview
from wiki_p2_support import msg, wiki_home as wiki_home


def write_page(h):
    stamp = h.now - 9000
    h.session(messages=[msg("user", "desktop owner", stamp), msg("assistant", "desktop reply", stamp + 1)])
    h.on()
    h.run()
    (record,) = h.writer.storage.pages()
    return record


def tool(registry, name, **args):
    result = asyncio.run(registry.execute(name, args))
    return {k: v for k, v in result.items() if k != "duration_ms"}


def test_repository_tool_cli_prompt_and_desktop_match_absent_record(wiki_home, monkeypatch):
    h = wiki_home
    repo = h.memory.record_store
    unknown = "e" * 32

    def cli(*args):
        return execute_memory_command(h.memory, list(args), session_id="synthetic")

    baseline_cli = cli("status")
    baseline_view = memory_overview(history=True)
    baseline_stats = repo.stats()
    baseline_unused = h.memory.unused_memories()
    r = write_page(h)
    assert repo.get(r.record_id, include_pages=True) == r
    assert repo.resolve_prefix(r.record_id[:10], include_pages=True) == r
    assert r in repo.recall("hidden-canonical", include_pages=True) and r in repo.list_records(include_pages=True)
    assert repo.get(r.record_id) is None and repo.resolve_prefix(r.record_id[:10]) is None
    assert (
        not repo.recall("hidden-canonical")
        and not repo.recall("", kinds=["page"])
        and not repo.list_records(limit=None)
    )
    repo.note_use([r.record_id], read=True)
    assert not repo.usage() and not repo.forget(r.record_id) and repo.stats() == baseline_stats
    assert h.memory.unused_memories() == baseline_unused
    if repo.fts_enabled:
        assert not h.rows("SELECT id FROM memory_records_fts WHERE id=?", (r.record_id,))
    assert not h.memory.standing_candidates({""})
    core = h.memory.format_core_prompt()
    assert "<wiki-pages>" in core and "- #p1 Hidden project · Private wiki summary" in core
    assert r.record_id not in core and "hidden-canonical-content" not in core
    assert "Private wiki summary" not in h.memory.memory_index()
    assert cli("status") == baseline_cli and memory_overview(history=True) == baseline_view
    assert not memory_overview()["saved"] and cli("inspect", r.record_id) == cli("inspect", unknown)
    assert cli("inspect", "hidden-canonical") == cli("inspect", unknown)
    assert str(cli("timeline", r.record_id)).replace(r.record_id, unknown) == str(cli("timeline", unknown))
    assert "hidden-canonical-content" in h.command("show", "#P1")

    registry = ToolRegistry()
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "lexical")
    register_memory_tools(registry, h.memory, session_id=lambda: "private", workspace_key=lambda: "/synthetic/project")
    for name in ("read", "revise", "forget"):
        args = {"content": "replacement"} if name == "revise" else {}
        hidden = tool(registry, "memory", action=name, memory_id=r.record_id, **args)
        absent = tool(registry, "memory", action=name, memory_id=unknown, **args)
        assert hidden["error"] and str(hidden).replace(r.record_id, unknown) == str(absent)
    for name, args in (("list", {}), ("search", {"query": "hidden-canonical-content"})):
        result = tool(registry, "memory", action=name, **args)["output"]
        assert "#p1 Hidden project · Private wiki summary" in result
        assert r.record_id[:8] not in result and "\n- hidden-canonical-content" not in result
    read = tool(registry, "memory", action="read", memory_id="p1")["output"]
    assert "Wiki page #p1" in read and "hidden-canonical-content" in read and r.record_id not in read
    status = tool(registry, "memory", action="status")["output"]
    assert all(value not in status for value in (r.record_id[:8], r.metadata["summary"], "Hidden project"))
    bad = tool(registry, "memory", action="remember", kind="page", summary="new page", content="another")
    assert bad.get("error") and h.writer.storage.pages() == [r]
    with pytest.raises(ValueError, match="Unknown memory kind"):
        asyncio.run(BuiltinMemoryProvider(h.memory).retain(kind="page", content="ordinary provider"))
    assert not asyncio.run(BuiltinMemoryProvider(h.memory).recall("hidden-canonical"))


def test_consolidation_input_proposals_and_hindsight_cannot_access_pages(wiki_home):
    h = wiki_home
    r = write_page(h)
    messages = [
        proposals.ArchiveMessage(1, "desktop", "user", "Grounded local result", h.now - 100, "/synthetic/project")
    ]
    known = proposals.reviewed_memories(h.memory, messages)
    assert not known and r.record_id[:8] not in str(proposals.build_request(known, messages, h.memory))
    proposed = {"action": "revise", "memory_id": r.record_id, "evidence": [1], "content": "edit"}
    logical = {**proposed, "memory_id": "p1"}
    create = {"action": "remember", "kind": "page", "evidence": [1], "summary": "new page", "scope": "global"}
    assert proposals.parse_proposals(json.dumps({"proposals": [proposed, logical, create]}), known, messages, h.memory) == []
    for edit in (proposed, logical):
        (saved,) = h.memory.record_store.add_proposals([(edit, [])], model="synthetic")
        assert "dismissed" in proposals.accept_proposal(
            h.memory, {**edit, "id": saved, "evidence": []}, archive=h.archive
        )
    assert h.writer.storage.pages() == [r]

    class Peer:
        async def arecall(self, **kw):
            return SimpleNamespace(results=[{"id": "alien", "text": "Synthetic Hindsight result", "type": "page"}])

        async def aretain(self, **kw):
            assert kw["metadata"]["kind"] == "observation"
            return {"success": True}

    remote = HindsightMemoryProvider(base_url="http://127.0.0.1:1", bank_id="unit", client=Peer())
    (recalled,) = asyncio.run(remote.recall("local query", limit=1))
    assert recalled.kind == "observation"
    assert asyncio.run(remote.retain(kind="page", content="example", metadata={"kind": "page"})).kind == "observation"


@pytest.mark.usefixtures("unhurried_memory_chains")
def test_lexical_vector_context_open_and_session_annotations_keep_pages_separate(wiki_home, monkeypatch):
    h = wiki_home
    r = write_page(h)
    now = datetime.fromtimestamp(h.now, timezone.utc)
    ws = WorkspaceIdentity("/synthetic/project", "", "project")
    # Give the page an otherwise matching archive anchor; the normal wiki writer uses its own citation table.
    with h.memory.record_store.core_transaction() as db:
        db.execute(
            "UPDATE memory_records SET source_session_id='desktop', source_message_id='archive:1' WHERE id=?",
            (r.record_id,),
        )
        raw = db.execute("SELECT * FROM memory_records WHERE id=?", (r.record_id,)).fetchone()
        revision = _revision(raw)
    query = "hidden canonical project"
    visible = h.memory.add_record(kind="observation", content="A visible canonical project note with hidden hinges.")
    plan = plan_query(query, now)
    source = RecordSource(h.memory.path, deadline_ms=1000)
    lexical = source.recommend(plan, ws, frozenset())
    assert {c.identity for c in lexical.relevance} == {visible.record_id}
    wiki_source = RecordSource(h.memory.path, pages_only=True, archive_path=h.archive, deadline_ms=1000)
    (term_hit,) = wiki_source.recommend(plan, ws, frozenset()).relevance
    assert term_hit.identity == r.record_id and term_hit.cited_messages == (1,)
    locator = SourceLocator("memory_record", r.record_id, revision=revision)
    assert not source.open(locator, 0).items
    forged = replace(lexical.relevance[0], identity=r.record_id, locator=locator, revision=revision)
    verified = verify_records(h.memory.path, (forged,), ws, h.now, deadline_ms=1000)
    assert not verified.records and verified.invalid == 1
    assert verify_records(h.memory.path, (term_hit,), ws, h.now, deadline_ms=1000, pages_only=True).records

    class Encoder:
        def __init__(self):
            self.texts = []

        def encode(self, texts):
            self.texts.extend(texts)
            return [(1.0, 0.0) for _ in texts]

    vectors = h.root / "vectors.db"
    encoder = Encoder()
    assert {i.item_id for i in canonical_items(h.memory.path, "memory")} == {visible.record_id, r.record_id}
    assert rebuild_source(h.memory.path, vectors, "memory", backend=encoder)["encoded"] == 2
    assert set(encoder.texts) == {visible.content, r.content}
    reader = SemanticReader(h.archive, vectors)
    matches = reader.recommend("memory", h.memory.path, plan, ws, "other", frozenset(), query_vector=(1.0, 0.0))
    assert matches.availability == "available" and [c.identity for c in matches.relevance] == [visible.record_id]
    (vector_hit,) = reader.recommend("memory", h.memory.path, plan, ws, "other", frozenset(),
                                    query_vector=(1.0, 0.0), pages_only=True).relevance
    assert vector_hit.identity == r.record_id and vector_hit.cited_messages == term_hit.cited_messages

    broker = ContextIndexBroker(
        "session",
        2000,
        SessionRecommendationSource(h.archive),
        ActivityRecommendationReader(h.root / "absent.db"),
        source_deadline_seconds=2,
    )
    pack = asyncio.run(broker.build(query, "request", "other", ws, now, frozenset(), memory_path=h.memory.path))
    assert visible.content in pack.rendered and r.metadata["summary"] in pack.rendered
    memory_handle = next(row.handle for row in pack.rows if row.wiki_page)
    registry = ToolRegistry()
    register_context_index_tools(registry, broker)
    opened = tool(registry, "context_open", handles=[memory_handle], window=0)
    assert "Wiki page #p1" in opened["fresh_output"] and "Astra wiki page" in opened["fresh_output"]
    chains = ChainReader(h.memory.path, h.archive, ws, now)
    resolution = chains.resolve([1], 1000)
    assert resolution.counts["unlinked"] == 1 and not resolution.notes
    assert [note.page for note in resolution.wiki_pages[1]] == ["p1"]
    root = h.memory.add_record(
        kind="user_fact", content="ordinary old version", source_session_id="desktop", source_message_id="archive:1"
    )
    ordinary = h.memory.record_store.supersede(root.record_id, content="ordinary revised version")
    with h.memory.record_store.core_transaction() as db:
        db.execute("UPDATE memory_records SET supersedes_id=? WHERE id=?", (root.record_id, r.record_id))
    (note,) = chains.resolve([1], 1000).notes[1]
    assert note.memory_id == ordinary.record_id

    session_recall.register_session_recall_tools(registry)
    monkeypatch.setenv("ASTRA_SESSION_SEARCH_MODE", "legacy")
    with closing(SessionRecall(h.archive)) as archive:
        monkeypatch.setattr(session_recall, "_SR", archive)
        result = tool(registry, "session_search", query="desktop owner", source_type="astra", window=1)
    assert "desktop owner" in result["output"] and r.record_id not in result["output"]
    assert "hidden-canonical-content" not in result["output"] and r.record_id[:8] not in result["output"]
    messages = json.loads(result["output"])["results"]
    anchored = [m for row in messages for m in (row, *row["window_context"]) if m.get("message_id", m.get("id")) == 1]
    assert anchored and all([n["memory_id"] for n in m["later_memory"]] == [ordinary.record_id[:8]] for m in anchored)
    assert all(m["in_wiki"] == [{"page": "p1", "title": "Hidden project"}] for m in anchored)


def test_database_export_and_clear_include_wiki_state(wiki_home, monkeypatch):
    h = wiki_home
    r = write_page(h)
    memory = data_commands.Item("memory", "Test memory", h.memory.path, True)
    monkeypatch.setattr(data_commands, "items", lambda: [memory])
    out = h.root / "export.zip"
    data_commands.export(out)
    with ZipFile(out) as archive:
        copied = h.root / "restored.db"
        copied.write_bytes(archive.read("astra-export/memory/memory.db"))
    destination = MemoryRecordRepository(copied)
    assert destination.get(r.record_id, include_pages=True) == r
    with closing(sqlite3.connect(copied)) as db:
        assert db.execute("SELECT count(*) FROM wiki_citations").fetchone()[0] == 1
        assert db.execute("SELECT status FROM wiki_passes").fetchone()[0] == "done"
    root = h.root / "synthetic-install"
    root.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname="agent-lab-local"\n')
    (root / "agent").mkdir()
    monkeypatch.setattr(data_commands, "_others_running", lambda *a, **kw: [])
    assert not data_commands.wipe(data_commands.CONFIRMATION, root=root)["failed"]
    assert not h.memory.path.exists() and copied.exists()
