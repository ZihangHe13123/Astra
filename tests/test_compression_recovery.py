"""Tests for compression failure-safety and provider overflow recovery.

Complements test_compression_protection.py for long coding sessions:
- a failed summary must not silently drop history on the opportunistic path
- the pre-LLM prompt path gets the same forced-compaction retry as the
  post-tool path
- provider context-overflow errors trigger one forced compaction + retry
"""

import asyncio
import base64
import copy
import json

import pytest

from agent.core.msg import Msg, ContentBlock
from agent.runtime.context_compressor import ContextCompressor
from agent.runtime.llm import LLMConfig, LLMResponseError, OpenAICompatibleProvider
from agent.runtime.react import ReActAgent
from agent.runtime.token_estimator import estimate_messages_tokens, estimate_value_tokens
from agent.runtime.tools.registry import ToolDef, ToolRegistry


def run(coro):
    return asyncio.run(coro)


class ExplodingLLM:
    async def chat(self, messages, **kwargs):
        raise RuntimeError("provider down")

    async def chat_limited(self, messages, *, max_tokens, **kwargs):
        raise RuntimeError("provider down")


def _history():
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "第一个请求：调研压缩机制"},
        {"role": "assistant", "content": "已完成调研"},
        {"role": "user", "content": "第二个请求：实现修复"},
        {"role": "assistant", "content": "正在实现"},
        {"role": "user", "content": "最新请求：继续"},
    ]


class TestNonForcedFailureKeepsHistory:
    def test_non_forced_summary_failure_returns_messages_unchanged(self):
        compressor = ContextCompressor(ExplodingLLM())
        messages = _history()
        result = run(compressor.compress(messages, max_prompt_tokens=10_000))
        assert result is messages

    def test_forced_summary_failure_still_frees_space(self):
        compressor = ContextCompressor(ExplodingLLM())
        messages = _history()
        result = run(compressor.compress(messages, max_prompt_tokens=10_000, force=True))
        assert result is not messages
        assert len(result) < len(messages)
        text = " ".join(str(m.get("content", "")) for m in result)
        assert "Summary unavailable" in text
        assert "最新请求" in text

    def test_forced_retry_after_non_forced_failure(self):
        compressor = ContextCompressor(ExplodingLLM())
        messages = _history()
        first = run(compressor.compress(messages, max_prompt_tokens=10_000))
        assert first is messages  # nothing silently dropped
        second = run(compressor.compress(messages, max_prompt_tokens=10_000, force=True))
        # Forced path clears the failure cooldown and still frees space.
        assert len(second) < len(messages)

    def test_rejected_fallback_leaves_the_prior_request_and_publication_state_intact(self):
        hooks = ToolRegistry().hooks
        published, previews = [], []
        hooks.on_post_compact(published.append)
        compressor = ContextCompressor(ExplodingLLM(), hooks=hooks)
        messages = [*_history(),
                    {"role": "assistant", "tool_calls": [
                        {"id": "call", "function": {"name": "read", "arguments": "x" * 2000}},
                    ]},
                    {"role": "tool", "tool_call_id": "call", "content": "receipt"}]
        original = copy.deepcopy(messages)

        def reject(proposal):
            previews.append(proposal)
            return False

        result = run(compressor.compress(messages, 10_000, force=True, fallback_fits=reject))
        assert len(previews) == 1 and "Summary unavailable" in str(previews[0])
        assert result is messages and messages == original
        assert not published and compressor.compression_count == 0
        assert compressor._previous_summary is None
        # An explicit manual compression keeps its own fallback semantics.
        accepted = run(compressor.compress(messages, 10_000, force=True))
        assert accepted is not messages and "Summary unavailable" in str(accepted)
        assert len(published) == compressor.compression_count == 1


