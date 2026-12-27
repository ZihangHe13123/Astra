"""The turn's archive row is visible on scroll and after the turn has ended."""

import asyncio
import json

import pytest

from agent.channels.base import ChannelMessage
from agent.channels.router import AgentChannelRouter
from agent.runtime.context import AgentContext
from agent.runtime.session_recall import SessionRecall, hide_turn_messages, restore_turn_messages, turn_messages
from agent.runtime.tools import session_recall as recall_tool
from agent.runtime.tools.registry import ToolRegistry
from weixin_fixture import OWNER

QUERY = "orchid fertilizer"
OTHER = "The orchid fertilizer is in the blue cabinet under the sink."
REQUEST = "Where did I put the orchid fertilizer last time?"


@pytest.fixture
def recall(tmp_path):
    archive = SessionRecall(tmp_path / "recall.db")
    archive.init_db()
    try:
        yield archive
    finally:
        archive.close()


@pytest.fixture
def registry(monkeypatch, recall):
    monkeypatch.setattr(recall_tool, "_SR", recall)
    tools = ToolRegistry()
    recall_tool.register_session_recall_tools(tools)
    return tools


async def _search(registry, **arguments):
    result = await registry.execute("session_search", {"source_type": "astra", **arguments})
    assert not result.get("error"), result
    return json.loads(result["output"])


def _during_turn(archive, current, registry, **arguments):
    token = hide_turn_messages(turn_messages(archive, current))
    try:
        return asyncio.run(_search(registry, **arguments))
    finally:
        restore_turn_messages(token)


def _hits(found):
    return {row["message_id"]: row for row in found["results"]}


def _ids(window):
    return [row["id"] for row in window]


def test_fts_keeps_earlier_identical_text_and_fills_its_window(recall, registry):
    other = recall.log_message(recall.get_or_create_session("garden"), "user", OTHER)
    chat = recall.get_or_create_session("chat")
    earlier = recall.log_message(chat, "user", REQUEST)
    reply = recall.log_message(chat, "assistant", "The new bottle is for the bathroom plants.")
    current = recall.log_message(chat, "user", REQUEST)
    next_visible = recall.log_message(chat, "assistant", "Check the bamboo plant too.")

    found = _during_turn(recall, current, registry, query=QUERY, window=2)
    assert "matching" not in found
    hits = _hits(found)
    assert hits.keys() == {other, earlier}
    assert _ids(hits[earlier]["window_context"]) == [earlier, reply, next_visible]
    assert found["total_matches"] == 2
    first_page = _during_turn(recall, current, registry, query=QUERY, limit=1)
    assert first_page["returned"] == 1
    assert first_page["total_matches"] == 2

    after = asyncio.run(_search(registry, query=QUERY, window=2))
    assert _hits(after).keys() == {other, earlier, current}
    assert _ids(_hits(after)[earlier]["window_context"]) == [earlier, reply, current]


def test_substring_search_uses_any_term_when_only_the_request_contains_all(recall, registry):
    chat = recall.get_or_create_session("plants")
    earlier = recall.log_message(chat, "user", "兰花上周换了新盆，放在北边窗台。")
    current = recall.log_message(chat, "user", "兰花的肥料上次放哪了？")

    found = _during_turn(recall, current, registry, query="兰花 肥料")
    assert found["matching"] == "substring"
    assert "any one of them" in found["matching_note"]
    assert _hits(found).keys() == {earlier}
    assert _ids(found["results"][0]["window_context"]) == [earlier]
    assert found["total_matches"] == 1


def test_browse_excludes_a_chat_with_only_the_request_and_counts_visible_rows(recall, registry):
    old = recall.get_or_create_session("old")
    recall.log_message(old, "user", "What time is the dentist on Friday?")
    new = recall.get_or_create_session("new")
    first = recall.log_message(new, "user", "Help me plan Saturday.")

    during_first = _during_turn(recall, first, registry)
    assert [row["session_id"] for row in during_first["sessions"]] == [old]
    assert during_first["total_sessions"] == 1

    reply = recall.log_message(new, "assistant", "Saturday has the market and a haircut.")
    follow_up = recall.log_message(new, "user", "Move the haircut to Sunday.")
    during_next = _during_turn(recall, follow_up, registry)
    row = next(row for row in during_next["sessions"] if row["session_id"] == new)
    assert (row["preview"], row["first_message_id"], row["last_message_id"], row["messages"]) == (
        "Help me plan Saturday.", first, reply, 2,
    )
    assert during_next["total_sessions"] == 2


