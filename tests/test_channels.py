import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from websockets.asyncio.client import connect

from agent.channels import onebot
from agent.channels.base import ChannelAdapter, ChannelImage, ChannelMessage
from agent.channels.config import ChannelsConfig, OneBotConfig, channels_config_path, load_channels_config
from agent.channels.manager import ChannelManager, is_address_in_use
from agent.channels.media import download_image_data_url
from agent.channels.onebot import OneBotAdapter
from agent.channels.router import (
    AgentChannelRouter,
    active_channel_message,
    channel_session_name,
)
from agent.channels.tools import register_channel_tools
from agent.runtime.context import AgentContext
from agent.runtime.tools.policy import ToolPolicy
from agent.runtime.tools.registry import ToolRegistry
from test_persistent_jobs_worker import provider as provider_fixture

# A loopback model whose responses a test sets.
provider = provider_fixture


class FakeConnection:
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, value: str):
        self.sent.append(value)


def test_channel_config_is_opt_in_and_supports_env_override(tmp_path, monkeypatch):
    path = tmp_path / "channels.json"
    path.write_text(json.dumps({
        "qq": {
            "enabled": False,
            "port": 2299,
            "wake_prefixes": ["!", "/astra "],
        }
    }), encoding="utf-8")

    config = load_channels_config(path)
    assert config.enabled is False
    assert config.onebot.port == 2299
    assert config.onebot.wake_prefixes == ("!", "/astra ")

    monkeypatch.setenv("ASTRA_QQ_ENABLED", "1")
    assert load_channels_config(path).onebot.enabled is True


def test_channels_config_path_uses_astra_home(tmp_path, monkeypatch):
    home = tmp_path / "user data"
    home.mkdir()
    monkeypatch.setenv("ASTRA_HOME", str(home))
    (home / "channels.json").write_text(json.dumps({"weixin": {"enabled": True}}))
    assert channels_config_path() == home / "channels.json"
    assert load_channels_config().weixin.enabled


def test_channels_config_path_in_source_checkout(without_astra_home):
    assert channels_config_path() == Path(__file__).resolve().parents[1] / ".astra" / "channels.json"


def test_channels_config_path_prefers_explicit_path_and_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASTRA_CHANNEL_CONFIG", str(tmp_path / "override.json"))
    assert channels_config_path() == tmp_path / "override.json"
    assert channels_config_path(tmp_path / "explicit.json") == tmp_path / "explicit.json"


def test_channels_config_path_follows_home_changes_after_import(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTRA_HOME", raising=False)
    initial = channels_config_path()
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "next"))
    assert channels_config_path() == tmp_path / "next" / "channels.json" != initial


def test_channel_session_names_are_stable_and_isolated():
    private = ChannelMessage("qq", "123", "123", "hello")
    same_private = ChannelMessage("qq", "123", "123", "again")
    group = ChannelMessage("qq", "123", "456", "hello", is_group=True)
    assert channel_session_name(private) == channel_session_name(same_private)
    assert channel_session_name(private) != channel_session_name(group)
    assert "123" not in channel_session_name(private)


def test_onebot_private_message_routes_and_replies():
    async def scenario():
        seen = []

        async def handler(message, reply_sink=None):
            seen.append(message)
            return "pong"

        adapter = OneBotAdapter(OneBotConfig(allow_users=("10001",)), handler)
        connection = FakeConnection()
        await adapter._handle_payload(connection, {
            "post_type": "message",
            "message_type": "private",
            "self_id": 42,
            "user_id": 10001,
            "message_id": 7,
            "message": [{"type": "text", "data": {"text": "ping"}}],
            "sender": {"nickname": "tester"},
        })

        assert len(seen) == 1
        assert seen[0].conversation_id == "10001"
        assert seen[0].text == "ping"
        payload = json.loads(connection.sent[0])
        assert payload["action"] == "send_private_msg"
        assert payload["params"] == {"message": "pong", "user_id": 10001}

    asyncio.run(scenario())


def test_onebot_downloads_image_segments_for_the_agent(monkeypatch):
    async def scenario():
        seen = []

        async def fake_download(url, *, max_bytes):
            assert url == "https://example.com/qq.png"
            assert max_bytes == 12345
            return "data:image/png;base64,aW1hZ2U=", "image/png"

        async def handler(message, reply_sink=None):
            seen.append(message)
            return "seen"

        monkeypatch.setattr(
            "agent.channels.onebot.download_image_data_url",
            fake_download,
        )
        adapter = OneBotAdapter(OneBotConfig(max_image_bytes=12345, allow_users=("10001",)), handler)
        connection = FakeConnection()
        await adapter._handle_payload(connection, {
            "post_type": "message",
            "message_type": "private",
            "self_id": 42,
            "user_id": 10001,
            "message": [{
                "type": "image",
                "data": {
                    "file": "qq.png",
                    "url": "https://example.com/qq.png",
                },
            }],
        })

        assert seen[0].text == "[image]"
        assert seen[0].images == (
            ChannelImage(
                "data:image/png;base64,aW1hZ2U=",
                "qq.png",
                "https://example.com/qq.png",
            ),
        )

    asyncio.run(scenario())


def test_channel_image_loader_rejects_private_urls():
    with pytest.raises(ValueError, match="public HTTP"):
        asyncio.run(download_image_data_url(
            "http://127.0.0.1/private.png",
            max_bytes=1024,
        ))


def test_onebot_group_requires_mention_or_prefix():
    async def scenario():
        seen = []

        async def handler(message, reply_sink=None):
            seen.append(message)
            return "ok"

        adapter = OneBotAdapter(
            OneBotConfig(group_require_mention=True, wake_prefixes=("/",), allow_users=("10001",)),
            handler,
        )
        connection = FakeConnection()
        base = {
            "post_type": "message",
            "message_type": "group",
            "self_id": 42,
            "user_id": 10001,
            "group_id": 20002,
            "sender": {"card": "Alice"},
        }
        await adapter._handle_payload(connection, {**base, "message": "ordinary chat"})
        assert seen == []
        await adapter._handle_payload(connection, {**base, "message": "/ hello"})
        assert seen[-1].text == "hello"
        await adapter._handle_payload(connection, {
            **base,
            "message": [
                {"type": "at", "data": {"qq": "42"}},
                {"type": "text", "data": {"text": " hi"}},
            ],
        })
        assert seen[-1].text == "hi"
        assert len(connection.sent) == 2

    asyncio.run(scenario())


