"""Tool forms through the backend protocol and real nested tool execution."""

import asyncio
import base64
import json
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.code_mode import register_run_code_tool
from agent.runtime.deepseek import DEEPSEEK_FLASH
from agent.runtime.llm import LLMConfig
from agent.runtime.react import ReActAgent
from agent.runtime.tools.disclosure import register_dispatch_tools
from agent.runtime.tools.image import register_image_tools
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.runtime.vision_policy import VisionPreprocessPolicy
from test_backend_task_protocol import (
    _QuestionOpenAIHandler,
    _start_question_protocol_backend,
    _stop_protocol_backend,
)
from test_image_tools import _write_png
from test_tool_disclosure import ScriptedLLM, calls, registry_with, reply


def _tool_names(tools):
    return [schema["function"]["name"] for schema in tools]


def _tool_bytes(tools):
    return json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class _RecordingHandler(_QuestionOpenAIHandler):
    def do_GET(self):
        if self.path.endswith("/models"):
            self._json({"object": "list", "data": [{"id": "Qwen3.6-35B-A3B"}]})
        else:
            self.send_error(404)

    def do_POST(self):
        if not self.path.endswith("/chat/completions"):
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(request)
        base = {
            "id": "chatcmpl-ptc",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "Qwen3.6-35B-A3B",
        }
        if "bar_turn" in _tool_names(request.get("tools") or []):
            delta = {"role": "assistant", "tool_calls": [{
                "index": 0, "id": "call-bar", "type": "function",
                "function": {"name": "bar_turn", "arguments": '{"reply":"Hello!","actions":[]}'},
            }]}
            reason = "tool_calls"
        else:
            delta = {"role": "assistant", "content": "Hello!"}
            reason = "stop"
        self._sse([
            {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": reason}]},
        ])


@pytest.fixture
def model_server():
    with ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler) as server:
        server.requests = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class _Backend:
    def __init__(self, proc, seen, wait_for):
        self.proc = proc
        self.seen = seen
        self.wait_for = wait_for

    def send(self, **frame):
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(frame) + "\n")
        self.proc.stdin.flush()

    def wait(self, event_type, **fields):
        return self.wait_for(
            lambda event: event["type"] == event_type and all(event.get(k) == v for k, v in fields.items()),
        )

    def command(self, text):
        start = len(self.seen)
        self.send(type="command", cmd=text)
        self.wait("done")
        return self.seen[start:]

    def turn_tools(self, server, text):
        start = len(server.requests)
        self.send(type="message", text=text)
        self.wait("done")
        self.wait("model_info")
        request = next(
            request for request in server.requests[start:]
            if any(message["role"] == "user" and text in str(message.get("content"))
                   for message in request["messages"])
        )
        return request.get("tools") or []


@contextmanager
def _backend(directory, server, *, mode=None, allow_host=True, gui=False):
    directory.mkdir(exist_ok=True)
    env = {
        "ASTRA_HOME": str(directory / "home"),
        "RUN_CODE_ALLOW_HOST": "1" if allow_host else "",
        "ASTRA_TOOL_DISCLOSURE": "deferred",
        "ASTRA_LOCAL_MODE_FILE": str(Path(__file__).parent / "fixtures/local_mode.py"),
    }
    if gui:
        env["ASTRA_UI_SURFACE"] = "gui"
    proc, _, seen, wait_for = _start_question_protocol_backend(
        directory, server.server_port, "ptc_startup",
        settings_overrides={"ptc_mode": mode} if mode is not None else None,
        env_overrides=env,
    )
    try:
        yield _Backend(proc, seen, wait_for)
    finally:
        _stop_protocol_backend(proc)


def _command_result(events, name):
    return next(event for event in events if event["type"] == "tool_result" and event["name"] == name)


def _reported_form(events):
    return next(event["code_mode"] for event in events if event["type"] == "model_info")