def test_browse_uses_visible_rows_when_the_hidden_request_is_the_first_user(recall, registry):
    chat = recall.get_or_create_session("outbound-first")
    sent = recall.log_message(chat, "assistant", "A reminder sent before you asked anything.")
    current = recall.log_message(chat, "user", REQUEST)

    listed = _during_turn(recall, current, registry)
    row, = listed["sessions"]
    assert (row["session_id"], row["preview"], row["first_message_id"], row["last_message_id"], row["messages"]) == (
        chat, "", sent, sent, 1,
    )


def test_same_message_id_is_hidden_only_in_the_normalized_archive_path(recall, registry, tmp_path):
    current = recall.log_message(recall.get_or_create_session("chat"), "user", REQUEST)
    (tmp_path / "alias").mkdir()
    same = SessionRecall(tmp_path / "alias" / ".." / "recall.db")
    other = SessionRecall(tmp_path / "different.db")
    try:
        other.init_db()
        unrelated = other.log_message(other.get_or_create_session("different"), "user", OTHER)
        assert current == unrelated
        assert _hits(_during_turn(same, current, registry, query=QUERY)).keys() == set()
        assert _hits(_during_turn(other, unrelated, registry, query=QUERY)).keys() == {current}
    finally:
        same.close()
        other.close()


def test_scroll_can_read_the_request_during_the_turn(recall, registry):
    chat = recall.get_or_create_session("chat")
    earlier = recall.log_message(chat, "user", "I bought orchid fertilizer at the market today.")
    current = recall.log_message(chat, "user", REQUEST)
    found = _during_turn(recall, current, registry, session_id=chat, around_message_id=current)
    assert _ids(found["window"]) == [earlier, current]
    assert found["window"][-1]["content"] == REQUEST


def test_task_created_during_the_turn_inherits_the_exclusion(recall, registry):
    chat = recall.get_or_create_session("chat")
    earlier = recall.log_message(chat, "user", OTHER)
    current = recall.log_message(chat, "user", REQUEST)

    async def turn():
        token = hide_turn_messages(turn_messages(recall, current))
        try:
            return await asyncio.create_task(_search(registry, query=QUERY))
        finally:
            restore_turn_messages(token)

    assert _hits(asyncio.run(turn())).keys() == {earlier}


class _SearchingChannelAgent:
    def __init__(self, registry, end):
        self.context = AgentContext(persona_id="archive-fixture")
        self.llm = None
        self.registry = registry
        self.end = end
        self.searched = asyncio.Event()
        self.found = None

    async def reply_stream(self, message):
        self.context.add_user(message.get_text())
        self.found = await _search(self.registry, query=QUERY)
        self.searched.set()
        if self.end == "error":
            raise RuntimeError("synthetic model failure")
        if self.end == "cancel":
            await asyncio.Future()
        self.context.add_assistant("checked")
        yield {"type": "chunk", "content": "checked"}


@pytest.mark.parametrize("end, archive_result", [
    ("reply", "written"), ("error", "written"), ("cancel", "written"),
    ("reply", None), ("reply", 1),
], ids=["reply", "error", "cancel", "no-archive-reference", "unsupported-archive-reference"])
def test_router_hides_only_a_reported_write_and_restores_it(
    end, archive_result, recall, registry, tmp_path, monkeypatch,
):
    old = recall.log_message(recall.get_or_create_session("garden"), "user", OTHER)
    inbound = []

    async def write(session, role, text, *, persona, workspace):
        sid = recall.get_or_create_session(session, title=session, personality=persona)
        message_id = recall.log_message(sid, role, text)
        if role == "user":
            inbound.append(message_id)
        return turn_messages(recall, message_id) if archive_result == "written" else archive_result

    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.setenv("SANDBOX_WORKDIR", str(workdir))
    message = ChannelMessage("weixin", OWNER, OWNER, REQUEST, local_tools=True)

    async def scenario():
        agent = _SearchingChannelAgent(registry, end)
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path / "sessions", archive=write)

        async def query_after_handle():
            if end == "error":
                with pytest.raises(RuntimeError, match="synthetic model failure"):
                    await router.handle(message)
            elif end == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await router.handle(message)
            else:
                assert await router.handle(message) == "checked"
            # Test restoration in the same task that ran handle, including after cancellation.
            return await _search(registry, query=QUERY)

        task = asyncio.create_task(query_after_handle())
        if end == "cancel":
            await asyncio.wait_for(agent.searched.wait(), timeout=5)
            task.cancel()
        return agent, await task

    agent, after = asyncio.run(scenario())
    current, = inbound
    expected = {old} if archive_result == "written" else {old, current}
    assert _hits(agent.found).keys() == expected
    assert _hits(after).keys() == {old, current}
