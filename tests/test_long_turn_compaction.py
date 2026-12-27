"""One long turn, in Chinese as in English: what is kept, what is summarized, and when it has to stop.

The part a compaction keeps word for word was measured in characters, four to a token. Chinese is
about one to a token, so four times too much of it was kept: a long Chinese turn in a 64K window found
nothing to compact and was stopped with room to spare. The real agent loop and compressor, and a model
that reads pages one at a time.
"""

import asyncio
import copy
import time
from types import SimpleNamespace

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime import codex_auth
from agent.runtime.codex_provider import CodexProvider
from agent.runtime.context_compressor import SUMMARY_PREFIX, ContextCompressor
from agent.runtime.llm import LLMConfig
from agent.runtime.prompt_budget import completion_safe_limit, prompt_token_budget
from agent.runtime.react import ReActAgent
from agent.runtime.token_estimator import estimate_messages_tokens, estimate_value_tokens
from agent.runtime.tools.registry import ToolDef, ToolRegistry

CHINESE = "这个模块负责保存对话并在重启之后恢复原来的状态同时检查文件是否完整，"
ENGLISH = "this module keeps the conversation and restores its earlier state after a restart, "
SUMMARY = "## Active Task\nRead every page.\n\n## Critical Context\nThe port is 48213."
REPLAY, PREFIX = "[Context checkpoint request", "The following messages are the PREFIX"


def text(tokens: int, unit: str = CHINESE) -> str:
    return unit * max(1, round(tokens / estimate_value_tokens(unit * 100) * 100))


class PageReader:
    """Reads ``pages`` pages, one in each step, then answers."""

    def __init__(self, pages: int, *, window: int = 65_536, model: str = "pages", provider: str = "openai-compatible"):
        self.config = SimpleNamespace(provider=provider, model=model, max_tokens=8_192, context_limit=window,
                                      capabilities=frozenset())
        self.pages, self.read = pages, 0
        self.sent: list[list[dict]] = []
        self.asked: list[list[dict]] = []

    def estimate_tokens(self, messages):
        return estimate_messages_tokens(messages)

    async def chat_stream(self, messages, tools, **kwargs):
        self.sent.append(copy.deepcopy(messages))
        if self.read < self.pages:
            self.read += 1
            yield {"type": "tool_calls", "content": "", "reasoning_content": "", "usage": None,
                   "calls": [{"id": f"page-{self.read}", "name": "page", "arguments": f'{{"number": {self.read}}}'}]}
        else:
            yield {"type": "done", "content": "All read.", "usage": None}

    async def chat_limited(self, messages, tools=None, *, max_tokens, **kwargs):
        self.asked.append(copy.deepcopy(messages))
        return {"content": SUMMARY}

    def ways(self) -> list[str]:
        """How each summary was asked for."""
        last = [str(messages[-1]["content"]) for messages in self.asked]
        return ["conversation" if ask.startswith(REPLAY) else "prefix" if ask.startswith(PREFIX) else "transcript"
                for ask in last]


class Reading:
    def __init__(self, llm: PageReader, *, page_tokens: int = 3_500, unit: str = CHINESE):
        self.llm = llm
        registry = ToolRegistry()
        registry.register(ToolDef("page", "Read a page",
                                  {"type": "object", "properties": {"number": {"type": "integer"}}},
                                  lambda number: f"PAGE-{number:03d} {text(page_tokens, unit)}"))
        self.agent = ReActAgent("agent", llm, registry, system_prompt="You are Astra.",  # type: ignore[arg-type]
                                max_iterations=llm.pages + 2, query_profile_enabled=False)
        config = llm.config
        self.agent.context.max_prompt_tokens = prompt_token_budget(
            config.context_limit, config.max_tokens, model=config.model, provider=config.provider)
        self.compactions: list[dict] = []
        self.agent.context.compaction_observer = (
            lambda event: self.compactions.append(event) if event["status"] != "started" else None)

    def turn(self, request: str) -> list[str]:
        """Run one turn; the errors it reported."""
        async def run():
            return [event["message"] async for event in self.agent.reply_stream(Msg(content=[ContentBlock.text(request)]))
                    if event["type"] == "error"]
        return asyncio.run(run())


