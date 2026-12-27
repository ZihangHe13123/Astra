"""lyra-chief: Lyra as the one who manages projects, chosen for the personal thread alone."""

import io
import json
import threading
import time
from http.server import ThreadingHTTPServer

import pytest
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from test_session_lifecycle_protocol import send
from test_weixin_backend_protocol import ModelHandler

from agent.runtime import prompts

CHIEF, LYRA = prompts.LYRA_CHIEF_PERSONA.strip(), prompts.LYRA_PERSONA.strip()


def _text(message: dict) -> str:
    content = message.get("content")
    parts = content if isinstance(content, list) else [{"text": content}]
    return "".join(str(part.get("text") or "") for part in parts if isinstance(part, dict))


class SystemRecordingHandler(ModelHandler):
    """Records each model request's system prompt with its last user message."""

    requests: list[tuple[str, str]] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}"
        messages = json.loads(body).get("messages") or []
        if messages:
            system = "".join(_text(m) for m in messages if m.get("role") == "system")
            user = next((_text(m) for m in reversed(messages) if m.get("role") == "user"), "")
            type(self).requests.append((system, user))
        self.rfile = io.BytesIO(body)
        self.headers.replace_header("Content-Length", str(len(body)))
        super().do_POST()


def _system_for(text: str, deadline: float = 30) -> str:
    """The system prompt of the first request that answered ``text``."""
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        for system, user in list(SystemRecordingHandler.requests):
            if text in user:
                return system
        time.sleep(0.05)
    raise AssertionError(f"no model request answered {text!r}")


def test_the_chief_is_offered_as_the_same_lyra_and_leaves_wechat_alone():
    chief, lyra = prompts.get_prompt_profile("lyra-chief"), prompts.get_prompt_profile("lyra")
    assert chief.name in prompts.selectable_prompt_profiles()
    assert CHIEF in chief.system_prompt()
    assert (chief.primary_identity, chief.invariants) == (lyra.primary_identity, lyra.invariants)
    assert prompts.channel_prompt_profile(chief.name, "weixin") == prompts.get_prompt_profile("lyra-weixin")
    assert prompts.persona_generation_overrides(chief.name) == prompts.persona_generation_overrides(lyra.name)


@pytest.fixture
def model():
    SystemRecordingHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), SystemRecordingHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port
    server.shutdown()
    server.server_close()


def test_the_personal_thread_keeps_its_own_persona_and_the_default_stays(tmp_path, model):
    # Every start has the same settings and saved conversations, as on one machine.
    settings, sessions = tmp_path / "settings.json", tmp_path / "sessions"
    settings.write_text(json.dumps({"selected_model": "Qwen3.6-35B-A3B", "selected_persona": "lyra"}),
                        encoding="utf-8")
    sessions.mkdir()

    def start(session, place, *, personal):
        root = tmp_path / place
        root.mkdir()
        env = {"ASTRA_CHANNEL_CONFIG": str(tmp_path / "no-channels.json"), "ASTRA_CONTEXT_INDEX_EMBEDDING": "off",
               "AGENT_SETTINGS_PATH": str(settings), "AGENT_SESSION_DIR": str(sessions),
               **({"ASTRA_PERSONAL_THREAD": "1"} if personal else {})}
        proc, _, _, wait_for = _start_question_protocol_backend(root, model, session, env_overrides=env)
        wait_for(lambda e: e.get("type") == "model_info", timeout=30)
        return proc, wait_for

    def command(proc, wait_for, text, name):
        send(proc, {"type": "command", "cmd": text})
        result = wait_for(lambda e: e.get("type") == "tool_result" and e.get("name") == name, timeout=30)
        assert not result["error"]
        wait_for(lambda e: e.get("type") == "done", timeout=30)
        return result["output"]

    def system(proc, wait_for, text):
        send(proc, {"type": "message", "text": text})
        wait_for(lambda e: e.get("type") == "done", timeout=30)
        return _system_for(text)

    def default():
        return json.loads(settings.read_text(encoding="utf-8"))["selected_persona"]

    proc, wait_for = start("personal", "first", personal=True)
    try:
        assert command(proc, wait_for, "/persona lyra-chief", "persona").startswith("Persona switched to: lyra-chief")
        assert default() == "lyra"
    finally:
        _stop_protocol_backend(proc)

    # Nothing was said after the switch: the conversation itself has kept it.
    proc, wait_for = start("personal", "second", personal=True)
    try:
        prompt = system(proc, wait_for, "first words after the restart")
        assert CHIEF in prompt and LYRA not in prompt
        # Reloading brings back the thread's own persona, not the default of other conversations.
        assert "lyra-chief" in command(proc, wait_for, "/reload persona", "reload")
        assert CHIEF in system(proc, wait_for, "after the reload")
    finally:
        _stop_protocol_backend(proc)

    # Any other conversation starts on the default, and choosing there still sets it.
    proc, wait_for = start("session_other", "other", personal=False)
    try:
        prompt = system(proc, wait_for, "another conversation")
        assert LYRA in prompt and CHIEF not in prompt
        command(proc, wait_for, "/persona lyra-chief", "persona")
        assert default() == "lyra-chief"
    finally:
        _stop_protocol_backend(proc)
