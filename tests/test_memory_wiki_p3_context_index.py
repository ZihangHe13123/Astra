"""P3 context-index isolation, fold accounting and evidence budgets."""

import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import sqlite3
from time import perf_counter

import pytest

from agent.runtime.context_index.activity_source import ActivityRecommendationReader
from agent.runtime.context_index import embedder, semantic_index
from agent.runtime.context_index.broker import ContextIndexBroker, OPEN_TOKEN_BUDGET
from agent.runtime.context_index.models import RecommendationCandidate, SourceLocator, SourceResult
from agent.runtime.context_index.query import plan_query
from agent.runtime.context_index.record_source import RecordSource
from agent.runtime.context_index.retrieval_config import RetrievalConfig
from agent.runtime.context_index.selection import score_pool, select_rows
from agent.runtime.context_index.semantic_index import rebuild_source
from agent.runtime.context_index.semantic_reader import SemanticReader
from agent.runtime.context_index.session_source import SessionRecommendationSource
from agent.runtime.context_index.workspace import WorkspaceIdentity
from agent.runtime.memory_records import MemoryRecordRepository
from agent.runtime.tools.context_index import register_context_index_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.wiki.read import PageUsage, page_usage
from test_memory_search_hybrid import Encoder
from wiki_p2_support import wiki_home as wiki_home
from wiki_p3_support import tool, write_pages


WS = WorkspaceIdentity("/synthetic/project", "/synthetic/project", "cobalt")
CONFIG = RetrievalConfig("wiki-test", 0.2, "rrf", 0.7, 0.0)


def make_broker(h, workspace=WS, *, query="cobalt project evidence", events=None, semantic_reader=None):
    broker = ContextIndexBroker(
        "all", 2000, SessionRecommendationSource(h.archive), ActivityRecommendationReader(h.root / "absent.db"),
        source_deadline_seconds=2, semantic_reader=semantic_reader,
    )
    if events is not None:
        broker.set_feedback_sink(events.append)
    pack = asyncio.run(broker.build(
        query, "request", "active", workspace, datetime.fromtimestamp(h.now, timezone.utc), frozenset(),
        memory_path=h.memory.path,
    ))
    return broker, pack


def point(source, number, *, tier=1, ranks=()):
    locator = SourceLocator(
        "session_message" if source == "session" else "memory_record" if source == "memory" else "activity_summary",
        f"{source}-{number}", secondary=number if source == "session" else 0,
    )
    return RecommendationCandidate(
        source, f"{source}-{number}", f"cobalt {source} file number {number}", 1000 + number, tier,
        float(number), source, "historical_context", locator, channel_ranks=ranks,
    )


@pytest.mark.parametrize("fusion", ["rrf", "score"])
def test_untruncated_scores_and_non_page_order_do_not_depend_on_page_channels(fusion):
    result = {name: SourceResult("available", tuple(replace(point(name, n, tier=2), utility=-0.1) for n in range(1, 34)))
              for name in ("session", "memory", "activity")}
    config = replace(CONFIG, fusion=fusion)
    original = score_pool(result["session"], result["activity"], memory_result=result["memory"], config=config)
    assert len(original) == 99
    page = replace(point("memory", 90, tier=0, ranks=(("page-lexical", 1), ("page-vector", 1))),
                   topic_key="page", locator=SourceLocator("memory_record", "page-only", wiki_page=True), revision="rev")
    pages = SourceResult("available", (page,), vector_scores={"page-only": ("rev", 0.99)})
    after = score_pool(result["session"], result["activity"],
                       memory_result=replace(result["memory"], pages=pages), config=config)
    assert len(after) == 100 and after[0][0].topic_key == "page"
    assert tuple(pair for pair in after if pair[0].topic_key != "page") == original


def test_fold_skips_only_the_citation_of_an_already_chosen_page():
    old = point("session", 1, tier=0)
    replacement = replace(point("session", 2, tier=0), description="Different evidence from a second conversation")
    pages = replace(point("memory", 10, tier=0, ranks=(("page-vector", 1), ("page-lexical", 1))),
                    topic_key="page", locator=SourceLocator("memory_record", "page", wiki_page=True), cited_messages=(1,))
    sources = SourceResult("available", (old, replacement))
    wiki = SourceResult("available", pages=SourceResult("available", (pages,)))
    absent = SourceResult("absent")
    selected = select_rows(sources, absent, memory_result=wiki, config=CONFIG)
    assert [item.identity for item in selected] == [pages.identity, replacement.identity]
    assert selected.folded_by_page == 1
    stronger_session = replace(old, channel_ranks=(("session-lexical", 1), ("session-vector", 1), ("session-recent", 1)))
    selected = select_rows(replace(sources, relevance=(stronger_session, replacement)), absent, memory_result=wiki, config=CONFIG)
    assert [item.identity for item in selected] == [old.identity, pages.identity, replacement.identity]
    assert selected.folded_by_page == 0