def kept(unit: str, line: int) -> int:
    """The tokens a compaction at ``line`` keeps word for word of a conversation in this language."""
    messages = [{"role": "system", "content": "system"}]
    while estimate_messages_tokens(messages) < line:
        messages += [{"role": "user", "content": text(200, unit)}, {"role": "assistant", "content": text(1_500, unit)}]
    messages.append({"role": "user", "content": "Go on"})
    result = asyncio.run(ContextCompressor(PageReader(0)).compress(messages, int(line * 0.9)))  # type: ignore[arg-type]
    summary = next(i for i, m in enumerate(result) if str(m["content"]).startswith(SUMMARY_PREFIX))
    return estimate_messages_tokens([m for m in result[summary + 1:] if m.get("provenance") != "runtime:compression_recap"])


@pytest.mark.parametrize("unit", [CHINESE, ENGLISH], ids=["chinese", "english"])
def test_the_part_kept_word_for_word_is_measured_in_tokens(unit):
    # The budget and at most the message that crosses it.
    assert 20_000 <= kept(unit, 100_000) <= 20_000 + 1_700


@pytest.mark.parametrize("unit", [CHINESE, ENGLISH], ids=["chinese", "english"])
def test_a_long_turn_in_a_64k_window_is_compacted_and_finishes(unit):
    llm = PageReader(30)
    reading = Reading(llm, unit=unit)
    assert reading.turn("Read every page.") == []
    assert llm.read == 30 and reading.agent.context.messages[-1]["content"] == "All read."
    assert reading.compactions and all(event["status"] == "completed" for event in reading.compactions)
    assert max(map(estimate_messages_tokens, llm.sent)) < completion_safe_limit(65_536, 8_192)


def test_the_start_of_a_long_turn_is_summarized_with_the_conversation_in_one_request():
    llm = PageReader(14)
    reading = Reading(llm)
    context = reading.agent.context
    context.add_user("The port is 48213.")
    context.add_assistant("Noted.")
    request = "Read every page and keep what matters."
    assert reading.turn(request) == []

    assert llm.ways() == ["conversation"]
    (asked,), (event,) = llm.asked, reading.compactions
    said = str(asked)
    assert "The port is 48213." in said and "PAGE-001" in said, "the model reads the turn's own start"
    assert "earlier work on the latest user request" in asked[-1]["content"]
    assert event["summary"] == {"source": "conversation"}
    contents = [str(message["content"]) for message in context.messages]
    summary = next(i for i, content in enumerate(contents) if content.startswith(SUMMARY_PREFIX))
    assert "## Split Turn Context" not in contents[summary]
    assert contents[summary + 1] == request, "the request itself stays as it was"
    assert "PAGE-001" not in str(contents) and "PAGE-014" in str(contents)


def test_a_long_first_turn_is_summarized_from_the_conversation_each_time():
    llm = PageReader(40)
    reading = Reading(llm)
    assert reading.turn("Read every page.") == []
    assert len(llm.asked) >= 2 and set(llm.ways()) == {"conversation"}
    # A later summary is told to carry the earlier one forward, which the request holds.
    assert "earlier checkpoint summary" in llm.asked[1][-1]["content"]
    assert any(str(message["content"]).startswith(SUMMARY_PREFIX) for message in llm.asked[1])


@pytest.mark.parametrize("restarted", [False, True])
def test_an_idle_summary_covers_the_start_of_a_long_last_turn_and_keeps_its_request(tmp_path, restarted):
    """The kept part can start inside the last turn: such a conversation got no idle summary, and the
    return after the cache had gone read all of it at the full price."""
    reading = Reading(PageReader(8))
    context = reading.agent.context
    context.set_session(str(tmp_path / "conversation.json"))
    context.add_user("The port is 48213.")
    context.add_assistant("Noted.")
    request = "Read every page and keep what matters."
    assert reading.turn(request) == [] and not reading.compactions
    assert asyncio.run(context.prepare_idle_summary(time.time()))
    assert reading.llm.ways() == ["conversation"]
    assert "earlier work on the latest user request" in reading.llm.asked[0][-1]["content"]

    if restarted:
        reading = Reading(PageReader(0))
        context = reading.agent.context
        context.set_session(str(tmp_path / "conversation.json"))
        assert context.load()
    context.add_user("And the last page?")
    assert context.apply_idle_summary(time.time() + 3_700, 3_600)
    contents = [str(message["content"]) for message in context.messages]
    assert contents[0].startswith(SUMMARY_PREFIX) and contents[1] == request
    assert "PAGE-001" not in str(contents) and "PAGE-008" in str(contents)
    assert "And the last page?" in contents