def test_onebot_server_accepts_a_real_reverse_websocket():
    async def scenario():
        async def handler(message, reply_sink=None):
            return f"reply:{message.text}"

        adapter = OneBotAdapter(OneBotConfig(host="127.0.0.1", port=0, allow_users=("10001",)), handler)
        await adapter.start()
        try:
            port = adapter._server.sockets[0].getsockname()[1]
            async with connect(f"ws://127.0.0.1:{port}") as websocket:
                await websocket.send(json.dumps({
                    "post_type": "message",
                    "message_type": "private",
                    "self_id": 42,
                    "user_id": 10001,
                    "message": "ping",
                }))
                response = json.loads(await asyncio.wait_for(websocket.recv(), timeout=2))
                assert response["action"] == "send_private_msg"
                assert response["params"]["message"] == "reply:ping"
        finally:
            await adapter.stop()

    asyncio.run(scenario())


def test_a_cancelled_request_leaves_the_same_qq_inbox_ready_for_the_next_message(tmp_path):
    class Agent:
        context = AgentContext()
        llm = None

        async def reply_stream(self, msg):
            if msg.get_text() == "first":
                yield {"type": "chunk", "content": "partial"}
                yield {"type": "error", "code": "cancelled", "cancelled": True}
            else:
                yield {"type": "chunk", "content": "next answer"}

    async def scenario():
        router = AgentChannelRouter(Agent(), asyncio.Lock(), tmp_path)
        adapter = OneBotAdapter(OneBotConfig(host="127.0.0.1", port=0, allow_users=("10001",)), router.handle)
        await adapter.start()
        try:
            async with connect(f"ws://127.0.0.1:{adapter._server.sockets[0].getsockname()[1]}") as bridge:
                for text in ("first", "second"):
                    await bridge.send(json.dumps({"post_type": "message", "message_type": "private", "self_id": 42,
                                                  "user_id": 10001, "message": text}))
                notice = json.loads(await asyncio.wait_for(bridge.recv(), timeout=3))["params"]["message"]
                reply = json.loads(await asyncio.wait_for(bridge.recv(), timeout=3))["params"]["message"]
                assert "还没处理完" in notice and "partial" not in notice and reply == "next answer"
        finally:
            await adapter.stop()

    asyncio.run(scenario())


def test_onebot_sends_reply_phases_before_handler_finishes():
    async def scenario():
        release_second_phase = asyncio.Event()

        async def handler(message, reply_sink=None):
            assert reply_sink is not None
            await reply_sink("before tool")
            await release_second_phase.wait()
            await reply_sink("after tool")
            return ""

        adapter = OneBotAdapter(OneBotConfig(host="127.0.0.1", port=0, allow_users=("10001",)), handler)
        await adapter.start()
        try:
            port = adapter._server.sockets[0].getsockname()[1]
            async with connect(f"ws://127.0.0.1:{port}") as websocket:
                await websocket.send(json.dumps({
                    "post_type": "message",
                    "message_type": "private",
                    "self_id": 42,
                    "user_id": 10001,
                    "message": "ping",
                }))
                first = json.loads(await asyncio.wait_for(websocket.recv(), timeout=2))
                assert first["params"]["message"] == "before tool"
                release_second_phase.set()
                second = json.loads(await asyncio.wait_for(websocket.recv(), timeout=2))
                assert second["params"]["message"] == "after tool"
        finally:
            await adapter.stop()

    asyncio.run(scenario())


def test_onebot_uploads_a_private_file_and_waits_for_action_result(tmp_path):
    async def scenario():
        async def handler(message, reply_sink=None):
            return "unused"

        adapter = OneBotAdapter(OneBotConfig(host="127.0.0.1", port=0, allow_users=("10001",)), handler)
        await adapter.start()
        try:
            port = adapter._server.sockets[0].getsockname()[1]
            async with connect(f"ws://127.0.0.1:{port}") as websocket:
                await asyncio.sleep(0)
                message = ChannelMessage("qq", "10001", "10001", "send it")
                task = asyncio.create_task(adapter.send_file(
                    message,
                    str(tmp_path / "report.txt"),
                    "report.txt",
                ))
                request = json.loads(await asyncio.wait_for(websocket.recv(), timeout=2))
                assert request["action"] == "upload_private_file"
                assert request["params"]["user_id"] == 10001
                await websocket.send(json.dumps({
                    "status": "ok",
                    "retcode": 0,
                    "data": {},
                    "echo": request["echo"],
                }))
                result = await asyncio.wait_for(task, timeout=2)
                assert result["status"] == "ok"
        finally:
            await adapter.stop()

    asyncio.run(scenario())


def test_onebot_file_action_ignores_a_receipt_without_echo_until_it_times_out(tmp_path, monkeypatch):
    monkeypatch.setattr("agent.channels.onebot._ACTION_SECONDS", 0.3)

    async def scenario():
        async def handler(message, reply_sink=None):
            return "unused"

        adapter = OneBotAdapter(OneBotConfig(host="127.0.0.1", port=0, allow_users=("10001",)), handler)
        await adapter.start()
        try:
            port = adapter._server.sockets[0].getsockname()[1]
            async with connect(f"ws://127.0.0.1:{port}") as websocket:
                await asyncio.sleep(0)
                message = ChannelMessage("qq", "10001", "10001", "send it")
                task = asyncio.create_task(adapter.send_file(
                    message,
                    str(tmp_path / "report.txt"),
                    "report.txt",
                ))
                request = json.loads(await asyncio.wait_for(websocket.recv(), timeout=2))
                assert request["echo"].startswith("astra-")
                await websocket.send(json.dumps({
                    "status": "ok",
                    "retcode": 0,
                    "data": {},
                    "echo": "",
                }))
                # It may be this upload's receipt or another request's: it settles nothing.
                await asyncio.sleep(0.1)
                assert not task.done()
                with pytest.raises(TimeoutError, match="outcome unknown"):
                    await asyncio.wait_for(task, timeout=2)
        finally:
            await adapter.stop()

    asyncio.run(scenario())


