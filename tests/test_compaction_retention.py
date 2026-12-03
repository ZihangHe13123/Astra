"""Retention at the compaction boundary, with recorded requests and synthetic history."""

import asyncio

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.context_compressor import ContextCompressor, SUMMARY_PREFIX
from agent.runtime.react import ReActAgent
from agent.runtime.tools.registry import ToolRegistry
from tests.test_compaction_prefix_replay import RecordingLLM


HEADING = "## Protected Context (verbatim — do not paraphrase)"
PREFERENCE = "以后都用 pnpm，不要用 npm。"
DECISION = "Keep the authority boundary unchanged."
SUMMARY = f"## Key Decisions\n{DECISION}"


class SummaryLLM:
    def __init__(self, answer=SUMMARY):
        self.answer = answer
        self.prompts = []

    async def chat_limited(self, messages, **kwargs):
        self.prompts.append(messages[-1]["content"])
        if isinstance(self.answer, Exception):
            raise self.answer
        return {"content": self.answer}


def user(text):
    return {"role": "user", "content": text}


def assistant(text):
    return {"role": "assistant", "content": text}


def initial_history():
    return [
        {"role": "system", "content": "system"}, user(PREFERENCE),
        assistant("Acknowledged."), user("Review the package scripts."),
    ]


def continue_history(messages):
    return [*messages, assistant("Reviewed the package scripts."), user("Check the build output.")]


def compress(compressor, messages):
    return asyncio.run(compressor.compress(messages, max_prompt_tokens=20_000, force=True))


def summary_body(messages):
    (body,) = [m["content"] for m in messages if m["content"].startswith(SUMMARY_PREFIX)]
    return body.removeprefix(SUMMARY_PREFIX).strip()


def test_latest_ten_statements_include_the_final_correction_in_time_order():
    statements = [f"第{i}条：这里应该用方案{i}，别再用旧的" for i in range(12)]
    correction = "不是，是用方案 Z（最终决定）"
    items = ContextCompressor._extract_protected_content([user(s) for s in [*statements, correction]])
    assert items == [*statements[3:], correction]


@pytest.mark.parametrize(("text", "expected"), [
    ("背景" * 160 + PREFERENCE, [PREFERENCE]),
    ("以后都用 pnpm。" + "背景" * 200 + "记住，我的端口是 8081。", ["以后都用 pnpm。", " … ", "记住，我的端口是 8081。"]),
    ("我喜欢简洁的界面\n以后都用这个", ["我喜欢简洁的界面 以后都用这个"]),
], ids=["late-match", "distant-matches", "multiline"])
def test_snippet_keeps_the_matched_statements(text, expected):
    (item,) = ContextCompressor._extract_protected_content([user(text)])
    for phrase in expected:
        assert phrase in item
    assert len(item) <= 200 and "\n" not in item


def test_an_omitted_preference_survives_another_compression_and_a_restart():
    llm = SummaryLLM()
    compressor = ContextCompressor(llm)
    first = compress(compressor, initial_history())
    assert f"- {PREFERENCE}" in summary_body(first).split(HEADING)[1]

    history = continue_history(first)
    second = compress(compressor, history)
    assert summary_body(second).endswith(f"\n- {PREFERENCE}")
    prompt = llm.prompts[1]
    previous = prompt.split("PREVIOUS SUMMARY:\n")[1].split("NEW TURNS TO INCORPORATE:")[0]
    assert DECISION in previous and HEADING not in previous
    assert PREFERENCE in prompt.split("## MUST PRESERVE VERBATIM")[1]

    restarted = SummaryLLM()
    assert compress(ContextCompressor(restarted), history) == second
    assert restarted.prompts == [prompt]


def test_the_runtime_replaces_model_written_protected_sections():
    llm = SummaryLLM(f"{HEADING}\n- 随便写的条目\n\n{SUMMARY}\n\n## Protected Context (draft)\n- 草稿")
    body = summary_body(compress(ContextCompressor(llm), initial_history()))
    assert body.count(HEADING) == 1
    assert body == (
        f"{SUMMARY}\n\n{HEADING}\n"
        f"User statements, oldest first; a later one overrides an earlier one.\n- {PREFERENCE}"
    )


def test_only_the_last_exact_legacy_section_is_carried_and_newer_duplicates_win():
    shared = "I prefer " + "a" * 75
    earlier = f"{shared} with the old setting."
    newer = f"{shared.upper()} with the new setting."
    kept = [f"以后都用第{i}个配置。" for i in range(9)]
    legacy = (
        f"{HEADING}\n- obsolete\n\n## Critical Context\ncontext\n\n"
        f"{HEADING}   \n- {earlier}\n" + "\n".join(f"- {item}" for item in kept)
        + "\n## Protected Context (draft)\n- draft"
    )
    messages = [
        {"role": "system", "content": "system"}, assistant(f"{SUMMARY_PREFIX}\n{legacy}"),
        user(newer), assistant("Acknowledged."), user("Check the build output."),
    ]
    llm = SummaryLLM()
    body = summary_body(compress(ContextCompressor(llm), messages))
    assert body.split(HEADING)[1].splitlines()[2:] == [f"- {item}" for item in [*kept, newer]]
    previous = llm.prompts[0].split("PREVIOUS SUMMARY:\n")[1].split("NEW TURNS TO INCORPORATE:")[0]
    assert previous.strip() == "## Critical Context\ncontext"


