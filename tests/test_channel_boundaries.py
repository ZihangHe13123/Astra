import asyncio
import json

from agent.channels.base import ChannelMessage
from agent.channels.config import OneBotConfig
from agent.channels.onebot import OneBotAdapter
from agent.channels.router import AgentChannelRouter
from agent.runtime.memory import MemoryStore
from agent.runtime.react import ReActAgent
from agent.runtime.skills import SkillStore
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.memory import register_memory_tools
from agent.runtime.tools import session_recall as recall_tool
from agent.runtime.session_recall import SessionRecall


def test_qq_admission_and_owner_authority_are_explicit():
    async def run():
        seen = []
        class Connection:
            async def send(self, payload):
                pass
        async def handler(message, sink=None):
            seen.append(message)
            return "ok"
        payload = {"post_type": "message", "message_type": "private", "self_id": 42, "user_id": 1,
                   "message": "go", "local_tools": True}
        await OneBotAdapter(OneBotConfig(enabled=True), handler)._handle_payload(Connection(), payload)
        assert seen == []
        adapter = OneBotAdapter(OneBotConfig(allow_users=("1",), owner_users=("2",)), handler)
        await adapter._handle_payload(Connection(), payload, True)
        await adapter._handle_payload(Connection(), {**payload, "user_id": 2}, True)
        await adapter._handle_payload(Connection(), {**payload, "user_id": 2, "message_type": "group", "group_id": 3, "message": "/ hi"}, True)
        # The owner's ID on a connection that presented no access token is an ordinary contact.
        await adapter._handle_payload(Connection(), {**payload, "user_id": 2})
        assert [message.local_tools for message in seen] == [False, True, False, False]
    asyncio.run(run())


def test_qq_owner_control_needs_the_access_token_and_no_web_page_can_connect(tmp_path, monkeypatch, caplog):
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosedError, InvalidStatus
    from agent.runtime.context import AgentContext
    from agent.runtime.tools.access_scope import tool_access_scope

    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    scopes = []

    class Agent:
        def __init__(self):
            self.context = AgentContext(system_prompt="OWNER_PROMPT_MARKER")
            self.llm = None

        async def reply_stream(self, msg):
            scopes.append(tool_access_scope.get())
            yield {"type": "chunk", "content": "OWNER_ANSWER" if tool_access_scope.get() is None else "chat"}

    async def owner_turn(headers=None, origin=None):
        router = AgentChannelRouter(Agent(), asyncio.Lock(), tmp_path / "sessions")
        adapter = OneBotAdapter(OneBotConfig(host="127.0.0.1", port=0, owner_users=("2",)), router.handle)
        await adapter.start()
        try:
            url = f"ws://127.0.0.1:{adapter._server.sockets[0].getsockname()[1]}"
            async with connect(url, origin=origin, additional_headers=headers or {}) as bridge:
                await bridge.send(json.dumps({"post_type": "message", "message_type": "private", "self_id": 42,
                                              "user_id": 2, "message": "list my files"}))
                return json.loads(await asyncio.wait_for(bridge.recv(), 5))["params"]["message"]
        finally:
            await adapter.stop()

    monkeypatch.delenv("ASTRA_QQ_ACCESS_TOKEN", raising=False)
    with caplog.at_level("WARNING", logger="agent.channels.onebot"):
        # A web page's socket carries its Origin; the handshake is refused before any message.
        try:
            asyncio.run(owner_turn(origin="https://attacker.example"))
        except InvalidStatus as exc:
            assert exc.response.status_code == 403
        else:
            raise AssertionError("a browser origin was accepted")
        assert scopes == []
        # Without a token the owner's ID gets what a contact gets.
        assert asyncio.run(owner_turn()) == "chat"
    assert scopes[-1] is not None and "write_file" not in scopes[-1]
    assert any("ASTRA_QQ_ACCESS_TOKEN" in record.getMessage() and "ordinary contacts" in record.getMessage()
               for record in caplog.records)

    monkeypatch.setenv("ASTRA_QQ_ACCESS_TOKEN", "fixture-token")
    try:
        asyncio.run(owner_turn({"Authorization": "Bearer wrong-token"}))
    except ConnectionClosedError as exc:
        assert exc.rcvd is not None and exc.rcvd.code == 1008
    else:
        raise AssertionError("a wrong token was accepted")
    assert asyncio.run(owner_turn({"Authorization": "Bearer fixture-token"})) == "OWNER_ANSWER"
    assert scopes[-1] is None