class TestOverflowClassification:
    @pytest.mark.parametrize("text", [
        "Error code: 400 - {'error': {'message': \"This model's maximum "
        "context length is 128000 tokens.\", 'code': 'context_length_exceeded'}}",
        "prompt is too long: 200001 tokens > 200000 maximum",
        "context length exceeded, please reduce the input",
        "input too long for requested model",
        "too many tokens in the request",
        "The input exceeds the model's context window",
    ])
    def test_detects_overflow(self, text):
        assert ReActAgent._is_context_overflow_error(RuntimeError(text))

    @pytest.mark.parametrize("text", [
        "invalid api key",
        "rate limit exceeded, retry later",
        "too many tokens per minute for this account",
        "tool execution failed: file not found",
        "connection timeout",
    ])
    def test_rejects_non_overflow(self, text):
        assert not ReActAgent._is_context_overflow_error(RuntimeError(text))

    def test_rejects_non_exception(self):
        assert not ReActAgent._is_context_overflow_error(asyncio.CancelledError())


class TestPreparePromptForcedRetry:
    def test_pre_llm_path_forces_compaction_when_opportunistic_noop(self):
        class AlwaysOverLLM(ExplodingLLM):
            def estimate_tokens(self, messages):
                return 10_000_000  # always over budget

        async def scenario():
            agent = ReActAgent("agent", AlwaysOverLLM(), ToolRegistry(), max_iterations=1)
            agent.context.max_prompt_tokens = 10_000
            for msg in _history()[1:]:
                agent.context.messages.append(dict(msg))
            before = len(agent.context.messages)

            prompt, estimate = await agent._prepare_prompt_for_llm(
                "最新请求：继续",
                agent.llm.estimate_tokens,
            )

            # Non-forced compaction was a no-op (summary backend down), the
            # forced retry still freed space with the protected fallback.
            assert len(agent.context.messages) < before
            text = " ".join(str(m.get("content", "")) for m in agent.context.messages)
            assert "Summary unavailable" in text
            assert prompt  # rebuilt prompt returned for the LLM call

        run(scenario())


class OfflineSummaryModel:
    def __init__(self, *, after_tool=False, window=128_000):
        self.config = LLMConfig(model="test", base_url="http://127.0.0.1:1/v1",
                                context_limit=window, max_tokens=4096)
        self.after_tool = after_tool
        self.prompts = []
        self.schemas = []
        self.summaries = 0
        self.disconnected = False

    def estimate_tokens(self, messages):
        return estimate_messages_tokens(messages)

    async def chat_limited(self, messages, **kwargs):
        self.summaries += 1
        raise ConnectionError("summary offline")

    async def chat_stream(self, messages, tools):
        self.prompts.append(messages)
        self.schemas.append(tools)
        if self.after_tool and len(self.prompts) == 1:
            yield {"type": "tool_calls", "content": "", "usage": None,
                   "calls": [{"id": "receipt", "name": "collect", "arguments": "{}"}]}
        elif self.disconnected:
            raise LLMResponseError("stream_closed", "offline")
        else:
            yield {"type": "done", "content": "received", "usage": None}


def long_conversation(tmp_path, model, *, reopen=False, catalog="Collect a receipt", call_limit=None):
    tools = ToolRegistry(max_inline_chars=200_000)
    tools.register(ToolDef("collect", catalog, {"type": "object"},
                           lambda: "receipt-58 " * 12_000, max_inline_chars=200_000,
                           max_calls_per_turn=call_limit))
    agent = ReActAgent("agent", model, tools, system_prompt="local", max_iterations=3,
                       progressive_tools=False, query_profile_enabled=False)
    ctx = agent.context
    ctx.set_session(str(tmp_path / "history.json"))
    ctx.max_prompt_tokens = 64_000
    if reopen:
        assert ctx.load(readonly=True)
        return agent
    for i in range(26 if model.after_tool else 29):
        ctx.add_user(f"question-{i} " + "abc def " * 567)
        ctx.add_assistant(f"answer-{i} " + "ghi jkl " * 567)
    ctx.save()
    return agent


