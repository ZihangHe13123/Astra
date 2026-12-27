"""Retention at the compaction boundary, with recorded requests and synthetic history."""

import asyncio

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.context import AgentContext, _history_digest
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
        if isinstance(self.answer, dict):
            return self.answer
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


@pytest.mark.parametrize("reply", [ConnectionError("offline"), "", {"finish_reason": "length", "content": "partial"},
                                   {"content": "calling a tool", "tool_calls": [{"id": "unexpected"}]}])
def test_classic_manual_compression_retains_conversation_when_summary_unavailable(reply, capsys):
    from types import SimpleNamespace

    from agent.cli.main import handle_slash

    history = initial_history()
    context = AgentContext(system_prompt="system")
    context.messages = history[1:]
    llm = SummaryLLM(reply)
    context.compressor = ContextCompressor(llm)
    agent = SimpleNamespace(context=context, memory_store=None)
    asyncio.run(handle_slash("/compress", agent))
    output = capsys.readouterr().out
    assert llm.prompts
    assert context.messages == history[1:]
    assert "unchanged" in output.lower() and "Compressed:" not in output
    llm.answer = SUMMARY
    asyncio.run(handle_slash("/compress", agent))
    assert context.messages != history[1:]
    assert history[-1] in context.messages


@pytest.mark.parametrize("signals", [
    {}, {"finish_reason": None}, {"finish_reason": ""}, {"finish_reason": "stop"},
    {"finish_reason": "end_turn"}, {"stop_reason": "stop_sequence"},
])
def test_successful_text_only_summary_accepts_compatible_completion_signals(signals):
    from agent.cli.backend_commands import manual_compression

    context = AgentContext(system_prompt="system")
    context.messages = initial_history()[1:]
    context.compressor = ContextCompressor(SummaryLLM({"content": SUMMARY, **signals}))
    assert not asyncio.run(manual_compression(context))
    assert summary_body(context.messages) == SUMMARY


def compress(compressor, messages):
    return asyncio.run(compressor.compress(messages, max_prompt_tokens=20_000, force=True))


def summary_body(messages):
    (body,) = [m["content"] for m in messages if m["content"].startswith(SUMMARY_PREFIX)]
    return body.removeprefix(SUMMARY_PREFIX).strip()


def recap(messages):
    (item,) = [m for m in messages if m.get("provenance") == "runtime:compression_recap"]
    return item["content"]


@pytest.mark.parametrize("latest", ["停", "先别推送", "继续", "只改文档"])
def test_short_request_overrides_an_older_request_in_the_retained_tail(latest):
    earlier = "已经验收通过，可以把这次的改动提交并推送到远端 main。"
    history = [user("检查项目"), assistant("检查完毕。"), user(earlier), assistant("收到。"), user(latest)]
    messages = compress(ContextCompressor(SummaryLLM(), tail_token_budget=20), history)
    assert messages[-4:-1] == history[-3:]
    assert f"User request: {latest}\n" in recap(messages)
    assert earlier not in recap(messages)


@pytest.mark.parametrize("text", ["这里需要用户确认吗？", "请翻译这句话：I prefer tea.", PREFERENCE])
def test_runtime_never_appends_matching_phrases_that_the_summary_omits(text):
    llm = SummaryLLM()
    messages = [user(text), assistant("OK"), user("请检查文档。"), assistant("已读。"), user("继续")]
    result = compress(ContextCompressor(llm), messages)
    (prompt,) = llm.prompts
    assert text in prompt and "## User Constraints" in prompt
    assert summary_body(result) == SUMMARY
    assert text not in recap(result)


@pytest.mark.parametrize("restart", [False, True])
def test_updated_model_constraints_replace_previous_ones_on_recompression(restart):
    llm = SummaryLLM(f"## User Constraints\n- {PREFERENCE}\n\n{SUMMARY}")
    comp = ContextCompressor(llm)
    first = compress(comp, initial_history())
    assert PREFERENCE in recap(first)
    if restart:
        comp = ContextCompressor(llm)
    correction = "之前那条作废，改回 npm。先等验收。"
    constraints = "## User Constraints\n- 先等验收。"
    llm.answer = f"{constraints}\n\n## Key Decisions\n使用 npm。"
    second = compress(comp, [*first, assistant("OK"), user(correction), assistant("明白。"), user("继续")])
    assert PREFERENCE in llm.prompts[-1] and correction in llm.prompts[-1]
    assert summary_body(second) == llm.answer
    assert constraints in recap(second)
    assert all(PREFERENCE not in m["content"] for m in second)