def test_chat_scope_blocks_tools_and_automatic_owner_context_and_restores_owner(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    (tmp_path / "AGENTS.md").write_text("OWNER_PROJECT_MARKER")
    registry = ToolRegistry()
    register_file_tools(registry, workdir=str(tmp_path))
    store = MemoryStore(tmp_path / "memory.db")
    record, _ = store.remember(kind="user_fact", summary="OWNER_MEMORY_MARKER")
    recall = SessionRecall(tmp_path / "recall.db")
    recall.init_db()
    sid = recall.get_or_create_session("owner")
    recall.log_message(sid, "user", "OWNER_HISTORY_MARKER")
    monkeypatch.setattr(recall_tool, "_SR", recall)
    recall_tool.register_session_recall_tools(registry)
    denied = []
    class Model:
        async def chat_stream(self, messages, tools):
            text = json.dumps(messages)
            for marker in ("OWNER_PROMPT_MARKER", "OWNER_MEMORY_MARKER", "OWNER_HISTORY_MARKER", "OWNER_PROJECT_MARKER", "OWNER_RUNTIME_MARKER"):
                assert marker not in text
            for name, args in [("write_file", {"path": str(tmp_path / "bad.txt"), "content": "bad"}),
                               ("memory", {"action": "read", "memory_id": record.record_id}),
                               ("session_search", {"query": "OWNER_HISTORY_MARKER"})]:
                # A nested task bypassing schemas must still meet the caller ceiling.
                denied.append(await asyncio.create_task(registry.execute(name, args)))
            yield {"type": "done", "content": "chat", "usage": None}
    agent = ReActAgent("fixture", Model(), registry, system_prompt="OWNER_PROMPT_MARKER",
                       skill_store=SkillStore(tmp_path / "skills"), timing_log_enabled=False, memory_store=store)
    register_memory_tools(registry, store, session_id=lambda: agent.context.session_scope)
    agent.context.set_session(str(tmp_path / "owner.json"))
    agent.runtime_context_provider = lambda: "OWNER_RUNTIME_MARKER"
    router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path / "sessions")
    async def run():
        for sender in ("A", "B", "A"):
            await router.handle(ChannelMessage("qq", sender, sender, "hello"))
        await router.handle(ChannelMessage("qq", "A", "A", "/new"))
        await router.handle(ChannelMessage("qq", "A", "A", "after reset"))
        assert agent.memory_store is store and agent.context.system_prompt == "OWNER_PROMPT_MARKER"
        result = await registry.execute("memory", {"action": "read", "memory_id": record.record_id})
        assert "OWNER_MEMORY_MARKER" in result["output"]
    asyncio.run(run())
    assert all(result["code"] == "caller_scope_denied" for result in denied)
    assert not (tmp_path / "bad.txt").exists()


