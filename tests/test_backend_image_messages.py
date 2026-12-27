"""A real desktop-mode backend with an isolated, vision-capable model fixture."""

import base64
import threading
from http.server import ThreadingHTTPServer

import pytest
from PIL import Image
from test_backend_task_protocol import (
    _OneToolCallHandler,
    _start_question_protocol_backend,
    _stop_protocol_backend,
)
from test_session_lifecycle_protocol import send

from agent.runtime.message_time import strip_leading_message_time_marker


@pytest.mark.parametrize("surface", ["gui", "tui"])
def test_model_gets_exact_text_and_only_the_selected_images(tmp_path, surface):
    work = tmp_path / "project"
    work.mkdir()
    first, second = work / "first  照片.png", work / "second.png"
    Image.new("RGB", (1, 1), "red").save(first)
    Image.new("RGB", (1, 1), "green").save(second)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OneToolCallHandler)
    server.call = None
    server.prompts = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    models = tmp_path / "vision.yaml"
    models.write_text(f"""
version: 1
models:
  Qwen3.6-35B-A3B:
    provider: openai-compatible
    base_url: http://127.0.0.1:{server.server_port}/v1
    api_key_env: ''
    context_limit: 131072
    capabilities: [tools, streaming, vision]
""", encoding="utf-8")
    proc, _, seen, wait = _start_question_protocol_backend(
        tmp_path, server.server_port, "images", workdir=work,
        env_overrides={"ASTRA_UI_SURFACE": surface, "ASTRA_WORKSPACE": str(work),
                       "SANDBOX_WORKDIR": str(work), "ASTRA_HOME": str(tmp_path / "home"),
                       "ASTRA_ENV_FILE": str(tmp_path / "no.env"), "ASTRA_TOOL_DISCLOSURE": "full",
                       "AGENT_MODELS_FILE": str(models), "MAX_IMAGE_UPLOAD_BYTES": "1024"},
    )

    def check(command, expected_images, *, retry=False):
        if surface == "tui":
            command = {k: v for k, v in command.items() if k != "submission_id"}
        start = len(seen)
        send(proc, {"type": "command", "cmd": "/retry"} if retry else command)
        wait(lambda e: (e["type"] == "done" and "request_id" in e) or e["type"] == "message_rejected")
        if surface == "gui":
            assert any(e["type"] == "message_accepted" for e in seen[start:]), seen[start:]
        content = next(m["content"] for m in reversed(server.prompts[-1]) if m["role"] == "user")
        parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
        text = "".join(p["text"] for p in parts if p["type"] == "text")
        assert strip_leading_message_time_marker(text) == command["text"]
        images = [p["image_url"]["url"] for p in parts if p["type"] == "image_url"]
        assert [base64.b64decode(data.split(",")[1]) for data in images] == expected_images

    try:
        wait(lambda e: e["type"] == "startup_banner")
        text = f'  将 "{second}" 改名。   保留缩进\n    print("a  b")\n"{first}"'
        command = {"type": "message", "text": text, "submission_id": "one", "image_paths": [str(first)]}
        check(command, [first.read_bytes()])
        first.unlink()
        if surface == "gui":
            send(proc, command)
            assert wait(lambda e: e["type"].startswith("message_"))["type"] == "message_accepted"
            send(proc, {**command, "image_paths": [str(second)]})
            assert wait(lambda e: e["type"].startswith("message_"))["code"] == "submission_payload_conflict"
        check({"type": "message", "text": f'  给 "{second}"  改名。  ', "submission_id": "two"}, [])
        if surface == "gui":
            # The GUI only authorizes files explicitly attached in the composer.
            check({"type": "message", "text": f'"{second}"', "submission_id": "three"}, [])
        else:
            check({"type": "message", "text": f'"{second}"'}, [second.read_bytes()])
            # A missing image might be created later. Retrying plain text cannot
            # pick up the file that has since appeared under that name.
            missing = {"type": "message", "text": str(first)}
            check(missing, [])
            Image.new("RGB", (1, 1), "blue").save(first)
            check(missing, [], retry=True)
        second.write_bytes(b"x" * 1025)
        check({"type": "message", "text": f'检查  是否超限\n"{second}"',
               "image_paths": [str(second)], "submission_id": "four"}, [])
        assert len(server.prompts) == (4 if surface == "gui" else 6)
        [notice] = [e for e in seen if e["type"] == "attachment_notice"]
        assert "1,024" in notice["message"] and str(second) not in notice["message"]

        if surface == "tui":
            # A space inside an absolute filename must not authorize either
            # shorter name even when both happen to exist in this workspace.
            copy = work / "first.png copy.png"
            Image.new("RGB", (1, 1), "yellow").save(copy)
            Image.new("RGB", (1, 1), "red").save(work / "first.png")
            Image.new("RGB", (1, 1), "green").save(work / "copy.png")
            drop = {"type": "message", "text": f" {copy} {first} "}
            check(drop, [copy.read_bytes(), first.read_bytes()])
            copy.unlink()
            check(drop, [])

        # /image uses a separate GUI frame. On either surface an oversized
        # explicit image still carries the command, even with no typed prompt.
        before = len(seen)
        explicit = ({"type": "image", "path": str(second), "prompt": "Describe this image.", "submission_id": "five"}
                    if surface == "gui" else {"type": "message", "text": f'/image "{second}"'})
        send(proc, explicit)
        result = wait(lambda e: e["type"] in {"message_rejected", "error"} or
                      (e["type"] == "done" and "request_id" in e))
        assert result["type"] == "done", result
        [skipped] = [e for e in seen[before:] if e["type"] == "attachment_notice"]
        assert "未上传" in skipped["message"] and str(second) not in skipped["message"]
        sent = next(m["content"] for m in reversed(server.prompts[-1]) if m["role"] == "user")
        assert isinstance(sent, str) and str(second) in sent and "未上传" in sent
        if surface == "gui":
            assert any(e["type"] == "message_accepted" for e in seen[before:])
            count = len(server.prompts)
            second.unlink()
            send(proc, explicit)
            assert wait(lambda e: e["type"].startswith("message_"))["type"] == "message_accepted"
            send(proc, {**explicit, "submission_id": "six"})
            assert wait(lambda e: e["type"].startswith("message_"))["type"] == "message_rejected"
            assert len(server.prompts) == count
    finally:
        _stop_protocol_backend(proc)
        server.shutdown()
        server.server_close()
