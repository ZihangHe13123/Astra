"""Persist reasoning intensity independently of model budgets and tool exposure."""

from agent.runtime.paths import state_path

import json
import os
from dataclasses import replace
from pathlib import Path

from agent.runtime.json_preferences import update_preferences

from agent.runtime.deepseek import is_deepseek_model
from agent.runtime.gemini_wire import supports_thinking
from agent.runtime.kimi import is_kimi_endpoint
from agent.runtime.llm import LLMConfig
from agent.runtime.minimax import is_minimax_endpoint
from agent.runtime.reasoning_efforts import DEFAULT_REASONING_EFFORT, REASONING_EFFORTS

_LEGACY_MODES = {"coding": "max", "chat": "high"}
EFFORT_USAGE = "Usage: /effort [low|high|xhigh|max]"


def _settings_path() -> Path:
    override = os.getenv("AGENT_SETTINGS_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    return state_path("settings.json")


def _read_settings() -> dict:
    try:
        data = json.loads(_settings_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def read_reasoning_effort() -> str:
    data = _read_settings()
    if "reasoning_effort" in data:
        effort = data["reasoning_effort"]
        return effort if effort in REASONING_EFFORTS else DEFAULT_REASONING_EFFORT
    legacy = data.get("agent_mode")
    return _LEGACY_MODES.get(legacy, DEFAULT_REASONING_EFFORT) if isinstance(legacy, str) else DEFAULT_REASONING_EFFORT


def _validate(effort: str) -> None:
    if effort not in REASONING_EFFORTS:
        raise ValueError(f"Unknown reasoning effort: {effort}. {EFFORT_USAGE}")


def save_reasoning_effort(effort: str) -> Path:
    """Save the intensity and retire both old mode keys without touching other settings."""
    _validate(effort)
    def change(data):
        data["reasoning_effort"] = effort
        data.pop("agent_mode", None)
        data.pop("code_mode", None)
    return update_preferences(_settings_path(), change)


def apply_reasoning_effort(config: LLMConfig, effort: str | None = None) -> LLMConfig:
    effort = read_reasoning_effort() if effort is None else effort
    _validate(effort)
    return replace(config, reasoning_effort=effort)


def set_reasoning_effort(llm, effort: str) -> None:
    """Switch only effort, preserving the model's context limit and output allowance."""
    _validate(effort)
    config, provider = llm.config, llm.provider
    llm.switch_model(
        config.model,
        reasoning_effort=effort,
        context_limit=config.context_limit,
    )
    try:
        save_reasoning_effort(effort)
    except OSError:
        llm.config, llm.provider = config, provider
        raise


def applies_reasoning_effort(
    provider: str, model: str, *, base_url: str = "", reasoning_levels: tuple[str, ...] = (),
) -> bool:
    """Whether the model's adapter sends the effort with its requests; for any other it is only kept.
    Google AI Studio sends a thinking setting only to the Gemini models that think (2.5 and later)."""
    if provider == "google-gemini":
        return supports_thinking(model)
    if provider == "anthropic-api":
        from agent.runtime.anthropic_wire import adaptive_thinking
        return adaptive_thinking(model)
    if provider == "openai-compatible" and (is_minimax_endpoint(base_url) or is_kimi_endpoint(base_url)):
        return bool(reasoning_levels)
    return provider in {"openai-codex", "claude-code"} or is_deepseek_model(model)


def reasoning_effort_status(config: LLMConfig) -> str:
    text = f"Reasoning effort: {config.reasoning_effort}"
    if not applies_reasoning_effort(
        config.provider, config.model, base_url=config.base_url, reasoning_levels=config.reasoning_levels,
    ):
        text += "\nSaved preference only; the current model adapter does not apply reasoning effort."
    elif config.provider == "openai-codex":
        text += ("\nCodex returns reasoning summaries; max uses the model's highest advertised effort, "
                 "and xhigh the highest one up to xhigh.")
    elif config.provider == "claude-code":
        text += "\nClaude Code applies it as --effort (low, medium, high, xhigh, max)."
    elif config.provider == "anthropic-api":
        text += ("\nThe Claude API applies it as output_config.effort (low, medium, high, xhigh, max); "
                 "a model without a level uses the highest one below it.")
    elif config.provider == "google-gemini":
        text += ("\nGoogle AI Studio applies it as thinkingLevel (low, medium, high; xhigh only on "
                 "Gemini 4 Neon and Hydrogen; max uses the model's highest supported level).")
    elif config.provider == "openai-compatible" and is_minimax_endpoint(config.base_url):
        text += ("\nMiniMax applies it as reasoning_effort (low, high, xhigh, max); "
                 "thinking cannot be turned off, so low is the cheapest setting. A change during a "
                 "conversation makes the next request read the whole conversation again without "
                 "MiniMax's prompt cache.")
    elif config.provider == "openai-compatible" and is_kimi_endpoint(config.base_url):
        text += ("\nKimi applies it as reasoning_effort (low, high, max; xhigh runs as max); thinking cannot "
                 "be turned off, and Kimi recommends high for everyday work. A change during a conversation "
                 "makes the next request read the whole conversation again without Kimi's prompt cache.")
    elif config.reasoning_effort == "xhigh":
        text += "\nDeepSeek runs xhigh as high."
    return text