def test_weixin_contact_has_only_chat_tools_no_owner_context_or_archive(tmp_path, monkeypatch):
    from agent.runtime.tools.access_scope import CHAT_TOOLS, tool_access_scope
    from agent.runtime.tools.registry import ToolDef

    monkeypatch.chdir(tmp_path)
    (tmp_path / "AGENTS.md").write_text("OWNER_PROJECT_MARKER")
    store = MemoryStore(tmp_path / "memory.db")
    store.remember(kind="user_fact", summary="OWNER_MEMORY_MARKER")
    registry = ToolRegistry()
    for name in sorted(CHAT_TOOLS | {"write_file"}):
        registry.register(ToolDef(name, name, {"type": "object", "properties": {}}, lambda: "ok"))
    observed, archive = [], []

    async def write(*args, **kwargs):
        archive.append(args)

    class Model:
        async def chat_stream(self, messages, tools):
            observed.append((agent.context.session_scope, agent.memory_store, agent.tool_allowlist,
                             tool_access_scope.get(), json.dumps(messages), {t["function"]["name"] for t in tools}))
            yield {"type": "done", "content": "chat", "usage": None}

    agent = ReActAgent("fixture", Model(), registry, system_prompt="OWNER_PROMPT_MARKER",
                       skill_store=SkillStore(tmp_path / "skills"), timing_log_enabled=False, memory_store=store)
    router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path / "sessions", archive=write)
    message = ChannelMessage("weixin", "contact", "contact", "hi")
    asyncio.run(router.handle(message))
    [(session, memory, allowed, ceiling, sent, tools)] = observed
    assert session.endswith("_chat_v1")
    assert memory is None and allowed == ceiling == tools == CHAT_TOOLS
    assert all(marker not in sent for marker in ("OWNER_PROMPT_MARKER", "OWNER_MEMORY_MARKER", "OWNER_PROJECT_MARKER"))
    assert not archive


def test_weixin_owner_keeps_the_original_session_and_unrestricted_tools(tmp_path):
    from agent.runtime.context import AgentContext
    from agent.runtime.tools.access_scope import tool_access_scope

    observed = []

    class Agent:
        context = AgentContext()
        llm = None
        tool_allowlist = None

        async def reply_stream(self, message):
            observed.append((message.metadata["channel_session"], self.tool_allowlist, tool_access_scope.get()))
            yield {"type": "chunk", "content": "ok"}

    router = AgentChannelRouter(Agent(), asyncio.Lock(), tmp_path / "sessions")
    asyncio.run(router.handle(ChannelMessage("weixin", "owner", "owner", "hi", local_tools=True)))
    assert observed == [("channel_weixin_private_bd03719ff65335dd", None, None)]


def test_weixin_contact_cannot_approve_their_own_request(tmp_path):
    from agent.channels.config import WeixinConfig
    from agent.channels.router import active_channel_message
    from agent.runtime.approval_inbox import ApprovalInbox
    from agent.runtime.context import AgentContext
    from test_approval_decision_time import _backend
    from test_weixin_channel import _inert_approval_adapter, until
    from weixin_fixture import STRANGER

    sent, desktop, results = [], [], []

    async def send(_client, _account, peer, text):
        sent.append((peer, text))

    channel = _inert_approval_adapter(send)
    channel.config = WeixinConfig(allow_users=(STRANGER,))
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    backend = _backend(inbox, None, desktop.append, channel="weixin", chat=channel)
    backend["active_channel_message"] = active_channel_message

    class Agent:
        context = AgentContext()
        llm = None

        async def reply_stream(self, message):
            results.append(await backend["request_tool_approval"]({
                "request_id": "contact", "tool": "fetch_url", "approval_title": "访问内网", "choices": ["once", "deny"],
            }))
            yield {"type": "chunk", "content": "ok"}

    async def scenario():
        router = AgentChannelRouter(Agent(), asyncio.Lock(), tmp_path / "sessions")
        turn = asyncio.create_task(router.handle(ChannelMessage("weixin", STRANGER, STRANGER, "查看内网")))
        try:
            await until(lambda: "contact" in backend["approval_deadlines"], "approval ready")
            assert any(e["type"] == "tool_approval_request" and e["request_id"] == "contact" for e in desktop)
            accepted = await channel._answered_approval({
                "from_user_id": STRANGER, "message_id": "vote", "create_time_ms": 1800000004500,
                "item_list": [{"type": 1, "text_item": {"text": "同意"}}],
            })
            assert not accepted and not sent
            assert inbox.get("contact").state == "pending" and not turn.done()
            assert backend["resolve_tool_approval"]("contact", "deny")
            await asyncio.wait_for(turn, 2)
            assert results == ["deny"] and inbox.get("contact").state == "denied"
        finally:
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)

    asyncio.run(scenario())


