"""Mixed desktop frames must keep their order and individual completion semantics."""

import json

from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from agent.cli.backend_protocol import reject_regenerating_input
from agent.ui.submissions import Submissions


def test_mixed_frames_keep_reply_order_and_leave_the_backend_usable(tmp_path):
    proc, _, seen, wait = _start_question_protocol_backend(
        tmp_path, 9, "mixed-frames", workdir=tmp_path,
        env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_GUI_DISABLE_APPSHOT": "1"},
    )
    try:
        wait(lambda event: event["type"] == "gui_ready")
        start = len(seen)
        frames = [
            None,
            {"type": "unknown"},
            {"type": "command", "cmd": 7},
            {"type": "user_question_response", "request_id": "late-answer", "answers": []},
            {"type": "user_question_editing", "request_id": "late-answer", "editing": "true"},
            {"type": "user_question_cancel", "request_id": "late-dismiss"},
            {"type": "restart_ack", "request_id": "stale-restart"},
            {"type": "message", "text": False},
            {"type": "submission_status", "submission_id": "never-submitted"},
            {"type": "command", "cmd": "/budget"},
        ]
        proc.stdin.write("\nnot json\n" + "".join(json.dumps(frame) + "\n" for frame in frames))
        proc.stdin.flush()
        wait(lambda event: event["type"] == "tool_result" and event.get("name") == "budget")
        wait(lambda event: event["type"] == "done")
        replies = [event for event in seen[start:] if event["type"] in {
            "error", "done", "user_question_response_rejected", "submission_status", "tool_result",
        }]
        assert [event["type"] for event in replies] == [
            "error", "done", "error", "done", "user_question_response_rejected",
            "user_question_response_rejected", "error", "done", "submission_status", "tool_result", "done",
        ]
        assert [event["message"] for event in replies if event["type"] == "error"] == [
            "Invalid backend event: expected a JSON object.",
            "Invalid command event: expected a string field 'cmd'.",
            "Invalid message event: expected a string field 'text'.",
        ]
        rejected = [event for event in replies if event["type"] == "user_question_response_rejected"]
        assert [(event["request_id"], event["retryable"]) for event in rejected] == [
            ("late-answer", False), ("late-dismiss", False),
        ]
        assert (replies[-3]["submission_id"], replies[-3]["status"]) == ("never-submitted", "unknown")
    finally:
        _stop_protocol_backend(proc)


def test_unknown_slash_command_is_answered_and_the_backend_stays_usable(tmp_path):
    proc, _, seen, wait = _start_question_protocol_backend(
        tmp_path, 9, "unknown-command", workdir=tmp_path,
        env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_GUI_DISABLE_APPSHOT": "1"},
    )
    try:
        wait(lambda event: event["type"] == "gui_ready")
        start = len(seen)
        for command in ("/definitely-not-a-command", "/budget"):
            proc.stdin.write(json.dumps({"type": "command", "cmd": command}) + "\n")
        proc.stdin.flush()
        wait(lambda event: event["type"] == "tool_result" and event.get("name") == "budget")
        wait(lambda event: event["type"] == "done")
        replies = [event for event in seen[start:] if event["type"] in {"tool_result", "done"}]
        assert [(event["type"], event.get("name")) for event in replies] == [
            ("tool_result", "command"), ("done", None), ("tool_result", "budget"), ("done", None),
        ]
        assert replies[0]["error"] == "Unknown command. Use /help to see available commands."
    finally:
        _stop_protocol_backend(proc)


def test_regeneration_guard_reuses_submission_receipts_and_keeps_cancel_available():
    submissions = Submissions()
    sent = []
    accepted = {"type": "message", "text": "first", "submission_id": "one"}
    assert submissions.begin(accepted) is None
    receipt = submissions.finish("one", True)
    assert reject_regenerating_input(accepted, submissions, sent.append)
    assert sent == [receipt]

    new = {"type": "image", "submission_id": "two"}
    assert reject_regenerating_input(new, submissions, sent.append)
    assert sent[-1]["type"] == "message_rejected"
    assert submissions.status("two")["status"] == "rejected"
    sent.clear()
    assert reject_regenerating_input({"type": "command", "cmd": "/reset"}, submissions, sent.append)
    assert [event["name"] for event in sent] == ["retry"]
    sent.clear()
    for frame in ({"type": "command", "cmd": " /cancel "}, {"type": "tool_approval_response"}):
        assert not reject_regenerating_input(frame, submissions, sent.append)
    assert sent == []
