"""Kimi over its OpenAI-compatible APIs: catalog, connections, request shape and replay.

Request bodies are read off a mocked HTTP transport behind the real OpenAI SDK client, so they are
what Kimi would receive. Keys are fixtures; nothing reads a real credential.
"""
from __future__ import annotations

import asyncio
import json
import os
from copy import deepcopy

import httpx
import pytest
from openai import AsyncOpenAI
from test_tool_schema_digests import sent_tools

from agent.cli import connections, model_catalog, models, provider_connections
from agent.cli.mode_preferences import applies_reasoning_effort, apply_reasoning_effort, reasoning_effort_status
from agent.core.msg import ContentBlock, Msg
from agent.runtime.kimi import kimi_request
from agent.runtime.llm import LLMClient, LLMConfig, OpenAICompatibleProvider
from agent.runtime.react import ReActAgent
from agent.runtime.tools.registry import ToolDef, ToolRegistry

CODE = "https://api.kimi.com/coding/v1"
CODE_GLOBAL = "https://api.kimi.ai/coding/v1"
PLATFORM = "https://api.moonshot.cn/v1"
OTHER = "https://open.bigmodel.cn/api/paas/v4"
LEVELS = ("low", "high", "max")
AGENT_CAPABILITIES = frozenset({"tools", "reasoning", "thinking-required", "vision", "streaming"})
TOOLS = [{"type": "function", "function": {
    "name": "echo_note", "description": "Echo a note",
    "parameters": {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}}}]
