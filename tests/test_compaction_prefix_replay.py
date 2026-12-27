"""A compaction summary is asked for after the conversation's own last request.

Repeating that request byte for byte lets the provider bill it at its cached-prefix
rate, and the model reads the original messages instead of a flattened transcript.
"""

import asyncio
import copy
import time
from types import SimpleNamespace

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.react import ReActAgent
from agent.runtime.tools.registry import ToolDef, ToolRegistry

SUMMARY = "## Active Task\nFinish the storage migration.\n\n## Completed Actions\n- Surveyed the notes folder."

HISTORY = [
    {"role": "user", "content": "Survey the notes folder"},
    {"role": "assistant", "content": "The folder holds three notes about storage."},
    {"role": "user", "content": "Plan the storage migration"},
    {"role": "assistant", "content": "Plan: copy, verify, switch."},
    {"role": "user", "content": "Start with the copy"},
    {"role": "assistant", "content": "Copy finished; verification is next."},
]


class RecordingLLM:
    def __init__(self, first_summary_answer: dict | None = None):
        self.streamed: list[tuple[list[dict], list[dict]]] = []
        self.limited: list[tuple[list[dict], list[dict] | None]] = []
        self.limited_options: list[dict] = []
        self.first_summary_answer = first_summary_answer or {"content": SUMMARY}
        self.oversized = False

    async def chat_stream(self, messages, tools, **kwargs):
        self.streamed.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        yield {"type": "done", "content": "Verification passed.", "usage": None}

    async def chat_limited(self, messages, tools=None, *, max_tokens, **kwargs):
        self.limited.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        self.limited_options.append(kwargs)
        return self.first_summary_answer if len(self.limited) == 1 else {"content": SUMMARY}

    def estimate_tokens(self, messages):
        return 10_000_000 if self.oversized else 1 + sum(len(str(m.get("content", ""))) for m in messages) // 4


def run_conversation(llm: RecordingLLM) -> ReActAgent:
    async def lookup(q: str = ""):
        return "note"

    registry = ToolRegistry()
    registry.register(ToolDef(name="lookup", description="Look up a note",
                              parameters={"type": "object", "properties": {"q": {"type": "string"}}}, fn=lookup))
    agent = ReActAgent("agent", llm, registry, max_iterations=2)
    agent.context.messages.extend(dict(message) for message in HISTORY)

    async def scenario():
        async for _ in agent.reply_stream(Msg(content=[ContentBlock.text("Verify the copy")])):
            pass
    asyncio.run(scenario())
    return agent


LINE, WINDOW = 1_000, 40_000


def past_the_line(**config) -> tuple[RecordingLLM, ReActAgent]:
    """A conversation that has reached its compaction line, on a model whose window holds far more."""
    llm = RecordingLLM()
    llm.config = SimpleNamespace(**{"provider": "claude-code", "model": "opus", "max_tokens": 8_000,
                                    "context_limit": WINDOW, "capabilities": frozenset(), **config})
    agent = run_conversation(llm)
    agent.context.messages.append({"role": "user", "content": "The deploy port is 48213. " + "background " * 600})
    agent.context.messages.append({"role": "assistant", "content": "Noted."})
    agent.context.messages.append({"role": "user", "content": "Go on"})
    agent.context.max_prompt_tokens = LINE
    assert llm.estimate_tokens(agent.context.get_prompt()) > LINE
    return llm, agent


def replayed(llm: RecordingLLM) -> bool:
    (request, _), = llm.limited
    return "Context checkpoint request" in str(request[-1]["content"])


def summarized(agent: ReActAgent) -> bool:
    return any("Finish the storage migration." in str(message.get("content")) for message in agent.context.messages)


def compact(agent: ReActAgent, **options) -> dict:
    """Compact, and return what the clients are told when it is done."""
    events: list[dict] = []
    agent.context.compaction_observer = events.append
    asyncio.run(agent.context.compress_if_needed(**options))
    assert [event["status"] for event in events] == ["started", "completed"]
    assert "summary" not in events[0]
    return events[1]