def test_onebot_file_action_preserves_failure_with_its_echo(tmp_path):
    async def scenario():
        async def handler(message, reply_sink=None):
            return "unused"

        adapter = OneBotAdapter(OneBotConfig(host="127.0.0.1", port=0, allow_users=("10001",)), handler)
        await adapter.start()
        try:
            port = adapter._server.sockets[0].getsockname()[1]
            async with connect(f"ws://127.0.0.1:{port}") as websocket:
                await asyncio.sleep(0)
                message = ChannelMessage("qq", "10001", "10001", "send it")
                task = asyncio.create_task(adapter.send_file(
                    message,
                    str(tmp_path / "report.txt"),
                    "report.txt",
                ))
                request = json.loads(await asyncio.wait_for(websocket.recv(), timeout=2))
                await websocket.send(json.dumps({
                    "status": "failed",
                    "retcode": 1400,
                    "message": "file upload failed",
                    "echo": request["echo"],
                }))
                with pytest.raises(RuntimeError, match="file upload failed"):
                    await asyncio.wait_for(task, timeout=2)
        finally:
            await adapter.stop()

    asyncio.run(scenario())


class FakeAdapter(ChannelAdapter):
    name = "fake"

    def __init__(self, handler):
        super().__init__(handler)
        self.started = False
        self.stopped = False

    @property
    def running(self):
        return self.started and not self.stopped

    async def start(self):
        self.started = True

    async def stop(self):
        self.stopped = True


def test_channel_manager_owns_adapter_lifecycle():
    async def scenario():
        async def handler(message, reply_sink=None):
            return message.text

        adapter = FakeAdapter(handler)
        manager = ChannelManager(ChannelsConfig(), handler, adapters=[adapter])
        await manager.start()
        assert manager.statuses() == [{"name": "fake", "running": True}]
        await manager.stop()
        assert adapter.stopped is True

    asyncio.run(scenario())


def test_channel_manager_rolls_back_partially_started_adapter():
    class FailingAdapter(FakeAdapter):
        name = "failing"

        async def start(self):
            self.started = True
            raise RuntimeError("startup failed after acquiring resources")

    async def scenario():
        async def handler(message, reply_sink=None):
            return message.text

        adapter = FailingAdapter(handler)
        manager = ChannelManager(ChannelsConfig(), handler, adapters=[adapter])
        try:
            await manager.start()
        except RuntimeError as exc:
            assert str(exc) == "startup failed after acquiring resources"
        else:
            raise AssertionError("manager.start() should propagate adapter failure")
        assert adapter.stopped is True
        assert manager.statuses() == [{"name": "failing", "running": False, "error": "RuntimeError"}]

    asyncio.run(scenario())


class FakeAgent:
    def __init__(self, session_path: Path):
        self.context = AgentContext(system_prompt="system", max_messages=20, max_prompt_tokens=1000)
        self.context.set_session(str(session_path))
        self.llm = object()

    async def reply_stream(self, message):
        self.context.add_user(message.get_text())
        reply = f"{Path(self.context.session_path).stem}:{message.get_text()}"
        self.context.add_assistant(reply)
        yield {"type": "chunk", "content": reply}
        yield {"type": "done", "content": reply}


def test_agent_channel_router_restores_tui_context_and_isolates_chats(tmp_path):
    async def scenario():
        tui_path = tmp_path / "tui.json"
        agent = FakeAgent(tui_path)
        original = agent.context
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path)

        first = ChannelMessage("qq", "peer-a", "peer-a", "one")
        second = ChannelMessage("qq", "peer-b", "peer-b", "two")
        again = ChannelMessage("qq", "peer-a", "peer-a", "three")
        await router.handle(first)
        await router.handle(second)
        await router.handle(again)

        assert agent.context is original
        first_context = router._contexts[channel_session_name(first)]
        second_context = router._contexts[channel_session_name(second)]
        assert [item["content"] for item in first_context.messages if item["role"] == "user"] == ["one", "three"]
        assert [item["content"] for item in second_context.messages if item["role"] == "user"] == ["two"]

    asyncio.run(scenario())


@pytest.mark.parametrize("streamed", [True, False])
def test_grant_notice_reaches_only_the_current_chat_and_is_not_archived(tmp_path, streamed):
    from agent.channels.router import channel_turn_notices

    class WithNotice(FakeAgent):
        async def reply_stream(self, message):
            if message.get_text() == "first":
                channel_turn_notices.get().append("仅本会话有效")
            async for chunk in super().reply_stream(message):
                yield chunk

    async def scenario():
        archived, sent = [], []

        async def archive(session, role, text, **kwargs):
            archived.append(text)

        async def send(text):
            sent.append(text)

        router = AgentChannelRouter(WithNotice(tmp_path / "tui.json"), asyncio.Lock(), tmp_path, archive=archive)
        first = ChannelMessage("weixin", "owner", "owner", "first", local_tools=True)
        answer = await router.handle(first, reply_sink=send if streamed else None)
        assert ("".join(sent) + answer).count("仅本会话有效") == 1
        assert "仅本会话" not in str(archived) and "first" in str(archived)
        assert "仅本会话" not in str(router._contexts[channel_session_name(first)].messages)
        assert channel_turn_notices.get() is None
        assert "仅本会话" not in await router.handle(ChannelMessage("qq", "peer", "peer", "second", local_tools=True))

    asyncio.run(scenario())


def test_a_reply_the_model_had_to_be_asked_for_again_carries_no_error_notice(tmp_path, provider):
    """A real agent on a loopback model whose first response says nothing: the runtime discards it and
    asks again. The router used to open the reply with the notice of that, in brackets."""
    from agent.runtime.llm import LLMClient, LLMConfig
    from agent.runtime.react import ReActAgent

    provider.blank_answers, provider.reply = 1, "在的。"
    config = LLMConfig(model="channel-fixture", api_key="local", base_url=f"http://127.0.0.1:{provider.server_port}/v1",
                       context_limit=8192, max_tokens=512, max_retries=0)
    emitted: list[str] = []

    async def scenario():
        agent = ReActAgent("channel", LLMClient(config), ToolRegistry(), system_prompt="system", max_iterations=3,
                           progressive_tools=False, query_profile_enabled=False)
        agent.context.set_session(str(tmp_path / "window.json"))
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path)

        async def reply_sink(text: str):
            emitted.append(text)

        return await router.handle(ChannelMessage("weixin", "owner", "owner", "在吗", local_tools=True), reply_sink)

    assert asyncio.run(scenario()) == "" and emitted == ["在的。"]
    assert len(provider.requests) == 2
    assert "ended without an answer" in provider.requests[1]["body"]["messages"][-1]["content"]


