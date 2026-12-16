"""Session search and context_open annotate only currently cited messages."""

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
import re
import sqlite3

import pytest

from agent.runtime.context_index.activity_source import ActivityRecommendationReader
from agent.runtime.context_index.broker import ContextIndexBroker
from agent.runtime.context_index.memory_chains import ChainReader, chain_observer
from agent.runtime.context_index.session_source import SessionRecommendationSource
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.session_recall import SessionRecall
from agent.runtime.tools import session_recall
from agent.runtime.tools.context_index import register_context_index_tools
from agent.runtime.tools.registry import ToolRegistry
from wiki_p2_support import update, wiki_home as wiki_home
from wiki_p3_support import tool, write_pages

pytestmark = pytest.mark.usefixtures("unhurried_memory_chains")

WORKSPACE = WorkspaceIdentity("/synthetic/project", "/synthetic/project", "project")


def scan_results(h, registry, query, window=1):
    return json.loads(tool(registry, "session_search", query=query, source_type="astra", window=window)["output"])


def test_session_annotations_on_user_and_assistant_and_anchor_only(wiki_home, monkeypatch):
    h = wiki_home
    write_pages(h, evidence=("user", "assistant"), project=True)
    registry = ToolRegistry()
    session_recall.register_session_recall_tools(registry)
    monkeypatch.setenv("ASTRA_SESSION_SEARCH_MODE", "legacy")
    monkeypatch.setattr(session_recall, "_chain_workspace", lambda: WORKSPACE)
    with closing(SessionRecall(h.archive)) as archive:
        monkeypatch.setattr(session_recall, "_SR", archive)
        result = scan_results(h, registry, "Cobalt project")
        messages = [m for hit in result["results"] for m in (hit, *hit["window_context"])]
        assert {"user", "assistant"} == {m["role"] for m in messages if "in_wiki" in m}
        expected = [{"page": "p1", "title": "Cobalt project"}]
        assert all(m["in_wiki"] == expected for m in messages if m["role"] in {"user", "assistant"})
        assert all("later_memory" not in m for m in messages if m["role"] == "assistant")
        sid = result["results"][0]["session_id"]
        scrolled = json.loads(tool(registry, "session_search", session_id=sid, around_message_id=2)["output"])
        assert all(m["in_wiki"] == expected for m in scrolled["window"] if m["role"] in {"user", "assistant"})

        monkeypatch.setattr(session_recall, "_chain_workspace", lambda: WorkspaceIdentity("/other", "", "other"))
        assert "in_wiki" not in str(scan_results(h, registry, "Cobalt project"))
        monkeypatch.setattr(session_recall, "_chain_workspace", lambda: WORKSPACE)
        with monkeypatch.context() as changed:
            changed.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "off")
            assert "in_wiki" not in str(scan_results(h, registry, "Cobalt project"))

    # Match an archive message without matching the page to get an actual session handle.
    broker = ContextIndexBroker("session", 2000, SessionRecommendationSource(h.archive), ActivityRecommendationReader(h.root / "none"))
    pack = asyncio.run(broker.build("Cobalt project assistant", "request", "active", WORKSPACE,
                                   datetime.fromtimestamp(h.now, timezone.utc), frozenset(), memory_path=h.memory.path))
    handle = next(row.handle for row in pack.rows if row.source == "session" and "assistant" in row.description)
    assert "In wiki page" not in pack.rendered
    register_context_index_tools(registry, broker)
    view = tool(registry, "context_open", handles=[handle], window=1)["fresh_output"]
    assert "assistant: Cobalt project assistant&#xA;↳ In wiki page #p1 「Cobalt project」." in view
    assert view.count("↳ In wiki page") == 1


def test_session_annotations_follow_revision_and_forget_without_leaking_old_titles(wiki_home, monkeypatch):
    h = wiki_home
    first, = write_pages(h, evidence=("user", "assistant"), titles=("Original page",))
    h.session("replacement")
    h.handler = lambda request, packet: (
        h.answer(request, packet) if packet["messages"][-1]["content"].startswith("Session:") else
        {"operations": [{**update("p1", 1, re.search(r"(?m)^(c\d+) \|", packet["messages"][-1]["content"])[1],
                                  "New page text"), "title": "New title"}]}
    )
    h.run(manual=True)
    registry = ToolRegistry()
    session_recall.register_session_recall_tools(registry)
    monkeypatch.setattr(session_recall, "_chain_workspace", lambda: WORKSPACE)
    with closing(SessionRecall(h.archive)) as archive:
        monkeypatch.setattr(session_recall, "_SR", archive)
        old_view = scan_results(h, registry, "Cobalt project")
        assert "in_wiki" not in str(old_view) and first.metadata["title"] not in str(old_view)
        new = scan_results(h, registry, "replacement owner")
        assert new["results"][0]["in_wiki"] == [{"page": "p1", "title": "New title"}]
        h.command("forget", "p1")
        visible = tool(registry, "session_search", query="replacement owner", source_type="astra", window=1)["output"]
        with monkeypatch.context() as disabled:
            disabled.setenv("ASTRA_CONTEXT_INDEX_MEMORY_CHAINS", "off")
            expected = tool(registry, "session_search", query="replacement owner", source_type="astra", window=1)["output"]
        assert visible == expected and "in_wiki" not in visible


def test_note_limit_and_shared_source_error(wiki_home, monkeypatch):
    h = wiki_home
    write_pages(h, titles=("Page A", "Page B", "Page C"))
    reader = ChainReader(h.memory.path, h.archive, WORKSPACE, datetime.fromtimestamp(h.now, timezone.utc))
    notes = reader.resolve((1,), 1000)
    assert len(notes.wiki_pages[1]) == 2
    root = h.memory.add_record(
        kind="user_fact", content="Old fixture fact", source_session_id="desktop", source_message_id="archive:1",
    )
    later = h.memory.record_store.supersede(root.record_id, content="Revised fixture fact")
    registry = ToolRegistry()
    session_recall.register_session_recall_tools(registry)
    observed = []
    token = chain_observer.set(observed.append)

    def fail(*args):
        raise sqlite3.OperationalError("synthetic citation read failure")

    monkeypatch.setattr(ChainReader, "_wiki_pages", fail)
    try:
        with closing(SessionRecall(h.archive)) as archive:
            monkeypatch.setattr(session_recall, "_SR", archive)
            result = scan_results(h, registry, "Cobalt project owner")
        hit, = result["results"]
        assert "in_wiki" not in str(result)
        assert [note["memory_id"] for note in hit["later_memory"]] == [later.record_id[:8]]
        counts, = observed
        assert counts["source_error"] == counts["revised"] == 1
    finally:
        chain_observer.reset(token)
