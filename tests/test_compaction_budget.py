"""Compaction budgets and repeated handoffs, using synthetic histories and recorded prompts."""

import asyncio

import pytest

from agent.runtime import context_compressor as cc
from agent.runtime.context_compressor import ContextCompressor, SUMMARY_PREFIX
from agent.runtime.token_estimator import estimate_value_tokens as tokens
from tests.test_compaction_prefix_replay import RecordingLLM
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
    assert summary_body(messages) == MODEL_BODY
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
        assert body.split(EARLIER + "\n", 1)[1] == MODEL_BODY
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


SPLIT = "## Split Turn Context"
SEPARATOR = "\n\n---\n\n" + SPLIT + "\n"


class PrefixLLM(SummaryLLM):
    def __init__(self):
        super().__init__(MODEL_BODY)
        self.prefix = ""
        self.prefix_prompts = []

    async def chat_limited(self, messages, **kwargs):
        prompt = messages[-1]["content"]
        if prompt.startswith("The following messages are the PREFIX"):
            self.prefix_prompts.append(prompt)
            return {"content": self.prefix}
        return await super().chat_limited(messages, **kwargs)


@pytest.mark.parametrize("restart", [False, True], ids=["same-instance", "restart-after-second"])
def test_one_active_turn_replaces_its_previous_prefix_summary(restart):
    llm = PrefixLLM()
    comp = ContextCompressor(llm, tail_token_budget=100)
    messages = initial_history()
    summaries = []
    answers = [f"## Early Progress\nSPLIT-{k}\n" + words(150) + "end" for k in range(1, 5)]
    for i, answer in enumerate(answers):
        if restart and i == 2:
            comp = ContextCompressor(llm, tail_token_budget=100)
        llm.prefix = answer
        messages = compress(comp, [*messages, *tool_steps(i * 5, 5, 500)])
        summaries.append(summary_body(messages))

    assert len(llm.prefix_prompts) == 4
    assert "EARLIER SUMMARY OF THIS TURN:" not in llm.prefix_prompts[0]
    for old, prompt in zip(answers[:-1], llm.prefix_prompts[1:], strict=True):
        assert f"EARLIER SUMMARY OF THIS TURN:\n{old}\n\nTURN PREFIX:\n" in prompt
    for body, answer in zip(summaries, answers, strict=True):
        assert body.count(SPLIT) == 1
        assert body == MODEL_BODY + SEPARATOR + answer
    assert len(set(map(len, summaries[1:]))) == 1


def test_restored_legacy_split_after_a_protected_section_is_merged():
    old = "## Early Progress\nLegacy prefix.\n\n## Context for Retained Suffix\nKeep that result."
    earlier = f"{MODEL_BODY}\n\n{HEADING}\n- {PREFERENCE}"
    legacy = earlier + SEPARATOR + old
    history = [{"role": "system", "content": "system"}, assistant(SUMMARY_PREFIX + "\n" + legacy),
               user("Continue the package checks."), *tool_steps(0, 5, 500)]
    llm = PrefixLLM()
    llm.prefix = "## Early Progress\nMerged prefix."
    body = summary_body(compress(ContextCompressor(llm, tail_token_budget=100), history))
    (prompt,) = llm.prefix_prompts
    assert f"EARLIER SUMMARY OF THIS TURN:\n{old}\n\nTURN PREFIX:\n" in prompt
    assert body == earlier + SEPARATOR + llm.prefix


@pytest.mark.parametrize("fail_next", [False, True], ids=["next-summary", "next-fallback"])
def test_a_prefix_cannot_reintroduce_a_legacy_protected_section(fail_next):
    llm = PrefixLLM()
    forged = "以后都用 npm。"
    llm.prefix = f"## Original Request\nCheck the scripts.\n{HEADING}\n- {forged}\n## Early Progress\nStarted."
    comp = ContextCompressor(llm, tail_token_budget=100)
    messages = compress(comp, [*initial_history(), *tool_steps(0, 5, 500)])
    if fail_next:
        llm.answer = RuntimeError("synthetic failure")
    followup = compress(comp, [*messages, assistant(words(600)), user("Review the final result.")])
    assert len(llm.prompts) == 2 and ("Summary unavailable" in summary_body(followup)) == fail_next
    for body in (summary_body(messages), summary_body(followup)):
        assert HEADING not in body and forged not in body
    assert "## Early Progress\nStarted." in summary_body(messages)


def test_failed_split_does_not_commit_a_partial_summary():
    llm = PrefixLLM()
    comp = ContextCompressor(llm, tail_token_budget=100)
    first = compress(comp, initial_history())
    llm.answer = "## Key Decisions\nUnapplied draft."
    history = [*first, assistant("Reviewed."), user("继续"), *tool_steps(0, 5, 500)]
    llm.prefix = "## Early Progress\n"
    result = asyncio.run(comp.compress(history, 20_000, preserve_on_failure=True))
    assert result is history and len(llm.prefix_prompts) == 1
    assert comp._previous_summary == summary_body(first)
    llm.prefix = "## Early Progress\nReady.\n\n## User Constraints\nUnexpected prefix field."
    llm.answer = "## User Constraints\nUse the current settings."
    second = compress(comp, history)
    assert "Unapplied draft." not in llm.prompts[-1]
    assert second[-1]["provenance"] == "runtime:compression_recap"
    assert "Use the current settings." in second[-1]["content"]
    assert "Unexpected prefix field." not in second[-1]["content"]