def test_a_file_sent_with_a_request_is_read_but_a_job_records_only_what_the_person_typed(tmp_path, provider,
                                                                                         monkeypatch):
    """WeChat: "remind me to drink tea in ten minutes" with an agenda attached. The model reads both; the
    reminder's authority, kept with it and read again at every run, is only what the person typed."""
    from agent.runtime.jobs.store import JobStore
    from agent.runtime.llm import LLMClient, LLMConfig
    from agent.runtime.react import ReActAgent
    from agent.runtime.tools.jobs import register_jobs_tool

    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    provider.tool_rounds = 1
    provider.tool_call = ("jobs", json.dumps({"action": "add", "name": "喝茶", "kind": "reminder",
                                              "prompt": "该喝茶了", "after_minutes": 10}))
    provider.reply = "好，十分钟后提醒你。"
    config = LLMConfig(model="channel-fixture", api_key="local", base_url=f"http://127.0.0.1:{provider.server_port}/v1",
                       context_limit=8192, max_tokens=512, max_retries=0)
    registry = ToolRegistry()
    approvals: list[dict] = []

    async def approve(request):
        approvals.append(request)
        return "once"

    registry.set_approval_handler(approve)
    # The same authority the backend gives the jobs tool in a channel turn.
    register_jobs_tool(registry, home=tmp_path / "home", workdir=lambda: tmp_path, model_key=lambda: "fixture",
                       request=lambda: message.text if (message := active_channel_message.get()) else "")
    agenda = "\n".join(["[文件: 议程.md（18 B），已保存到 /inbox/议程.md]", "[文件内容开始: 议程.md]",
                        "1. 周会\n2. 喝茶", "[文件内容结束: 议程.md]"])

    async def scenario():
        agent = ReActAgent("channel", LLMClient(config), registry, system_prompt="system", max_iterations=4,
                           progressive_tools=False, query_profile_enabled=False)
        agent.context.set_session(str(tmp_path / "window.json"))
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path)
        return await router.handle(ChannelMessage(
            "weixin", "owner", "owner", "十分钟后提醒我喝茶", attachments=agenda, local_tools=True))

    assert asyncio.run(scenario()) == "好，十分钟后提醒你。"
    assert len(approvals) == 1
    [job] = JobStore(tmp_path / "home").jobs()
    assert job["spec"]["original_request"] == "十分钟后提醒我喝茶"
    asked = provider.requests[0]["body"]["messages"][-1]
    assert asked["role"] == "user"
    # The model reads the person's words and then what they sent.
    assert asked["content"].endswith("\n十分钟后提醒我喝茶\n" + agenda)


def test_an_error_the_turn_went_on_from_is_said_only_when_nothing_else_is(tmp_path):
    asked_again = {"type": "error", "code": "stream_closed", "recoverable": True,
                   "message": "Model connection interrupted; retrying the current response (1/2)."}
    stopped = {"type": "error", "code": "iteration_budget", "recoverable": True,
               "message": "Stopping: maximum ReAct iterations reached (limit=3)."}
    no_image = {"type": "error", "code": "vision_preprocess_failed", "recoverable": True,
                "message": "Vision preprocessing failed; the local image was not sent to the provider."}
    failed = {"type": "error", "code": "stream_closed", "recoverable": False,
              "message": "Stream ended without a completion signal."}
    cases = [
        # Asked again, and answered: the answer.
        ([asked_again, {"type": "chunk", "content": "好的。"}], "好的。"),
        # Stopped by a guard, with the answer the runtime asks for then: that answer.
        ([stopped, {"type": "chunk", "content": "查到这些。"}], "查到这些。"),
        # Asked again, and that failed as well: the failure, once.
        ([asked_again, failed], "[Error: Stream ended without a completion signal.]"),
        # Nothing came after it at all: what the runtime said is all there is to say.
        ([no_image], "[Error: Vision preprocessing failed; the local image was not sent to the provider.]"),
        # A failure after an answer has begun leaves the answer as it is, as before.
        ([{"type": "chunk", "content": "先说一半"}, failed], "先说一半"),
    ]

    class Scripted(FakeAgent):
        events: list[dict] = []

        async def reply_stream(self, message):
            self.context.add_user(message.get_text())
            for event in self.events:
                yield dict(event)
            yield {"type": "done", "content": ""}

    async def scenario():
        agent = Scripted(tmp_path / "tui.json")
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path)
        replies = []
        for events, _ in cases:
            agent.events = events
            replies.append(await router.handle(ChannelMessage("qq", "peer-a", "peer-a", "查一下")))
        return replies

    assert asyncio.run(scenario()) == [expected for _, expected in cases]


def test_agent_channel_router_flushes_at_tool_call_boundary(tmp_path):
    emitted: list[str] = []

    class PhaseAgent(FakeAgent):
        async def reply_stream(self, message):
            self.context.add_user(message.get_text())
            yield {"type": "chunk", "content": "我先检查一下。"}
            yield {
                "type": "tool_calls",
                "calls": [{"id": "call-1", "name": "search", "arguments": {}}],
            }
            assert emitted == ["我先检查一下。"]
            yield {
                "type": "tool_result",
                "id": "call-1",
                "name": "search",
                "output": "found",
            }
            yield {"type": "chunk", "content": "找到了结果。"}
            yield {"type": "done", "content": "找到了结果。"}

    async def scenario():
        agent = PhaseAgent(tmp_path / "tui.json")
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path)

        async def reply_sink(text: str):
            emitted.append(text)

        response = await router.handle(
            ChannelMessage("qq", "peer-a", "peer-a", "查一下"),
            reply_sink,
        )
        assert response == ""
        assert emitted == ["我先检查一下。", "找到了结果。"]

    asyncio.run(scenario())