@pytest.mark.parametrize("after_tool", [False, True])
@pytest.mark.parametrize("disconnected", [False, True])
def test_failed_automatic_summary_keeps_history_that_fits_the_window(tmp_path, after_tool, disconnected):
    model = OfflineSummaryModel(after_tool=after_tool)
    model.disconnected = disconnected
    agent = long_conversation(tmp_path, model)
    earlier = list(agent.context.messages)
    # A long turn can raise its next threshold after attempting a compaction.
    trigger = agent._compaction_threshold(within_turn=after_tool)

    async def turn(current, text):
        return [e async for e in current.reply_stream(Msg(content=[ContentBlock.text(text)]))]

    events = run(turn(agent, "current question"))
    assert model.summaries > 0
    assert any(e["type"] == "error" for e in events) is disconnected
    assert len(model.prompts) == (2 if after_tool else 1)
    prompt = model.prompts[-1]
    if after_tool:
        assert model.estimate_tokens(model.prompts[0]) < agent.context.max_prompt_tokens
    assert trigger < model.estimate_tokens(prompt) < 128_000 - 8192
    assert any(earlier[0]["content"] in str(m["content"]) for m in prompt)
    assert agent.context.messages[:len(earlier)] == earlier
    agent.end_session("shutdown")
    model.disconnected = False
    reopened = long_conversation(tmp_path, model, reopen=True)
    assert reopened.context.messages == agent.context.messages
    assert not any(e["type"] == "error" for e in run(turn(reopened, "continue")))
    assert any(earlier[0]["content"] in str(m["content"]) for m in model.prompts[-1])
    if after_tool:
        for request in (prompt, model.prompts[-1]):
            assert any(m["role"] == "tool" and "receipt-58" in m["content"] for m in request)


@pytest.mark.parametrize("after_tool", [False, True])
@pytest.mark.parametrize("filtered", [False, True])
def test_failed_summary_budgets_only_the_next_requests_active_tools(tmp_path, after_tool, filtered):
    # In a restricted tool set the catalog can be filtered before the first
    # request, or a one-call tool can disappear after producing its result.
    model = OfflineSummaryModel(after_tool=after_tool, window=110_000 if after_tool else 85_000)
    model.disconnected = True
    agent = long_conversation(tmp_path, model, catalog="工具" * 6500, call_limit=1 if filtered else None)
    agent.tool_allowlist = {"collect"} if after_tool or not filtered else set()
    before = list(agent.context.messages)

    async def turn():
        return [e async for e in agent.reply_stream(Msg(content=[ContentBlock.text("next")]))]

    assert any(e["type"] == "error" for e in run(turn()))
    assert model.summaries and len(model.prompts) == 1 + int(after_tool)
    assert bool(model.schemas[-1]) is not filtered
    if after_tool:
        assert model.schemas[0] and any(m["role"] == "tool" for m in model.prompts[-1])
    agent.end_session("shutdown")
    restored = long_conversation(tmp_path, model, reopen=True)
    if filtered:
        assert restored.context.messages[:len(before)] == before
        assert before[0]["content"] in str(model.prompts[-1])
    else:
        # With the same schemas still present, there is no room for the answer.
        assert "Summary unavailable" in str(restored.context.messages)


