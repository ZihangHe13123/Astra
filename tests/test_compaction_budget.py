"""Compaction budgets and repeated handoffs, using synthetic histories and recorded prompts."""

import asyncio

import pytest

from agent.runtime import context_compressor as cc
from agent.runtime.context_compressor import ContextCompressor, SUMMARY_PREFIX
from tests.test_compaction_retention import (
    HEADING, PREFERENCE, SummaryLLM, assistant, initial_history, summary_body, user,
)


EARLIER = "## Earlier Summary (carried forward unchanged)"
MODEL_BODY = "## Key Decisions\nKeep the S0 marker.\n\n## Critical Context\n  First line.\nSecond line."


def words(size):
    return ("word " * (size // 5 + 1))[:size]


def tool_steps(start, count, size):
    messages = []
    for index in range(start, start + count):
        call_id = f"call-{index}"
        messages.extend([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": "check", "arguments": "{}"}},
            ]},
            {"role": "tool", "name": "check", "tool_call_id": call_id, "content": f"result-{index} " + words(size)},
        ])
    return messages


def compress(compressor, messages, window=150_000):
    return asyncio.run(compressor.compress(messages, max_prompt_tokens=window, force=True))


def fallback_input(messages, round_number):
    return [*messages, user(f"Request-{round_number}: inspect this batch of logs."),
            *tool_steps(round_number * 30, 30, 200), user("Continue reviewing the logs.")]


def test_repeated_fallbacks_carry_the_model_summary_and_only_the_latest_task_state():
    llm = SummaryLLM(MODEL_BODY)
    comp = ContextCompressor(llm)
    messages = compress(comp, initial_history())
    protected = cc._protected_section([PREFERENCE])
    assert summary_body(messages) == MODEL_BODY + "\n\n" + protected
    llm.answer = RuntimeError("synthetic failure")
    sizes = []
    for k in range(1, 6):
        source = fallback_input(messages, k)
        messages = compress(comp, source)
        if k == 3:
            restored = ContextCompressor(llm)
            assert compress(restored, source) == messages
            comp = restored
        body = summary_body(messages)
        assert body.count(EARLIER) == 1
        assert body.split(EARLIER + "\n", 1)[1] == MODEL_BODY + "\n\n" + protected
        assert f"Request-{k}:" in body and f"Request-{k - 1}:" not in body
        sizes.append(len(body))
    assert max(sizes[1:]) <= sizes[0] + 100


def test_two_failures_without_a_model_summary_do_not_promote_the_first_fallback():
    llm = SummaryLLM(RuntimeError("synthetic failure"))
    comp = ContextCompressor(llm)
    first = compress(comp, fallback_input([{"role": "system", "content": "system"}], 1))
    assert "Request-1:" in summary_body(first)
    second = summary_body(compress(comp, fallback_input(first, 2)))
    assert "Summary unavailable" in second and "Request-2:" in second
    assert EARLIER not in second and "Request-1:" not in second