@pytest.mark.parametrize("display_name", ["", "qq.png", "../private.png", "/tmp/../private.png"])
def test_agent_channel_router_passes_images_without_trusting_display_name_as_path(
    tmp_path,
    display_name,
):
    captured = []

    class VisionAgent(FakeAgent):
        async def reply_stream(self, message):
            captured.append(message.to_chat_content())
            yield {"type": "chunk", "content": "看到了"}
            yield {"type": "done", "content": "看到了"}

    async def scenario():
        agent = VisionAgent(tmp_path / "tui.json")
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path)
        message = ChannelMessage(
            "qq",
            "peer-a",
            "peer-a",
            "这是什么？",
            images=(ChannelImage("data:image/png;base64,aW1hZ2U=", display_name),),
        )
        await router.handle(message)
        assert captured == [[
            {"type": "text", "text": "这是什么？"},
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64,aW1hZ2U="},
            },
        ]]

    asyncio.run(scenario())


def test_channel_send_file_tool_is_scoped_to_trusted_sender_and_root(tmp_path):
    class FileAdapter(FakeAdapter):
        name = "qq"

        def __init__(self, handler):
            super().__init__(handler)
            self.uploads = []

        async def send_file(self, message, path, name):
            self.uploads.append((message.sender_id, path, name))
            return {"status": "ok"}

    async def scenario():
        async def handler(message, reply_sink=None):
            return message.text

        adapter = FileAdapter(handler)
        config = ChannelsConfig(onebot=OneBotConfig(
            send_files_enabled=True,
            file_allow_users=("10001",),
            send_file_roots=(str(tmp_path),),
        ))
        manager = ChannelManager(config, handler, adapters=[adapter])
        registry = ToolRegistry()
        register_channel_tools(registry, lambda: manager)
        source = tmp_path / "report.txt"
        source.write_text("report", encoding="utf-8")
        token = active_channel_message.set(
            ChannelMessage("qq", "10001", "10001", "把报告发给我"),
        )
        try:
            result = await registry.get("channel_send_file").fn(path=str(source))
        finally:
            active_channel_message.reset(token)
        assert result["status"] == "sent"
        assert adapter.uploads == [("10001", str(source.resolve()), "report.txt")]

    asyncio.run(scenario())


def test_channel_send_file_reports_an_unconfirmed_upload_and_the_path_it_could_not_find(tmp_path):
    class SilentAdapter(FakeAdapter):
        name = "qq"

        async def send_file(self, message, path, name):
            raise TimeoutError  # how the adapter's wait for the channel's confirmation ends

    async def scenario():
        async def handler(message, reply_sink=None):
            return message.text

        config = ChannelsConfig(onebot=OneBotConfig(
            send_files_enabled=True,
            file_allow_users=("10001",),
            send_file_roots=(str(tmp_path),),
        ))
        manager = ChannelManager(config, handler, adapters=[SilentAdapter(handler)])
        registry = ToolRegistry(ToolPolicy(mode="permissive"))
        register_channel_tools(registry, lambda: manager)
        source = tmp_path / "report.txt"
        source.write_text("report", encoding="utf-8")
        missing = tmp_path / "gone" / "report.txt"
        token = active_channel_message.set(ChannelMessage("qq", "10001", "10001", "把报告发给我"))
        try:
            return (await registry.execute("channel_send_file", {"path": str(source)}),
                    await registry.execute("channel_send_file", {"path": str(missing)}), missing)
        finally:
            active_channel_message.reset(token)

    unconfirmed, not_found, missing = asyncio.run(scenario())

    # Not the registry's own "[ToolTimeout] ... exceeded 45s", which is neither the time
    # that passed nor a statement about the file.
    assert unconfirmed["code"] == "channel_send_unconfirmed"
    assert "may or may not have reached the user" in unconfirmed["error"]
    assert "exceeded" not in unconfirmed["error"]
    assert unconfirmed["retryable"] is False and "Do not send it again" in unconfirmed["recovery_hint"]
    # The whole path that was asked for, not its first missing directory.
    assert str(missing) in not_found["error"]


_BRIDGE = {"Authorization": "Bearer fixture-token"}
_OWNER_ASKS = json.dumps({"post_type": "message", "message_type": "private", "self_id": 42, "user_id": 10001,
                          "message": "send me the report"})


def _owner_upload_stack(tmp_path, monkeypatch, phase=""):
    """The real channel manager, QQ adapter, router and tool, with a turn that calls channel_send_file
    (after saying ``phase``, when given)."""
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("ASTRA_QQ_ACCESS_TOKEN", "fixture-token")
    source = tmp_path / "out" / "report.txt"
    source.parent.mkdir()
    source.write_text("report", encoding="utf-8")
    config = OneBotConfig(enabled=True, host="127.0.0.1", port=0, owner_users=("10001",), send_files_enabled=True,
                          file_allow_users=("10001",), send_file_roots=(str(source.parent),))
    registry = ToolRegistry(ToolPolicy(mode="permissive"))
    results = []

    class UploadingAgent(FakeAgent):
        async def reply_stream(self, message):
            if phase:
                yield {"type": "chunk", "content": phase}
                yield {"type": "tool_calls", "calls": [{"id": "call-1", "name": "channel_send_file", "arguments": {}}]}
            results.append(await registry.execute("channel_send_file", {"path": str(source)}))
            yield {"type": "chunk", "content": "sent"}

    router = AgentChannelRouter(UploadingAgent(tmp_path / "tui.json"), asyncio.Lock(), tmp_path / "sessions")
    manager = ChannelManager(ChannelsConfig(onebot=config), router.handle)
    register_channel_tools(registry, lambda: manager)
    return manager, source, results