@pytest.mark.parametrize("system_size, tool_size, question_size, receipt_size", [
    (5, 16_000, 4, 0),        # Tools alone.
    (2200, 14_000, 4, 0),     # Tools and system.
    (1600, 14_000, 1500, 0),  # The current request must survive a compaction.
    (1600, 14_000, 9000, 0),  # Even the physical window is too small.
    (5, 12_000, 4, 5000),     # The latest call and its receipt must stay together.
])
def test_failed_summary_never_discards_history_for_a_fallback_that_cannot_fit(
    tmp_path, system_size, tool_size, question_size, receipt_size,
):
    model = OfflineSummaryModel(window=24_000, after_tool=bool(receipt_size))
    model.disconnected = True
    tools = ToolRegistry()
    tools.register(ToolDef("collect", "文" * tool_size, {"type": "object"}, lambda: "单" * receipt_size))
    agent = ReActAgent("agent", model, tools, system_prompt="字" * system_size,
                       progressive_tools=False, query_profile_enabled=False)
    ctx = agent.context
    ctx.max_prompt_tokens = 12_000
    ctx.set_session(str(tmp_path / "history.json"))
    for i in range(12):
        ctx.add_user(f"question-{i}" + "甲" * 16)
        ctx.add_assistant(f"answer-{i}" + "乙" * 10)
    ctx.save()
    before = list(ctx.messages)
    question = "问" * question_size
    reports = []
    ctx.compaction_observer = reports.append

    async def turn():
        return [e async for e in agent.reply_stream(Msg(content=[ContentBlock.text(question)]))]

    assert any(e["type"] == "error" for e in run(turn()))
    minimum = system_size + estimate_value_tokens(model.schemas[0]) + receipt_size + question_size
    assert minimum > agent._window_limit()
    assert len(model.prompts) == 1
    assert before[0]["content"] in str(model.prompts[0])
    if question_size > 4 or receipt_size:
        assert model.summaries > 0 and reports
    assert not any(report["status"] == "completed" for report in reports)
    assert ctx.compressor.compression_count == 0
    agent.end_session("shutdown")
    restored = ctx.stage_session(ctx.session_path).messages
    assert restored[:len(before)] == before
    assert restored[len(before)]["content"] == question
    if receipt_size:
        call = next(m for m in restored if m.get("tool_calls"))
        receipt = next(m for m in restored if m["role"] == "tool")
        assert call["tool_calls"][0]["id"] == receipt["tool_call_id"] == "receipt"
        assert "单" * receipt_size in receipt["content"]


@pytest.mark.parametrize("dynamic", [None, "runtime_context_provider", "runtime_turn_context_provider"])
def test_post_tool_fallback_must_fit_the_fresh_result_and_runtime_state(tmp_path, dynamic):
    model = OfflineSummaryModel(window=24_000, after_tool=True)
    receipt = "单" * 5000 + "confirmed-58"
    tools = ToolRegistry(artifact_dir=tmp_path / "outputs", max_inline_chars=300)
    tools.register(ToolDef("collect", "文" * (9200 if dynamic else 12_000), {"type": "object"}, lambda: receipt))
    agent = ReActAgent("agent", model, tools, system_prompt="local",
                       progressive_tools=False, query_profile_enabled=False)
    if dynamic:
        # Restricted modes add current scene state beside the request, outside saved history.
        agent.tool_allowlist = {"collect"}
        setattr(agent, dynamic, lambda: "景" * 1900)
    ctx = agent.context
    ctx.max_prompt_tokens = 12_000
    ctx.set_session(str(tmp_path / "history.json"))
    ctx.add_user("first question")
    ctx.add_assistant("first answer")
    ctx.save()
    before = list(ctx.messages)

    async def turn():
        return [e async for e in agent.reply_stream(Msg(content=[ContentBlock.text("confirm")]))]

    events = run(turn())
    assert len(model.prompts) == 1
    assert any(e["type"] == "error" and "budget" in e["message"] for e in events)
    assert model.summaries and ctx.compressor.compression_count == 0
    agent.end_session("shutdown")
    restored = ctx.stage_session(ctx.session_path).messages
    assert restored[:len(before)] == before
    tool = next(m for m in restored if m["role"] == "tool")
    assert tool["tool_call_id"] == "receipt" and receipt not in tool["content"]
    assert any(p.read_text(encoding="utf-8") == receipt for p in (tmp_path / "outputs").glob("*.txt"))
    if dynamic:
        assert "景" * 1900 in str(model.prompts[0]) and "景" * 1900 not in str(restored)