def test_without_a_usable_request_the_start_of_the_turn_is_summarized_from_a_transcript():
    llm = PageReader(14)
    reading = Reading(llm)
    context = reading.agent.context
    context.add_user("The port is 48213.")
    context.add_assistant("Noted.")
    context.summary_replay = lambda: None  # type: ignore[method-assign]
    assert reading.turn("Read every page.") == []
    assert llm.ways() == ["transcript", "prefix"]
    assert reading.compactions[0]["summary"] == {"source": "excerpt", "reason": "changed"}
    assert "## Split Turn Context" in str(context.messages)


def test_a_request_that_fills_most_of_a_small_window_does_not_compact_at_every_step():
    """28,000 characters pasted into a 64K window: a compaction cannot bring the turn under its
    threshold, and the turn goes on in the room the window still has."""
    llm = PageReader(20)
    reading = Reading(llm)
    assert reading.turn("Compare every page with this text. " + text(28_000)) == []
    assert llm.read == 20
    assert len(llm.asked) <= 4 and len(reading.compactions) <= 8
    assert max(map(estimate_messages_tokens, llm.sent)) < completion_safe_limit(65_536, 8_192)


def test_a_turn_stops_only_when_the_window_cannot_take_the_next_request():
    limit = completion_safe_limit(65_536, 8_192)
    llm = PageReader(20)
    reading = Reading(llm)
    errors = reading.turn("Compare every page with this text. " + text(54_500))
    assert len(errors) == 1 and f"budget={limit:,}" in errors[0]
    last = estimate_messages_tokens(llm.sent[-1])
    assert reading.agent.context.max_prompt_tokens * 4 // 3 < last < limit


def test_a_gpt_conversation_that_reaches_its_line_is_summarized_from_the_conversation_itself():
    llm = PageReader(70, window=272_000, model="gpt-6.3-astra", provider="openai-codex")
    reading = Reading(llm, page_tokens=5_000)
    assert reading.turn("Read every page.") == []
    assert llm.ways() == ["conversation"]


def test_first_gpt_summary_with_a_large_tool_list_replays_the_conversation():
    """On a 272k window, charging only messages can use up the room for the summary."""
    window, output = 272_000, 8192
    sent, summaries, events = [], [], []

    class MeteredGPT(CodexProvider):
        async def chat_stream(self, messages, tools, **kwargs):
            total = estimate_messages_tokens(messages) + estimate_value_tokens(tools)
            sent.append((messages, tools, total))
            yield {"type": "done", "content": "文" * 6000, "usage": {"prompt_tokens": total}}

        async def chat_limited(self, messages, tools=None, **kwargs):
            summaries.append((messages, tools))
            return {"content": SUMMARY}

    model = MeteredGPT(LLMConfig(model="gpt-test", provider="openai-codex", base_url=codex_auth.BASE_URL,
                                context_limit=window, max_tokens=output))
    tools = ToolRegistry()
    for index in range(40):
        tools.register(ToolDef(f"lookup_{index}", "文" * 350,
                               {"type": "object", "properties": {"path": {"type": "string"}}}, lambda: ""))
    agent = ReActAgent("agent", model, tools, system_prompt="Keep these notes.", progressive_tools=False,
                       query_profile_enabled=False, timing_log_enabled=False)
    ctx = agent.context
    line = ctx.max_prompt_tokens = prompt_token_budget(window, output, model=model.config.model,
                                                       provider=model.config.provider)
    ctx.compaction_observer = events.append

    async def turns():
        for n in range(50):
            request = Msg(content=[ContentBlock.text(f"Note {n}: " + "查" * 110)])
            async for event in agent.reply_stream(request):
                assert event["type"] != "error", event
            if events:
                break

    asyncio.run(turns())
    assert events and events[1]["summary"]["source"] == "conversation"
    previous, schemas, _ = sent[-2]  # The last request was sent after compaction.
    cost = estimate_value_tokens(schemas)
    assert 14_000 < cost < 16_000
    assert all(total < line for _, _, total in sent[:-1])
    assert line <= events[0]["tokens_before"] < line + cost
    (replayed, replay_tools), = summaries
    assert replayed[:len(previous)] == previous and replay_tools == schemas
    assert estimate_messages_tokens(replayed) + cost <= completion_safe_limit(window, output)


