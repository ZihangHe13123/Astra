"""Hand-off belongs to the window, even when it hosts the person's own WeChat or QQ conversation."""

import asyncio
import json
import os
import time
from contextlib import contextmanager

import pytest
from test_backend_task_protocol import _stop_protocol_backend
from test_personal_handoff_protocol import Script, send, start
from test_tool_disclosure import ScriptedLLM, agent_with, calls, names, registry_with, reply
from weixin_fixture import OWNER, FakeIlink

from agent.channels.base import ChannelMessage
from agent.channels.router import active_channel, active_channel_message
from agent.runtime.peer_link import PeerLink
from agent.runtime.runtime_context_projection import RECENT_CHAT_MARKER
from agent.runtime.tools.peers import register_peer_tools
from agent.runtime.tools.work_items import register_work_items_tool
from agent.runtime.work_items import WorkItems

HANDOFF = {"work_items", "peer_list", "peer_send", "peer_task_update"}


@contextmanager
def owner_chat(channel):
    token = active_channel.set(channel)
    source = active_channel_message.set(ChannelMessage(channel, "chat", "owner", "hi", local_tools=True))
    try:
        yield
    finally:
        active_channel_message.reset(source)
        active_channel.reset(token)


def desk(tmp_path):
    registry = registry_with([])
    thread = PeerLink(tmp_path / "test.db")
    thread.join("personal", "个人对话")
    worker = PeerLink(thread.path)
    worker.join("worker", "project")
    items = WorkItems(thread.path)

    async def listing():
        return "OPEN-SESSION"

    async def send_work(**args):
        return json.dumps(thread.send(**args))

    async def update(**args):
        return json.dumps(thread.update(**args))

    async def changed():
        pass

    register_peer_tools(registry, listing=listing, send=send_work, update=update, personal=True)
    register_work_items_tool(registry, items, requester=lambda: thread.peer_id, changed=changed)
    registry.add_core_tools(HANDOFF)
    return registry, thread, worker, items


@pytest.mark.parametrize("channel", ["weixin", "qq"])
@pytest.mark.parametrize("mode", ["deferred", "full"])
def test_channels_cannot_discover_handoff_and_switching_back_restores_it(tmp_path, monkeypatch, channel, mode):
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", mode)
    registry, *_ = desk(tmp_path)
    llm = ScriptedLLM([])
    agent = agent_with(registry, llm)
    agent.context.set_session(str(tmp_path / "personal.json"))
    reply(agent)
    before = llm.calls[-1][1]
    assert HANDOFF <= set(names(before))
    with owner_chat(channel):
        agent.context.set_session(str(tmp_path / "chat.json"))
        if mode == "deferred":
            llm.replies.append(calls(("search", "tool_search", {"names": sorted(HANDOFF)})))
        events = reply(agent)
        assert not HANDOFF.intersection(names(llm.calls[-1][1]))
        assert not HANDOFF.intersection(tool["name"] for tool in registry.describe())
        if mode == "deferred":
            [result] = [e for e in events if e.get("type") == "tool_result" and e.get("id") == "search"]
            assert result["error"] and not result.get("_tool_disclosures")
            assert not HANDOFF.intersection(t.name for t in registry.deferred_tools())
            llm.replies.append(calls(("dispatch", "call_tool", {"name": "peer_list"})))
            [denial] = [e for e in reply(agent) if e.get("type") == "tool_result" and e.get("id") == "dispatch"]
            assert "侧栏最上面的 Lyra" in denial["error"]
    agent.context.set_session(str(tmp_path / "another.json"))
    reply(agent)
    assert llm.calls[-1][1] == before


@pytest.mark.parametrize("channel", ["weixin", "qq"])
@pytest.mark.parametrize("mode", ["deferred", "full"])
def test_channel_with_a_previously_applied_list_cannot_use_it_for_handoff(tmp_path, monkeypatch, channel, mode):
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", mode)
    registry, thread, worker, items = desk(tmp_path)
    item = items.save(title="PERSONAL-ONLY")["item_id"]
    task = thread.send("pending", to=worker.peer_id)["task_id"]
    worker.claim_inbox()
    llm = ScriptedLLM([])
    agent = agent_with(registry, llm)
    # Apply the old host's complete list first, then run the saved conversation as a channel.
    agent.context.set_session(str(tmp_path / "legacy.json"))
    reply(agent)
    before = llm.calls[-1][1]
    assert HANDOFF <= set(names(before))
    attempts = [
        ("peer_list", {}),
        ("peer_send", {"to": "project", "text": "new work"}),
        ("peer_task_update", {"task_id": task, "state": "canceled"}),
        ("work_items", {"action": "list"}),
        ("work_items", {"action": "save", "title": "extra"}),
        ("work_items", {"action": "close", "item_id": item, "outcome": "done"}),
    ]
    with owner_chat(channel):
        for n, (name, arguments) in enumerate(attempts):
            llm.replies.append(calls((f"try-{n}", name, arguments)))
            events = reply(agent, f"try {n}")
            [result] = [e for e in events if e.get("type") == "tool_result" and e.get("id") == f"try-{n}"]
            assert all(word in result["error"] for word in ("Lyra", "桌面", "手机网页"))
            assert "PERSONAL-ONLY" not in str(llm.calls[-1][0][-1])
            assert llm.calls[-1][1] == before
    assert not worker.has_mail()
    assert [(t["task_id"], t["state"]) for t in thread.tasks()] == [(task, "working")]
    assert [i["item_id"] for i in items.overview(thread.peer_id)["items"]] == [item]


