"""Defensive normalization tests for session token-usage accumulation."""

import pytest

from agent.runtime import anthropic_wire, claude_code_provider, codex_wire
from agent.runtime.context import AgentContext


def _codex(raw: dict) -> dict:
    output = [{"type": "message", "content": [{"type": "output_text", "text": "Done."}]}]
    return codex_wire.completed_response({"status": "completed", "output": output, "usage": raw}, account="a", model="m")["usage"]


@pytest.mark.parametrize("reported, cache", [
    ({}, {}), ({"cached": None}, {}),
    ({"cached": 0}, {"prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 10_000}),
    ({"cached": 9_400}, {"prompt_cache_hit_tokens": 9_400, "prompt_cache_miss_tokens": 600})])
@pytest.mark.parametrize("read", [anthropic_wire.normalize_usage, claude_code_provider._usage, _codex],
                         ids=["anthropic", "claude-code", "codex"])
def test_a_cache_count_a_provider_does_not_report_stays_unknown(read, reported, cache):
    if read is _codex:
        raw = {"input_tokens": 10_000, "output_tokens": 5,
               **({"input_tokens_details": {"cached_tokens": reported["cached"]}} if reported else {})}
    else:
        raw = {"input_tokens": 10_000 - (reported.get("cached") or 0), "output_tokens": 5,
               **({"cache_read_input_tokens": reported["cached"]} if reported else {})}
    usage = read(raw)
    assert usage == {"prompt_tokens": 10_000, "completion_tokens": 5, "total_tokens": 10_005, **cache}
    context = AgentContext()
    context.add_usage(usage)  # the session's totals take it either way
    assert context.total_prompt_tokens == 10_000 and context.total_cache_hit_tokens == cache.get("prompt_cache_hit_tokens", 0)


def test_add_usage_accepts_null_and_string_fields():
    ctx = AgentContext()
    ctx.add_usage({
        "prompt_tokens": None,
        "completion_tokens": None,
        "prompt_cache_hit_tokens": None,
        "prompt_cache_miss_tokens": None,
    })
    ctx.add_usage({
        "prompt_tokens": "120",
        "completion_tokens": "8",
        "prompt_cache_hit_tokens": "96",
        "prompt_cache_miss_tokens": "24",
    })

    assert ctx.total_prompt_tokens == 120
    assert ctx.total_completion_tokens == 8
    assert ctx.total_cache_hit_tokens == 96
    assert ctx.total_cache_miss_tokens == 24
    assert ctx.last_prompt_tokens == 120


def test_add_usage_clamps_negative_and_invalid_values():
    ctx = AgentContext()
    ctx.add_usage({
        "prompt_tokens": -5,
        "completion_tokens": "not-a-number",
        "prompt_cache_hit_tokens": -2,
        "prompt_cache_miss_tokens": 7,
    })

    assert ctx.total_prompt_tokens == 0
    assert ctx.total_completion_tokens == 0
    assert ctx.total_cache_hit_tokens == 0
    assert ctx.total_cache_miss_tokens == 7
    assert ctx.last_prompt_tokens == 0