@pytest.mark.parametrize("line", [15_000, 25_000])
def test_optional_system_prefix_must_fit_with_tools_under_the_line_and_window(line):
    llm = PageReader(0, window=24_000)
    llm.config.capabilities = frozenset({"system-prompt-in-history", "tools"})
    registry = ToolRegistry()
    registry.register(ToolDef("page", "文" * 6000, {"type": "object"}, lambda: ""))
    agent = ReActAgent("agent", llm, registry, system_prompt="旧" * 6000, progressive_tools=False,
                       query_profile_enabled=False)
    agent.context.max_prompt_tokens = line

    async def turn():
        return [e async for e in agent.reply_stream(Msg(content=[ContentBlock.text("next")]))]

    assert not any(e["type"] == "error" for e in asyncio.run(turn()))
    agent.context.set_system_prompt("新" * 5000)
    assert not any(e["type"] == "error" for e in asyncio.run(turn()))
    cost = estimate_value_tokens(registry.to_openai_tools())
    latest = llm.sent[-1]
    budget = min(line, completion_safe_limit(llm.config.context_limit, llm.config.max_tokens))
    assert estimate_messages_tokens(latest) + cost < budget
    assert estimate_messages_tokens([llm.sent[0][0], *latest]) + cost > budget
    assert [m["content"] for m in latest if m["role"] == "system"] == ["新" * 5000]


@pytest.mark.parametrize("exhausted", [False, True])
def test_post_tool_stop_budgets_only_the_schemas_for_the_next_step(exhausted):
    llm = PageReader(1, window=24_000)
    tools = ToolRegistry()
    tools.register(ToolDef("page", "文" * 12_000,
                           {"type": "object", "properties": {"number": {"type": "integer"}}},
                           lambda number: text(5000), max_calls_per_turn=1 if exhausted else None))
    agent = ReActAgent("agent", llm, tools, system_prompt="Read.", max_iterations=3, progressive_tools=False,
                       query_profile_enabled=False)
    agent.tool_allowlist = {"page"}
    agent.context.max_prompt_tokens = 12_000
    agent.context.compaction_enabled = False

    async def run():
        return [e async for e in agent.reply_stream(Msg(content=[ContentBlock.text("Read page one.")]))]

    events = asyncio.run(run())
    limit = completion_safe_limit(llm.config.context_limit, llm.config.max_tokens)
    cost = estimate_value_tokens(tools.to_openai_tools())
    assert estimate_messages_tokens(llm.sent[0]) + cost < limit
    after = estimate_messages_tokens(agent.context.get_prompt())
    assert after < limit < after + cost
    if exhausted:
        assert len(llm.sent) == 2 and not any(e["type"] == "error" for e in events)
    else:
        assert len(llm.sent) == 1
        assert any(e["type"] == "error" and f"budget={limit:,}" in e["message"] for e in events)


def test_a_transcript_for_a_small_window_is_bounded_in_tokens():
    """A long Chinese conversation moved to a small local model: half the characters its window holds
    in English were more tokens than the whole window."""
    compressor = ContextCompressor(PageReader(0))  # type: ignore[arg-type]
    turns = [{"role": "user", "content": f"第{n}条 " + text(500)} for n in range(200)]
    for line in (12_000, 24_576, 300_000):
        plan = compressor._plan([*turns, {"role": "user", "content": "继续"}], line)
        assert plan is not None
        excerpt = compressor._format_turns_for_summary(
            plan.turns, max_chars=plan.summary_input_chars, max_tokens=plan.summary_input_tokens)
        assert estimate_value_tokens(excerpt) <= line // 2 + 100
        assert plan.turns[-1]["content"][:5] in excerpt, "the newest lines are the ones kept"
        assert len(excerpt) <= 60_200
    assert len(excerpt) > 50_000, "a large window still gets all the characters a transcript may have"