def test_a_summary_of_the_conversation_reports_what_came_from_the_cache(caplog):
    llm, agent = past_the_line()
    llm.first_summary_answer = {"content": SUMMARY, "usage": {"prompt_tokens": 5_000, "prompt_cache_hit_tokens": 4_600}}
    with caplog.at_level("INFO"):
        event = compact(agent)
    assert replayed(llm)
    assert event["method"] == "summary"
    assert event["summary"] == {"source": "conversation", "prompt_tokens": 5_000, "cached_tokens": 4_600}
    assert "method=summary source=conversation prompt_tokens=5000 cached_tokens=4600" in caplog.text


def test_a_provider_that_reports_no_usage_leaves_the_counts_out():
    _, agent = past_the_line()
    assert compact(agent)["summary"] == {"source": "conversation"}


@pytest.mark.parametrize("config, reason", [
    ({"context_limit": 9_000}, "window"), ({"context_limit": None}, "unknown_window")])
def test_a_summary_from_an_excerpt_reports_which_limit_it_met(config, reason):
    llm, agent = past_the_line(**config)
    assert compact(agent)["summary"] == {"source": "excerpt", "reason": reason}
    assert not replayed(llm)


def test_a_summary_from_an_excerpt_reports_a_changed_model_a_lost_cache_or_a_changed_history(monkeypatch):
    llm, agent = past_the_line()
    llm.config.model = "sonnet"
    assert compact(agent)["summary"] == {"source": "excerpt", "reason": "model_changed"}

    llm, agent = past_the_line()
    del agent.context.messages[4:7]
    assert compact(agent, force=True)["summary"] == {"source": "excerpt", "reason": "changed"}

    llm, agent = past_the_line()
    later = time.time() + 3_700
    monkeypatch.setattr(time, "time", lambda: later)
    assert compact(agent)["summary"] == {"source": "excerpt", "reason": "cache_gone"}


@pytest.mark.parametrize("answer, reason", [
    ({"content": "", "tool_calls": [{"id": "call-1", "type": "function",
                                     "function": {"name": "lookup", "arguments": "{}"}}]}, "tool_call"),
    ({"content": "  "}, "empty"),
    ({"content": "partial", "finish_reason": "length"}, "failed")])
def test_an_unusable_answer_is_the_reason_for_the_excerpt(answer, reason):
    llm, agent = past_the_line()
    llm.first_summary_answer = answer
    assert compact(agent)["summary"] == {"source": "excerpt", "reason": reason}
    assert len(llm.limited) == 2 and summarized(agent)


def test_a_summary_request_that_fails_is_the_reason_for_the_excerpt():
    llm, agent = past_the_line()
    answer = llm.chat_limited

    async def fails_once(messages, tools=None, **options):
        reply = await answer(messages, tools, **options)
        if len(llm.limited) == 1:
            raise RuntimeError("overloaded")
        return reply
    llm.chat_limited = fails_once
    assert compact(agent)["summary"] == {"source": "excerpt", "reason": "failed"}
    assert summarized(agent)


def test_messages_removed_without_a_summary_are_reported_as_that():
    llm, agent = past_the_line()

    async def fails(messages, tools=None, **options):
        raise RuntimeError("overloaded")
    llm.chat_limited = fails
    assert compact(agent, force=True)["summary"] == {"source": "none"}
    assert not summarized(agent)


def test_a_later_compaction_does_not_repeat_an_earlier_report():
    llm, agent = past_the_line()
    assert compact(agent)["summary"]["source"] == "conversation"
    before = [dict(message) for message in agent.context.messages]
    events: list[dict] = []
    agent.context.compaction_observer = events.append
    agent.context.messages[:] = before[-1:]  # nothing is left to summarize
    asyncio.run(agent.context.compress_if_needed(force=True))
    assert "summary" not in events[-1]


def test_the_summary_request_repeats_the_last_request_then_asks_for_the_checkpoint():
    llm = RecordingLLM()
    agent = run_conversation(llm)
    sent, sent_tools = llm.streamed[-1]

    asyncio.run(agent.context.compress_if_needed(force=True))

    assert len(llm.limited) == 1
    request, tools = llm.limited[0]
    assert request[:len(sent)] == sent
    assert tools == sent_tools and [tool["function"]["name"] for tool in tools] == ["lookup"]
    # What the conversation gained after that request comes next, then the instruction.
    assert request[len(sent)]["role"] == "assistant" and request[len(sent)]["content"] == "Verification passed."
    assert request[-1]["role"] == "user" and "Context checkpoint request" in request[-1]["content"]
    assert len(request) == len(sent) + 2
    # Thinking is left as the conversation has it: switching it off renders the whole
    # prompt differently for DeepSeek, so nothing of the prefix would be cached.
    assert not llm.limited_options[0].get("disable_thinking")
    assert summarized(agent)


