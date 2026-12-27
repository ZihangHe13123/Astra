"""Each model-facing tool schema is pinned by a reviewed digest.

Tool schemas open every request and stay fixed for a conversation, so changing one
changes what the model is told and the cached prefix of every new conversation. The
digests make such a change deliberate: a failure names the tool and its new digest,
and the fixture records why each schema last changed. A tool the fixture does not
know fails; a tool this platform does not offer is not required, and a platform
whose schema text legitimately differs may list its own digest next to the others.

To accept a reviewed change: UPDATE_TOOL_DIGESTS=1 pytest tests/test_tool_schema_digests.py,
then write the reason for every entry it left without one. The updater sees the local
platform. For execute_shell, review both host routing projections before replacing the pins.
"""

import hashlib
import json
import os
import shutil
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from test_backend_task_protocol import _SlowOpenAIHandler, _start_question_protocol_backend, _stop_protocol_backend
from test_session_lifecycle_protocol import send

from agent.runtime.peer_link import PeerLink
from agent.runtime.tools import code
from agent.runtime.tools.peers import register_peer_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.runtime.tools.work_items import register_work_items_tool
from agent.runtime.work_items import WorkItems
from agent.sandbox.local import LocalSandbox

FIXTURE = Path(__file__).parent / "fixtures" / "tool_schema_digests.json"