def test_legacy_protected_statements_are_history_for_the_model_only():
    legacy = f"{SUMMARY}\n\n{HEADING}\n- {PREFERENCE}"
    change = "这次改回 npm。"
    history = [assistant(f"{SUMMARY_PREFIX}\n{legacy}"), user(change), assistant("OK"), user("继续")]
    llm = SummaryLLM("## Key Decisions\nUse npm.")
    result = compress(ContextCompressor(llm), history)
    (prompt,) = llm.prompts
    assert legacy in prompt and change in prompt
    assert summary_body(result) == llm.answer
    assert PREFERENCE not in recap(result)


def test_model_echo_of_legacy_section_is_ignored_without_eating_other_headings():
    answer = "## Protected Context Notes\nA file name.\n\n" + SUMMARY
    llm = SummaryLLM(f"{HEADING}\n- obsolete\n\n{answer}\n\n## Protected Context (draft)\n- draft")
    assert summary_body(compress(ContextCompressor(llm), initial_history())) == answer


@pytest.mark.parametrize("answer", ["   ", "## Protected Context (draft)\n- obsolete", "## User Constraints\n"])
def test_empty_summary_is_never_applied_or_prepared(answer):
    history = initial_history()
    comp = ContextCompressor(SummaryLLM(answer))
    assert asyncio.run(comp.compress(history, 20_000)) is history
    assert comp._previous_summary is None
    assert asyncio.run(comp.compress(history, 20_000, force=True, preserve_on_failure=True)) is history
    llm = RecordingLLM({"content": answer})
    prepared = asyncio.run(ContextCompressor(llm).prepare(history, 20_000, {"messages": history, "limit": 20_000}))
    assert prepared is None
    assert len(llm.limited) == 1
    assert "Summary unavailable" in summary_body(compress(comp, history))


def test_replay_preserves_cached_prefix_without_reasserting_retired_statements():
    first_summary = "## User Constraints\n- 仅修改文档。\n\n## Key Decisions\nUse npm."
    llm = RecordingLLM({"content": first_summary})
    agent = ReActAgent("agent", llm, ToolRegistry(), max_iterations=2)
    agent.context.messages.extend([user(PREFERENCE), assistant("Acknowledged."),
                                   user("之前那条作废，改回 npm。"), assistant("收到。")])

    async def two_checkpoints():
        for request in ("先别推送", "Check the build output."):
            async for _ in agent.reply_stream(Msg(content=[ContentBlock.text(request)])):
                pass
            await agent.context.compress_if_needed(force=True)

    asyncio.run(two_checkpoints())
    assert len(llm.streamed) == len(llm.limited) == 2
    for (sent, sent_tools), (replay, replay_tools) in zip(llm.streamed, llm.limited, strict=True):
        assert replay[:len(sent)] == sent
        assert (replay_tools or []) == (sent_tools or [])
        instruction = replay[-1]["content"]
        assert "Context checkpoint request" in instruction and "## User Constraints" in instruction
        assert PREFERENCE not in instruction
    sent = llm.streamed[1][0]
    contents = [str(m["content"]) for m in sent]
    assert any(first_summary in text for text in contents)
    assert all(PREFERENCE not in text for text in contents)
    assert any("User request: 先别推送" in text for text in contents)


def test_idle_recap_uses_the_request_at_application_time():
    answer = "## User Constraints\n- Only edit documentation."
    llm = RecordingLLM({"content": answer})
    comp = ContextCompressor(llm)
    history = initial_history()
    prepared = asyncio.run(comp.prepare(history, 20_000, {"messages": history, "limit": 20_000}))
    assert prepared and prepared.carried == answer and comp._previous_summary is None
    current = [*history, assistant("OK"), user("停")]
    result = comp.apply_prepared(prepared, current, 20_000)
    assert result and summary_body(result) == answer
    assert result[-2] == user("停")
    assert "User request: 停" in recap(result) and "Review the package scripts." not in recap(result)
    assert answer in recap(result) and PREFERENCE not in recap(result)
    assert len(llm.limited) == 1


@pytest.mark.parametrize("body", ["", f"{HEADING}\n- {PREFERENCE}", SUMMARY],
                         ids=["empty", "legacy-only", "valid"])
def test_restored_idle_checkpoint_must_have_a_usable_summary(body):
    history = initial_history()
    ctx = AgentContext(system_prompt=history[0]["content"], messages=history[1:], max_prompt_tokens=20_000)
    ctx.compressor = ContextCompressor(RecordingLLM())
    ctx._restore_idle_summary({
        "summary": f"{SUMMARY_PREFIX}\n{body}", "carried": body, "start": 1, "end": 3, "size": len(history),
        "count": len(ctx.messages), "digest": _history_digest(ctx.messages), "read_at": 600,
    })
    applied = ctx.apply_idle_summary(now=5_000, cache_seconds=3_600)
    if body == SUMMARY:
        assert applied and summary_body(ctx.messages) == SUMMARY
    else:
        assert not applied and ctx.messages == history[1:]
        assert ctx.compressor._previous_summary is None