def test_onebot_turn_upload_is_confirmed_through_the_receive_loop_on_its_own_connection(tmp_path, monkeypatch):
    manager, source, results = _owner_upload_stack(tmp_path, monkeypatch)
    adapter = manager.adapter("qq")

    async def scenario():
        await manager.start()
        try:
            url = f"ws://127.0.0.1:{adapter._server.sockets[0].getsockname()[1]}"
            async with connect(url, additional_headers=_BRIDGE) as first, \
                    connect(url, additional_headers=_BRIDGE) as second:
                while len(adapter._connections) < 2:
                    await asyncio.sleep(0)
                # The message arrives on the connection the adapter does not list first.
                listed = next(iter(adapter._connections)).remote_address[1]
                bridge, other = (second, first) if first.local_address[1] == listed else (first, second)
                await bridge.send(_OWNER_ASKS)
                request = json.loads(await asyncio.wait_for(bridge.recv(), 2))
                assert request["action"] == "upload_private_file"
                assert request["params"] == {"user_id": 10001, "file": str(source.resolve()), "name": "report.txt"}
                await bridge.send(json.dumps({"status": "ok", "retcode": 0, "data": {}, "echo": request["echo"]}))
                # The receipt is read while the turn waits for it, long before the 30 s limit.
                reply = json.loads(await asyncio.wait_for(bridge.recv(), 2))
                assert reply["params"]["message"] == "sent"
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(other.recv(), 0.1)
        finally:
            await manager.stop()

    asyncio.run(scenario())
    assert not results[0].get("error") and "'status': 'sent'" in results[0]["output"]


def test_onebot_turn_upload_without_a_receipt_is_reported_unconfirmed(tmp_path, monkeypatch):
    monkeypatch.setattr("agent.channels.onebot._ACTION_SECONDS", 0.2)
    manager, _source, results = _owner_upload_stack(tmp_path, monkeypatch)
    adapter = manager.adapter("qq")

    async def scenario():
        await manager.start()
        try:
            url = f"ws://127.0.0.1:{adapter._server.sockets[0].getsockname()[1]}"
            async with connect(url, additional_headers=_BRIDGE) as bridge:
                await bridge.send(_OWNER_ASKS)
                request = json.loads(await asyncio.wait_for(bridge.recv(), 2))
                assert request["action"] == "upload_private_file"
                # NapCat took the upload and never confirmed it.
                reply = json.loads(await asyncio.wait_for(bridge.recv(), 2))
                assert reply["params"]["message"] == "sent"
        finally:
            await manager.stop()

    asyncio.run(scenario())
    assert results[0]["code"] == "channel_send_unconfirmed"


@pytest.mark.parametrize("own_receipt", [
    {"status": "failed", "retcode": 1400, "message": "file upload failed"},
    {"status": "ok", "retcode": 0, "data": {}},
])
def test_onebot_turn_upload_is_settled_by_its_own_receipt_not_one_without_echo(tmp_path, monkeypatch, own_receipt):
    manager, _source, results = _owner_upload_stack(tmp_path, monkeypatch, phase="我先发给你。")
    adapter = manager.adapter("qq")

    async def scenario():
        await manager.start()
        try:
            url = f"ws://127.0.0.1:{adapter._server.sockets[0].getsockname()[1]}"
            async with connect(url, additional_headers=_BRIDGE) as bridge:
                await bridge.send(_OWNER_ASKS)
                text = json.loads(await asyncio.wait_for(bridge.recv(), 2))
                assert text["action"] == "send_private_msg" and text["echo"].startswith("astra-")
                upload = json.loads(await asyncio.wait_for(bridge.recv(), 2))
                assert upload["action"] == "upload_private_file" and upload["echo"] != text["echo"]
                # The text's receipt comes back without its echo, then the upload's own.
                await bridge.send(json.dumps({"status": "ok", "retcode": 0, "data": {"message_id": 7}}))
                await bridge.send(json.dumps({**own_receipt, "echo": upload["echo"]}))
                reply = json.loads(await asyncio.wait_for(bridge.recv(), 2))
                assert reply["params"]["message"] == "sent"
        finally:
            await manager.stop()

    asyncio.run(scenario())
    if own_receipt["status"] == "ok":
        assert not results[0].get("error") and "'status': 'sent'" in results[0]["output"]
    else:
        assert results[0]["code"] == "execution_failed" and "file upload failed" in results[0]["error"]


def test_onebot_waits_only_with_messages_it_answers_and_keeps_their_order(caplog):
    async def scenario():
        release, handled = asyncio.Event(), []

        async def handler(message, reply_sink=None):
            handled.append(message.text)
            await release.wait()
            return ""

        def private(user, text):
            return json.dumps({"post_type": "message", "message_type": "private", "self_id": 42, "user_id": user,
                               "message": text})

        ignored = [
            json.dumps({"post_type": "meta_event", "meta_event_type": "heartbeat", "self_id": 42, "interval": 30000}),
            json.dumps({"post_type": "notice", "notice_type": "group_increase", "self_id": 42, "group_id": 20002}),
            json.dumps({"post_type": "message", "message_type": "group", "self_id": 42, "user_id": 10001,
                        "group_id": 20002, "message": "chat without a mention"}),
            private(99999, "not admitted"),
            json.dumps({"status": "ok", "retcode": 0, "data": {}, "echo": "astra-not-waited-for"}),
        ]
        adapter = OneBotAdapter(OneBotConfig(host="127.0.0.1", port=0, allow_users=("10001",)), handler)
        await adapter.start()
        try:
            async with connect(f"ws://127.0.0.1:{adapter._server.sockets[0].getsockname()[1]}") as bridge:
                await bridge.send(private(10001, "first"))
                while not handled:
                    await asyncio.sleep(0.01)
                # While that turn runs: a flood of frames there is nothing to answer, then more messages.
                for _ in range(40):
                    for frame in ignored:
                        await bridge.send(frame)
                sent = [f"m{index}" for index in range(40)]
                for text in sent:
                    await bridge.send(private(10001, text))

                def drops():
                    return sum("dropped" in record.getMessage() for record in caplog.records)

                for _ in range(200):
                    if drops():
                        break
                    await asyncio.sleep(0.01)
                assert drops(), "the waiting messages had no limit"
                limit = onebot._INBOX_LIMIT
                for _ in range(200):
                    if drops() >= len(sent) - limit:
                        break
                    await asyncio.sleep(0.01)
                # The ignored frames took no place in the queue: only the messages beyond it were dropped.
                assert drops() == len(sent) - limit
                release.set()
                for _ in range(200):
                    if len(handled) == 1 + limit:
                        break
                    await asyncio.sleep(0.01)
                assert handled == ["first", *sent[:limit]]
        finally:
            await adapter.stop()

    with caplog.at_level("WARNING", logger="agent.channels.onebot"):
        asyncio.run(scenario())