def test_ptc_changes_new_conversations_and_preserves_restored_tool_lists(tmp_path, model_server):
    with _backend(tmp_path, model_server) as backend:
        assert backend.wait("model_info")["code_mode"] == "native"
        # The fixture fixes the name used by /reset. Start in a different saved conversation.
        assert not _command_result(backend.command("/session ptc_original"), "session")["error"]
        original = backend.turn_tools(model_server, "Original conversation")
        assert original and "run_code" not in _tool_names(original)

        result = _command_result(backend.command("/ptc both"), "ptc")
        assert not result["error"]
        assert result["output"] == "Tool form for this conversation: native\nNew conversations: both (saved default)"
        assert backend.wait("model_info")["code_mode"] == "native"
        assert _tool_bytes(backend.turn_tools(model_server, "Still the original")) == _tool_bytes(original)

        backend.send(type="command", cmd="/reset")
        assert backend.wait("model_info")["code_mode"] == "both"
        fresh = backend.turn_tools(model_server, "A new conversation")
        ptc = {"run_code", "code_wait", "code_cancel"}
        assert ptc.issubset(_tool_names(fresh))
        assert not ptc.intersection(_tool_names(original))
        native_only = [schema for schema in fresh if schema["function"]["name"] not in ptc]
        assert _tool_bytes(native_only) == _tool_bytes(original)

        switched = backend.command("/session ptc_original")
        assert not _command_result(switched, "session")["error"]
        assert _reported_form(switched) == "native"
        assert _tool_bytes(backend.turn_tools(model_server, "Resumed original")) == _tool_bytes(original)

        settings = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert settings["ptc_mode"] == "both"
        assert "code_mode" not in settings


def test_saved_code_has_direct_interaction_approval_image_and_dispatch_tools(tmp_path, model_server):
    with _backend(tmp_path, model_server, mode="code") as backend:
        assert backend.wait("model_info")["code_mode"] == "code"
        tools = backend.turn_tools(model_server, "Inspect the tool catalog")

    names = _tool_names(tools)
    assert {"run_code", "read_image", "ask_user_question", "plan_update",
            "tool_search", "call_tool", "execute_shell"} <= set(names)
    assert names.count("run_code") == 1
    assert {"search_web", "web_extract"}.isdisjoint(names)
    run_code = tools[names.index("run_code")]["function"]
    assert "[ImageResult]" in run_code["description"]
    assert "a sanitized environment and no host network access" in run_code["description"]
    assert "Docker network access follows `DOCKER_NETWORK`" in run_code["description"]
    assert "inherits the host environment" in run_code["description"]
    description = run_code["parameters"]["properties"]["code"]["description"]
    signatures = [line for line in description.splitlines() if line.startswith("- ")]
    assert any(line.startswith("- search_web(query: str") for line in signatures)
    assert any(line.startswith("- web_extract(urls: list[str]") for line in signatures)
    assert not any(name in line for line in signatures for name in ("tool_search", "call_tool"))
    assert description.splitlines()[-1] == (
        "Deferred tools in the catalog: inspect with tool_search first, then call via call_tool or tools.<name>(...)."
    )


def test_local_ptc_exposes_only_restricted_javascript_without_host_opt_in(tmp_path, model_server):
    with _backend(tmp_path / "native", model_server, mode="native", allow_host=False) as backend:
        assert backend.wait("model_info")["code_mode"] == "native"
        native = backend.turn_tools(model_server, "Native tools")
        assert native

    with _backend(tmp_path / "both", model_server, mode="both", allow_host=False) as backend:
        assert backend.wait("model_info")["code_mode"] == "both"
        tools = backend.turn_tools(model_server, "Host Python disabled")
        ptc = {"run_code", "code_wait", "code_cancel"}
        assert ptc.issubset(_tool_names(tools))
        assert _tool_bytes([s for s in tools if s["function"]["name"] not in ptc]) == _tool_bytes(native)
        run = next(s["function"] for s in tools if s["function"]["name"] == "run_code")
        assert "QuickJS" in run["description"] and "Promise.all" in run["description"]
        assert "JavaScript" in run["parameters"]["properties"]["code"]["description"]
        assert "Python" not in str(run) and "asyncio" not in str(run)
        status = _command_result(backend.command("/ptc status"), "ptc")
        assert not status["error"]
        assert "QuickJS" in status["output"]
        assert not _command_result(backend.command("/sandbox on"), "sandbox")["error"]
        assert _tool_bytes(backend.turn_tools(model_server, "Keep frozen JS tools")) == _tool_bytes(tools)
        backend.send(type="command", cmd="/reset")
        assert backend.wait("model_info")["code_mode"] == "both"
        docker = backend.turn_tools(model_server, "New Docker tools")
        assert "Python" in next(s["function"]["description"] for s in docker if s["function"]["name"] == "run_code")