HELLO = [{"role": "system", "content": "Test system"}, {"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def bundled_profiles(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_MODELS_FILE", str(models.DEFAULT_MODELS_PATH))
    monkeypatch.setenv("AGENT_USER_MODELS_FILE", str(tmp_path / "absent.yaml"))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    for name in ("KIMI_API_KEY", "KIMI_BASE_URL", "MOONSHOT_API_KEY", "MOONSHOT_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def run(awaitable):
    return asyncio.run(awaitable)


async def collect(stream):
    return [event async for event in stream]


def config(model="k3.2-flash", base_url=CODE, levels=LEVELS, **overrides) -> LLMConfig:
    values = {
        "model": model, "base_url": base_url, "api_key": "fixture-kimi-key", "provider": "openai-compatible",
        "capabilities": AGENT_CAPABILITIES, "context_limit": 1_048_576, "max_tokens": 131_072,
        "reasoning_levels": levels, "reasoning_effort": "high", "max_retries": 0,
    }
    values.update(overrides)
    return LLMConfig(**values)


def chunk(delta=None, finish=None, usage=None) -> dict:
    choices = [] if delta is None else [{"index": 0, "finish_reason": finish, "delta": delta}]
    return {"id": "chatcmpl-6adb0ef5ba679679914a2719", "object": "chat.completion.chunk", "created": 1792741109,
            "model": "k3.2-flash", "choices": choices, "usage": usage}


def sse(*chunks) -> httpx.Response:
    body = "".join(f"data: {json.dumps(item)}\n\n" for item in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def answer(text="OK") -> httpx.Response:
    return sse(chunk({"reasoning_content": "brief"}), chunk({"content": text}, finish="stop"))


def completion(text="OK") -> httpx.Response:
    return httpx.Response(200, json={
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1792741109, "model": "k3.2-flash",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {
            "role": "assistant", "content": text, "reasoning_content": "brief"}}],
        "usage": {"total_tokens": 20, "prompt_tokens": 12, "completion_tokens": 8},
    })


def wired(cfg: LLMConfig, responses: list[httpx.Response]):
    """A real client and provider whose OpenAI SDK sends to a mocked Kimi."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) > len(responses):
            return httpx.Response(500, json={"error": {"message": "unexpected extra request"}})
        return responses[len(bodies) - 1]

    provider = OpenAICompatibleProvider(cfg)
    provider._client = AsyncOpenAI(
        api_key=cfg.api_key, base_url=cfg.base_url, max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return LLMClient(cfg, provider=provider), bodies


# Catalog and connections ---------------------------------------------------------------------


@pytest.mark.parametrize("key,base,env,context", [
    ("kimi-code::k3.2-flash", CODE, "KIMI_API_KEY", 1_048_576),
    ("kimi-code::k3.1-pro", CODE, "KIMI_API_KEY", 262_144),
    ("kimi::kimi-k3.1-pro", PLATFORM, "MOONSHOT_API_KEY", 1_048_576),
])
def test_bundled_models_keep_each_platform_with_its_own_key(monkeypatch, key, base, env, context):
    monkeypatch.setenv(env, "fixture-kimi-key")
    entry = model_catalog.configured_model_catalog().resolve_persisted(key)
    assert entry is not None and entry.metadata_known
    assert (entry.base_url, entry.profile.api_key_env, entry.profile.context_limit) == (base, env, context)
    assert AGENT_CAPABILITIES <= entry.profile.capabilities
    assert entry.profile.reasoning_levels == LEVELS


def test_a_membership_key_adds_only_kimi_code(monkeypatch):
    monkeypatch.setenv("KIMI_API_KEY", "fixture-kimi-key")
    endpoints = {endpoint.id: endpoint for endpoint in model_catalog.provider_endpoints()}
    assert endpoints["kimi-code"].profile.api_key() == "fixture-kimi-key"
    assert "kimi" not in endpoints
    unlisted, = model_catalog.entries_from_items(endpoints["kimi-code"], [{"id": "k3-256k"}], source="live")
    assert unlisted.profile.context_limit == 262_144 and unlisted.profile.reasoning_levels == LEVELS
    assert AGENT_CAPABILITIES <= unlisted.profile.capabilities


@pytest.mark.parametrize("route,base,custom", [
    ("kimi-code", CODE, ""), ("kimi", PLATFORM, ""), ("custom", CODE_GLOBAL, CODE_GLOBAL),
])
def test_connecting_lists_models_ready_for_agent_use(monkeypatch, route, base, custom):
    seen: list[httpx.Request] = []
    listing = {"object": "list", "data": [
        {"id": "k3.1-pro", "object": "model", "context_length": 1_048_576, "supports_reasoning": True},
        {"id": "kimi-k3.2-flash", "object": "model", "context_length": 1_048_576},
        {"id": "k3-256k", "object": "model"},
    ]}
    client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=listing)

    monkeypatch.setattr(model_catalog.httpx, "AsyncClient", lambda timeout, **_: client(
        transport=httpx.MockTransport(handler), timeout=timeout))
    provider_id, catalog = run(connections.connect_provider(route, base_url=custom, api_key="fixture-kimi-key"))
    assert str(seen[0].url) == f"{base}/models"
    entries = {entry.model_id: entry for entry in catalog.entries if entry.provider_id == provider_id}
    # The plan behind the key decides K3.1 Pro's window, so the listing wins over the bundled 256K.
    assert {name: entry.profile.context_limit for name, entry in entries.items()} == {
        "k3.1-pro": 1_048_576, "kimi-k3.2-flash": 1_048_576, "k3-256k": 262_144}
    for entry in entries.values():
        assert AGENT_CAPABILITIES <= entry.profile.capabilities
        assert entry.profile.reasoning_levels == LEVELS and entry.profile.max_tokens == 131_072
    assert "fixture-kimi-key" not in json.dumps([entry.to_event() for entry in catalog.entries])


def test_base_url_override_moves_kimi_code_to_the_global_host(monkeypatch):
    monkeypatch.setenv("KIMI_API_KEY", "fixture-kimi-key")
    monkeypatch.setenv("KIMI_BASE_URL", CODE_GLOBAL)
    entry = model_catalog.configured_model_catalog().resolve_persisted("kimi-code::k3.2-flash")
    assert entry is not None and entry.metadata_known and entry.base_url == CODE_GLOBAL


def test_project_env_keys_win_over_stale_shell_keys(tmp_path, monkeypatch):
    from agent.cli.environment import load_project_env
    (tmp_path / ".env").write_text("KIMI_API_KEY=fixture-code\nMOONSHOT_API_KEY=fixture-platform\n", encoding="utf-8")
    monkeypatch.setenv("KIMI_API_KEY", "fixture-stale")
    monkeypatch.setenv("MOONSHOT_API_KEY", "fixture-stale")
    load_project_env(tmp_path)
    assert (os.environ["KIMI_API_KEY"], os.environ["MOONSHOT_API_KEY"]) == ("fixture-code", "fixture-platform")


def test_keys_are_only_offered_for_their_own_route(monkeypatch):
    monkeypatch.setenv("MOONSHOT_API_KEY", "fixture-platform")
    event = {route["id"]: route for route in provider_connections.connection_routes_event()}
    assert event["kimi"]["key_available"] and not event["kimi-code"]["key_available"]


# Request shape -------------------------------------------------------------------------------


@pytest.mark.parametrize("base", [CODE, PLATFORM])
@pytest.mark.parametrize("effort,sent", [("low", "low"), ("high", "high"), ("xhigh", "max"), ("max", "max")])
def test_effort_is_sent_as_a_level_kimi_has(base, effort, sent):
    client, bodies = wired(apply_reasoning_effort(config(base_url=base), effort), [answer()])
    events = run(collect(client.chat_stream(HELLO, TOOLS)))
    assert events[-1]["type"] == "done" and events[-1]["content"] == "OK"
    body, = bodies
    assert body["reasoning_effort"] == sent
    assert body["tools"] == TOOLS and body["tool_choice"] == "auto"
    assert body["stream_options"] == {"include_usage": True}


def test_fixed_sampling_parameters_are_never_sent():
    """Kimi answers another value than its own with an error; personas, modes and side requests set them."""
    client, bodies = wired(config(top_k=20, min_p=0.1), [answer(), completion()])
    run(collect(client.chat_stream(HELLO, TOOLS, generation_overrides={
        "temperature": 0.8, "top_p": 0.9, "presence_penalty": 0.5})))
    run(client.chat_limited(HELLO, max_tokens=256, temperature=0.1, disable_thinking=True))
    for body in bodies:
        assert not {"temperature", "top_p", "top_k", "min_p", "presence_penalty"} & body.keys()
        assert "thinking" not in body and "chat_template_kwargs" not in body
    assert bodies[1]["reasoning_effort"] == "low", "thinking cannot be turned off, so a side request lowers it"


def test_a_named_tool_is_not_forced_but_no_tools_is_said():
    client, bodies = wired(config(), [completion()])
    assert not client.supports_forced_tool_choice()
    run(client.chat(HELLO, TOOLS, tool_choice="none"))
    assert bodies[0]["tools"] == TOOLS and bodies[0]["tool_choice"] == "none"


def test_a_conversation_begun_with_another_model_can_continue_on_kimi():
    call = {"id": "toolu_1", "type": "function", "function": {"name": "echo_note", "arguments": "{\"note\": \"a\"}"}}
    history = [
        *HELLO,
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "toolu_1", "content": "a"},
        {"role": "assistant", "content": "", "reasoning_content": "", "tool_calls": [{**call, "id": "toolu_2"}]},
        {"role": "tool", "tool_call_id": "toolu_2", "content": "a"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA", "detail": "original"}}]},
    ]
    before = deepcopy(history)
    client, bodies = wired(config(), [answer()])
    run(collect(client.chat_stream(history, TOOLS)))
    sent = bodies[0]["messages"]
    assert [m["reasoning_content"] for m in sent if m.get("tool_calls")] == [" ", " "]
    assert "reasoning_content" not in sent[6]
    assert sent[7]["content"][1]["image_url"] == {"url": "data:image/png;base64,AAAA"}
    assert history == before, "the stored conversation is untouched"


def test_the_cache_key_follows_the_conversation():
    client, bodies = wired(config(), [answer(), answer(), answer()])
    longer = [*HELLO, {"role": "assistant", "content": "OK"}, {"role": "user", "content": "more"}]
    other = [HELLO[0], {"role": "user", "content": "something else"}]
    for messages in (HELLO, longer, other):
        run(collect(client.chat_stream(messages, TOOLS)))
    first, second, third = (body["prompt_cache_key"] for body in bodies)
    assert first == second != third


def test_other_openai_compatible_hosts_keep_their_request_shape():
    client, bodies = wired(config("glm-5.3-flash", base_url=OTHER, temperature=0.7), [answer()])
    run(collect(client.chat_stream(HELLO, TOOLS)))
    assert bodies[0]["temperature"] == 0.7
    assert not {"reasoning_effort", "prompt_cache_key"} & bodies[0].keys()
    assert client.supports_forced_tool_choice()


# Tool schemas --------------------------------------------------------------------------------


def violations(node, path="") -> list[str]:
    """Places where a schema leaves what Kimi validates tools against."""
    found = []
    combined = {"anyOf", "oneOf", "allOf", "$ref"} & node.keys()
    if not isinstance(node.get("type"), str) and not combined:
        found.append(f"{path}: no single type")
    if "anyOf" in node and "type" in node:
        found.append(f"{path}: type beside anyOf")
    if any(value is None or value == "" for value in node.get("enum", [])):
        found.append(f"{path}: empty enum value")
    if node.get("type") == "object" and not set(node.get("required", ["?"])) <= set(node.get("properties", {})):
        found.append(f"{path}: required")
    children = [(f"{path}.{name}", child) for name, child in node.get("properties", {}).items()]
    children += [(f"{path}[]", node[key]) for key in ("items", "additionalProperties") if isinstance(node.get(key), dict)]
    children += [(f"{path}|{i}", child) for key in ("anyOf", "oneOf", "allOf") for i, child in enumerate(node.get(key, []))]
    return found + [item for name, child in children for item in violations(child, name)]


def projected(tools: list[dict]) -> list[dict]:
    return kimi_request({"messages": HELLO, "tools": tools})["tools"]


def test_every_tool_astra_offers_fits_kimis_schema_rules(tmp_path):
    tools = sent_tools(tmp_path)
    before = deepcopy(tools)
    sent = projected(tools)
    assert [tool["function"]["name"] for tool in sent] == [tool["function"]["name"] for tool in tools]
    assert [item for tool in sent for item in violations(tool["function"]["parameters"], tool["function"]["name"])] == []
    assert any(violations(tool["function"]["parameters"]) for tool in tools), "the projection has nothing to do"
    assert tools == before
    assert projected(tools) == sent, "equal requests keep an equal prefix"


def test_schemas_from_other_servers_are_rewritten_without_losing_their_meaning():
    tool, bare = projected([
        {"type": "function", "function": {"name": "mcp_tool", "parameters": {"type": "object", "properties": {
            "limit": {"type": ["integer", "null"], "description": "How many", "minimum": 1},
            "sort": {"enum": ["", "new", None]},
            "target": {"type": "string", "anyOf": [{"pattern": "^a"}, {"pattern": "^b"}]},
            "type": {"description": "A property that is called type"},
        }, "required": ["limit", "gone"]}}},
        {"type": "function", "function": {"name": "no_arguments"}},
    ])
    assert tool["function"]["parameters"] == {"type": "object", "required": ["limit"], "properties": {
        "limit": {"description": "How many", "anyOf": [{"type": "integer", "minimum": 1}, {"type": "null"}]},
        "sort": {"type": "string", "enum": ["new"]},
        "target": {"anyOf": [{"type": "string", "pattern": "^a"}, {"type": "string", "pattern": "^b"}]},
        "type": {"type": "string", "description": "A property that is called type"},
    }}
    assert bare["function"]["parameters"] == {"type": "object", "properties": {}, "required": []}


# Effort status and replay --------------------------------------------------------------------


def test_effort_status_covers_kimi():
    assert applies_reasoning_effort("openai-compatible", "k3.2-flash", base_url=CODE, reasoning_levels=LEVELS)
    status = reasoning_effort_status(config())
    assert "Kimi applies it as reasoning_effort" in status and "without Kimi's prompt cache" in status


def test_thinking_is_replayed_verbatim_and_every_request_only_appends(tmp_path):
    entry = model_catalog.configured_model_catalog().resolve_persisted("kimi-code::k3.2-flash")
    assert entry is not None
    cfg = apply_reasoning_effort(LLMConfig(
        model=entry.model_id, base_url=entry.base_url, api_key="fixture-kimi-key", provider=entry.profile.provider,
        capabilities=entry.profile.capabilities, context_limit=entry.profile.context_limit, max_retries=0,
        **entry.profile.generation_settings(),
    ), "high")
    thinking = "  The user wants a note echoed.\n\nI'll call echo_note.  \n"

    def call(number: int) -> dict:
        return {"index": 0, "id": f"echo_note_{number}_995b2511", "type": "function",
                "function": {"name": "echo_note", "arguments": json.dumps({"note": str(number)})}}

    client, bodies = wired(cfg, [
        sse(chunk({"reasoning_content": thinking[:12]}), chunk({"reasoning_content": thinking[12:]}),
            chunk({"content": "", "tool_calls": [call(0)]}, finish="tool_calls")),
        sse(chunk({"content": "", "tool_calls": [call(1)]}, finish="tool_calls")),  # a call without thinking first
        answer("Echoed."),
        answer("You're welcome."),
    ])
    registry = ToolRegistry()
    registry.register(ToolDef(
        name="echo_note", description="Echo a note",
        parameters={"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"],
                    "additionalProperties": False},
        fn=lambda note: f"echo:{note}", risk="read", idempotent=True,
    ))
    agent = ReActAgent("kimi-test", client, registry, system_prompt="Test system", progressive_tools=False)
    agent.context.set_session(str(tmp_path / "kimi-session.json"))

    async def turn(text: str):
        return [event async for event in agent.reply_stream(
            Msg(sender="user", role="user", content=[ContentBlock.text(text)]))]

    run(turn("Run echo_note twice"))
    run(turn("Thanks"))
    assert len(bodies) == 4
    for earlier, later in zip(bodies, bodies[1:]):
        assert later["messages"][:len(earlier["messages"])] == earlier["messages"]
        assert later["tools"] == earlier["tools"]
        assert later["prompt_cache_key"] == earlier["prompt_cache_key"]
        assert later["reasoning_effort"] == "high"
    calls = [message for message in bodies[-1]["messages"] if message.get("tool_calls")]
    assert [message["reasoning_content"] for message in calls] == [thinking, " "]
    stored = [message for message in agent.context.messages if message.get("tool_calls")]
    assert "reasoning_content" not in stored[1], "the placeholder is only on the wire"
