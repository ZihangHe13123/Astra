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


def test_connect_keeps_the_same_named_profile_and_the_backend_usable_on_save_failure(tmp_path):
    import threading
    from http.server import ThreadingHTTPServer
    from test_auto_review import FakeAnthropic, _send

    settings = tmp_path / "edited.json"
    models = tmp_path / "user.yaml"
    original = b"models:\n  fixture:\n    base_url: http://127.0.0.1:1/v1\n    context_limit: 32768\n"
    with ThreadingHTTPServer(("127.0.0.1", 0), FakeAnthropic) as server:
        server.models = {"data": [{"id": "fixture"}]}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        proc, _, _, wait = _start_question_protocol_backend(
            tmp_path, server.server_port, "failed-connect", workdir=tmp_path,
            env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_GUI_DISABLE_APPSHOT": "1",
                           "AGENT_SETTINGS_PATH": str(settings), "AGENT_USER_MODELS_FILE": str(models)},
        )
        try:
            wait(lambda event: event["type"] == "gui_ready")
            command = f"/connect fixture http://127.0.0.1:{server.server_port}/v1"
            for expected, prefs in ((original, b'{"theme":"light",}'), (b"- invalid profile\n", b'{}')):
                settings.write_bytes(prefs)
                models.write_bytes(expected)
                _send(proc, type="command", cmd=command)
                result = wait(lambda event: event["type"] == "tool_result" and event.get("name") == "connect")
                assert "current model unchanged" in result["error"]
                assert models.read_bytes() == expected
                assert settings.read_bytes() == prefs
            _send(proc, type="command", cmd="/budget")
            wait(lambda event: event["type"] == "tool_result" and event.get("name") == "budget")
        finally:
            _stop_protocol_backend(proc)
            server.shutdown()


def test_a_setting_that_cannot_be_saved_is_answered_and_the_settings_survive(tmp_path):
    """settings.json holds a slip of the hand from before the start: no command wipes it or ends the backend."""
    settings = tmp_path / "edited" / "settings.json"
    settings.parent.mkdir()
    broken = '{"approval_deny_rules": ["rm"], "bar_output_mode": "atomic",}\n'
    settings.write_text(broken, encoding="utf-8")
    proc, _, _, wait = _start_question_protocol_backend(
        tmp_path, 9, "unsaved-settings", workdir=tmp_path,
        env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_GUI_DISABLE_APPSHOT": "1",
                       "AGENT_SETTINGS_PATH": str(settings)},
    )
    try:
        wait(lambda event: event["type"] == "gui_ready")
        for command, reply in {
            "/effort low": "tool_result", "/ptc code": "tool_result", "/persona lyra": "tool_result",
            "/bar output stream": "tool_result", "/usage budget 5000": "tool_result",
            "/vision-tiles off": "tool_result", "/context-index session": "tool_result",
            "/search exa": "tool_result", "/voice on": "voice_status",
            "/memory consolidation review": "memory_consolidation_status",
        }.items():
            proc.stdin.write(json.dumps({"type": "command", "cmd": command}) + "\n")
            proc.stdin.flush()
            name = command.split()[0][1:] if reply == "tool_result" else None
            wait(lambda event, reply=reply, name=name: event["type"] == reply and event.get("name") == name
                 and "settings.json is not a JSON object" in (event.get("error") or ""))
            assert settings.read_text(encoding="utf-8") == broken, command
    finally:
        _stop_protocol_backend(proc)
