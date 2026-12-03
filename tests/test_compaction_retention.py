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
    assert body.index("Active task state:") < body.index(DECISION) < body.index(HEADING)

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


def transcript_turns():
    def ending(fill, size, tail):
        return fill * (size - len(tail)) + tail

    error = ReActAgent._tool_result_context({
        "name": "shell", "error": "test failed", "code": "E_TEST", "retryable": True,
        "recovery_hint": "Check the final assertion.",
        "tool_output": ending("e", 3_000, "FINAL-LINE-MARKER"),
    })
    success = ReActAgent._tool_result_context({
        "name": "shell", "tool_output": ending("s", 2_000, "SUCCESS-TAIL-MARKER"),
    })
    return [
        user(ending("u", 2_000, "最后，哪个测试超时了？")),
        {"role": "assistant", "content": "先跑超时相关的测试", "reasoning_content": "private reasoning",
         "tool_calls": [{"id": "first", "function": {"name": "shell", "arguments": {"command": "pytest -k timeout"}}}]},
        {"role": "tool", "tool_call_id": "first", "content": error},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "second", "function": {"name": "shell", "arguments": '{ "command": "pytest -q" }'}},
        ]},
        {"role": "tool", "tool_call_id": "second", "content": success},
        assistant(ending("a", 1_500, "结论：重跑后测试通过。")),
    ]


def format_transcript(turns):
    return ContextCompressor(SummaryLLM())._format_turns_for_summary(turns)


def test_transcript_keeps_the_assistant_body_before_the_call_and_arguments():
    turns = transcript_turns()
    assert format_transcript([turns[1], turns[3]]).splitlines() == [
        "[assistant] 先跑超时相关的测试",
        '[assistant] called: shell {"command":"pytest -k timeout"}',
        '[assistant] called: shell {"command":"pytest -q"}',
    ]


def test_transcript_keeps_the_error_tail_and_recovery_fields():
    text = format_transcript([transcript_turns()[2]])
    assert text.startswith("[tool] shell (error): ")
    assert "FINAL-LINE-MARKER\nError code: E_TEST\nRetryable: yes\nRecovery: Check the final assertion." in text


def test_transcript_bounds_success_output_and_keeps_its_tail():
    text = format_transcript([transcript_turns()[4]])
    assert "SUCCESS-TAIL-MARKER" in text and " chars omitted …] " in text
    assert text.startswith("[tool] shell (success): ") and len(text) <= 480


def test_transcript_keeps_the_question_at_the_end_of_a_long_user_message():
    text = format_transcript([transcript_turns()[0]])
    assert text.endswith("最后，哪个测试超时了？") and " [… 1200 chars omitted …] " in text


def test_transcript_keeps_the_conclusion_at_the_end_of_a_long_assistant_message():
    text = format_transcript([transcript_turns()[-1]])
    assert text.endswith("结论：重跑后测试通过。") and " [… 900 chars omitted …] " in text


def test_transcript_formats_each_call_and_bounds_legacy_results():
    turns = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"name": "lookup", "arguments": ' [ "中文", 2 ] '},
            {"function": {"arguments": "raw\n  " + "x" * 320}},
        ]},
        {"role": "tool", "tool_name": "old_tool", "tool_call_id": "legacy-id", "content": "y" * 480 + "TAIL"},
        {"role": "tool", "content": "[Tool result: shell | status: failed]\n" + "z" * 1_100},
    ]
    assert format_transcript(turns).splitlines() == [
        '[assistant] called: lookup ["中文",2]',
        "[assistant] called: ? raw " + "x" * 296 + "…",
        "[tool] old_tool: " + "y" * 200 + " [… 84 chars omitted …] " + "y" * 196 + "TAIL",
        "[tool] shell (failed): " + "z" * 1_100,
    ]


def test_split_turn_prefix_summary_receives_the_early_call_arguments_and_error_tail():
    llm = SummaryLLM()
    compressor = ContextCompressor(llm, tail_token_budget=10)
    turns = transcript_turns()
    messages = [
        {"role": "system", "content": "system"}, user("Review the package scripts."), assistant("Reviewed."),
        user("Investigate the timeout."), *turns[1:5],
    ]
    compressed = compress(compressor, messages)
    assert len(llm.prompts) == 2
    assert "## Split Turn Context" in summary_body(compressed)
    prefix = llm.prompts[1].split("TURN PREFIX:\n")[1]
    assert 'called: shell {"command":"pytest -k timeout"}' in prefix
    assert "FINAL-LINE-MARKER" in prefix and "SUCCESS-TAIL-MARKER" not in prefix
    assert next(m for m in compressed if m.get("tool_call_id") == "second") == turns[4]


@pytest.mark.parametrize("destination", ["recap", "summary-prompt"])
def test_multiline_request_stays_on_one_line_after_thirty_tool_calls(destination):
    turns = tool_chain(30)
    turns[0] = user("帮我做三件事：\n1. 把 A 模块的超时改成 30 秒\n2. 给 B 加重试\n3. 跑一遍全部测试")
    expected = "User request: 帮我做三件事： 1. 把 A 模块的超时改成 30 秒 2. 给 B 加重试 3. 跑一遍全部测试"
    llm = SummaryLLM()
    compressor = ContextCompressor(llm)
    if destination == "recap":
        recap = compressor._build_compression_recap(SUMMARY, turns, max_prompt_tokens=20_000)
        state = recap["content"].split("## Current Request and Live State\n", 1)[1].split("\n\n## ", 1)[0]
        assert_bounded_state(state, turns, 1_000)
    else:
        asyncio.run(compressor._generate_summary(turns))
        (prompt,) = llm.prompts
        block = prompt.split("## MUST PRESERVE — Active Task State\n", 1)[1]
        state = block.split("details preserved:\n", 1)[1]
    assert state.splitlines()[0] == expected


def test_request_whitespace_is_collapsed_before_the_300_character_cut():
    prefix = "A" * 295
    turns = [user(prefix + "\n\t    BCDEF")]
    assert ContextCompressor._extract_active_task_state(turns) == "User request: " + prefix + " BCDE"


def test_fallback_recap_keeps_the_earlier_critical_context_separate_from_the_active_task():
    llm = SummaryLLM("## Key Decisions\nKeep X.\n\n## Critical Context\nport 8081")
    compressor = ContextCompressor(llm)
    first = compress(compressor, initial_history())
    llm.answer = RuntimeError("simulated summary failure")
    fallback = compress(compressor, continue_history(first))

    (recap,) = [m["content"] for m in fallback if m.get("provenance") == "runtime:compression_recap"]
    critical = recap.removesuffix("\n[END COMPRESSION RECAP]").split("## Critical Context\n", 1)[1]
    assert critical.split("\n\n## ", 1)[0] == "port 8081"
    body = summary_body(fallback)
    assert (
        body.index("Summary unavailable") < body.index("Active task state:")
        < body.index("## Earlier Summary (carried forward unchanged)") < body.index("Keep X.") < body.index(HEADING)
    )