def test_post_tool_fallback_counts_the_image_before_deciding_to_drop_history(tmp_path, monkeypatch):
    from test_llm import png_url

    monkeypatch.chdir(tmp_path)
    (tmp_path / "receipt.png").write_bytes(base64.b64decode(png_url().split(",")[1]))
    model = OfflineSummaryModel(window=24_000, after_tool=True)
    model.config.capabilities = frozenset({"tools", "vision"})
    attachment = json.dumps({"type": "image_attachment", "image_paths": ["receipt.png"], "detail": "high"})
    tools = ToolRegistry()
    tools.register(ToolDef("collect", "文" * 13_650, {"type": "object"}, lambda: attachment))
    agent = ReActAgent("agent", model, tools, system_prompt="local",
                       progressive_tools=False, query_profile_enabled=False)
    ctx = agent.context
    ctx.max_prompt_tokens = 12_000
    ctx.set_session(str(tmp_path / "history.json"))
    for i in range(12):
        ctx.add_user(f"Q-{i}" + "字" * 70)
        ctx.add_assistant(f"A-{i}" + "字" * 70)
    ctx.save()
    before = list(ctx.messages)

    async def turn():
        return [e async for e in agent.reply_stream(Msg(content=[ContentBlock.text("hello")]))]

    events = run(turn())
    assert estimate_messages_tokens(model.prompts[0]) + estimate_value_tokens(model.schemas[0]) < agent._window_limit()
    assert len(model.prompts) == 1 and any(e["type"] == "error" and "budget" in e["message"] for e in events)
    agent.end_session("shutdown")
    restored = ctx.stage_session(ctx.session_path).messages
    assert restored[:len(before)] == before
    assert any(m.get("provenance") == "tool_image" for m in restored)
    assert "data:image/png" not in str(restored)


@pytest.mark.parametrize("count_tools", [True, False])
@pytest.mark.parametrize("update_system", [True, False])
def test_usage_with_or_without_tool_accounting_preserves_later_history(tmp_path, count_tools, update_system):
    class Metered(OpenAICompatibleProvider):
        def _tokenize_url(self):
            return None

        async def chat_limited(self, *args, **kwargs):
            raise ConnectionError("offline")

        async def chat_stream(self, messages, tools):
            self.last = messages
            self.cost = estimate_messages_tokens(messages) + estimate_value_tokens(tools)
            if "disconnect" in str(messages[-1]):
                raise LLMResponseError("stream_closed", "offline")
            usage = self.cost if count_tools else estimate_messages_tokens(messages)
            yield {"type": "done", "content": "ok", "usage": {"prompt_tokens": usage}}

    model = Metered(LLMConfig(model="test", base_url="http://127.0.0.1:1/v1",
                              context_limit=128_000, max_tokens=4096,
                              capabilities=frozenset({"system-prompt-in-history", "tools"})))
    tools = ToolRegistry()
    tools.register(ToolDef("read_file", "工具" * 6500, {"type": "object"}, lambda: "ok"))
    agent = ReActAgent("agent", model, tools, system_prompt="字" * 25_000 if update_system else "local",
                       query_profile_enabled=False)
    agent.context.set_session(str(tmp_path / "metered.json"))
    agent.context.max_prompt_tokens = 64_000

    async def turn(text):
        return [e async for e in agent.reply_stream(Msg(content=[ContentBlock.text(text)]))]

    for i in range(8):
        if i == 1 and update_system:
            agent.context.set_system_prompt("local")
        assert not any(e["type"] == "error" for e in run(turn(f"short question {i}")))
    if update_system:
        assert sum(m["role"] == "system" for m in model.last) == 2
    before = list(agent.context.messages)
    assert any(e["type"] == "error" for e in run(turn("disconnect " + "文档" * 33_750)))
    assert 64_000 < model.cost < 128_000 - 8192
    assert "short question 0" in str(model.last)
    assert model.estimate_tokens(model.last) == pytest.approx(estimate_messages_tokens(model.last), rel=0.01)
    agent.end_session("shutdown")
    assert agent.context.stage_session(agent.context.session_path).messages[:len(before)] == before


