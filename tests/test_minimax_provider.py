"""MiniMax over its OpenAI-compatible API: catalog, connections, request shape, replay and usage.

Request bodies are read off a mocked HTTP transport behind the real OpenAI SDK client, so they are
what MiniMax would receive. Keys are fixtures; nothing reads a real credential.
"""
from __future__ import annotations

import asyncio
import json
import os
from copy import deepcopy
from dataclasses import replace

import httpx
import pytest
from openai import AsyncOpenAI

from agent.cli import connections, mode_preferences, model_catalog, models, provider_connections
from agent.cli.mode_preferences import apply_reasoning_effort, reasoning_effort_status
from agent.core.msg import ContentBlock, Msg
from agent.runtime import usage as usage_module
from agent.runtime.context import AgentContext
from agent.runtime.llm import LLMClient, LLMConfig, OpenAICompatibleProvider
from agent.runtime.react import ReActAgent
from agent.runtime.tools.registry import ToolDef, ToolRegistry

MAINLAND = "https://api.minimax.cn/v1"
GLOBAL = "https://api.minimax.io/v1"
OTHER = "https://open.bigmodel.cn/api/paas/v4"
LEVELS = ("low", "medium", "high", "xhigh", "max")
AGENT_CAPABILITIES = frozenset({"tools", "reasoning", "thinking-required", "vision", "streaming"})
PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGD4DwABBAEAwS2OUA"
       "AAAABJRU5ErkJggg==")