def test_a_receipt_settles_only_the_action_with_its_echo(monkeypatch):
    from websockets.asyncio.client import connect
    monkeypatch.delenv("ASTRA_QQ_ACCESS_TOKEN", raising=False)
    async def run():
        async def unused(*args):
            return ""
        adapter = OneBotAdapter(OneBotConfig(host="127.0.0.1", port=0), unused)
        await adapter.start()
        try:
            url = f"ws://127.0.0.1:{adapter._server.sockets[0].getsockname()[1]}"
            async with connect(url) as a:
                await a.ping()
                while len(adapter._connections) < 1:
                    await asyncio.sleep(0)
                server_a = next(iter(adapter._connections))
                async with connect(url) as b:
                    await b.ping()
                    while len(adapter._connections) < 2:
                        await asyncio.sleep(0)
                    server_b = next(c for c in adapter._connections if c is not server_a)
                    first = asyncio.create_task(adapter._call_action(server_a, "fixture", {"for": "A"}))
                    second = asyncio.create_task(adapter._call_action(server_b, "fixture", {"for": "B"}))
                    req_a = json.loads(await asyncio.wait_for(a.recv(), 2))
                    req_b = json.loads(await asyncio.wait_for(b.recv(), 2))
                    # Without an echo, or with another connection's, a receipt settles nothing.
                    await b.send(json.dumps({"status": "ok", "retcode": 0, "data": "not B"}))
                    await b.send(json.dumps({"status": "ok", "retcode": 0, "echo": req_a["echo"], "data": "not A"}))
                    await asyncio.sleep(0.1)
                    assert not first.done() and not second.done()
                    await b.send(json.dumps({"status": "ok", "retcode": 0, "echo": req_b["echo"], "data": "B"}))
                    assert (await asyncio.wait_for(second, 2))["data"] == "B"
                    assert not first.done()
                    await a.send(json.dumps({"status": "ok", "retcode": 0, "echo": req_a["echo"], "data": "A"}))
                    assert (await asyncio.wait_for(first, 2))["data"] == "A"
        finally:
            await adapter.stop()
    asyncio.run(run())


def test_actions_without_their_receipt_time_out_unknown_and_are_never_replayed(monkeypatch):
    from websockets.asyncio.client import connect
    monkeypatch.delenv("ASTRA_QQ_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr("agent.channels.onebot._ACTION_SECONDS", 0.3)
    async def run():
        async def unused(*args):
            return ""
        adapter = OneBotAdapter(OneBotConfig(host="127.0.0.1", port=0), unused)
        await adapter.start()
        try:
            url = f"ws://127.0.0.1:{adapter._server.sockets[0].getsockname()[1]}"
            async with connect(url) as client:
                while not adapter._connections:
                    await asyncio.sleep(0)
                server = next(iter(adapter._connections))
                actions = [asyncio.create_task(adapter._call_action(server, "fixture", {"id": i})) for i in (1, 2)]
                requests = [json.loads(await asyncio.wait_for(client.recv(), 2)) for _ in actions]
                assert len({request["echo"] for request in requests}) == 2
                await client.send(json.dumps({"status": "ok", "retcode": 0}))
                results = await asyncio.wait_for(asyncio.gather(*actions, return_exceptions=True), 2)
                assert all(isinstance(result, TimeoutError) and "outcome unknown" in str(result) for result in results)
                assert not adapter._pending_actions
                try:
                    await asyncio.wait_for(client.recv(), .02)
                except TimeoutError:
                    pass
                else:
                    raise AssertionError("an unknown action was replayed")
        finally:
            await adapter.stop()
    asyncio.run(run())