def test_budgeting_tools_never_pins_a_list_before_the_first_dispatch(tmp_path):
    model = OfflineSummaryModel(window=85_000)
    agent = long_conversation(tmp_path, model, catalog="工具" * 6500)
    applied = []

    def on_compaction(event):
        if event["status"] == "started":
            applied.append("tools" in agent.context.guidance_snapshot)

    agent.context.compaction_observer = on_compaction
    run(agent.reply(Msg(content=[ContentBlock.text("continue")])))
    assert "Summary unavailable" in str(model.prompts[0])
    assert applied and not any(applied)
    assert agent.context.guidance_snapshot["tools"]["schemas"] == model.schemas[0]


def test_failed_summary_can_still_free_space_for_the_answer(tmp_path):
    model = OfflineSummaryModel(window=72_000)
    agent = long_conversation(tmp_path, model)
    agent.context.add_user("current question")
    size = model.estimate_tokens(agent.context.get_prompt())
    assert 72_000 - 8192 < size < 72_000
    prompt, estimate = run(agent._prepare_prompt_for_llm("current question", model.estimate_tokens))
    assert estimate < size
    assert "Summary unavailable" in str(prompt)
    assert "current question" in str(prompt)


class TestOverflowReactiveRecovery:
    def test_overflow_error_triggers_compaction_and_retry(self):
        class OverflowThenOkLLM:
            def __init__(self):
                self.calls = 0

            async def chat_limited(self, messages, *, max_tokens, **kwargs):
                raise RuntimeError("summary backend down")

            async def chat_stream(self, messages, tools):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError(
                        "Error code: 400 - {'error': {'message': \"This model's maximum "
                        "context length is 100 tokens.\", 'code': 'context_length_exceeded'}}"
                    )
                yield {"type": "done", "content": "recovered", "usage": None}

        async def scenario():
            llm = OverflowThenOkLLM()
            agent = ReActAgent("agent", llm, ToolRegistry(), max_iterations=3)
            for msg in _history()[1:]:
                agent.context.messages.append(dict(msg))
            before = len(agent.context.messages)

            events = [
                event
                async for event in agent.reply_stream(Msg(content=[ContentBlock.text("继续")]))
            ]

            assert events[-1]["type"] == "done"
            assert not any(event.get("type") == "error" for event in events)
            assert llm.calls == 2  # one rejected call + one successful retry
            # Forced compaction shrank the history despite the added user turn.
            assert len(agent.context.messages) < before + 1

        run(scenario())

    def test_token_shrink_retries_even_when_message_count_is_unchanged(self):
        class SameCountCompressor:
            async def compress(self, messages, max_prompt_tokens, force=False):
                compressed = [dict(message) for message in messages]
                compressed[1]["content"] = "short"
                return compressed

        class OverflowThenOkLLM:
            def __init__(self):
                self.calls = 0

            async def chat_stream(self, messages, tools):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("context_length_exceeded")
                yield {"type": "done", "content": "recovered", "usage": None}

        async def scenario():
            llm = OverflowThenOkLLM()
            agent = ReActAgent("agent", llm, ToolRegistry(), max_iterations=3)
            agent.context.compressor = SameCountCompressor()
            agent.context.messages.extend([
                {"role": "user", "content": "x" * 20_000},
                {"role": "assistant", "content": "prior answer"},
            ])
            before_count = len(agent.context.messages)

            events = [
                event
                async for event in agent.reply_stream(Msg(content=[ContentBlock.text("继续")]))
            ]

            assert events[-1]["type"] == "done"
            assert llm.calls == 2
            assert len(agent.context.messages) == before_count + 2

        run(scenario())

    def test_non_overflow_error_still_propagates(self):
        class AlwaysFailingLLM:
            async def chat_limited(self, messages, *, max_tokens, **kwargs):
                raise RuntimeError("summary backend down")

            async def chat_stream(self, messages, tools):
                raise RuntimeError("invalid api key")
                yield  # pragma: no cover

        async def scenario():
            agent = ReActAgent("agent", AlwaysFailingLLM(), ToolRegistry(), max_iterations=2)
            agent.context.messages.append({"role": "user", "content": "你好"})
            with pytest.raises(RuntimeError, match="invalid api key"):
                [event async for event in agent.reply_stream(Msg(content=[ContentBlock.text("你好")]))]

        run(scenario())