def test_onebot_disconnect_cancels_the_turn_in_progress():
    async def scenario():
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def handler(message, reply_sink=None):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return ""

        adapter = OneBotAdapter(OneBotConfig(host="127.0.0.1", port=0, allow_users=("10001",)), handler)
        await adapter.start()
        try:
            async with connect(f"ws://127.0.0.1:{adapter._server.sockets[0].getsockname()[1]}") as bridge:
                await bridge.send(json.dumps({"post_type": "message", "message_type": "private", "self_id": 42,
                                              "user_id": 10001, "message": "ping"}))
                await asyncio.wait_for(started.wait(), 2)
            await asyncio.wait_for(cancelled.wait(), 2)
            assert not adapter._connections
        finally:
            # Bounded: a turn that outlived its connection fails the test here instead of hanging it.
            await asyncio.wait_for(adapter.stop(), 5)

    asyncio.run(scenario())


def test_channel_send_file_states_its_turn_limit():
    registry = ToolRegistry()
    register_channel_tools(registry, lambda: None)
    tool = registry.get("channel_send_file")
    assert f"At most {tool.max_calls_per_turn} calls per turn" in tool.description


def test_is_address_in_use_detects_common_errnos():
    assert is_address_in_use(OSError(48, "address already in use"))
    assert is_address_in_use(OSError(98, "address already in use"))
    assert is_address_in_use(OSError(10048, "address already in use"))
    assert is_address_in_use(SimpleNamespace(winerror=10048, errno=None))
    assert not is_address_in_use(OSError(13, "permission denied"))


class _PortBusyAdapter(ChannelAdapter):
    name = "qq"

    def __init__(self):
        super().__init__(lambda *args, **kwargs: asyncio.sleep(0, result="ok"))
        self.stopped = False

    async def start(self):
        raise OSError(10048, "address already in use")

    async def stop(self):
        self.stopped = True

    @property
    def running(self):
        return False


def test_channel_manager_warns_for_port_in_use(caplog):
    adapter = _PortBusyAdapter()
    manager = ChannelManager(ChannelsConfig(), adapter.handler, adapters=[adapter])

    with caplog.at_level(logging.WARNING, logger="agent.channels.manager"):
        with pytest.raises(OSError):
            asyncio.run(manager.start())

    assert adapter.stopped is True
    assert any("port already in use" in record.message for record in caplog.records)
    assert "channel failed to start" not in caplog.text


def test_new_starts_a_new_conversation_that_survives_a_restart_and_keeps_the_old_one(tmp_path, monkeypatch):
    from agent.channels.router import NEW_CONVERSATION_REPLY
    from agent.runtime.session_store import SessionStore

    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    sessions = tmp_path / "sessions"
    sessions.mkdir()

    async def say(router, channel, text, sender="u1"):
        return await router.handle(ChannelMessage(channel, sender, sender, text, local_tools=channel == "weixin"))

    async def scenario():
        router = AgentChannelRouter(FakeAgent(tmp_path / "tui.json"), asyncio.Lock(), sessions)
        first = await say(router, "weixin", "第一句")
        started = await say(router, "weixin", " /NEW ")
        second = await say(router, "weixin", "新的开始")
        other = await say(router, "qq", "hi")
        # After a restart the chat stays in the conversation it started.
        restarted = AgentChannelRouter(FakeAgent(tmp_path / "tui.json"), asyncio.Lock(), sessions)
        third = await say(restarted, "weixin", "还在吗")
        return first, started, second, other, third

    first, started, second, other, third = asyncio.run(scenario())
    old, new = first.split(":")[0], second.split(":")[0]
    assert started == NEW_CONVERSATION_REPLY
    assert new.startswith(f"{old}_") and third.split(":")[0] == new
    assert other.split(":")[0] == channel_session_name(ChannelMessage("qq", "u1", "u1", "hi")), "other chats keep theirs"

    def said(name):
        data = SessionStore(str(sessions / f"{name}.json")).load(readonly=True)
        return [m["content"] for m in data["messages"] if m["role"] == "user"]

    assert said(old) == ["第一句"], "the old conversation is kept, and /new is not part of any"
    assert said(new) == ["新的开始", "还在吗"]


def test_cancelling_channel_startup_closes_all_acquired_adapters():
    class Interrupted(FakeAdapter):
        name = "interrupted"

        async def start(self):
            self.started = True
            raise asyncio.CancelledError

    async def scenario():
        async def handler(message, reply_sink=None):
            return "ok"

        first, second = FakeAdapter(handler), Interrupted(handler)
        manager = ChannelManager(ChannelsConfig(), handler, adapters=[first, second])
        with pytest.raises(asyncio.CancelledError):
            await manager.start()
        assert first.stopped and second.stopped

    asyncio.run(scenario())


@pytest.mark.parametrize("overlap", ["disable", "replace", "stop", "retry"])
def test_channel_start_is_serialized_with_other_lifecycle_operations(overlap):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(message, _reply=None):
            return message.text

        class WaitingAdapter(FakeAdapter):
            starts = 0

            async def start(self):
                self.starts += 1
                await super().start()
                entered.set()
                await release.wait()

        old, new = WaitingAdapter(handler), FakeAdapter(handler)
        manager = ChannelManager(ChannelsConfig(), handler, adapters=[old])
        starting = asyncio.create_task(manager.start())
        await asyncio.wait_for(entered.wait(), 2)
        if overlap == "stop":
            change = manager.stop()
        elif overlap == "retry":
            change = manager.start()
        else:
            change = manager.replace(old.name, new if overlap == "replace" else None)
        other = asyncio.create_task(change)
        await asyncio.sleep(0)
        release.set()
        try:
            await asyncio.wait_for(asyncio.gather(starting, other), 2)
            assert old.starts == 1
            assert old.running == (overlap == "retry")
            assert new.running == (overlap == "replace")
        finally:
            await manager.stop()
        assert not old.running and not new.running

    asyncio.run(scenario())