def test_runtime_switch_warns_until_the_current_conversation_is_refreshed(tmp_path, model_server):
    with _backend(tmp_path, model_server, mode="both", allow_host=False) as backend:
        backend.wait("model_info")

        def command(text):
            result = _command_result(backend.command(text), text.split()[0][1:])
            assert not result["error"], result
            return result["output"]

        def language(tools):
            return next(t["function"]["description"] for t in tools if t["function"]["name"] == "run_code")

        original = backend.turn_tools(model_server, "Conversation before sandbox switch")
        assert "QuickJS" in language(original)
        assert "/guidance refresh --now" not in command("/ptc status")
        for sandbox, before, after in (("on", "QuickJS", "Python"), ("off", "Python", "QuickJS")):
            switch = command(f"/sandbox {sandbox}")
            assert "/guidance refresh --now" in switch
            status = command("/ptc status")
            assert status.index(before) < status.index(after)
            assert "/guidance refresh --now" in status
            assert "Saved changes pending: tools" in command("/guidance status")
            unchanged = backend.turn_tools(model_server, f"Still using {before}")
            assert _tool_bytes(unchanged) == _tool_bytes(original)

            command("/guidance refresh --now")
            original = backend.turn_tools(model_server, f"Apply {after}")
            assert after in language(original)
            assert "Conversation before sandbox switch" in str(model_server.requests[-1]["messages"])
            status = command("/ptc status")
            assert after in status and "/guidance refresh --now" not in status
            assert "Saved changes pending: none" in command("/guidance status")


@pytest.mark.parametrize(("mode", "allow_host"), [("native", False), ("both", True)])
def test_sandbox_switch_does_not_flag_unchanged_tool_language(tmp_path, model_server, mode, allow_host):
    with _backend(tmp_path, model_server, mode=mode, allow_host=allow_host) as backend:
        backend.wait("model_info")
        backend.turn_tools(model_server, "Use the initial tool list")
        switched = _command_result(backend.command("/sandbox on"), "sandbox")
        assert not switched["error"] and "/guidance refresh --now" not in switched["output"]
        assert "/guidance refresh --now" not in _command_result(backend.command("/ptc status"), "ptc")["output"]
        assert "Saved changes pending: none" in _command_result(backend.command("/guidance status"), "guidance")["output"]


def test_bar_and_local_mode_keep_native_tool_form_after_ptc_code(tmp_path, model_server):
    with _backend(tmp_path / "native", model_server) as backend:
        backend.wait("model_info")
        assert not _command_result(backend.command("/bar"), "bar")["error"]
        native_bar = backend.turn_tools(model_server, "Hello from the Bar")
        assert native_bar

    with _backend(tmp_path / "code", model_server) as backend:
        backend.wait("model_info")
        assert not _command_result(backend.command("/ptc code"), "ptc")["error"]
        assert backend.wait("model_info")["code_mode"] == "code"

        bar = backend.command("/bar")
        assert not _command_result(bar, "bar")["error"]
        assert _reported_form(bar) == "native"
        assert _tool_bytes(backend.turn_tools(model_server, "Hello from the Bar")) == _tool_bytes(native_bar)

        assert not _command_result(backend.command("/bar leave"), "bar")["error"]
        local = backend.command("/fixture")
        assert not _command_result(local, "fixture")["error"]
        assert _reported_form(local) == "native"