@pytest.mark.parametrize("channel", ["weixin", "qq"])
@pytest.mark.parametrize("mode", ["deferred", "full"])
def test_a_program_in_a_channel_is_told_where_handoff_belongs(tmp_path, monkeypatch, channel, mode):
    from agent.runtime import code_mode
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", mode)
    registry, thread, worker, _ = desk(tmp_path)
    agent = agent_with(registry, ScriptedLLM([]))
    answers = []

    async def write(proc, payload):
        answers.append(payload)

    monkeypatch.setattr(code_mode, "_write_stdin", write)
    with owner_chat(channel):
        for name in sorted(HANDOFF | {"no_such_tool"}):
            asyncio.run(code_mode._handle_tool_request(None, agent, {"name": name, "id": name, "args": {}}, {}, "", asyncio.Lock()))
    said = {answer["id"]: answer["error"] for answer in answers}
    assert all(said[name].startswith("[ToolDisabled]") and "Lyra" in said[name] for name in HANDOFF)
    assert "not available in the current mode" in said["no_such_tool"] and "Lyra" not in said["no_such_tool"]
    assert not worker.has_mail() and not thread.tasks()


@pytest.mark.parametrize("mode", ["deferred", "full"])
def test_real_owner_wechat_cannot_read_items_or_send_as_the_personal_thread(tmp_path, mode):
    ilink = FakeIlink()
    channels = tmp_path / "channels.json"
    channels.write_text(json.dumps({"weixin": {"keep_awake": False}}), encoding="utf-8")
    worker = PeerLink(os.environ["ASTRA_PEER_DB"])
    worker.join("session_worker", "worker")
    results = []

    def latest_input(messages):
        # The owner's last input may be followed by a cross-channel
        # background excerpt, also carried in the provider's user role.
        return next(str(m["content"]) for m in reversed(messages)
                    if m["role"] == "user" and not str(m["content"]).startswith(RECENT_CHAT_MARKER))

    def respond(_user, last, messages):
        user = latest_input(messages)
        if last["role"] == "tool":
            if "CHAT-" in user:
                results.append(last["content"])
            return "finished"
        if "CHAT-LIST" in user:
            return "work_items", {"action": "list"}
        if "CHAT-ASK" in user:
            return "peer_send", {"to": "worker", "text": "from wechat"}
        return "work_items", {"action": "save", "title": "PERSONAL-ONLY"}

    script = Script(respond)
    host = None
    try:
        host, _, _, wait = start(tmp_path / "host", script.server_port, "personal", personal=True,
                                 ASTRA_CHANNEL_HOST="1", ASTRA_TOOL_DISCLOSURE=mode, ASTRA_CHANNEL_CONFIG=str(channels),
                                 ASTRA_WEIXIN_BASE_URL=ilink.base, ASTRA_WEIXIN_CDN_URL=ilink.cdn)
        wait(lambda e: e.get("type") == "peer_tasks", timeout=30)
        send(host, {"type": "message", "text": "DESKTOP-SAVE"})
        wait(lambda e: e.get("type") == "work_items" and e["items"])
        wait(lambda e: e.get("type") == "done")
        send(host, {"type": "command", "cmd": "/weixin login"})
        wait(lambda e: e.get("type") == "weixin_status" and e.get("state") == "online", timeout=25)
        for index, text in enumerate(("CHAT-LIST", "CHAT-ASK")):
            ilink.inbound.put(ilink.text_message(text, message_id=f"m-{index}", context_token=f"ctx-{index}"))
            until = time.monotonic() + 20
            while len(ilink.replies_to(OWNER)) <= index and time.monotonic() < until:
                time.sleep(0.05)
            assert ilink.replies_to(OWNER)[index] == "finished"
        requests = [r for r in script.requests if r["messages"][-1]["role"] == "user"
                    and "CHAT-" in latest_input(r["messages"])]
        assert len(requests) == len(results) == 2
        assert "CHAT-LIST" in latest_input(requests[0]["messages"])
        assert "CHAT-ASK" in latest_input(requests[1]["messages"])
        assert all("PERSONAL-ONLY" not in str(r["messages"]) for r in requests)
        assert not worker.has_mail() and not worker.tasks()
        assert "PERSONAL-ONLY" not in str(results)
        for request, refusal in zip(requests, results):
            offered = set(names(request["tools"]))
            assert not HANDOFF.intersection(offered)
            assert {"jobs", "channel_send_file"} <= offered
            assert all(word in refusal for word in ("Lyra", "桌面", "手机网页"))
        send(host, {"type": "message", "text": "DESKTOP-AGAIN"})
        wait(lambda e: e.get("type") == "done")
        assert HANDOFF <= set(names(script.requests[-1]["tools"]))
    finally:
        if host is not None:
            _stop_protocol_backend(host)
        ilink.close()
        script.shutdown()