def test_cited_near_duplicate_does_not_count_as_folded():
    body = "Cobalt mirror alignment was checked against the blue reference plate"
    duplicate = replace(point("session", 1, tier=0), private_text=body + " yesterday")
    distinct = replace(point("session", 2, tier=0), description="Cobalt tunnel lighting was replaced")
    fallback = replace(point("session", 3, tier=0), description="Cobalt archive log contains fresh parts inventory")
    page = replace(point("memory", 10, tier=0, ranks=(("page-vector", 1), ("page-lexical", 1))),
                   topic_key="page", private_text=body, cited_messages=(1, 2))
    sessions = SourceResult("available", (duplicate, distinct, fallback))
    absent = SourceResult("absent")

    def select(item):
        wiki = SourceResult("available", pages=SourceResult("available", (item,)))
        return select_rows(sessions, absent, memory_result=wiki, config=CONFIG)

    without_duplicate_citation = select(replace(page, cited_messages=(2,)))
    selected = select(page)
    assert [r.identity for r in selected] == [r.identity for r in without_duplicate_citation] == [page.identity, fallback.identity]
    assert selected.folded_by_page == without_duplicate_citation.folded_by_page == 1


@pytest.mark.parametrize("channel", ["lexical", "vector"])
def test_broker_page_preview_hides_external_body(wiki_home, monkeypatch, channel):
    h = wiki_home
    marker = "WIKIEXTERNALBODY789"
    title, summary = "Lab optics notebook", "Reference   plate observations"
    page, = write_pages(h, titles=(title,), summary=summary,
                        content=f"Cobalt project evidence mentions {marker}", evidence=("external",))
    reader = None
    query = "cobalt project evidence"
    if channel == "vector":
        encoder = Encoder()
        vectors = h.root / "vectors.db"
        monkeypatch.setenv("ASTRA_CONTEXT_INDEX_EMBEDDING", "on")
        monkeypatch.setattr(embedder, "_instance", encoder)
        assert rebuild_source(h.memory.path, vectors, "memory", backend=encoder)["encoded"] == 1
        reader = SemanticReader(h.archive, vectors)
        query = "ceramic drinkware"
    broker, pack = make_broker(h, query=query, semantic_reader=reader)
    row, = [item for item in pack.rows if item.wiki_page]
    assert row.channels == (f"page-{channel}",)
    assert row.description == "Lab optics notebook · Reference plate observations"
    assert row.description in pack.rendered and marker not in pack.rendered and marker in page.content
    registry = ToolRegistry()
    register_context_index_tools(registry, broker)
    opened = tool(registry, "context_open", handles=[row.handle], window=0)
    assert marker in opened["fresh_output"]
    assert opened["_outside_content"] == "wiki 页 #p1（含外部来源的条目）"


@pytest.mark.parametrize("evidence", ["external", "assistant"])
def test_wiki_candidates_are_scoped_even_without_a_verified_line(wiki_home, evidence):
    h = wiki_home
    page, = write_pages(h, evidence=(evidence,), project=True, titles=("Unique cobalt wiki title",))
    broker, pack = make_broker(h)
    row, = [item for item in pack.rows if item.wiki_page]
    assert row.source == "memory" and row.handle.startswith("ctx:m:") and row.channels == ("page-lexical",)
    assert not row.memory_id and page_usage(h.memory.record_store)["p1"] == PageUsage()
    assert page.metadata["title"] not in broker.format_last_trace()
    registry = ToolRegistry(artifact_dir=h.root / "artifacts")
    register_context_index_tools(registry, broker)
    opened = tool(registry, "context_open", handles=[row.handle], window=0)
    assert "Astra wiki page" in opened["fresh_output"] and "Wiki page #p1" in opened["fresh_output"]
    assert opened.get("_outside_content", "") == ("wiki 页 #p1（含外部来源的条目）" if evidence == "external" else "")
    assert page_usage(h.memory.record_store)["p1"] == PageUsage(reads=1)
    _, foreign = make_broker(h, WorkspaceIdentity("/synthetic/other", "", "other"))
    assert not any(item.wiki_page for item in foreign.rows)
    h.command("forget", "p1")
    stale = tool(registry, "context_open", handles=[row.handle], window=0)
    assert stale["code"] == "evidence_unavailable" and "_outside_content" not in stale
    assert page_usage(h.memory.record_store)["p1"] == PageUsage(reads=1)