def test_second_replay_instruction_carries_the_preference():
    llm = RecordingLLM()
    agent = ReActAgent("agent", llm, ToolRegistry(), max_iterations=2)
    agent.context.messages.extend([user(PREFERENCE), assistant("Acknowledged.")])

    async def two_checkpoints():
        for request in ("Review the package scripts.", "Check the build output."):
            async for _ in agent.reply_stream(Msg(content=[ContentBlock.text(request)])):
                pass
            await agent.context.compress_if_needed(force=True)

    asyncio.run(two_checkpoints())
    assert len(llm.streamed) == len(llm.limited) == 2
    for (sent, sent_tools), (replay, replay_tools) in zip(llm.streamed, llm.limited, strict=True):
        assert replay[:len(sent)] == sent
        assert (replay_tools or []) == (sent_tools or [])
        assert "Context checkpoint request" in replay[-1]["content"]
    assert PREFERENCE in llm.limited[1][0][-1]["content"]


def test_forced_fallback_carries_the_earlier_summary_and_protects_the_next_round():
    llm = SummaryLLM()
    compressor = ContextCompressor(llm)
    first = compress(compressor, initial_history())
    assert DECISION in summary_body(first) and PREFERENCE in summary_body(first)

    llm.answer = RuntimeError("simulated summary failure")
    fallback = compress(compressor, continue_history(first))
    body = summary_body(fallback)
    assert len(llm.prompts) == 2 and "Summary unavailable" in body
    assert f"## Earlier Summary (carried forward unchanged)\n{SUMMARY}" in body
    assert body.count(HEADING) == 1 and body.endswith(f"- {PREFERENCE}")
    assert body.index(DECISION) < body.index("Active task state:") < body.index(HEADING)

    llm.answer = "## Active Task\nReview the results."
    recovered = compress(compressor, continue_history(fallback))
    assert "Summary unavailable" in llm.prompts[2] and DECISION in llm.prompts[2]
    assert summary_body(recovered).split(HEADING)[1].endswith(f"- {PREFERENCE}")


def tool_chain(count):
    turns = [user("Review all package checks.")]
    for index in range(count):
        call_id = f"call-{index}"
        turns.extend([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": call_id, "function": {"name": "check", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": call_id, "name": "check",
             "content": f"result-{index:03d} " + "x" * 180},
        ])
    return turns


def assert_bounded_state(state, turns, limit):
    original = ContextCompressor._extract_active_task_state(turns).splitlines()
    first, omitted_line, *suffix = state.splitlines()
    assert first == original[0]
    assert suffix and suffix == original[-len(suffix):]
    omitted = len(original) - 1 - len(suffix)
    assert omitted > 0 and omitted_line == f"  [… {omitted} earlier tool line(s) omitted here]"
    assert len(state) <= limit


def test_recap_keeps_decisions_context_and_remaining_work_after_thirty_calls():
    headings = ["Completed Actions", "In Progress", "Key Decisions", "Relevant Files", "Remaining Work",
                "Critical Context"]
    summary = "\n\n".join(f"## {heading}\n{heading} detail. " + "x" * 700 for heading in headings)
    turns = tool_chain(30)
    recap = ContextCompressor._build_compression_recap(summary, turns, max_prompt_tokens=20_000)["content"]
    live = recap.split("## Current Request and Live State\n")[1].split("\n\n## ")[0]
    assert_bounded_state(live, turns, 1_000)
    assert "result-029" in live
    assert len(recap) <= 3_500
    sections = [recap.index(f"## {heading}\n{heading} detail.") for heading in
                ("Key Decisions", "Critical Context", "Remaining Work")]
    assert sections == sorted(sections)


def test_recap_uses_the_newest_whole_statements_in_time_order():
    items = [f"Statement {i}: " + "p" * 140 for i in range(10)]
    headings = ("Key Decisions", "Critical Context", "Remaining Work", "In Progress", "Completed Actions",
                "Relevant Files")
    summary = "\n\n".join(f"## {heading}\n{heading} detail." for heading in headings)
    summary += f"\n\n{HEADING}\n" + "\n".join(f"- {item}" for item in items)
    recap = ContextCompressor._build_compression_recap(summary, [user("Review all package checks.")],
                                                       max_prompt_tokens=20_000)["content"]
    label = "## User Statements (verbatim)\n"
    assert label in recap
    statements = recap.split(label)[1].split("\n\n## ")[0]
    assert len(statements) <= 700
    assert statements.splitlines() == [f"- {item}" for item in items[-4:]]
    assert [line for line in recap.splitlines() if line.startswith("## ")] == [
        "## Current Request and Live State", label.rstrip(), "## Key Decisions", "## Critical Context",
        "## Remaining Work", "## Earlier In Progress", "## Earlier Completed Actions", "## Relevant Files",
    ]


@pytest.mark.parametrize("path", ["prompt", "fallback"])
def test_active_task_state_after_one_hundred_calls_keeps_the_last_tool_lines(path):
    turns = tool_chain(100)
    llm = SummaryLLM()
    compressor = ContextCompressor(llm)
    if path == "prompt":
        # Keep the transcript small as well so the oldest result cannot arrive through either path.
        asyncio.run(compressor._generate_summary(turns, max_input_chars=1_000))
        (text,) = llm.prompts
        state = text.split("details preserved:\n")[1].split("\n\n")[0]
    else:
        llm.answer = RuntimeError("simulated summary failure")
        history = [{"role": "system", "content": "system"}, *turns, user("Check the build output.")]
        text = summary_body(compress(compressor, history))
        state = text.split("Active task state:\n")[1]
    assert_bounded_state(state, turns, 2_000)
    assert "result-099" in text and "result-000" not in text