def digest(tool: dict) -> str:
    text = json.dumps(tool, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def sent_tools(tmp_path, disclosure: str = "full", checkout: Path | None = None) -> list[dict]:
    """The tool schemas of a real backend's first model request in an ordinary conversation.

    ``full`` sends every default tool, so every schema a model can be told is pinned through it;
    ``deferred`` (the product default) sends the core set and the tool_search/call_tool pair.
    With ``checkout`` the backend runs that checkout's code, so it loads that checkout's .env.
    """
    seen: list[list[dict]] = []

    class Handler(_SlowOpenAIHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
            if "messages" not in payload:
                self._json({"total_tokens": 100})
                return
            if payload.get("stream") and payload.get("tools"):
                seen.append(payload["tools"])
            chunk = {"id": "fixture", "object": "chat.completion.chunk", "model": "Qwen3.6-35B-A3B",
                     "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
            if not payload.get("stream"):
                self._json({"id": "fixture", "object": "chat.completion", "model": "Qwen3.6-35B-A3B",
                            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}]})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    workdir = tmp_path / "work"
    workdir.mkdir()
    proc, _, _, wait_for = _start_question_protocol_backend(
        tmp_path, server.server_port, "schema_digest_session", workdir=workdir,
        env_overrides={"ASTRA_CHANNEL_CONFIG": str(tmp_path / "no-channels.json"),
                       "ASTRA_CONTEXT_INDEX_EMBEDDING": "off", "ASTRA_TOOL_DISCLOSURE": disclosure},
        bootstrap_code=None if checkout is None else (
            f"import sys\nsys.path.insert(0, {str(checkout)!r})\n"
            "runpy.run_module('agent.cli.backend', run_name='__main__')"
        ),
    )
    try:
        wait_for(lambda e: e.get("type") == "startup_banner", timeout=30)
        send(proc, {"type": "message", "text": "hello"})
        wait_for(lambda e: e.get("type") == "done", timeout=30)
    finally:
        _stop_protocol_backend(proc)
        server.shutdown()
        server.server_close()
    assert seen, "the backend sent no request with tools"
    # A description may name the workspace (apply_patch does); that path is this test's own.
    text = json.dumps(seen[0], ensure_ascii=False)
    for path in sorted({str(workdir.resolve()), str(workdir)}, key=len, reverse=True):
        text = text.replace(json.dumps(path)[1:-1], "<workspace>")
    return json.loads(text)


def test_every_tool_schema_the_model_receives_matches_its_reviewed_digest(tmp_path):
    tools = sent_tools(tmp_path)
    names = {item["function"]["name"] for item in tools}
    assert names.isdisjoint({"computer_begin_takeover", "channel_send_file", "load_workspace_dependencies", "mail"})
    check_pinned(tools)


def test_reviewed_shell_digests_cover_every_host_routing_description(tmp_path, monkeypatch):
    digests = set()
    for platform, distribution in (("linux", None), ("win32", "Ubuntu"), ("win32", None)):
        monkeypatch.setattr(code, "sys", SimpleNamespace(platform=platform))
        monkeypatch.setattr(code, "wsl_distribution", lambda name=distribution: name)
        registry = ToolRegistry()
        code.register_code_tools(registry, LocalSandbox(workdir=str(tmp_path)))
        (tool,) = registry.to_openai_tools(names={"execute_shell"})
        digests.add(digest(tool))
    pinned = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert digests == set(pinned["execute_shell"]["sha256"])


def test_deferred_disclosure_sends_the_core_set_and_the_dispatch_pair_as_reviewed(tmp_path):
    tools = sent_tools(tmp_path, "deferred")
    names = {tool["function"]["name"] for tool in tools}
    assert {"tool_search", "call_tool", "read_file", "execute_shell", "skill_manage"} <= names
    assert not names & {"browser_open", "git_status", "jobs"}, "deferred tools travel only as tool_search results"
    check_pinned(tools)


def test_a_checkout_set_up_from_the_example_config_is_told_the_reviewed_schemas(tmp_path):
    """A test backend loads its checkout's .env. One set up from .env.example (which sets the subagent
    slot limits that delegate_task states) is told the same reviewed schemas as a bare one."""
    root = Path(__file__).resolve().parents[1]
    checkout = tmp_path / "checkout"
    shutil.copytree(root / "agent", checkout / "agent", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copyfile(root / "pyproject.toml", checkout / "pyproject.toml")
    shutil.copyfile(root / ".env.example", checkout / ".env")
    check_pinned(sent_tools(tmp_path, checkout=checkout))
    # The backend ran as the checkout's installation: its runtime lease is there.
    assert (checkout / ".astra" / "launcher").is_dir()


def test_the_personal_thread_is_told_its_own_reviewed_schemas(tmp_path):
    """It can open conversations and keeps work items; no other conversation is offered either."""
    async def unused(*_args, **_kwargs):
        return ""

    registry = ToolRegistry()
    register_peer_tools(registry, listing=unused, send=unused, update=unused, personal=True)
    link = PeerLink(tmp_path / "peers.db")
    register_work_items_tool(registry, WorkItems(link.path), requester=lambda: "", changed=unused)
    check_pinned([tool for tool in registry.to_openai_tools() if tool["function"]["name"] != "peer_task_update"],
                 " (personal thread)")


def check_pinned(tools: list[dict], place: str = "") -> None:
    current = {tool["function"]["name"] + place: digest(tool) for tool in tools}
    pinned = json.loads(FIXTURE.read_text(encoding="utf-8")) if FIXTURE.exists() else {}

    if os.getenv("UPDATE_TOOL_DIGESTS") == "1":
        updated = dict(pinned)
        for name, value in current.items():
            entry = pinned.get(name)
            if entry is None or value not in entry["sha256"]:
                updated[name] = {"sha256": [value], "reason": ""}
        FIXTURE.write_text(json.dumps(dict(sorted(updated.items())), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pinned = updated

    changed = {name: value for name, value in current.items() if name in pinned and value not in pinned[name]["sha256"]}
    unknown = sorted(set(current) - set(pinned))
    unexplained = sorted(name for name, entry in pinned.items() if not entry.get("reason", "").strip())
    assert not changed and not unknown and not unexplained, (
        "Model-facing tool schemas changed. Review the change, then run with UPDATE_TOOL_DIGESTS=1 "
        "and give each updated entry a reason.\n"
        f"changed: {changed}\nnew: {unknown}\nwithout a reason: {unexplained}"
    )