def test_real_broker_reports_folds_in_trace_and_numeric_event(wiki_home):
    h = wiki_home
    write_pages(h, evidence=("user", "assistant"), titles=("Unique cobalt compilation",))
    h.memory.add_record(kind="observation", content="Cobalt project evidence from an older lab")
    events = []
    sessions = SessionRecommendationSource(h.archive)
    broker = ContextIndexBroker("all", 2000, sessions, ActivityRecommendationReader(h.root / "absent.db"))

    def prioritize_page(session, activity, plan, memory, config):
        # Separate the two relevant sources so the page wins before either cited message.
        back = lambda item: replace(item, workspace_tier=2, channel_ranks=(("session-lexical", 30),))
        return select_rows(replace(session, relevance=tuple(map(back, session.relevance))), activity, plan, memory, config)

    broker._select_rows = prioritize_page
    broker.set_feedback_sink(events.append)
    pack = asyncio.run(broker.build(
        "cobalt project", "request", "active", WS, datetime.fromtimestamp(h.now, timezone.utc), frozenset(),
        memory_path=h.memory.path,
    ))
    assert any(row.wiki_page for row in pack.rows)
    assert any(row.memory_id for row in pack.rows)
    assert not any(row.source == "session" for row in pack.rows)
    assert broker.last_trace is not None and broker.last_trace.folded_by_page == 2
    built, = events
    assert built["schema_version"] == 4 and built["folded_by_page"] == 2
    assert "Unique cobalt compilation" not in str(built)


def test_open_ordinary_record_keeps_its_usage_unchanged(wiki_home):
    h = wiki_home
    h.memory.add_record(kind="observation", content="Cobalt project evidence confirms star charts")
    broker, pack = make_broker(h)
    ordinary, = [item for item in pack.rows if item.source == "memory"]
    registry = ToolRegistry()
    register_context_index_tools(registry, broker)
    opened = tool(registry, "context_open", handles=[ordinary.handle], window=0)
    assert "confirms star charts" in opened["fresh_output"] and "_outside_content" not in opened
    assert not h.memory.record_store.usage()


def test_open_page_counts_usage_without_initializing_the_repository(wiki_home, monkeypatch):
    h = wiki_home
    write_pages(h)
    broker, pack = make_broker(h)
    row, = [item for item in pack.rows if item.wiki_page]
    registry = ToolRegistry()
    register_context_index_tools(registry, broker)
    initialized = []
    initialize = MemoryRecordRepository._initialize

    def track(repo):
        initialized.append(repo.path)
        return initialize(repo)

    monkeypatch.setattr(MemoryRecordRepository, "_initialize", track)
    opened = tool(registry, "context_open", handles=[row.handle], window=0)
    assert "Wiki page #p1" in opened["fresh_output"] and initialized == []
    assert page_usage(h.memory.record_store)["p1"] == PageUsage(reads=1)


