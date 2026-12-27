"""Preserve a turn's actual initiating request without granting it the person's authority."""
import asyncio

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.context_compressor import ContextCompressor, SUMMARY_PREFIX
from agent.runtime.learning_evidence import evidence_messages
from tests.test_compaction_retention import SummaryLLM, assistant, compress, recap, user
from tests.test_long_turn_compaction import PageReader, Reading


@pytest.mark.parametrize("source,metadata", [
    ("goal_continuation", {"goal_round": True}),
    ("command_workflow", {"source": "command_workflow", "display_command": "/handoff"}),
    ("peer_message", {"source": "peer_message"}),
    ("session_wakeup", {"source": "session_wakeup"}),
    ("background_completion", {"source": "background_completion"}),
    ("user", {}),
])
def test_active_request_survives_real_long_turn_and_is_never_replaced_by_old_question(source, metadata):
    model = PageReader(14)
    run = Reading(model)
    context = run.agent.context
    context.add_user("Earlier question A")
    context.add_assistant("Finished A.")
    text = "[通知 负责人]: 请继续任务 B" if source == "user" else "Current task B, read all the pages."

    async def scenario():
        msg = Msg(content=[ContentBlock.text(text)], metadata=dict(metadata))
        return [event async for event in run.agent.reply_stream(msg) if event["type"] == "error"]

    assert not asyncio.run(scenario())
    assert run.compactions and all(e["status"] == "completed" for e in run.compactions)
    assert model.read == 14
    messages = context.messages
    pos = next(i for i, msg in enumerate(messages) if str(msg["content"]).startswith(SUMMARY_PREFIX))
    request = messages[pos+1]
    assert request["content"] == text
    assert request["provenance"] == source
    assert context._provider_message(request) in model.sent[-1]
    assert all("provenance" not in msg for msg in model.sent[-1])
    state = recap(messages)
    assert text in state and "Earlier question A" not in state
    if source == "user":
        assert evidence_messages([request]) == [request]
    else:
        assert not evidence_messages([request])
        assert f"User request: {text}" not in state
        assert source in state


@pytest.mark.parametrize("extra", ["tool_image", "delegate", "notification", "user_steering",
                                   "user_question_answer", "background_run", "wakeup_notification"])
def test_in_turn_observations_do_not_take_over_a_peer_request(extra):
    task = {**user("Keep the peer task"), "provenance": "peer_message"}
    other = {**user("Later detail"), "provenance": extra}
    raw = [user("Earlier request"), assistant("OK"), task, assistant("started"), other, assistant("progress")]
    for response in ("Summary text", TimeoutError()):
        result = compress(ContextCompressor(SummaryLLM(response), tail_token_budget=1), raw)
        assert task in result
        assert "Keep the peer task" in recap(result)
        assert "Earlier request" not in recap(result)
        assert "User request: Later detail" not in recap(result)


def test_legacy_notification_fallback_does_not_capture_arbitrary_user_text():
    older = user("Earlier question A")
    plain = user("[通知 大家开会] 是什么语气？")
    assert "大家开会" in ContextCompressor._extract_active_task_state([older, plain])
    legacy = user("[通知 system]: background event")
    assert "Earlier question A" in ContextCompressor._extract_active_task_state([older, legacy])
    explicit = {**legacy, "provenance": "user"}
    assert "background event" in ContextCompressor._extract_active_task_state([older, explicit])


@pytest.mark.parametrize("source", ["tool_image", "user_steering", "user_question_answer", "background_run"])
def test_replay_does_not_drop_active_tool_evidence_before_an_in_turn_message(source):
    from agent.runtime.deterministic_compact import drop_completed_steps
    from agent.runtime.micro_compact import micro_compact_tool_results
    from tests.test_micro_compact import _chain

    active = {**user("Investigate the results"), "provenance": "command_workflow"}
    messages = [user("Old request"), assistant("done"), active,
                *_chain("first", "read_file", "x" * 2000),
                *_chain("second", "read_file", "y" * 2000),
                {**user("Observation"), "provenance": source}]
    assert drop_completed_steps(messages, keep_recent=0)[0] == messages
    assert micro_compact_tool_results(messages, char_budget=500, keep_recent=1, clear_batch=1)[0] == messages