def test_a_tool_call_instead_of_a_summary_falls_back_to_a_transcript():
    llm = RecordingLLM({"content": "", "tool_calls": [
        {"id": "call-1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]})
    agent = run_conversation(llm)

    asyncio.run(agent.context.compress_if_needed(force=True))

    assert len(llm.limited) == 2
    transcript, tools = llm.limited[1]
    assert len(transcript) == 1 and transcript[0]["role"] == "user" and not tools
    assert summarized(agent)


def test_a_replay_that_would_not_fit_is_not_sent():
    llm = RecordingLLM()
    agent = run_conversation(llm)
    llm.oversized = True

    asyncio.run(agent.context.compress_if_needed(force=True))

    assert len(llm.limited) == 1
    transcript, _ = llm.limited[0]
    assert len(transcript) == 1 and "Context checkpoint request" not in str(transcript[0]["content"])
    assert summarized(agent)


def test_a_conversation_changed_since_its_last_request_is_not_replayed():
    llm = RecordingLLM()
    agent = run_conversation(llm)
    # Rewound past the last request (for example a retry): that request no longer describes it.
    del agent.context.messages[-3:]

    asyncio.run(agent.context.compress_if_needed(force=True))

    assert len(llm.limited) == 1
    assert len(llm.limited[0][0]) == 1


def test_a_conversation_past_its_line_is_summarized_from_the_conversation_itself():
    llm, agent = past_the_line()
    sent, sent_tools = llm.streamed[-1]

    asyncio.run(agent.context.compress_if_needed())

    assert replayed(llm)
    (request, tools), = llm.limited
    assert request[:len(sent)] == sent and tools == sent_tools
    # Every message is there as it was, however long.
    assert [m["content"] for m in request[-4:-1]] == [m["content"] for m in (
        {"content": "The deploy port is 48213. " + "background " * 600}, {"content": "Noted."}, {"content": "Go on"})]
    assert summarized(agent)


@pytest.mark.parametrize("window", [None, 0, 9_000], ids=["unknown", "zero", "too-small"])
def test_a_conversation_its_window_cannot_take_is_summarized_from_a_transcript(window):
    llm, agent = past_the_line(context_limit=window)
    asyncio.run(agent.context.compress_if_needed())
    assert not replayed(llm) and summarized(agent)


@pytest.mark.parametrize("provider, repeats", [("claude-code", False), ("anthropic-api", False), ("openai-compatible", True)])
def test_a_request_known_to_have_left_the_cache_is_not_repeated_past_the_line(provider, repeats, monkeypatch):
    llm, agent = past_the_line(provider=provider)
    later = time.time() + 3_700
    monkeypatch.setattr(time, "time", lambda: later)
    asyncio.run(agent.context.compress_if_needed())
    assert replayed(llm) is repeats and summarized(agent)


def test_a_request_to_another_model_is_not_repeated_past_the_line():
    llm, agent = past_the_line()
    llm.config.model = "sonnet"
    asyncio.run(agent.context.compress_if_needed())
    assert not replayed(llm) and summarized(agent)


def test_the_size_the_provider_reported_decides_whether_it_fits():
    llm, agent = past_the_line()
    agent.context.add_usage({"prompt_tokens": WINDOW, "completion_tokens": 1})
    asyncio.run(agent.context.compress_if_needed())
    assert not replayed(llm) and summarized(agent)


def test_a_request_refused_as_too_long_is_not_repeated_for_the_summary():
    class TooLongOnce(RecordingLLM):
        config = SimpleNamespace(provider="claude-code", model="opus", max_tokens=8_000, context_limit=WINDOW,
                                 capabilities=frozenset())

        async def chat_stream(self, messages, tools, **kwargs):
            if not self.streamed:
                self.streamed.append((copy.deepcopy(messages), copy.deepcopy(tools)))
                raise RuntimeError("prompt is too long: context_length_exceeded")
            async for event in super().chat_stream(messages, tools, **kwargs):
                yield event

    llm = TooLongOnce()
    agent = run_conversation(llm)

    assert len(llm.streamed) == 2 and agent.context.messages[-1]["content"] == "Verification passed."
    assert not replayed(llm) and summarized(agent)