def test_open_page_returns_evidence_and_marker_while_usage_is_locked(wiki_home, caplog):
    h = wiki_home
    write_pages(h, evidence=("external",))
    broker, pack = make_broker(h)
    row, = [item for item in pack.rows if item.wiki_page]
    registry = ToolRegistry()
    register_context_index_tools(registry, broker)
    args = {"handles": [row.handle], "window": 0}
    with closing(sqlite3.connect(h.memory.path)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        start = perf_counter()
        opened = tool(registry, "context_open", **args)
        elapsed = perf_counter() - start
        assert elapsed < 8
        assert "Wiki page #p1" in opened["fresh_output"]
        assert opened["_outside_content"] == "wiki 页 #p1（含外部来源的条目）"
        assert page_usage(h.memory.record_store)["p1"] == PageUsage()
        assert "Wiki page usage not recorded (SQLITE_BUSY)" in caplog.text
    reopened = tool(registry, "context_open", **args)
    assert reopened["fresh_output"] == opened["fresh_output"]
    assert page_usage(h.memory.record_store)["p1"] == PageUsage(reads=1)


def test_open_page_does_not_recreate_missing_usage_table(wiki_home, caplog):
    h = wiki_home
    write_pages(h, evidence=("external",))
    broker, pack = make_broker(h)
    row, = [item for item in pack.rows if item.wiki_page]
    with h.memory.record_store.core_transaction() as db:
        db.execute("DROP TABLE memory_usage")
    registry = ToolRegistry()
    register_context_index_tools(registry, broker)
    opened = tool(registry, "context_open", handles=[row.handle], window=0)
    assert "Wiki page #p1" in opened["fresh_output"] and opened["_outside_content"]
    assert "Wiki page usage not recorded (SQLITE_ERROR)" in caplog.text
    assert not h.rows("SELECT 1 FROM sqlite_master WHERE name='memory_usage'")


def test_partial_open_preserves_the_marker_only_for_rendered_pages(wiki_home):
    h = wiki_home
    write_pages(h, titles=("Cobalt project external",), evidence=("external",))
    write_pages(h, key="related", titles=("Cobalt project telescope",), summary="Optics calibration notes",
                content="Telescope calibration checks from the second cobalt project run confirm mirror alignment.")

    def partial_open(*titles):
        broker, pack = make_broker(h, query="cobalt project")
        registry = ToolRegistry()
        register_context_index_tools(registry, broker)
        handles = [next(row.handle for row in pack.rows if row.wiki_page and title in row.description)
                   for title in titles]
        broker._open_tokens["request"] = OPEN_TOKEN_BUDGET - 170
        return tool(registry, "context_open", handles=handles, window=0)

    omitted = partial_open("external", "telescope")
    assert omitted["partial"] and "Wiki page #p1" not in omitted["fresh_output"]
    assert "Wiki page #p2" in omitted["fresh_output"]
    assert "_outside_content" not in omitted and page_usage(h.memory.record_store)["p1"] == PageUsage()
    included = partial_open("telescope", "external")
    assert included["partial"] and "Wiki page #p1" in included["fresh_output"]
    assert included["_outside_content"] == "wiki 页 #p1（含外部来源的条目）"
    assert page_usage(h.memory.record_store)["p1"] == PageUsage(reads=1)


def test_memory_vector_order_is_identical_before_and_after_encoding_pages(wiki_home):
    h = wiki_home
    for suffix in ("rope", "minerals", "tracks"):
        h.memory.add_record(kind="observation", content=f"Cobalt project evidence about {suffix}")
    vectors = h.root / "vectors.db"

    class Encoder:
        def encode(self, texts):
            return [(1., 0.) for _ in texts]

    reader = SemanticReader(h.archive, vectors)
    now = datetime.fromtimestamp(h.now, timezone.utc)
    plan = plan_query("cobalt project evidence", now)
    score = replace(CONFIG, fusion="score")

    def recommend(**kwargs):
        return reader.recommend("memory", h.memory.path, plan, WS, "active", frozenset(), score,
                                query_vector=(1., 0.), **kwargs)

    assert rebuild_source(h.memory.path, vectors, "memory", backend=Encoder())["encoded"] == 3
    before = recommend()
    record, = write_pages(h, evidence=("assistant",))
    assert rebuild_source(h.memory.path, vectors, "memory", backend=Encoder())["encoded"] == 1
    after = recommend()
    assert (after.relevance, after.vector_scores) == (before.relevance, before.vector_scores)
    page, = recommend(pages_only=True).relevance
    assert page.identity == record.record_id and page.channel_ranks == (("page-vector", 1),)
    assert page.cited_messages == (2,)
    assert not RecordSource(h.memory.path, pages_only=True).recommend(
        plan_query("what did we do yesterday", now), WS, frozenset(),
    ).recency


def test_page_vectors_do_not_displace_memory_at_the_archive_limit(wiki_home, monkeypatch):
    h = wiki_home
    monkeypatch.setattr(semantic_index, "ARCHIVE_LIMIT", 2)
    for suffix in ("rope", "minerals", "tracks"):
        h.memory.add_record(kind="observation", content=f"Cobalt project evidence about {suffix}")
    vectors = h.root / "vectors.db"

    class Encoder:
        def encode(self, texts):
            return [(1., 0.) for _ in texts]

    reader = SemanticReader(h.archive, vectors)
    plan = plan_query("cobalt project evidence", datetime.fromtimestamp(h.now, timezone.utc))

    def recommend(*, pages_only=False):
        return reader.recommend("memory", h.memory.path, plan, WS, "active", frozenset(),
                                query_vector=(1., 0.), pages_only=pages_only).relevance

    assert rebuild_source(h.memory.path, vectors, "memory", backend=Encoder())["retained"] == 2
    before = recommend()
    assert len(before) == 2
    write_pages(h, titles=("Cobalt project A", "Cobalt project B", "Cobalt project C"))
    rebuilt = rebuild_source(h.memory.path, vectors, "memory", backend=Encoder())
    assert rebuilt == {"encoded": 2, "pending": 0, "removed": 0, "retained": 4}
    assert recommend() == before
    assert len(recommend(pages_only=True)) == 2