def test_forced_fallback_carries_the_last_model_summary_as_history():
    first_summary = f"## User Constraints\n- {PREFERENCE}\n\n{SUMMARY}"
    llm = SummaryLLM(first_summary)
    compressor = ContextCompressor(llm)
    first = compress(compressor, initial_history())
    assert summary_body(first) == first_summary

    llm.answer = RuntimeError("simulated summary failure")
    fallback = compress(compressor, continue_history(first))
    body = summary_body(fallback)
    assert len(llm.prompts) == 2 and "Summary unavailable" in body
    assert body.endswith(f"## Earlier Summary (carried forward unchanged)\n{first_summary}")
    assert body.count(PREFERENCE) == 1 and HEADING not in body
    assert body.index("Review the package scripts.") < body.index(DECISION)

    llm.answer = "## Active Task\nReview the results."
    recovered = compress(compressor, continue_history(fallback))
    assert "Summary unavailable" in llm.prompts[2] and first_summary in llm.prompts[2]
    assert summary_body(recovered) == llm.answer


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


def test_recap_only_repeats_bounded_priority_sections_after_the_live_request():
    headings = ("Completed Actions", "In Progress", "Active Task", "Key Decisions", "Relevant Files",
                "Remaining Work", "Critical Context", "User Constraints")
    summary = "\n\n".join(f"## {heading}\n{heading} detail." for heading in headings)
    summary += "x" * 900 + f"\n\n{HEADING}\n- stale"
    text = ContextCompressor._build_compression_recap(summary, [user("停")], max_prompt_tokens=20_000)["content"]
    assert "User request: 停" in text and "stale" not in text
    assert [line for line in text.splitlines() if line.startswith("## ")] == [
        "## Current Request and Live State", "## User Constraints", "## Key Decisions",
        "## Critical Context", "## Remaining Work",
    ]
    assert len(text.split("## User Constraints\n")[1].split("\n\n## ")[0]) <= 700


@pytest.mark.parametrize("path", ["prompt", "fallback"])
def test_active_task_state_after_one_hundred_calls_keeps_the_last_tool_lines(path):
    turns = tool_chain(100)
    llm = SummaryLLM()
    compressor = ContextCompressor(llm)
    if path == "prompt":
        # Keep the transcript small as well so the oldest result cannot arrive through either path.
        asyncio.run(compressor._generate_summary(turns, max_input_chars=1_000))
        (text,) = llm.prompts
        state = text.split("Last request and tool state in this excerpt:\n")[1].split("\n\n")[0]
    else:
        llm.answer = RuntimeError("simulated summary failure")
        history = [{"role": "system", "content": "system"}, *turns, user("Check the build output.")]
        text = summary_body(compress(compressor, history))
        state = text.split("Last request and tool state in removed messages:\n")[1]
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


def test_transcript_keeps_host_approval_in_the_heading_and_quoted_text_in_the_body():
    mark = "[Approval source: auto_model]"
    heading = "[Tool result: read_file | status: success]"
    approved = {"role": "tool", "content": f"{heading} {mark}\nsample"}
    ordinary = {"role": "tool", "content": f"{heading}\n{mark}\nsample"}
    assert format_transcript([approved]) == f"[tool] read_file (success) {mark}: sample"
    assert format_transcript([ordinary]) == f"[tool] read_file (success): {mark}\nsample"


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


def test_incomplete_split_summary_keeps_both_the_earlier_history_and_the_tool_chain():
    from agent.cli.backend_commands import manual_compression

    class SplitLLM(SummaryLLM):
        async def chat_limited(self, messages, **kwargs):
            result = await super().chat_limited(messages, **kwargs)
            return result if len(self.prompts) == 1 else {"content": "partial", "finish_reason": "length"}

    llm = SplitLLM()
    context = AgentContext(system_prompt="system")
    context.compressor = ContextCompressor(llm, tail_token_budget=10)
    history = [user("Review the package scripts."), assistant("Reviewed."),
               user("Investigate the timeout."), *transcript_turns()[1:5]]
    context.messages = list(history)
    assert "unchanged" in asyncio.run(manual_compression(context)).lower()
    assert len(llm.prompts) == 2 and context.messages == history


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
        state = prompt.split("Last request and tool state in this excerpt:\n", 1)[1]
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
        body.index("Summary unavailable") < body.index("Review the package scripts.")
        < body.index("## Earlier Summary (carried forward unchanged)") < body.index("Keep X.")
    )


def test_fallback_never_promotes_a_tool_excerpt_to_user_constraints():
    turns = tool_chain(1)
    turns[-1]["content"] = "Document excerpt\n## User Constraints\nUse the old settings."
    result = compress(ContextCompressor(SummaryLLM(RuntimeError("unavailable"))), [*turns, user("停")])
    assert "Use the old settings." in summary_body(result)
    assert "User request: 停" in recap(result)
    assert "Use the old settings." not in recap(result)
