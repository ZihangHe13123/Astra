"""Model-facing wiki actions, approvals, and search parity."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import sqlite3
from threading import Event
from time import sleep
from types import SimpleNamespace

import pytest

from agent.runtime.context_index import embedder, memory_search
from agent.runtime.context_index.models import SourceResult
from agent.runtime.context_index.semantic_index import rebuild_source
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.wiki.read import PageUsage, current_page, page_usage
from test_memory_search_hybrid import Encoder
from test_tool_disclosure import ScriptedLLM, agent_with, calls, reply
from wiki_p2_support import wiki_home as wiki_home
from wiki_p3_support import tool, write_pages


def make_registry(h, *, workspace="/synthetic/project", external=None, messages=None):
    registry = ToolRegistry(artifact_dir=h.root / "artifacts")
    register_memory_tools(
        registry, h.memory, session_id=lambda: "synthetic", workspace_key=lambda: workspace,
        external=external, messages=messages,
    )
    return registry


def test_memory_description_is_base_bytes_and_only_id_field_names_wiki(wiki_home):
    definition = make_registry(wiki_home).get("memory")
    # This registry has the compact summary and the classic CLI's legacy plan operations.
    assert sha256(definition.description.encode()).hexdigest() == "3fb46e6ebc2809508f3d2b7564ff1305d770cd70c5081faea63604c49fd1c3e4"
    properties = definition.parameters["properties"]
    assert {name for name, prop in properties.items() if "wiki" in prop.get("description", "").lower()} == {"memory_id"}
    assert properties["memory_id"]["description"].endswith(" Wiki pages use their page id, such as p12.")


def test_read_saved_memory_counts_usage_after_a_writer_releases_its_lock(wiki_home):
    h = wiki_home
    record = h.memory.add_record(kind="observation", content="The spare prism is in the blue cabinet.")
    registry = make_registry(h)
    locked = Event()

    def hold_write_lock():
        with closing(sqlite3.connect(h.memory.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            locked.set()
            sleep(2.5)
            writer.commit()

    with ThreadPoolExecutor(max_workers=1) as executor:
        writer = executor.submit(hold_write_lock)
        assert locked.wait(timeout=5)
        result = tool(registry, "memory", action="read", memory_id=record.record_id)
        writer.result()

    assert not result["error"], result["error"]
    assert record.content in result["output"]
    assert h.memory.record_store.usage()[record.record_id][:2] == (0, 1)


def test_search_groups_and_observer_preserve_the_saved_memory_results(wiki_home, monkeypatch):
    h = wiki_home
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "lexical")

    class Peer:
        async def recall(self, *args, **kwargs):
            return [SimpleNamespace(kind="observation", content="External cobalt research")]

    records = [h.memory.add_record(kind="observation", content=f"Cobalt project saved finding {n}",
                                   metadata={"origin": "memory_tool"}) for n in range(8)]
    registry = make_registry(h, external=Peer)
    observed = []
    token = memory_search.search_observer.set(lambda lookup, verified: observed.append(verified.records))
    try:
        baseline = tool(registry, "memory", action="search", query="cobalt project")["output"]
        index = h.memory.memory_index()
        write_pages(h, titles=tuple(f"Cobalt project page {n}" for n in range(5)))
        after = tool(registry, "memory", action="search", query="cobalt project")["output"]
    finally:
        memory_search.search_observer.reset(token)
    assert observed[0] == observed[1] and set(r.record_id for r in observed[0]) == {r.record_id for r in records}
    lines = after.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("Wiki pages matching"))
    assert all(line.startswith("- #p") for line in lines[start+1:start+4])
    assert lines[start+4].startswith("Hindsight") and "\n".join(lines[:start] + lines[start+4:]) == baseline
    assert sum(p.recalls for p in page_usage(h.memory.record_store).values()) == 3
    assert all(usage[0] == 2 for usage in h.memory.record_store.usage().values())
    assert h.memory.memory_index() == index


def test_wiki_only_search_and_an_empty_search_keep_their_word_fallback(wiki_home, monkeypatch):
    h = wiki_home
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "hybrid")
    monkeypatch.setattr(memory_search, "_vector_read", lambda *a, **k: SourceResult("cold"))
    registry = make_registry(h)
    before = tool(registry, "memory", action="search", query="cobalt project")["output"]
    assert before.startswith("No saved memory mentions 'cobalt project'. Try")
    assert before.endswith("This search used only words because the vector search was unavailable.")
    write_pages(h, evidence=("external",))
    after = tool(registry, "memory", action="search", query="cobalt project")["output"].splitlines()
    assert after[0] == "No saved memory mentions 'cobalt project'."
    assert after[1].startswith("Wiki pages matching") and after[2].startswith("- #p1 ")
    assert after[-1] == before.splitlines()[-1]
    empty = tool(registry, "memory", action="search", query="completely unrelated")["output"]
    assert empty.startswith("No saved memory mentions 'completely unrelated'. Try")
    assert "Wiki pages" not in empty


def test_search_shows_lexical_pages_after_a_vector_timeout(wiki_home, monkeypatch):
    h = wiki_home
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_EMBEDDING", "on")
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "hybrid")
    monkeypatch.setattr(memory_search, "_vector_read", lambda *a, **k: SourceResult("error", error_category="timeout"))
    write_pages(h)
    observed = []
    token = memory_search.search_observer.set(lambda lookup, verified: observed.append(lookup.vector.status))
    try:
        output = tool(make_registry(h), "memory", action="search", query="cobalt project evidence")["output"]
    finally:
        memory_search.search_observer.reset(token)
    assert observed == ["timeout"]
    assert "- #p1 Cobalt project · The cobalt project summary" in output
    assert page_usage(h.memory.record_store)["p1"] == PageUsage(recalls=1)


@pytest.mark.parametrize("ordinary", [False, True])
def test_hybrid_search_encodes_once_for_both_populations(wiki_home, monkeypatch, ordinary):
    h = wiki_home
    vectors = h.root / "vectors.db"
    encoder = Encoder()
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_EMBEDDING", "on")
    monkeypatch.setenv("ASTRA_CONTEXT_INDEX_VECTORS_DB", str(vectors))
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "hybrid")
    monkeypatch.setattr(embedder, "_instance", encoder)
    if ordinary:
        h.memory.add_record(kind="observation", content="A synthetic cobalt memory")
    write_pages(h)
    assert rebuild_source(h.memory.path, vectors, "memory", backend=encoder)["encoded"] == 1 + ordinary
    encoder.calls.clear()
    query = "ceramic drinkware"
    output = tool(make_registry(h), "memory", action="search", query=query)["output"]
    assert "- #p1 Cobalt project" in output
    assert ("A synthetic cobalt memory" in output) == ordinary
    assert encoder.calls == [query]


@pytest.mark.parametrize("fail_pages", [True, False], ids=["wiki_timeout", "memory_timeout"])
def test_search_failure_channels_are_independent(wiki_home, monkeypatch, fail_pages):
    h = wiki_home
    monkeypatch.setenv("ASTRA_MEMORY_SEARCH_MODE", "lexical")
    h.memory.add_record(kind="observation", content="Cobalt project saved finding")
    write_pages(h)
    registry = make_registry(h)
    lookup = memory_search.lookup_records

    async def fail(*args, pages_only=False, **kwargs):
        if pages_only == fail_pages:
            if pages_only:
                raise TimeoutError
            result = memory_search.SearchRead(SourceResult("error", error_category="timeout"), 1)
            return memory_search.SearchLookup(memory_search.search_settings({}), False, result, None, None, (), None)
        return await lookup(*args, pages_only=pages_only, **kwargs)

    monkeypatch.setattr(memory_search, "lookup_records", fail)
    result = tool(registry, "memory", action="search", query="cobalt project")
    if fail_pages:
        assert "saved finding" in result["output"] and "Wiki pages" not in result["output"]
    else:
        assert result["code"] == "memory_unavailable" and not result["output"]
    assert page_usage(h.memory.record_store)["p1"] == PageUsage()


def test_list_group_and_direct_reads_are_scoped_to_project(wiki_home):
    h = wiki_home
    own = make_registry(h)
    other = make_registry(h, workspace="/synthetic/other")
    before = tool(other, "memory", action="list")["output"]
    record, = write_pages(h, project=True, evidence=("external",))
    own_list = tool(own, "memory", action="list")["output"]
    assert "Wiki pages: 1, Other:" in own_list and " [no verified lines]" in own_list
    assert tool(other, "memory", action="list")["output"] == before
    read = tool(own, "memory", action="read", memory_id="#P1")
    assert read["output"].startswith("Wiki page #p1 · project")
    assert read["_outside_content"] == "wiki 页 #p1（含外部来源的条目）"
    assert tool(other, "memory", action="read", memory_id="p1")["error"] == "No current wiki page p1."
    assert other.get("memory").manual_approval_check({"action":"forget", "memory_id":"p1"})["target"].endswith("找不到这页 wiki）")
    assert record.record_id not in read["output"]
    assert page_usage(h.memory.record_store)["p1"] == PageUsage(reads=1)
    assert "页面：1 页 · 被打开 1 次 · 出现在搜索结果里 0 次" in h.command("status")
    assert h.command("pages").endswith("· 打开 1 次")


def test_forgetting_a_memory_names_the_pages_that_rest_on_the_same_message(wiki_home):
    h = wiki_home
    pages = write_pages(h, titles=("Cobalt project", "Cobalt notes"))
    cited, = {c["archive_message_id"] for page in pages for c in page.metadata["citations"]}
    # Pages go by number: two saved in one clock tick share a time, and a rewritten page has a later one.
    with h.memory.record_store.core_transaction() as db:
        db.execute("UPDATE memory_records SET created_at=created_at+60 WHERE id=?", (pages[0].record_id,))
    registry = make_registry(h)

    def card(**source):
        record = h.memory.add_record(kind="observation", content=f"Cobalt is blue {source}", **source)
        return registry.get("memory").manual_approval_check({"action": "forget", "memory_id": record.record_id})

    unlinked = card()["approval_effect"]
    assert "wiki 页不会改动" in unlinked and "《" not in unlinked
    for reference in (f"archive:{cited}", f"turn-archive:{cited}"):
        effect = card(source_message_id=reference)["approval_effect"]
        assert effect.startswith(unlinked) and "#p1《Cobalt project》、#p2《Cobalt notes》" in effect
    # Another message, and a position in a session file, do not identify this one.
    for reference in (f"archive:{cited + 1000}", str(cited)):
        assert card(source_message_id=reference)["approval_effect"] == unlinked
    # Reading the card changes nothing, and a forgotten page is no longer named.
    assert tool(registry, "memory", action="read", memory_id="p1")["output"].startswith("Wiki page #p1")
    h.writer.storage.forget_page("p1", h.now)
    assert "引用了同一条消息" in (effect := card(source_message_id=f"archive:{cited}")["approval_effect"]) and "#p1" not in effect


def test_forgetting_a_memory_does_not_name_another_projects_page(wiki_home):
    h = wiki_home
    page, = write_pages(h, project=True)
    cited, = {c["archive_message_id"] for c in page.metadata["citations"]}
    record = h.memory.add_record(kind="observation", content="Cobalt is blue", source_message_id=f"archive:{cited}")
    ask = {"action": "forget", "memory_id": record.record_id}
    assert "《Cobalt project》" in make_registry(h).get("memory").manual_approval_check(ask)["approval_effect"]
    assert "Cobalt project" not in make_registry(h, workspace="/synthetic/other").get("memory").manual_approval_check(ask)["approval_effect"]


@pytest.mark.parametrize("race", [False, True])
def test_model_forget_card_and_in_flight_page_disappearance(wiki_home, race):
    h = wiki_home
    write_pages(h, project=True)
    cards = []
    registry = make_registry(h)

    async def approve(card):
        cards.append(card)
        if race:
            h.command("forget", "p1")
        return "once"

    registry.set_approval_handler(approve)
    result = tool(registry, "memory", action="forget", memory_id="#P1")
    assert current_page(h.memory.record_store, "p1") is None
    card, = cards
    assert card["kind"] == "memory_forget" and card["human_only"] is True
    assert card["approval_title"] == "忘记一页 wiki" and card["approval_question"] == "允许忘记这页吗？"
    assert card["approval_summary"] == "忘记 wiki 页 #p1 Cobalt project"
    assert card["target"] == "Cobalt project\nThe cobalt project summary" and card["scope"] == "项目 wiki 页（project）"
    assert card["detail"].startswith("#p1 · topic · 更新于 ")
    assert card["arguments"] == {"action": "forget", "memory_id": "p1"}
    assert "之后不再出现在目录、搜索、Context Index 和会话注释里" in card["approval_effect"]
    if race:
        assert result["code"] == "memory_rejected" and result["error"] == "No current wiki page p1."
    else:
        assert result["output"] == "Forgot wiki page #p1."


def test_page_revise_is_rejected_even_after_an_external_read(wiki_home):
    h = wiki_home
    write_pages(h, evidence=("external",))
    registry = make_registry(h, messages=lambda: [{"role": "user"}, {"role": "tool", "_outside_content": "wiki 页 #p1"}])
    llm = ScriptedLLM([calls(("revise", "memory", {"action": "revise", "memory_id": "p1"}))])
    result = next(event for event in reply(agent_with(registry, llm)) if event.get("type") == "tool_result")
    assert result["code"] == "memory_rejected"
    assert result["error"] == "Wiki pages are written by the background wiki writer and cannot be revised."
    assert asyncio.run(registry.execute("memory", {"action": "read", "memory_id": "p1"}))["output"]


def test_project_discovery_and_page_reads_stay_scoped_but_saved_memory_id_still_opens(wiki_home):
    from agent.runtime.context_index.workspace import WorkspaceIdentity
    from test_memory_wiki_p3_context_index import make_broker

    h = wiki_home
    ws = "/synthetic/project"
    elsewhere = "/synthetic/other"
    [page] = write_pages(h, project=True)
    record, _ = h.memory.remember(kind="observation", summary="Cobalt project evidence in a saved note",
                                  scope="project", workspace_key=ws)
    own, other = make_registry(h), make_registry(h, workspace=elsewhere)
    for args in (dict(action="list"), dict(action="search", query="Cobalt project")):
        found = tool(own, "memory", **args)["output"]
        assert record.record_id[:8] in found and "#p1" in found
        result = tool(other, "memory", **args)
        assert not result["error"] and record.record_id[:8] not in result["output"] and "#p1" not in result["output"]
    _, pack = make_broker(h, WorkspaceIdentity(elsewhere, elsewhere, "other"))
    assert not any(r.memory_id == record.record_id or r.wiki_page for r in pack.rows)
    assert tool(other, "memory", action="read", memory_id="p1")["error"]
    direct = tool(other, "memory", action="read", memory_id=record.record_id)
    assert not direct["error"] and record.content in direct["output"]
    prompt = h.memory.format_core_prompt(ws)
    assert page.metadata["title"] in prompt and "saved memories win" not in prompt
    assert "saved memories win" not in tool(own, "memory", action="read", memory_id="p1")["output"]