def test_cancelling_a_channel_retry_preserves_the_healthy_channel():
    async def scenario():
        entered = asyncio.Event()

        async def handler(message, _reply=None):
            return message.text

        class RetryingAdapter(FakeAdapter):
            name = "qq"

            async def start(self):
                if not self.started:
                    self.started = True
                    raise OSError(48, "busy")
                self.stopped = False
                entered.set()
                await asyncio.Event().wait()

        qq, chat = RetryingAdapter(handler), FakeAdapter(handler)
        manager = ChannelManager(ChannelsConfig(), handler, adapters=[qq, chat])
        await manager.start()
        try:
            retry = asyncio.create_task(manager.start())
            await asyncio.wait_for(entered.wait(), 2)
            retry.cancel()
            with pytest.raises(asyncio.CancelledError):
                await retry
            assert not qq.running and chat.running
        finally:
            await manager.stop()
        assert not chat.running

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["stop", "replace"])
def test_cancelling_channel_shutdown_settles_the_adapter_before_releasing_it(operation):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(message, _reply=None):
            return message.text

        class Closing(FakeAdapter):
            name = "closing"

            async def stop(self):
                entered.set()
                await release.wait()
                await super().stop()

        healthy, old, new = FakeAdapter(handler), Closing(handler), Closing(handler)
        manager = ChannelManager(ChannelsConfig(), handler, adapters=[healthy, old])
        await manager.start()
        try:
            action = asyncio.create_task(manager.stop() if operation == "stop" else manager.replace(old.name, new))
            await asyncio.wait_for(entered.wait(), 2)
            action.cancel()
            await asyncio.sleep(0)
            action.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(action, 2)
            assert not old.running and not new.running
            assert healthy.running == (operation == "replace")
        finally:
            release.set()
            await manager.stop()
        assert not healthy.running

    asyncio.run(scenario())


def test_channel_model_setup_failure_does_not_take_the_window(tmp_path):
    def unavailable(_channel):
        raise RuntimeError("model unavailable")

    agent = FakeAgent(tmp_path / "window.json")
    previous = (agent.context, agent.llm)
    router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path, model_for=unavailable)
    message = ChannelMessage("qq", "42", "42", "hello")
    with pytest.raises(RuntimeError, match="model unavailable"):
        asyncio.run(router.handle(message))
    assert not router.borrower and agent.context is previous[0] and agent.llm is previous[1]
    assert not router.turn_lock.locked()


@pytest.mark.parametrize("stage", ["start", "finish"])
def test_cancelled_qq_turn_drains_its_task_before_returning_the_window(tmp_path, stage):
    import threading

    from agent.runtime.task_store import TaskStore

    async def scenario():
        started, release = threading.Event(), threading.Event()
        writes = []

        class Journal(TaskStore):
            def start_run(self, *args, **kwargs):
                row = super().start_run(*args, **kwargs)
                if stage == "start":
                    started.set()
                    assert release.wait(6)
                return row

            def finish_run(self, *args, **kwargs):
                if stage == "finish":
                    started.set()
                    assert release.wait(6)
                super().finish_run(*args, **kwargs)
                writes.append(args[1])

        agent = FakeAgent(tmp_path / "window.json")
        window, model = agent.context, agent.llm
        tasks = Journal(tmp_path / "tasks.db")
        router = AgentChannelRouter(agent, asyncio.Lock(), tmp_path, tasks=tasks, model_for=lambda _: object())
        peer = ChannelMessage("qq", "42", "42", "hello")
        action = asyncio.create_task(router.handle(peer))
        try:
            assert await asyncio.to_thread(started.wait, 4)
            for _ in range(3):
                action.cancel()
                await asyncio.sleep(0)
            assert not action.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(action, 4)
        finally:
            release.set()
        assert agent.context is window and agent.llm is model and not router.borrower
        assert not router.turn_lock.locked()
        [row] = TaskStore(tasks.path).list_tasks()
        assert writes == [row["status"]] == ["cancelled" if stage == "start" else "completed"]
        assert await router.handle(peer) and agent.context is window and not router.borrower

    asyncio.run(scenario())


def test_bom_channels_load_and_update_preserve_other_settings(tmp_path, monkeypatch):
    from agent.channels.config import set_channel_setting

    monkeypatch.delenv("ASTRA_QQ_ENABLED", raising=False)
    path = tmp_path / "channels.json"
    original = {"qq": {"enabled": True, "allow_users": ["321"]}, "weixin": {"model": "old"}, "extra": "保留"}
    path.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8-sig")
    saved = load_channels_config(path)
    assert saved.onebot.enabled and saved.onebot.allow_users == ("321",)
    assert load_channels_config(path, strict=True) == saved
    set_channel_setting("weixin", "model", "updated", path)
    assert json.loads(path.read_text(encoding="utf-8-sig")) == {**original, "weixin": {"model": "updated"}}


def test_unreadable_channels_warn_without_logging_contents_or_overwriting(tmp_path, monkeypatch, caplog):
    from agent.channels.config import set_channel_setting
    from agent.runtime.json_preferences import UnreadablePreferences

    monkeypatch.delenv("ASTRA_QQ_ENABLED", raising=False)
    path = tmp_path / "channels.json"
    path.write_text('{"qq":PRIVATE_WORD', encoding="utf-8-sig")
    original = path.read_bytes()
    assert not load_channels_config(path).enabled
    assert "channels.json" in caplog.text and "PRIVATE_WORD" not in caplog.text
    with pytest.raises(ValueError):
        load_channels_config(path, strict=True)
    with pytest.raises(UnreadablePreferences):
        set_channel_setting("qq", "enabled", True, path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("segments", [True, False])
@pytest.mark.parametrize("ids", [("42", "all"), ("all", "42"), ("all",)])
def test_group_mention_of_everyone_does_not_cancel_or_replace_a_direct_mention(ids, segments):
    async def scenario():
        seen = []

        async def handler(message, reply_sink=None):
            seen.append(message.text)
            return "ok"

        adapter = OneBotAdapter(OneBotConfig(group_require_mention=True, allow_users=("10001",)), handler)
        connection = FakeConnection()
        if segments:
            message = [{"type": "at", "data": {"qq": number}} for number in ids]
            message.append({"type": "text", "data": {"text": " hi"}})
        else:
            message = "".join(f"[CQ:at,qq={number}]" for number in ids) + " hi"
        await adapter._handle_payload(connection, {
            "post_type": "message", "message_type": "group", "self_id": 42,
            "user_id": 10001, "group_id": 20002, "message": message,
        })
        assert seen == (["hi"] if "42" in ids else [])
        assert len(connection.sent) == len(seen)

    asyncio.run(scenario())
