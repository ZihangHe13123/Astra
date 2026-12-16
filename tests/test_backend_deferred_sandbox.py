"""A real backend turn crosses the host approval boundary only after auto selection."""

import json
import os
import shutil
import sys
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

import pytest

from test_backend_task_protocol import _OneToolCallHandler, _start_question_protocol_backend, _stop_protocol_backend
from test_session_lifecycle_protocol import send

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX auto probe and Docker CLI recording fixture")


IMAGE = "python:3.12-slim"
TOOL_CODE = ("import sys\nwith open('execution-receipt.txt', 'a') as f:\n"
             "    f.write(sys.platform + '\\n')\nprint('fixture ran', sys.platform)")


@contextmanager
def model_server():
    with ThreadingHTTPServer(("127.0.0.1", 0), _OneToolCallHandler) as server:
        server.call = None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def check_session(tmp_path, *, route, decision, real=False, image=IMAGE):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    marker = workspace / "execution-receipt.txt"
    commands = tmp_path / "docker.jsonl"
    binary = tmp_path / "docker"
    real_cli = shutil.which("docker")
    if real:
        assert real_cli
    forward = (f"os.execv({real_cli!r}, [{real_cli!r}, *sys.argv[1:]])" if real else
               f"sys.exit(1 if sys.argv[1] == 'ps' and {route == 'down'!r} else 7 if sys.argv[1] == 'run' else 0)")
    binary.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                      f"with open({str(commands)!r}, 'a') as f: f.write(json.dumps(sys.argv[1]) + '\\n')\n"
                      f"{forward}\n", encoding="utf-8")
    binary.chmod(0o700)

    with model_server() as model:
        proc, _, events, wait = _start_question_protocol_backend(tmp_path, model.server_port, "pending",
            workdir=workspace, env_overrides={
                "ASTRA_UI_SURFACE": "gui", "ASTRA_GUI_DISABLE_APPSHOT": "1",
                "SANDBOX_DOCKER": "auto", "ASTRA_DOCKER_IMAGE": image, "DOCKER_REUSE_CONTAINER": "0",
                "DOCKER_NETWORK": "0", "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            })
        try:
            wait(lambda e: e.get("type") == "gui_ready")
            start = len(events)
            send(proc, {"type": "message", "text": "Just say hello."})
            wait(lambda e: e.get("type") == "done")
            # A plain reply: the conversation is healthy before any execution is requested.
            assert not [e for e in events[start:] if e.get("type") == "error"]
            send(proc, {"type": "command", "cmd": "/sandbox status"})
            status = wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "sandbox")
            assert status["output"].startswith("Sandbox: AUTO\n")
            wait(lambda e: e.get("type") == "done")
            assert not commands.exists() and not marker.exists()

            model.call = ("execute_python", {"code": TOOL_CODE})
            send(proc, {"type": "message", "text": "Run the fixture program once."})
            first = wait(lambda e: e.get("type") == "tool_approval_request" or
                         (e.get("type") == "tool_result" and e.get("name") == "execute_python"))
            if route != "docker":
                assert first["type"] == "tool_approval_request" and first["tool_name"] == "execute_python"
                assert first["kind"] == "host_execution" and first["call_id"] == "call-execute_python"
                assert not marker.exists()
                calls = [json.loads(line) for line in commands.read_text().splitlines()]
                assert calls.count("ps") == 1 and calls.count("run") == (1 if route == "failed" else 0)
                send(proc, {"type": "tool_approval_response", "request_id": first["request_id"], "decision": decision})
                result = wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "execute_python")
            else:
                assert first["type"] == "tool_result"
                result = first
            wait(lambda e: e.get("type") == "done")
            if decision == "deny":
                assert result["error"] and not marker.exists()
            else:
                expected = "linux" if route == "docker" else sys.platform
                assert not result.get("error") and f"fixture ran {expected}" in result["output"]
                assert marker.read_text().splitlines() == [expected]
            send(proc, {"type": "command", "cmd": "/sandbox status"})
            after = wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "sandbox")
            assert ("DockerSandbox" if route == "docker" else "LocalSandbox") in after["output"]
            assert sum(e.get("type") == "tool_approval_request" for e in events) == (route != "docker")
        finally:
            _stop_protocol_backend(proc)
    calls = [json.loads(line) for line in commands.read_text().splitlines()]
    assert calls.count("ps") == 1
    assert calls.count("run") == {"down": 0, "failed": 1, "docker": 2}[route]


@pytest.mark.parametrize("route", ["down", "failed"])
@pytest.mark.parametrize("decision", ["deny", "once"])
def test_real_backend_with_controlled_docker_failure(tmp_path, route, decision):
    check_session(tmp_path, route=route, decision=decision)


def test_saved_docker_keeps_chat_but_never_runs_locally_during_outage(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    marker = workspace / "execution-receipt.txt"
    binary = tmp_path / "docker"
    binary.write_text("#!/bin/sh\necho 'Docker offline fixture' >&2\nexit 1\n", encoding="utf-8")
    binary.chmod(0o700)
    with model_server() as model:
        proc, _, events, wait = _start_question_protocol_backend(
            tmp_path, model.server_port, "pending", workdir=workspace,
            settings_overrides={"sandbox_mode": "docker"},
            env_overrides={"ASTRA_UI_SURFACE": "gui", "ASTRA_GUI_DISABLE_APPSHOT": "1",
                           "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
        )
        try:
            wait(lambda e: e.get("type") == "gui_ready")
            start = len(events)
            send(proc, {"type": "message", "text": "Just say hello."})
            wait(lambda e: e.get("type") == "done")
            # A plain reply: the conversation is healthy before any execution is requested.
            assert not [e for e in events[start:] if e.get("type") == "error"]
            model.call = ("execute_python", {"code": TOOL_CODE})
            send(proc, {"type": "message", "text": "Run the fixture program once."})
            outcome = wait(lambda e: e.get("type") == "tool_approval_request" or
                           (e.get("type") == "tool_result" and e.get("name") == "execute_python"))
            assert outcome["type"] == "tool_result", outcome
            # The supervisor delivers Python failures as stderr in the result text.
            failure = outcome["output"] + outcome["error"]
            assert "Docker" in failure and "[ExecutionFailed]" in failure, outcome
            wait(lambda e: e.get("type") == "done")
            send(proc, {"type": "command", "cmd": "/sandbox status"})
            status = wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "sandbox")
            assert "DockerSandbox" in status["output"]
            assert not marker.exists() and not any(e.get("type") == "tool_approval_request" for e in events)
        finally:
            _stop_protocol_backend(proc)


@pytest.mark.skipif(not os.getenv("ASTRA_RUN_DEFERRED_DOCKER_CASE"), reason="requires the specified real Docker state")
@pytest.mark.parametrize("decision", ["once", "deny"])
def test_live_docker_boundary(tmp_path, decision):
    route = os.environ["ASTRA_RUN_DEFERRED_DOCKER_CASE"]
    assert route in {"down", "failed", "docker"}
    if route == "docker" and decision == "deny":
        pytest.skip("this container invocation has no host approval")
    check_session(tmp_path, route=route, decision=decision, real=True,
                  image=os.environ.get("ASTRA_RUN_DEFERRED_DOCKER_IMAGE", IMAGE))
