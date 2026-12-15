"""Wiki page approval receipts survive sessions and stay out of model requests."""

import json

import pytest

from agent.runtime.context import AgentContext
from agent.runtime.context_index.activity_source import ActivityRecommendationReader
from agent.runtime.context_index.broker import ContextIndexBroker
from agent.runtime.context_index.session_source import SessionRecommendationSource
from agent.runtime.react import ReActAgent
from agent.runtime.tools.context_index import register_context_index_tools
from agent.runtime.tools.memory import outside_content, register_memory_tools
from agent.runtime.tools.registry import ToolRegistry
from test_memory_wiki_p3_context_index import make_broker
from test_standing_memory_projection import RecordingLLM, _text, _turn
from test_tool_disclosure import ScriptedLLM, agent_with, calls, reply
from wiki_p2_support import wiki_home as wiki_home
from wiki_p3_support import write_pages


def test_memory_recall_events_exclude_pages_from_the_injected_context_index(wiki_home):
    h = wiki_home
    ordinary = "Cobalt project evidence from the old prism inventory"
    h.memory.add_record(kind="observation", content=ordinary)

    def run(session):
        model = RecordingLLM()
        broker = ContextIndexBroker("session", 2000, SessionRecommendationSource(h.archive),
                                    ActivityRecommendationReader(h.root / "absent.db"), source_deadline_seconds=2)
        agent = ReActAgent("wiki-test", model, ToolRegistry(), memory_store=h.memory, context_index_broker=broker)
        agent.context.set_session(str(h.root / f"{session}.json"))
        events = []
        agent.on_memory_recall = lambda event: events.append({"type": "memory_recall", **event})
        _turn(agent, "cobalt project evidence")
        rendered, = [_text(message) for message in model.requests[-1] if "<context-index" in _text(message)]
        return rendered, events

    without_page, baseline = run("ordinary")
    write_pages(h, titles=("Cobalt circuit notes",), summary="Magnet alignment review",
                content="Cobalt project evidence records the electrical tests", evidence=("external",))
    mixed, events = run("mixed")
    assert ordinary in without_page and ordinary in mixed
    assert "Cobalt circuit notes · Magnet alignment review" in mixed
    assert events == baseline == [{"type": "memory_recall", "count": 1, "items": [ordinary]}]


@pytest.mark.parametrize("opener", ["memory", "context_open"])
@pytest.mark.parametrize("external", [True, False], ids=["external", "verified"])
def test_opening_external_page_gates_writes_only_in_that_turn(wiki_home, opener, external):
    h = wiki_home
    write_pages(h, evidence=("user", "external") if external else ("user", "assistant"))
    saved, _ = h.memory.remember(kind="preference", summary="Synthetic fixture", content="User likes blue notebooks")
    registry = ToolRegistry(artifact_dir=h.root / "artifact")
    name, args = "memory", {"action": "read", "memory_id": "p1"}
    if opener == "context_open":
        broker, pack = make_broker(h)
        handle = next(row.handle for row in pack.rows if row.wiki_page)
        register_context_index_tools(registry, broker)
        name, args = "context_open", {"handles": [handle], "window": 0}
    model = ScriptedLLM([
        calls(("open", name, args)),
        calls(("remember", "memory", {"action": "remember", "kind": "user_fact", "summary": "Synthetic remembered fact"})),
        calls(("revise", "memory", {"action": "revise", "memory_id": saved.record_id, "content": "User likes orange"})),
    ])
    agent = agent_with(registry, model)
    agent.context.set_session(str(h.root / "receipt.json"))
    register_memory_tools(registry, h.memory, session_id=lambda: "synthetic", messages=lambda: agent.context.messages)
    cards = []

    async def accept(request):
        cards.append(request)
        return "once"

    registry.set_approval_handler(accept)
    events = reply(agent, "Open this fixture and write these memories.")
    expected = "wiki 页 #p1（含外部来源的条目）" if external else ""
    assert len(cards) == (2 if external else 0)
    assert all(card["kind"] == "memory_outside_write" and expected in card["approval_effect"] for card in cards)
    assert outside_content(agent.context.messages, registry) == expected
    read_event = next(event for event in events if event.get("type") == "tool_result" and event["id"] == "open")
    assert not read_event.get("code")
    assert "_outside_content" not in json.dumps(model.calls)
    assert "Wiki page #p1" in json.dumps(model.calls)

    agent.context.save()
    restored = AgentContext()
    restored.set_session(str(h.root / "receipt.json"))
    assert restored.load()
    assert outside_content(restored.messages, registry) == expected
    if opener == "context_open":
        persisted = next(message for message in restored.messages if message.get("tool_call_id") == "open")
        assert "<context-evidence>" not in persisted["content"]
    cards.clear()
    model.replies.append(calls(("new", "memory", {"action": "remember", "kind": "user_fact", "summary": "Next turn fact"})))
    reply(agent, "This following turn has no external read.")
    assert not cards and not outside_content(agent.context.messages, registry)
    assert "_outside_content" not in json.dumps(model.calls)