def test_sandbox_commands_refresh_ptc_status_after_the_result(tmp_path, model_server):
    with _backend(tmp_path, model_server, mode="both", allow_host=False) as backend:
        assert backend.wait("model_info")["code_mode"] == "both"
        for action, form in (("on", "both"), ("off", "both")):
            assert not _command_result(backend.command(f"/sandbox {action}"), "sandbox")["error"]
            assert backend.wait("model_info")["code_mode"] == form


def test_desktop_permissions_refresh_ptc_status_after_the_result(tmp_path, model_server):
    with _backend(tmp_path, model_server, mode="both", allow_host=False, gui=True) as backend:
        assert backend.wait("model_info")["code_mode"] == "both"
        backend.turn_tools(model_server, "Apply the Local tool list")
        backend.send(type="desktop_permissions", request_id="overview", request={"action": "overview"})
        overview = backend.wait("desktop_permissions_result", request_id="overview")["result"]
        assert "/guidance refresh --now" not in str(overview["sandbox"]["detail"])
        backend.send(type="desktop_permissions", request_id="docker", request={
            "action": "sandbox", "scope": overview["scope"], "value": "docker",
            "version": overview["sandbox"]["version"],
        })
        result = backend.wait("desktop_permissions_result", request_id="docker")["result"]
        assert not result.get("error") and not result.get("warning")
        assert "/guidance refresh --now" in str(result["sandbox"]["detail"])
        assert backend.wait("model_info")["code_mode"] == "both"


class _RunCodeThenReply:
    def __init__(self, code):
        self.code = code
        self.called = False

    async def chat_stream(self, messages, tools):
        if not self.called:
            self.called = True
            yield {
                "type": "tool_calls",
                "calls": [{
                    "id": "call-run-code", "name": "run_code",
                    "arguments": json.dumps({"code": self.code, "description": "Inspect tool output"}),
                }],
                "content": "", "reasoning_content": "", "usage": None,
            }
        else:
            yield {"type": "done", "content": "Done", "usage": None}


def _run_program(registry, code, *, vision_tiles=False):
    llm = _RunCodeThenReply(code)
    if vision_tiles:
        llm.config = LLMConfig(
            model=DEEPSEEK_FLASH, capabilities=frozenset({"vision"}),
            vision_preprocess=VisionPreprocessPolicy(strategy="tiled"),
        )
    agent = ReActAgent("agent", llm, registry, system_prompt="system", max_iterations=3, code_mode="code")
    agent.set_vision_tiles_enabled(vision_tiles)
    register_run_code_tool(registry, agent_getter=lambda: agent)

    async def run():
        message = Msg(content=[ContentBlock.text("Run the program")], id="turn-1")
        return [event async for event in agent.reply_stream(message)]

    result = _command_result(asyncio.run(run()), "run_code")
    assert not result["error"]
    return json.loads(result["output"])