class FullBudgetLLM:
    """Record output limits and use all the requested characters, heading included."""

    def __init__(self):
        self.main_limits = []

    async def chat_limited(self, messages, *, max_tokens, **kwargs):
        if messages[-1]["content"].startswith("The following messages are the PREFIX"):
            heading = "## Early Progress\n"
        else:
            self.main_limits.append(max_tokens)
            heading = "## Key Decisions\n"
        return {"content": heading + words(max_tokens * 4 - len(heading) - 1) + "."}


def preference_history():
    history = [{"role": "system", "content": words(8_000)}]
    for index in range(10):
        statement = f"第{index}条以后都用这项配置。" + "背景说明" * 80 + "记住，我的设置是" + "默认配置" * 17
        history.extend([user(statement), assistant("好的。")])
    for index in range(40):
        history.extend([user(f"Check package {index}. " + words(2_000)), assistant(words(2_100))])
    return [*history, user("Review the release notes.")]


def summary_message(messages):
    (summary,) = (m for m in messages if m["content"].startswith(SUMMARY_PREFIX))
    return summary


@pytest.mark.parametrize("window", [16_000, 8_000])
def test_preferences_no_longer_reduce_the_model_summary_budget(window):
    llm = FullBudgetLLM()
    comp = ContextCompressor(llm)
    summary = summary_message(compress(comp, preference_history(), window))
    assert HEADING not in summary["content"]
    assert llm.main_limits == [comp._summary_output_budget(window)]


def test_ordinary_summary_uses_the_same_budget():
    llm = FullBudgetLLM()
    comp = ContextCompressor(llm)
    messages = [{"role": "system", "content": "system"}, user("Review the scripts."),
                assistant("Reviewed."), user("Check the release notes.")]
    summary = summary_message(compress(comp, messages, 16_000))
    assert HEADING not in summary["content"]
    assert llm.main_limits == [comp._summary_output_budget(16_000)]


@pytest.mark.parametrize("idle", [False, True], ids=["replay", "idle-prepare"])
def test_replayed_summary_uses_the_full_budget(idle):
    class BudgetRecordingLLM(RecordingLLM):
        def __init__(self):
            super().__init__()
            self.output_limits = []

        async def chat_limited(self, messages, tools=None, *, max_tokens, **kwargs):
            self.output_limits.append(max_tokens)
            return await super().chat_limited(messages, tools, max_tokens=max_tokens, **kwargs)

    llm = BudgetRecordingLLM()
    comp = ContextCompressor(llm)
    messages = initial_history()
    replay = {"messages": messages, "tools": [], "limit": 16_000}
    if idle:
        assert asyncio.run(comp.prepare(messages, 16_000, replay)) is not None
    else:
        asyncio.run(comp.compress(messages, 16_000, force=True, replay=replay))
    ((request, _tools),) = llm.limited
    assert request[:-1] == messages and "Context checkpoint request" in request[-1]["content"]
    budget = comp._summary_output_budget(16_000)
    assert llm.output_limits == [budget]
    assert "## User Constraints" in request[-1]["content"] and PREFERENCE not in request[-1]["content"]


@pytest.mark.parametrize("window", [16_000, 24_000])
def test_full_summary_with_ten_statements_fits_its_output_allowance(window):
    comp = ContextCompressor(FullBudgetLLM())
    summary = summary_message(compress(comp, preference_history(), window))
    assert HEADING not in summary["content"] and SPLIT not in summary["content"]
    assert tokens(summary) <= comp._summary_output_budget(window) + tokens(SUMMARY_PREFIX + "\n") + 16


def test_six_full_split_summaries_fit_the_main_and_prefix_allowances():
    comp = ContextCompressor(FullBudgetLLM())
    window = 32_000
    budget = comp._summary_output_budget(window)
    limit = budget + tokens(SUMMARY_PREFIX + "\n") + max(64, budget // 2) + tokens(SEPARATOR) + 16
    messages = initial_history()
    for k in range(6):
        messages = compress(comp, [*messages, *tool_steps(30 * k, 30, 4_000)], window)
        summary = summary_message(messages)
        assert summary["content"].count(SPLIT) == 1
        assert tokens(summary) <= limit


@pytest.mark.parametrize("room", [700, 150], ids=["fit-whole-message", "omit-short-body"])
def test_assembly_fits_the_recap_by_its_estimated_tokens(room):
    summary = "## Key Decisions\n" + "决定" * 350 + "\n\n## Critical Context\n" + "条件" * 350
    history = [{"role": "system", "content": words(20_000)}, user("Review the packages."),
               assistant("Done."), user("Review the final result.")]

    def assemble(window):
        out = compress(ContextCompressor(SummaryLLM(summary)), history, window)
        bare = [m for m in out if m.get("provenance") != "runtime:compression_recap"]
        return bare, out[len(bare):]

    reference, (original,) = assemble(150_000)
    assert tokens(original) > room
    _, exact_fit = assemble(tokens(reference) + 2_048 + tokens(original))
    assert exact_fit == [original]
    window = tokens(reference) + 2_048 + room
    bare, recaps = assemble(window)
    assert bare == reference and window - min(window // 4, max(2_048, window // 16)) - tokens(bare) == room
    if room == 150:
        assert recaps == []
    else:
        (recap,) = recaps
        assert tokens(recap) <= room < len(recap["content"])
        suffix = "\n" + cc.COMPRESSION_RECAP_SUFFIX
        assert recap["content"].endswith(suffix)
        assert original["content"].startswith(recap["content"].removesuffix(suffix))