TOOLS = [{"type": "function", "function": {
    "name": "echo_note", "description": "Echo a note",
    "parameters": {"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]}}}]
LISTING = {"object": "list", "data": [
    {"id": "MiniMax-M4", "object": "model", "created": 1795848530, "owned_by": "minimax"},
    {"id": "MiniMax-M3.1-Flash", "object": "model", "created": 1789556118, "owned_by": "minimax"},
    {"id": "MiniMax-M3", "object": "model", "created": 1780272000, "owned_by": "minimax"},
]}


@pytest.fixture(autouse=True)
def bundled_profiles(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_MODELS_FILE", str(models.DEFAULT_MODELS_PATH))
    monkeypatch.setenv("AGENT_USER_MODELS_FILE", str(tmp_path / "absent.yaml"))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    for name in ("MINIMAX_API_KEY", "MINIMAX_GLOBAL_API_KEY", "MINIMAX_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def run(awaitable):
    return asyncio.run(awaitable)


async def collect(stream):
    return [event async for event in stream]


def config(model="MiniMax-M4", base_url=MAINLAND, levels=LEVELS, **overrides) -> LLMConfig:
    values = {
        "model": model, "base_url": base_url, "api_key": "fixture-minimax-key",
        "provider": "openai-compatible", "capabilities": AGENT_CAPABILITIES,
        "context_limit": 1_000_000, "max_tokens": 131_072, "reasoning_levels": levels,
        "reasoning_effort": "high", "max_retries": 0,
    }
    values.update(overrides)
    return LLMConfig(**values)


def chunk(delta=None, finish=None, usage=None) -> dict:
    choices = [] if delta is None else [{"index": 0, "finish_reason": finish, "delta": {
        "role": "assistant", "name": "MiniMax AI", "audio_content": "", **delta}}]
    return {"id": "066a34c738d29f66", "object": "chat.completion.chunk", "created": 1780154823,
            "model": "MiniMax-M4", "choices": choices, "usage": usage,
            "input_sensitive": False, "output_sensitive": False}


def sse(*chunks) -> httpx.Response:
    body = "".join(f"data: {json.dumps(item)}\n\n" for item in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def answer(text="OK") -> httpx.Response:
    return sse(chunk({"reasoning_content": "brief"}), chunk({"content": text}, finish="stop"))


def completion(text="OK") -> httpx.Response:
    return httpx.Response(200, json={
        "id": "066b366b8e8beeaf", "object": "chat.completion", "created": 1780220779, "model": "MiniMax-M4",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {
            "role": "assistant", "name": "MiniMax AI", "content": text, "reasoning_content": "brief",
            "audio_content": ""}}],
        "usage": {"total_tokens": 20, "prompt_tokens": 12, "completion_tokens": 8,
                  "prompt_tokens_details": {"cached_tokens": 0}},
        "base_resp": {"status_code": 0, "status_msg": ""},
    })


def wired(cfg: LLMConfig, responses: list[httpx.Response]):
    """A real client and provider whose OpenAI SDK sends to a mocked MiniMax."""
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


def mock_listing(monkeypatch, seen: list):
    client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=LISTING)

    monkeypatch.setattr(model_catalog.httpx, "AsyncClient", lambda timeout, **_: client(
        transport=httpx.MockTransport(handler), timeout=timeout))


# Catalog and connections ---------------------------------------------------------------------


@pytest.mark.parametrize("model,levels", [
    ("MiniMax-M4", LEVELS), ("MiniMax-M3.1-Flash", LEVELS), ("MiniMax-M3", ()),
])
def test_bundled_models_restore_offline_with_documented_metadata(monkeypatch, model, levels):
    monkeypatch.setenv("MINIMAX_API_KEY", "fixture-minimax-key")
    entry = model_catalog.configured_model_catalog().resolve_persisted(f"minimax::{model}")
    assert entry is not None and entry.metadata_known
    assert (entry.provider_id, entry.model_id, entry.base_url) == ("minimax", model, MAINLAND)
    assert entry.profile.api_key_env == "MINIMAX_API_KEY"
    assert entry.profile.provider == "openai-compatible"
    assert entry.profile.context_limit == 1_000_000
    assert entry.profile.max_tokens == 131_072
    assert AGENT_CAPABILITIES <= entry.profile.capabilities
    assert entry.profile.reasoning_levels == levels


def test_key_in_environment_adds_minimax_and_unlisted_models_stay_agent_ready(monkeypatch):
    assert not any(endpoint.id == "minimax" for endpoint in model_catalog.provider_endpoints())
    monkeypatch.setenv("MINIMAX_API_KEY", "fixture-minimax-key")
    endpoint = next(e for e in model_catalog.provider_endpoints() if e.id == "minimax")
    assert endpoint.profile.base_url == MAINLAND
    assert endpoint.profile.api_key() == "fixture-minimax-key"
    future, legacy = model_catalog.entries_from_items(
        endpoint, [{"id": "MiniMax-M5-preview"}, {"id": "MiniMax-M3"}], source="live")
    assert future.profile.context_limit == 1_000_000
    assert AGENT_CAPABILITIES <= future.profile.capabilities
    assert future.profile.reasoning_levels == LEVELS
    assert legacy.metadata_known and legacy.profile.reasoning_levels == ()


def test_base_url_override_moves_the_bundled_models_to_the_global_host(monkeypatch):
    monkeypatch.setenv("MINIMAX_API_KEY", "fixture-minimax-key")
    monkeypatch.setenv("MINIMAX_BASE_URL", GLOBAL)
    entry = model_catalog.configured_model_catalog().resolve_persisted("minimax::MiniMax-M4")
    assert entry is not None and entry.metadata_known
    assert entry.base_url == GLOBAL and entry.profile.api_key_env == "MINIMAX_API_KEY"
    assert entry.profile.reasoning_levels == LEVELS


def test_routes_keep_the_two_platforms_and_their_keys_apart(monkeypatch):
    routes = {route.id: route for route in provider_connections.ROUTES}
    assert (routes["minimax"].base_url, routes["minimax"].api_key_env) == (MAINLAND, "MINIMAX_API_KEY")
    assert (routes["minimax-global"].base_url, routes["minimax-global"].api_key_env) == (
        GLOBAL, "MINIMAX_GLOBAL_API_KEY")
    with pytest.raises(ValueError):
        provider_connections.connection_record("minimax", base_url=GLOBAL, api_key="fixture")
    monkeypatch.setenv("MINIMAX_GLOBAL_API_KEY", "fixture-global-key")
    event = {route["id"]: route for route in provider_connections.connection_routes_event()}
    assert event["minimax-global"]["key_available"] and not event["minimax"]["key_available"]
    assert "fixture-global-key" not in json.dumps(event)


@pytest.mark.parametrize("route,base", [("minimax", MAINLAND), ("minimax-global", GLOBAL)])
def test_connecting_either_platform_lists_models_ready_for_agent_use(monkeypatch, route, base):
    seen: list = []
    mock_listing(monkeypatch, seen)
    provider_id, catalog = run(connections.connect_provider(route, api_key="fixture-region-key"))
    assert provider_id == route
    assert str(seen[0].url) == f"{base}/models"
    assert seen[0].headers["Authorization"] == "Bearer fixture-region-key"
    entries = {entry.model_id: entry for entry in catalog.entries if entry.provider_id == route}
    assert set(entries) == {"MiniMax-M4", "MiniMax-M3.1-Flash", "MiniMax-M3"}
    for entry in entries.values():
        assert entry.base_url == base and entry.profile.context_limit == 1_000_000
        assert AGENT_CAPABILITIES <= entry.profile.capabilities
    assert entries["MiniMax-M4"].profile.reasoning_levels == LEVELS
    assert entries["MiniMax-M3.1-Flash"].profile.reasoning_levels == LEVELS
    if route == "minimax":
        assert entries["MiniMax-M3"].profile.reasoning_levels == ()
    assert "fixture-region-key" not in json.dumps([entry.to_event() for entry in catalog.entries])
    assert provider_connections.read_connections()[route]["route_id"] == route


# Request shape -------------------------------------------------------------------------------


@pytest.mark.parametrize("effort", ["low", "high", "xhigh", "max"])
def test_request_sends_effort_and_split_thinking_but_no_tool_choice(effort):
    client, bodies = wired(apply_reasoning_effort(config(), effort), [answer()])
    events = run(collect(client.chat_stream([{"role": "user", "content": "hi"}], TOOLS)))
    assert events[-1]["type"] == "done" and events[-1]["content"] == "OK"
    body, = bodies
    assert body["reasoning_effort"] == effort
    assert body["reasoning_split"] is True
    assert body["tools"] == TOOLS and "tool_choice" not in body
    assert "thinking" not in body and "chat_template_kwargs" not in body
    assert body["max_tokens"] == 131_072
    assert body["stream_options"] == {"include_usage": True}


def test_m3_gets_split_thinking_but_no_effort():
    client, bodies = wired(apply_reasoning_effort(config("MiniMax-M3", levels=()), "low"), [answer()])
    run(collect(client.chat_stream([{"role": "user", "content": "hi"}], TOOLS)))
    body, = bodies
    assert "reasoning_effort" not in body
    assert body["reasoning_split"] is True
    assert "tool_choice" not in body


def test_other_openai_compatible_hosts_keep_their_request_shape():
    cfg = config("glm-5.3-flash", base_url=OTHER)
    client, bodies = wired(cfg, [answer()])
    run(collect(client.chat_stream([{"role": "user", "content": "hi"}], TOOLS)))
    body, = bodies
    assert "reasoning_effort" not in body and "reasoning_split" not in body
    assert body["tool_choice"] == "auto"
    assert client.supports_forced_tool_choice()


def test_forced_and_forbidden_tool_use_without_tool_choice():
    client, bodies = wired(config(), [completion()])
    assert not client.supports_forced_tool_choice()
    result = run(client.chat([{"role": "user", "content": "report now"}], TOOLS, tool_choice="none"))
    assert result["content"] == "OK"
    body, = bodies
    assert "tools" not in body and "tool_choice" not in body


def test_side_requests_lower_effort_instead_of_disabling_thinking():
    client, bodies = wired(apply_reasoning_effort(config(), "max"), [completion(), completion()])
    run(client.chat_limited([{"role": "user", "content": "title"}], max_tokens=256, disable_thinking=True))
    run(client.chat_limited([{"role": "user", "content": "check"}], max_tokens=256, reasoning_effort="high"))
    cheap, chosen = bodies
    assert cheap["reasoning_effort"] == "low"
    assert "thinking" not in cheap and "chat_template_kwargs" not in cheap
    assert chosen["reasoning_effort"] == "high"


def test_image_detail_uses_minimax_values_and_history_is_untouched():
    messages = [{"role": "user", "content": [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": PNG, "detail": "original"}},
        {"type": "image_url", "image_url": {"url": PNG, "detail": "auto"}},
        {"type": "image_url", "image_url": {"url": PNG, "detail": "low"}},
        {"type": "image_url", "image_url": {"url": PNG}},
    ]}]
    before = deepcopy(messages)
    client, bodies = wired(config(), [answer(), answer()])
    run(collect(client.chat_stream(messages)))
    run(collect(client.chat_stream(messages)))
    images = [part["image_url"] for part in bodies[0]["messages"][0]["content"] if part["type"] == "image_url"]
    assert [image.get("detail") for image in images] == ["high", None, "low", None]
    assert bodies[0]["messages"] == bodies[1]["messages"]
    assert messages == before


def test_other_hosts_keep_original_image_detail():
    messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": PNG, "detail": "original"}}]}]
    client, bodies = wired(config("glm-5.3-flash", base_url=OTHER), [answer()])
    run(collect(client.chat_stream(messages)))
    assert bodies[0]["messages"][0]["content"][0]["image_url"]["detail"] == "original"


# Effort status and model switches ------------------------------------------------------------


def test_effort_is_reported_only_for_minimax_models_that_take_it():
    applies = mode_preferences.applies_reasoning_effort
    assert applies("openai-compatible", "MiniMax-M4", base_url=MAINLAND, reasoning_levels=LEVELS)
    assert applies("openai-compatible", "MiniMax-M3.1-Flash", base_url=GLOBAL, reasoning_levels=LEVELS)
    assert not applies("openai-compatible", "MiniMax-M3", base_url=MAINLAND, reasoning_levels=())
    assert not applies("openai-compatible", "glm-5.3-flash", base_url=OTHER, reasoning_levels=LEVELS)
    assert "MiniMax applies it as reasoning_effort" in reasoning_effort_status(config())
    assert "Saved preference only" in reasoning_effort_status(config("MiniMax-M3", levels=()))


def test_switching_models_does_not_carry_reasoning_levels_over():
    client = LLMClient(config())
    client.switch_model("MiniMax-M3", MAINLAND, provider_name="openai-compatible", max_tokens=131_072)
    assert client.config.reasoning_levels == ()
    client.switch_model("MiniMax-M4", MAINLAND, provider_name="openai-compatible", reasoning_levels=LEVELS)
    assert client.config.reasoning_levels == LEVELS
    mode_preferences.set_reasoning_effort(client, "low")
    assert client.config.reasoning_levels == LEVELS and client.config.reasoning_effort == "low"


# Usage ---------------------------------------------------------------------------------------


def test_cached_tokens_reach_the_ledger_and_the_priced_cost(tmp_path):
    settings = tmp_path / "prices.json"
    settings.write_text(json.dumps({"model_prices": {"MiniMax-M4": {"input": 5, "output": 20, "cached_input": 0.3}}}))
    ledger = usage_module.UsageLedger(tmp_path / "usage.sqlite3",
                                      preferences=usage_module.UsagePreferences(settings))
    usage = {"total_tokens": 1500, "prompt_tokens": 1200, "completion_tokens": 300,
             "prompt_tokens_details": {"cached_tokens": 800}}
    client, _ = wired(config(), [sse(chunk({"reasoning_content": "t"}), chunk({"content": "OK"}, finish="stop"),
                                     chunk(None, usage=usage))])
    usage_module.install_usage_ledger(ledger)
    try:
        events = run(collect(client.chat_stream([{"role": "user", "content": "hi"}])))
    finally:
        usage_module.install_usage_ledger(None)
    done = events[-1]
    assert done["usage"]["prompt_cache_hit_tokens"] == 800
    assert done["usage"]["prompt_cache_miss_tokens"] == 400
    entry, = ledger.day()["models"]
    assert (entry["model"], entry["prompt"], entry["completion"], entry["cached"]) == ("MiniMax-M4", 1200, 300, 800)
    assert entry["cost"] == pytest.approx((400 * 5 + 800 * 0.3 + 300 * 20) / 1_000_000)


# Thinking replay and the prompt prefix -------------------------------------------------------


def test_thinking_is_replayed_verbatim_and_every_request_only_appends(tmp_path):
    entry = model_catalog.configured_model_catalog().resolve_persisted("minimax::MiniMax-M4")
    assert entry is not None
    profile = entry.profile
    cfg = apply_reasoning_effort(LLMConfig(
        model=entry.model_id, base_url=entry.base_url, api_key="fixture-minimax-key", provider=profile.provider,
        capabilities=profile.capabilities, context_limit=profile.context_limit, max_retries=0,
        **profile.generation_settings(),
    ), "high")
    thinking = "  The user wants a note echoed.\n\nI'll call echo_note.  \n"
    call = {"index": 0, "id": "call_function_a1nrtksph4pi_1", "type": "function",
            "function": {"name": "echo_note", "arguments": "{\"note\": \"hi\"}"}}
    client, bodies = wired(cfg, [
        sse(chunk({"reasoning_content": thinking[:12]}), chunk({"reasoning_content": thinking[12:]}),
            chunk({"content": "", "tool_calls": [call]}, finish="tool_calls")),
        sse(chunk({"reasoning_content": "Echo came back."}), chunk({"content": "Echo returned: hi"}, finish="stop")),
        # M4 thinks on demand: a simple turn may come back with no reasoning_content at all.
        sse(chunk({"content": "You're welcome."}, finish="stop")),
    ])
    registry = ToolRegistry()
    registry.register(ToolDef(
        name="echo_note", description="Echo a note",
        parameters={"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"],
                    "additionalProperties": False},
        fn=lambda note: f"echo:{note}", risk="read", idempotent=True,
    ))
    agent = ReActAgent("minimax-test", client, registry, system_prompt="Test system", progressive_tools=False)
    session = tmp_path / "minimax-session.json"
    agent.context.set_session(str(session))

    async def turn(text: str):
        return [event async for event in agent.reply_stream(
            Msg(sender="user", role="user", content=[ContentBlock.text(text)]))]

    run(turn("Run echo_note with hi"))
    run(turn("Thanks"))
    assert len(bodies) == 3
    first, second, third = bodies
    assert second["messages"][:len(first["messages"])] == first["messages"]
    assert third["messages"][:len(second["messages"])] == second["messages"]
    tool_turn = second["messages"][len(first["messages"])]
    assert tool_turn["role"] == "assistant" and tool_turn["reasoning_content"] == thinking
    assert tool_turn["tool_calls"][0]["id"] == call["id"]
    reply = third["messages"][len(second["messages"])]
    assert reply["role"] == "assistant" and reply["reasoning_content"] == "Echo came back."
    assert first["tools"] == second["tools"] == third["tools"]
    assert [body["reasoning_effort"] for body in bodies] == ["high"] * 3
    assert all(body["reasoning_split"] is True and "tool_choice" not in body for body in bodies)

    restored = AgentContext()
    restored.set_session(str(session))
    restored.load()
    calls = [m for m in restored.messages if m.get("role") == "assistant" and m.get("tool_calls")]
    assert calls and calls[0]["reasoning_content"] == thinking


def test_disabled_thinking_flags_are_never_sent_to_thinking_required_minimax():
    cfg = replace(config(), capabilities=AGENT_CAPABILITIES)
    client, bodies = wired(cfg, [completion()])
    run(client.chat_limited([{"role": "user", "content": "x"}], max_tokens=64, disable_thinking=True))
    body, = bodies
    assert "thinking" not in body and "chat_template_kwargs" not in body


def test_project_env_key_wins_over_a_stale_shell_key(tmp_path, monkeypatch):
    from agent.cli.environment import load_project_env
    (tmp_path / ".env").write_text(
        "MINIMAX_API_KEY=fixture-env-key\nMINIMAX_GLOBAL_API_KEY=fixture-env-global\n", encoding="utf-8")
    monkeypatch.setenv("MINIMAX_API_KEY", "fixture-stale-shell-key")
    monkeypatch.setenv("MINIMAX_GLOBAL_API_KEY", "fixture-stale-global")
    load_project_env(tmp_path)
    assert os.environ["MINIMAX_API_KEY"] == "fixture-env-key"
    assert os.environ["MINIMAX_GLOBAL_API_KEY"] == "fixture-env-global"


# Retired models and the effort cache note ----------------------------------------------------

RETIRED_IDS = ("MiniMax-M2", "MiniMax-M2.1", "MiniMax-M2.1-highspeed", "MiniMax-M2.5", "MiniMax-M2.5-highspeed",
               "MiniMax-M2.7", "MiniMax-M2.7-highspeed", "M2-her")
CURRENT_IDS = {"MiniMax-M4", "MiniMax-M3.1-Flash", "MiniMax-M3", "MiniMax-M5-preview"}
LISTING_WITH_RETIRED = {"object": "list", "data": [
    *LISTING["data"],
    *({"id": model_id, "object": "model", "created": 1760000000, "owned_by": "minimax"} for model_id in RETIRED_IDS),
    {"id": "MiniMax-M5-preview", "object": "model", "created": 1799999999, "owned_by": "minimax"},
]}


@pytest.mark.parametrize("route", ["minimax", "minimax-global"])
def test_listings_leave_out_the_models_minimax_has_retired(monkeypatch, route):
    client = httpx.AsyncClient
    monkeypatch.setattr(model_catalog.httpx, "AsyncClient", lambda timeout, **_: client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=LISTING_WITH_RETIRED)),
        timeout=timeout))
    provider_id, catalog = run(connections.connect_provider(route, api_key="fixture-region-key"))
    assert {entry.model_id for entry in catalog.entries if entry.provider_id == provider_id} == CURRENT_IDS
    # The cached listing read at the next start leaves them out as well; typing one by hand still works.
    restored = model_catalog.configured_model_catalog()
    assert {entry.model_id for entry in restored.entries if entry.provider_id == provider_id} == CURRENT_IDS
    manual = model_catalog.ModelCatalog((), {}).resolve_persisted(f"{provider_id}::MiniMax-M2.5")
    assert manual is not None and manual.source == "manual"


def test_other_hosts_keep_models_named_like_retired_minimax_ones():
    endpoint = model_catalog.ProviderEndpoint("openrouter", "OpenRouter", models.ModelProfile(
        "https://openrouter.ai/api/v1", 32_768, api_key_env="", capabilities=frozenset({"streaming"})),
        inferred=True)
    entries = model_catalog.entries_from_items(
        endpoint, [{"id": "MiniMax-M2.5"}, {"id": "minimax/minimax-m2.7"}], source="live")
    assert {entry.model_id for entry in entries} == {"MiniMax-M2.5", "minimax/minimax-m2.7"}


def test_effort_status_says_a_change_restarts_the_minimax_prompt_cache():
    assert "without MiniMax's prompt cache" in reasoning_effort_status(config())
    assert "without MiniMax's prompt cache" not in reasoning_effort_status(config("glm-5.3-flash", base_url=OTHER))
