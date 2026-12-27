"""Model usage: every request is accounted by day, model, source and conversation; prices are the person's;
the daily budget is said once and holds back scheduled checks until the next day."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from agent.cli.usage_commands import execute_usage_command, main as usage_main, over_budget_message
from agent.runtime.jobs.store import BUDGET_NOTICE, JobStore
from agent.runtime.llm import LLMClient, LLMConfig
from agent.runtime.usage import (
    UsageLedger,
    UsagePreferences,
    budget_exceeded,
    install_usage_ledger,
    usage_context,
)
from tests.descriptor_probe import collection_paused, descriptors_open_on, requires_descriptor_listing


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setenv("ASTRA_USAGE_DB", str(tmp_path / "home" / "usage.sqlite3"))
    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    yield tmp_path
    install_usage_ledger(None)


def settings(tmp_path: Path, **values) -> None:
    (tmp_path / "settings.json").write_text(json.dumps(values))


class Provider:
    """Answers each request with fixed usage, streamed or not."""

    async def chat_stream(self, messages, tools):
        yield {"type": "chunk", "content": "hi"}
        yield {"type": "done", "content": "hi", "usage": {"prompt_tokens": 1000, "completion_tokens": 200,
                                                         "prompt_cache_hit_tokens": 800}}

    async def chat(self, messages, tools):
        return {"content": "ok", "usage": {"prompt_tokens": 300, "completion_tokens": 50}}


def ledger(tmp_path: Path) -> UsageLedger:
    return UsageLedger(preferences=UsagePreferences(tmp_path / "settings.json"))


def test_every_answered_request_is_accounted_with_its_source_and_conversation(home):
    install_usage_ledger(ledger(home))
    client = LLMClient(LLMConfig(provider="openai", model="deepseek-chat", api_key="k"), provider=Provider())

    async def talk() -> None:
        with usage_context(source="channel", session="channel_weixin_private_owner"):
            async for _ in client.chat_stream([{"role": "user", "content": "hi"}]):
                pass
        await client.chat([{"role": "user", "content": "summarise"}])

    asyncio.run(talk())
    day = ledger(home).day()
    assert day["tokens"] == 1550 and day["sources"] == {"channel": 1200, "chat": 350}
    assert day["models"] == [{"model": "deepseek-chat", "prompt": 1300, "completion": 250, "cached": 800,
                              "requests": 2, "cost": None}]
    assert day["cost"] is None and day["unpriced"] == ["deepseek-chat"]
    assert ledger(home).session("channel_weixin_private_owner") == {"prompt": 1000, "completion": 200, "requests": 1}
    # Without an installed ledger nothing is written.
    install_usage_ledger(None)
    asyncio.run(client.chat([{"role": "user", "content": "x"}]))
    assert ledger(home).day()["tokens"] == 1550


def test_cost_follows_the_persons_prices_and_cached_input_is_cheaper(home):
    settings(home, model_prices={"deepseek-chat": {"input": 2, "output": 8, "cached_input": 0.5}}, price_currency="¥")
    book = ledger(home)
    book.record(provider="openai", model="deepseek-chat", usage={"prompt_tokens": 1_000_000, "completion_tokens": 100_000,
                                                                  "prompt_cache_hit_tokens": 600_000}, source="chat")
    book.record(provider="openai", model="other", usage={"prompt_tokens": 10, "completion_tokens": 10}, source="job")
    day = book.day()
    # 400k fresh at 2, 600k cached at 0.5, 100k out at 8: 0.8 + 0.3 + 0.8.
    assert day["models"][0]["cost"] == pytest.approx(1.9) and day["cost"] == pytest.approx(1.9)
    assert day["unpriced"] == ["other"]


def test_the_budget_is_said_once_a_day_whichever_process_crosses_it(home):
    settings(home, usage_budget={"daily_tokens": 1000})
    said: list[str] = []
    first, second = ledger(home), ledger(home)
    for book in (first, second):
        book.on_over_budget = lambda summary: said.append(over_budget_message(summary))
    first.record(provider="p", model="m", usage={"prompt_tokens": 600, "completion_tokens": 0})
    assert said == [] and not first.day()["over_budget"]
    first.record(provider="p", model="m", usage={"prompt_tokens": 600, "completion_tokens": 0})
    second.record(provider="p", model="m", usage={"prompt_tokens": 600, "completion_tokens": 0})
    assert len(said) == 1 and said[0].startswith("今天的模型用量 1.2k token 已超过每日预算 1.0k token")
    # Tomorrow starts fresh.
    tomorrow = time.time() + 86_400
    second.record(provider="p", model="m", usage={"prompt_tokens": 2000, "completion_tokens": 0}, at=tomorrow)
    assert len(said) == 2


def test_usage_command_reads_today_and_sets_the_budget_and_prices(home):
    book = ledger(home)
    install_usage_ledger(book)
    book.record(provider="p", model="deepseek-chat", usage={"prompt_tokens": 120_000, "completion_tokens": 8_000},
                source="chat", session="s1")
    text, error = execute_usage_command("", session="s1")
    assert error == "" and "120.0k" in text and "本会话：输入 120.0k，输出 8.0k，1 次请求" in text
    assert execute_usage_command("budget 500000")[0].startswith("每日预算设为 500.0k token")
    assert execute_usage_command("price deepseek-chat 2 8 0.5")[0].startswith("deepseek-chat 的单价")
    assert execute_usage_command("budget ¥5")[0].startswith("每日预算设为 ¥5.00")
    stored = json.loads((home / "settings.json").read_text())
    assert stored["usage_budget"] == {"daily_cost": 5.0}
    assert stored["model_prices"] == {"deepseek-chat": {"input": 2.0, "output": 8.0, "cached_input": 0.5}}
    assert "约 ¥0.30" in execute_usage_command("")[0]
    assert execute_usage_command("budget off")[0] == "已关闭每日预算。"
    assert "usage_budget" not in json.loads((home / "settings.json").read_text())
    for bad in ("budget lots", "price deepseek-chat two", "nonsense"):
        assert execute_usage_command(bad)[1], bad
    assert usage_main(["today"]) == 0 and usage_main(["budget", "-3"]) == 1


def test_over_budget_checks_wait_for_tomorrow_but_reminders_and_asked_runs_do_not(home):
    store = JobStore(home / "home")
    now = time.time()
    # The check comes due first, so the claim that returns the reminder has already passed it by.
    check = store.add(name="新闻", prompt="看看新闻", original_request="每天看新闻", workdir=home, next_at=now - 2,
                      interval_seconds=3600, model="fixture", now=now - 10)
    reminder = store.add(name="喝水", prompt="喝水", original_request="提醒我喝水", kind="reminder", workdir=home,
                         next_at=now - 1, now=now - 10)
    first = store.claim_due(now=now, over_budget=True)
    assert first is not None and first["job_id"] == reminder["id"]
    skipped = [run for run in store.history(check["id"]) if run["state"] == "skipped"]
    assert len(skipped) == 1 and skipped[0]["detail"] == BUDGET_NOTICE
    assert store.job(check["id"])["next_at"] > now
    # Skipped for the budget is not pushed, and asking for a run still runs it.
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM deliveries WHERE run_id=?", (skipped[0]["id"],)).fetchone()[0] == 0
    asked = store.claim_due(now=now, manual_job=check["id"])
    assert asked is not None and asked["state"] == "claimed"


def test_the_scheduler_only_looks_at_the_budget_when_nothing_was_accounted(home):
    assert not budget_exceeded() and not (home / "home" / "usage.sqlite3").exists()
    settings(home, usage_budget={"daily_tokens": 10})
    ledger(home).record(provider="p", model="m", usage={"prompt_tokens": 50, "completion_tokens": 0})
    assert budget_exceeded()


@requires_descriptor_listing
def test_looking_at_the_budget_leaves_the_ledger_closed(home):
    # A process without a ledger of its own opens one each time it looks, for as long as it runs.
    settings(home, usage_budget={"daily_tokens": 10})
    ledger(home).record(provider="p", model="m", usage={"prompt_tokens": 50, "completion_tokens": 0})
    with collection_paused():
        looks = [budget_exceeded() for _ in range(3)]
        held = descriptors_open_on(home / "home" / "usage.sqlite3")
    assert looks == [True, True, True]
    assert held == 0


@pytest.mark.parametrize(("responses", "expected_error", "attempts"), [
    (["ok"], "", 1),
    (["limited"], "response_truncated", 1),
    (["empty", "empty"], "empty_response", 2),
    (["empty", "ok"], "", 2),
    (["empty", "limited"], "response_truncated", 2),
    (["empty", "no_usage"], "", 1),
    (["closed"], "stream_closed", 1),
    (["no_usage"], "", 0),
])
def test_stream_usage_counts_each_answered_attempt_even_if_validation_fails(
        home, responses, expected_error, attempts):
    from types import SimpleNamespace as NS

    from agent.runtime.llm import LLMResponseError
    from test_llm_stream_semantics import chunk, provider

    settings(home, usage_budget={"daily_tokens": 100},
             model_prices={"fixture": {"input": 2, "output": 8, "cached_input": 1}})
    book = ledger(home)
    notices = []
    book.on_over_budget = lambda summary: notices.append(summary["tokens"])
    install_usage_ledger(book)

    def stream(kind):
        body = chunk("" if kind == "empty" else "answer",
                     finish={"limited": "length", "closed": None}.get(kind, "stop"))
        if kind == "no_usage":
            return [body]
        # Some providers repeat a cumulative count in a trailer. Both frames
        # belong to a single request.
        body.usage = NS(prompt_tokens=100, completion_tokens=10, prompt_cache_hit_tokens=40)
        return [body, NS(choices=[], usage=body.usage)]

    endpoint, _, requests = provider(*(stream(response) for response in responses))
    endpoint.config.model = "fixture"
    client = LLMClient(endpoint.config, provider=endpoint)

    async def run():
        with usage_context(source="job", session="scheduled"):
            return [event async for event in client.chat_stream([{"role": "user", "content": "hi"}])]

    if expected_error:
        with pytest.raises(LLMResponseError) as error:
            asyncio.run(run())
        assert error.value.code == expected_error
    else:
        final = asyncio.run(run())[-1]
        if attempts == 2:
            assert final["usage"]["prompt_tokens"] == 200
            assert final["usage"]["last_prompt_tokens"] == 100
    assert len(requests) == len(responses)
    assert book.session("scheduled") == {"requests": attempts, "prompt": 100 * attempts, "completion": 10 * attempts}
    assert notices == ([110] if attempts else [])
    if attempts:
        assert book.day()["sources"] == {"job": 110 * attempts}
        assert book.day()["models"][0]["cached"] == 40 * attempts
        assert book.day()["cost"] == pytest.approx(0.00024 * attempts)


@pytest.mark.parametrize("adapter", ["anthropic", "gemini", "codex", "claude-code"])
@pytest.mark.parametrize("success", [True, False])
def test_native_provider_attempts_keep_reported_usage_when_the_answer_is_unusable(
        home, monkeypatch, adapter, success):
    import httpx

    from agent.runtime.llm import LLMResponseError

    def transport(*frames):
        body = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
        return httpx.MockTransport(lambda req: httpx.Response(200, content=body.encode()))

    if adapter == "anthropic":
        from agent.runtime.anthropic_provider import AnthropicProvider
        from test_anthropic_provider import config, finish, start, text
        frames = [start(input_tokens=100), *text(0, "partial"),
                  *finish("end_turn" if success else "max_tokens", output_tokens=10)]
        endpoint = AnthropicProvider(config(), transport=transport(*frames))
    elif adapter == "gemini":
        from agent.runtime.gemini_provider import GeminiProvider
        from test_gemini_provider import config
        frame = {"candidates": [{"content": {"role": "model", "parts": [{"text": "partial"}]},
                                  "finishReason": "STOP" if success else "MAX_TOKENS"}],
                 "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 7, "thoughtsTokenCount": 3}}
        endpoint = GeminiProvider(config(), transport=transport(frame))
    elif adapter == "codex":
        from unittest.mock import AsyncMock
        from agent.runtime import codex_provider
        from test_codex_provider import config, terminal
        frame = terminal()
        frame["response"]["usage"] = {"input_tokens": 100, "output_tokens": 10}
        if not success:
            frame.update(type="response.incomplete")
            frame["response"]["status"] = "incomplete"
        monkeypatch.setattr(codex_provider, "_request_credentials",
                            AsyncMock(return_value={"access_token": "fixture", "account_id": "fixture"}))
        endpoint = codex_provider.CodexProvider(config(max_retries=0), transport=transport(frame))
    else:
        from agent.runtime import claude_code_provider as cli
        endpoint = cli.ClaudeCodeProvider(LLMConfig(model="sonnet", provider="claude-code"))

        async def scripted_result(*args):
            reader = asyncio.StreamReader()
            reader.feed_data(json.dumps({
                "type": "result", "subtype": "success", "is_error": False, "result": "ok" if success else "",
                "usage": {"input_tokens": 100, "output_tokens": 10},
            }).encode() + b"\n")
            reader.feed_eof()
            async for event in endpoint._events(cli._Lines(reader)):
                yield event

        monkeypatch.setattr(endpoint, "_stream", scripted_result)

    book = ledger(home)
    install_usage_ledger(book)
    client = LLMClient(endpoint.config, provider=endpoint)
    with usage_context(source="channel", session="channel-session"):
        if success:
            answer = asyncio.run(client.chat([{"role": "user", "content": "hi"}]))
            assert answer["content"]
        else:
            with pytest.raises(LLMResponseError):
                asyncio.run(client.chat([{"role": "user", "content": "hi"}]))
    assert book.session("channel-session") == {"requests": 1, "prompt": 100, "completion": 10}


@pytest.mark.parametrize("adapter", ["openai", "gemini"])
@pytest.mark.parametrize("limited", [False, True])
@pytest.mark.parametrize("tail", ["split", "total", "zero", "total_only"])
def test_sparse_usage_trailers_are_merged_within_one_attempt(home, adapter, limited, tail):
    import httpx
    from types import SimpleNamespace as NS
    from agent.runtime.llm import LLMResponseError
    from test_llm_stream_semantics import chunk, provider

    settings(home, usage_budget={"daily_tokens": 100})
    book = ledger(home)
    install_usage_ledger(book)
    if adapter == "openai":
        first = chunk("answer", finish="length" if limited else "stop")
        first.usage = NS(prompt_tokens=100, prompt_tokens_details=NS(cached_tokens=40))
        if tail == "total_only":
            first.usage = None
        elif tail != "split":
            first.usage.completion_tokens = 10
        receipt = NS(total_tokens=110)
        if tail == "split":
            receipt.completion_tokens = 10
        if tail == "zero":
            receipt.prompt_cache_hit_tokens = receipt.completion_tokens = 0
            receipt.total_tokens = 100
        endpoint, _, _ = provider([first, NS(choices=[], usage=receipt)])
    else:
        from agent.runtime.gemini_provider import GeminiProvider
        from test_gemini_provider import config, sse
        initial = {"promptTokenCount": 100, "cachedContentTokenCount": 40, "candidatesTokenCount": 7}
        receipt = {"totalTokenCount": 110}
        if tail == "total_only":
            initial = {}
        elif tail == "split":
            receipt.update(thoughtsTokenCount=3)
        else:
            initial.update(thoughtsTokenCount=3)
        if tail == "zero":
            receipt.update(candidatesTokenCount=0, thoughtsTokenCount=0, cachedContentTokenCount=0, totalTokenCount=100)
        data = sse({"candidates": [{"content": {"role": "model", "parts": [{"text": "answer"}]},
                                    "finishReason": "MAX_TOKENS" if limited else "STOP"}], "usageMetadata": initial},
                   {"usageMetadata": receipt})
        endpoint = GeminiProvider(config(), transport=httpx.MockTransport(lambda _: httpx.Response(200, content=data)))
    client = LLMClient(endpoint.config, provider=endpoint)

    async def ask():
        return [event async for event in client.chat_stream([{"role": "user", "content": "hi"}])]

    if limited:
        with pytest.raises(LLMResponseError, match="response_truncated"):
            asyncio.run(ask())
    else:
        usage = asyncio.run(ask())[-1]["usage"]
        if tail == "total_only":
            assert "prompt_tokens" not in usage and "completion_tokens" not in usage
        else:
            assert usage["prompt_tokens"] == 100
            assert usage["completion_tokens"] == (0 if tail == "zero" else 10)
            assert usage["prompt_cache_hit_tokens"] == (0 if tail == "zero" else 40)
            assert usage["prompt_cache_miss_tokens"] == (100 if tail == "zero" else 60)
    day = book.day()
    if tail == "total_only":
        assert not day["models"] and day["tokens"] == 0
    else:
        assert day["models"][0]["requests"] == 1
        assert day["tokens"] == (100 if tail == "zero" else 110)
        assert day["models"][0]["cached"] == (0 if tail == "zero" else 40)
        assert day["over_budget"]


def test_split_usage_counters_do_not_carry_over_to_the_semantic_retry(home):
    from types import SimpleNamespace as NS
    from test_llm_stream_semantics import chunk, provider

    book = ledger(home)
    install_usage_ledger(book)
    first, second = chunk(finish="stop"), chunk("answer", finish="stop")
    first.usage = NS(prompt_tokens=100, prompt_cache_hit_tokens=70)
    second.usage = NS(completion_tokens=10, total_tokens=70)
    endpoint, _, _ = provider([first], [second])
    client = LLMClient(endpoint.config, provider=endpoint)

    async def ask():
        return [event async for event in client.chat_stream([{"role": "user", "content": "hi"}])]

    usage = asyncio.run(ask())[-1]["usage"]
    assert usage["prompt_tokens"] == 100 and usage["last_prompt_tokens"] == 0
    assert book.session("") == {"requests": 2, "prompt": 100, "completion": 10}


@pytest.mark.parametrize("outcome", [
    "closed", "assistant_only", "failed", "success", "answered_history", "history_no_usage_trailer",
    "history_closed", "history_assistant", "history_ack",
])
def test_claude_code_charges_each_request_once_including_partial_usage(home, monkeypatch, outcome):
    from agent.runtime import claude_code_provider as cli
    from agent.runtime.llm import LLMResponseError

    def lines(*frames):
        reader = asyncio.StreamReader()
        for frame in frames:
            reader.feed_data(json.dumps(frame).encode() + b"\n")
        reader.feed_eof()
        return cli._Lines(reader)

    history = "history" in outcome
    answered = history and outcome != "history_ack"

    async def scripted(self, *args):
        if history and self.replay:
            previous = {"input_tokens": 30, "output_tokens": 4}
            receipt = {"type": "result", "num_turns": int(answered), "is_error": False}
            frames = [{"type": "stream_event", "event": {"type": "message_start", "message": {
                "id": "old", "usage": {"input_tokens": 30}}}},
                {"type": "stream_event", "event": {"type": "message_delta", "usage": {"output_tokens": 4}}}]
            if outcome == "history_assistant":
                frames = [{"type": "assistant", "message": {"id": "old", "usage": previous, "content": []}}]
            elif outcome != "history_closed":
                if outcome == "answered_history":
                    receipt["usage"] = previous
                frames.append(receipt)
            await self._acknowledged(lines(*frames))
        await self._acknowledged(lines({"type": "result", "num_turns": 0, "is_error": False,
                                        "usage": {"input_tokens": 0, "output_tokens": 0}}))
        counts = {"input_tokens": 100, "output_tokens": 10}
        assistant = {"type": "assistant", "message": {"id": "m1", "usage": counts, "content": []}}
        frames = [{"type": "stream_event", "event": {"type": "message_start", "message": {
            "id": "m1", "usage": {"input_tokens": 100}}}},
            {"type": "stream_event", "event": {"type": "message_delta", "usage": {"output_tokens": 10}}}]
        if outcome == "assistant_only":
            frames = [assistant, assistant]
        elif outcome != "closed":
            frames += [assistant, {"type": "result", "subtype": "success", "is_error": outcome == "failed",
                                   "result": "done", "usage": counts}]
        async for event in self._events(lines(*frames)):
            yield event

    monkeypatch.setattr(cli.ClaudeCodeProvider, "replay", True)
    monkeypatch.setattr(cli.ClaudeCodeProvider, "_stream", scripted)
    book = ledger(home)
    install_usage_ledger(book)
    client = LLMClient(LLMConfig(model="sonnet", provider="claude-code", base_url=cli.BASE_URL))
    reply = client.chat([{"role": "user", "content": "hi"}])
    if outcome == "success" or history:
        assert asyncio.run(reply)["content"] == "done"
    else:
        with pytest.raises(LLMResponseError):
            asyncio.run(reply)
    expected = ({"requests": 2, "prompt": 130, "completion": 14} if answered
                else {"requests": 1, "prompt": 100, "completion": 10})
    assert book.session("") == expected