@pytest.mark.parametrize("kind", ["paths", "truncated", "tiles-disabled", "tiles-enabled", "data-urls"])
def test_nested_image_results_follow_react_attachment_rules(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    artifact_dir = tmp_path / "artifacts"
    registry = ToolRegistry(artifact_dir=artifact_dir)
    tile = tmp_path / "r1c1.png"
    _write_png(tile)
    data_url = "data:image/png;base64," + base64.b64encode(tile.read_bytes()).decode("ascii")
    if kind.startswith("tiles-"):
        selections = []

        def select(tile_set_id, tile_ids):
            selections.append((tile_set_id, tile_ids))
            return {
                "data_urls": [data_url], "labels": ["image1-r1c1 [0,1) x [0,1)"],
                "unserved_ids": [], "remaining_images": 10, "remaining_inline_bytes": 1_000_000,
            }

        register_image_tools(registry, workdir=str(tmp_path), select_tiles=select)
        invoke = "tools.read_image_tiles(tile_set_id='opaque', tile_ids=['image1-r1c1'])"
    else:
        payload = {"type": "image_attachment"}
        if kind == "data-urls":
            payload["image_data_urls"] = [data_url]
        else:
            payload["image_paths"] = [str(tile)]
        if kind == "truncated":
            payload["note"] = "long description " * 30
        output = json.dumps(payload)
        registry.register(ToolDef(
            "fixture_image", "Return an image result", {"type": "object", "properties": {}},
            lambda: output, max_inline_chars=32 if kind == "truncated" else None,
        ))
        invoke = "tools.fixture_image()"

    result = _run_program(
        registry, f"try:\n    return await {invoke}\nexcept ToolCallError as exc:\n    return str(exc)",
        vision_tiles=kind == "tiles-enabled",
    )
    if kind == "data-urls":
        assert result == output
    elif kind == "tiles-disabled":
        assert result.startswith("[VisionTileSelectionUnavailable]")
        assert selections == []
    else:
        assert result.startswith("[ImageResult]")
        assert "attached" not in result
    if kind == "truncated":
        assert any(path.read_text(encoding="utf-8") == output for path in artifact_dir.glob("*.txt"))
    if kind == "tiles-enabled":
        assert selections == [("opaque", ["image1-r1c1"])]


def test_nested_dispatch_tools_are_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
    registry = ToolRegistry(artifact_dir=tmp_path / "artifacts")
    register_dispatch_tools(registry)
    result = _run_program(registry, """errors = []
for call in (tools.call_tool(name="fixture_image"), tools.tool_search(names=["fixture_image"])):
    try:
        await call
    except ToolCallError as exc:
        errors.append(str(exc))
return errors""")
    assert len(result) == 2
    for error, name in zip(result, ("call_tool", "tool_search")):
        assert error.startswith("[ToolDisabled]") and name in error


def test_deferred_code_tool_search_and_dispatch_keep_folded_tools_in_run_code(monkeypatch):
    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", "deferred")
    ran = []
    registry = registry_with(ran)

    def search_web(query):
        ran.append(("search_web", {"query": query}))
        return "search ran"

    registry.register(ToolDef(
        "search_web", "Search the web", {
            "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
        }, search_web,
    ))
    llm = ScriptedLLM([
        calls(("only", "tool_search", {"names": ["search_web"]})),
        calls(("mixed", "tool_search", {"names": ["browser_open", "search_web"]})),
        calls(("dispatch", "call_tool", {"name": "search_web", "arguments": {"query": "x"}})),
        calls(("direct", "search_web", {"query": "x"})),
        calls(("deferred", "tool_search", {"names": ["browser_open"]})),
        calls(("browser", "call_tool", {"name": "browser_open", "arguments": {"url": "https://example.invalid"}})),
    ])
    agent = ReActAgent("agent", llm, registry, code_mode="code", max_iterations=8)
    register_run_code_tool(registry, lambda: agent)
    events = {event["id"]: event for event in reply(agent) if event["type"] == "tool_result"}
    history = {message["tool_call_id"]: message for message in agent.context.messages if message["role"] == "tool"}

    only = events["only"]
    assert not only["error"] and "available inside run_code" in only["output"]
    assert "already in your tool list" not in only["output"] and "Loaded tools:" not in only["output"]
    assert 'run_code-only definitions:\n{"name":"search_web"' in only["output"]
    assert not history["only"].get("_tool_disclosures")
    mixed = events["mixed"]["output"]
    assert mixed.splitlines()[0] == "Loaded tools: browser_open"
    assert 'run_code-only definitions:\n{"name":"search_web"' in mixed
    assert history["mixed"]["_tool_disclosures"] == ["browser_open"]
    for call_id in ("dispatch", "direct"):
        assert events[call_id]["code"] == "tool_dispatch"
        assert "await tools.search_web(...) inside run_code" in events[call_id]["error"]
        assert not history[call_id].get("_tool_disclosures")
    assert history["deferred"]["_tool_disclosures"] == ["browser_open"]
    assert events["browser"]["output"] == "browser_open ran"
    assert ran == [("browser_open", {"url": "https://example.invalid"})]
