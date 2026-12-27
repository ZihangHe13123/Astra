"""Switching a live model has the same request limits as cold-starting that model."""
from types import SimpleNamespace

import pytest

from agent.cli import connections
from agent.cli.backend import _apply_reloaded_model_profile
from agent.cli.models import ModelProfile
from agent.runtime.codex_auth import BASE_URL
from agent.runtime.llm import LLMClient, LLMConfig


@pytest.fixture(autouse=True)
def isolate_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    for key in ("LLM_TIMEOUT", "LLM_IDLE_TIMEOUT", "LLM_CONNECT_TIMEOUT", "LLM_OVERALL_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)


def _timeouts(client):
    cfg = client.config
    return cfg.timeout, cfg.connect_timeout, cfg.idle_timeout, cfg.overall_timeout, cfg.stream_overall_timeout


@pytest.mark.parametrize("start", ["openai-compatible", "anthropic-api", "google-gemini"])
@pytest.mark.parametrize("destination,url", [
    ("claude-code", "claude-code://local"),
    ("openai-codex", BASE_URL),
])
@pytest.mark.parametrize("switch", ["profile", "reload"])
def test_switch_and_return_follow_each_providers_defaults(start, destination, url, switch):
    initial = LLMConfig(model="remote", provider=start, base_url="https://model.example.invalid/v1")
    client = LLMClient(initial)
    before = _timeouts(client)
    assert before[-2:] == (600.0, 0.0)
    direct = LLMClient(LLMConfig(provider=destination, model="other", base_url=url))
    assert _timeouts(direct)[-2:] == (None, None)
    agent = SimpleNamespace(llm=client, context=SimpleNamespace(max_prompt_tokens=1),
                            invalidate_tool_schema_cache=lambda: None)
    profile = ModelProfile(url, 272_000, model_id="other", provider=destination, api_key_env="")
    if switch == "profile":
        connections.switch_to_profile(agent, "other", profile, valid_models={"other"})
    else:
        entry = SimpleNamespace(profile=profile, model_id="other", base_url=url)
        _apply_reloaded_model_profile(agent, entry, "")
    assert _timeouts(client) == _timeouts(direct)
    client.switch_model(initial.model, initial.base_url, provider_name=start)
    assert _timeouts(client) == before


@pytest.mark.parametrize("settings", [
    {"overall_timeout": 600, "stream_overall_timeout": 0},
    {"overall_timeout": 23, "stream_overall_timeout": 43},
    {"overall_timeout": 0},
    {"stream_overall_timeout": 1.25},
    {"timeout": 180, "idle_timeout": 72, "connect_timeout": 17},
])
def test_explicit_limits_survive_even_when_they_equal_a_provider_default(settings):
    expected = LLMConfig(**settings)
    client = LLMClient(LLMConfig(**settings))
    client.switch_model("local", "http://127.0.0.1:8080/v1")
    client.switch_model("gpt", BASE_URL, provider_name="openai-codex")
    assert _timeouts(client) == _timeouts(SimpleNamespace(config=expected))


def test_explicit_switch_limits_and_live_edits_take_precedence():
    client = LLMClient(LLMConfig())
    client.config.overall_timeout = 43
    client.switch_model("opus", "claude-code://local", provider_name="claude-code", stream_overall_timeout=12)
    assert _timeouts(client)[-2:] == (43, 12)
    client.switch_model("gpt", BASE_URL, provider_name="openai-codex")
    assert _timeouts(client)[-2:] == (43, 12)


def test_environment_deadlines_are_resolved_by_the_target_adapter(monkeypatch):
    monkeypatch.setenv("LLM_OVERALL_TIMEOUT", "32")
    monkeypatch.setenv("LLM_TIMEOUT", "125")
    monkeypatch.setenv("LLM_IDLE_TIMEOUT", "45")
    monkeypatch.setenv("LLM_CONNECT_TIMEOUT", "28")
    client = LLMClient(LLMConfig(overall_timeout=11, stream_overall_timeout=19))
    assert _timeouts(client) == (125, 28, 45, 32, 32)
    client.switch_model("opus", "claude-code://local", provider_name="claude-code")
    assert _timeouts(client) == (600, 30, 120, 11, 19)
    client.switch_model("remote", "https://example.invalid", provider_name="openai-compatible")
    assert _timeouts(client) == (125, 28, 45, 32, 32)


def test_remote_local_remote_resets_only_the_resolved_defaults():
    client = LLMClient(LLMConfig())
    before = _timeouts(client)
    client.switch_model("local", "http://localhost:8080/v1")
    assert _timeouts(client) == _timeouts(LLMClient(LLMConfig(base_url="http://localhost:8080/v1")))
    client.switch_model("remote", "https://model.example.invalid")
    assert _timeouts(client) == before


@pytest.mark.parametrize("destination,url", [
    ("claude-code", "claude-code://local"),
    ("openai-codex", BASE_URL),
])
@pytest.mark.parametrize("limits", [
    {}, {"overall_timeout": 600, "stream_overall_timeout": 0},
    {"overall_timeout": 23, "stream_overall_timeout": 43},
])
def test_cloning_a_live_client_for_a_worker_keeps_the_original_limits(destination, url, limits):
    from agent.runtime.tools.delegate import _worker_llm

    parent = LLMClient(LLMConfig(model="remote", base_url="https://model.example.invalid/v1", **limits))
    before = _timeouts(parent)
    worker = _worker_llm(parent, {})
    assert worker is not parent and _timeouts(worker) == before
    worker.switch_model("other", url, provider_name=destination)
    direct = LLMClient(LLMConfig(model="other", base_url=url, provider=destination, **limits))
    assert _timeouts(worker) == _timeouts(direct)
    assert parent.config.provider == "openai-compatible" and _timeouts(parent) == before


def test_a_worker_cache_distinguishes_explicit_limits_even_if_the_http_values_match():
    from agent.runtime.tools.delegate import _worker_llm

    parent = LLMClient(LLMConfig(model="remote", base_url="https://model.example.invalid/v1"))
    cache = {}
    default = _worker_llm(parent, cache)
    parent.switch_model("remote", overall_timeout=600, stream_overall_timeout=0)
    explicit = _worker_llm(parent, cache)
    assert _timeouts(default) == _timeouts(explicit)
    explicit.switch_model("other", BASE_URL, provider_name="openai-codex")
    default.switch_model("other", BASE_URL, provider_name="openai-codex")
    assert _timeouts(explicit)[-2:] == (600, 0)
    assert _timeouts(default)[-2:] == (None, None)
