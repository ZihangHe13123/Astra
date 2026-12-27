"""Provider connection presets and installation-private credential storage."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit

from agent.runtime.kimi import is_kimi_endpoint
from agent.runtime.paths import state_path
from .models import ModelProfile


@dataclass(frozen=True)
class ConnectionRoute:
    id: str
    provider: str
    label: str
    base_url: str
    api_key_env: str
    auth_mode: str = "api-key"


# Routes are separate connections: a plan key is never retried on a billable API.
ROUTES = (
    ConnectionRoute("codex", "ChatGPT / Codex", "Subscription · sign in with ChatGPT",
                    "https://chatgpt.com/backend-api/codex", "", "oauth"),
    # The official claude CLI signs its own requests; Astra never sees the Claude login.
    ConnectionRoute("claude-code", "Claude / Claude Code", "Subscription · your signed-in claude CLI",
                    "claude-code://local", "", "oauth"),
    ConnectionRoute("claude-api", "Claude API", "API key · Anthropic Console, billed per token",
                    "https://api.anthropic.com/v1", "CLAUDE_API_KEY"),
    ConnectionRoute("gemini", "Google AI Studio", "Gemini API",
                    "https://generativelanguage.googleapis.com/v1beta", "GEMINI_API_KEY"),
    ConnectionRoute("deepseek", "DeepSeek", "API", "https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    ConnectionRoute("qwen38", "Qwen / Model Studio", "Token Plan · Beijing", "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1", "QWEN38_API_KEY"),
    ConnectionRoute("qwen-token-sg", "Qwen / Model Studio", "Token Plan · Singapore", "https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1", "QWEN_TOKEN_SG_API_KEY"),
    ConnectionRoute("qwen-api", "Qwen / Model Studio", "Regular API · enter workspace / region URL", "", "DASHSCOPE_API_KEY"),
    ConnectionRoute("zhipu", "Zhipu", "API", "https://open.bigmodel.cn/api/paas/v4", "ZHIPU_API_KEY"),
    ConnectionRoute("zhipu-coding", "Zhipu", "Coding Plan", "https://open.bigmodel.cn/api/coding/paas/v4", "ZHIPU_CODING_API_KEY"),
    ConnectionRoute("hunyuan", "Hunyuan", "TokenHub", "https://tokenhub.tencentmaas.com/v1", "HUNYUAN_API_KEY"),
    # One host serves both a pay-as-you-go API key and an M Plan key; keys are tied to their platform.
    ConnectionRoute("minimax", "MiniMax", "API / M Plan · Mainland China (platform.minimax.cn)",
                    "https://api.minimax.cn/v1", "MINIMAX_API_KEY"),
    ConnectionRoute("minimax-global", "MiniMax", "API / M Plan · Global (platform.minimax.io)",
                    "https://api.minimax.io/v1", "MINIMAX_GLOBAL_API_KEY"),
    # Two platforms whose keys do not mix: a membership key (sk-kimi-...) and a pay-as-you-go key.
    ConnectionRoute("kimi-code", "Kimi", "Kimi Code membership · key from the Kimi Code console",
                    "https://api.kimi.com/coding/v1", "KIMI_API_KEY"),
    ConnectionRoute("kimi", "Kimi", "API · billed per token (platform.kimi.com)",
                    "https://api.moonshot.cn/v1", "MOONSHOT_API_KEY"),
    ConnectionRoute("openrouter", "OpenRouter", "API", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    ConnectionRoute("custom", "Custom OpenAI-compatible", "Enter base URL", "", "LLM_API_KEY"),
)


def private_json_write(path: Path, data: dict) -> None:
    """Replace atomically, with owner-only POSIX permissions, including the temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def connections_path() -> Path:
    override = os.getenv("AGENT_CONNECTIONS_DIR", "").strip()
    return Path(override).expanduser() if override else state_path("connections")


# settings.json key for where a Claude Code conversation compacts, read when its profile is built
# (so at the next start). Unset, the provider's own line applies (CLAUDE_CODE_COMPACT_TOKENS).
CLAUDE_CODE_COMPACT_SETTING = "claude_code_compact_tokens"
# Below this a conversation would compact every few turns; above it each request's replay of the
# earlier turns gets close to the model's window and takes minutes (prompt_budget.py).
CLAUDE_CODE_COMPACT_RANGE = (50_000, 900_000)


def claude_code_compact_tokens() -> int | None:
    """The configured compaction line for Claude Code models, or None for the default."""
    override = os.getenv("AGENT_SETTINGS_PATH", "").strip()
    path = (Path(override).expanduser() if override
            else state_path("settings.json", root=Path(__file__).resolve().parents[2]))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict) or CLAUDE_CODE_COMPACT_SETTING not in data:
        return None
    value = data[CLAUDE_CODE_COMPACT_SETTING]
    low, high = CLAUDE_CODE_COMPACT_RANGE
    if type(value) is int and low <= value <= high:
        return value
    logging.getLogger(__name__).warning(
        "Ignoring %s=%r in %s: it must be a whole number of tokens from %d to %d",
        CLAUDE_CODE_COMPACT_SETTING, value, path.name, low, high)
    return None


def read_connections() -> dict[str, dict]:
    records = {}
    for path in sorted(connections_path().glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("version") != 1 or not isinstance(data.get("connection"), dict):
                raise ValueError
            records[path.stem] = data["connection"]
        except (OSError, ValueError, AttributeError, UnicodeError):
            logging.getLogger(__name__).warning("Ignoring unreadable provider connection file: %s", path.name)
    return records


def validate_base_url(value: str) -> str:
    if value.strip() == "claude-code://local":
        return "claude-code://local"
    url = value.strip().rstrip("/")
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or any(c.isspace() or ord(c) < 32 for c in url) or "{" in url or "}" in url):
        raise ValueError("Use an HTTP(S) API base URL without credentials, query or placeholders.")
    if url.endswith(("/models", "/chat/completions")):
        raise ValueError("Use the API base URL, without /models or /chat/completions.")
    return url


def connection_record(route_id: str, *, base_url: str = "", api_key: str = "", api_key_env: str = "") -> tuple[str, dict]:
    route = next((r for r in ROUTES if r.id == route_id), None)
    if route is None:
        raise ValueError("Unknown provider route. Reopen /connect.")
    url = validate_base_url(base_url or route.base_url)
    if route.base_url and url != route.base_url:
        raise ValueError("Use Custom OpenAI-compatible for a different endpoint.")
    if route.auth_mode == "oauth":
        if api_key or api_key_env:
            raise ValueError(f"{route.provider} uses its own sign-in, not an API key.")
        return route.id, {"label": f"{route.provider} · {route.label}", "base_url": url,
                         "route_id": route.id, "auth_mode": "oauth"}
    if api_key_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", api_key_env):
        raise ValueError("Enter an environment variable name, not its value.")
    if any(ord(c) < 32 or ord(c) == 127 for c in api_key) or len(api_key) > 8192:
        raise ValueError("Invalid API key.")
    if api_key and api_key_env:
        raise ValueError("Choose an API key or an environment reference.")
    if api_key_env and not os.getenv(api_key_env, "").strip():
        raise ValueError(f"Environment variable {api_key_env} is empty in this process.")
    if not api_key and not api_key_env and urlsplit(url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Enter an API key or use an existing environment variable.")
    provider_id = route.id if route.base_url else f"{route.id}-{hashlib.sha256(url.encode()).hexdigest()[:10]}"
    return provider_id, {"label": f"{route.provider} · {route.label}", "base_url": url,
                         "api_key": api_key.strip(), "api_key_env": api_key_env, "route_id": route.id}


def minimax_endpoint_profile(
    base_url: str,
    *,
    api_key_env: str,
    api_key_resolver: Callable[[], str] | None,
    provider_id: str,
    label: str,
) -> ModelProfile:
    """Describe MiniMax chat models returned by a listing without model metadata."""
    from agent.runtime.minimax import CONTEXT_LIMIT, MAX_OUTPUT_TOKENS, MINIMAX_EFFORTS

    return ModelProfile(
        base_url=base_url,
        context_limit=CONTEXT_LIMIT,
        max_tokens=MAX_OUTPUT_TOKENS,
        api_key_env=api_key_env,
        api_key_resolver=api_key_resolver,
        catalog_provider=provider_id,
        provider_label=label,
        capabilities=frozenset({"streaming", "tools", "reasoning", "thinking-required", "vision"}),
        reasoning_levels=MINIMAX_EFFORTS,
    )


def kimi_endpoint_profile(
    base_url: str,
    *,
    api_key_env: str,
    api_key_resolver: Callable[[], str] | None,
    provider_id: str,
    label: str,
) -> ModelProfile:
    """Describe Kimi chat models without a bundled profile; a listing gives each one's context length."""
    from agent.runtime.kimi import CONTEXT_LIMIT, KIMI_EFFORTS, MAX_OUTPUT_TOKENS

    return ModelProfile(
        base_url=base_url,
        context_limit=CONTEXT_LIMIT,
        max_tokens=MAX_OUTPUT_TOKENS,
        api_key_env=api_key_env,
        api_key_resolver=api_key_resolver,
        catalog_provider=provider_id,
        provider_label=label,
        capabilities=frozenset({"streaming", "tools", "reasoning", "thinking-required", "vision"}),
        reasoning_levels=KIMI_EFFORTS,
    )


def record_profile(provider_id: str, record: dict) -> ModelProfile:
    if record.get("route_id") == "claude-code":
        from agent.runtime.claude_code_provider import BASE_URL, claude_command
        return ModelProfile(base_url=BASE_URL, context_limit=1_000_000, provider="claude-code",
            api_key_env="", api_key_resolver=lambda: "claude-cli" if claude_command() else "",
            catalog_provider=provider_id, provider_label=str(record["label"]),
            capabilities=frozenset({"streaming", "tools", "reasoning", "vision"}),
            reasoning_levels=("low", "medium", "high", "xhigh", "max"),
            auto_compact_token_limit=claude_code_compact_tokens())
    if record.get("route_id") == "codex":
        from agent.runtime.codex_auth import BASE_URL, credential_hint
        return ModelProfile(base_url=BASE_URL, context_limit=32_768, provider="openai-codex",
            api_key_env="", api_key_resolver=credential_hint,
            catalog_provider=provider_id, provider_label=str(record["label"]),
            capabilities=frozenset({"streaming", "tools", "reasoning"}))
    if record.get("route_id") == "claude-api":
        from agent.runtime.anthropic_wire import DEFAULT_CONTEXT_LIMIT, DEFAULT_MAX_OUTPUT_TOKENS, EFFORTS, PROVIDER_NAME
        return ModelProfile(
            base_url=validate_base_url(record["base_url"]),
            context_limit=DEFAULT_CONTEXT_LIMIT,
            max_tokens=DEFAULT_MAX_OUTPUT_TOKENS,
            provider=PROVIDER_NAME,
            api_key_env=record.get("api_key_env", ""),
            api_key_resolver=lambda: str(record.get("api_key", "")),
            catalog_provider=provider_id,
            provider_label=str(record["label"]),
            capabilities=frozenset({"streaming", "tools", "reasoning", "vision"}),
            reasoning_levels=EFFORTS,
        )
    if record.get("route_id") in {"minimax", "minimax-global"}:
        return minimax_endpoint_profile(
            validate_base_url(record["base_url"]),
            api_key_env=record.get("api_key_env", ""),
            api_key_resolver=lambda: str(record.get("api_key", "")),
            provider_id=provider_id,
            label=str(record["label"]),
        )
    if record.get("route_id") == "gemini":
        from agent.runtime.gemini_wire import (
            DEFAULT_CONTEXT_LIMIT,
            DEFAULT_SYNC_MAX_OUTPUT_TOKENS,
            GEMINI_4_LEVELS,
            PROVIDER_NAME,
        )
        return ModelProfile(
            base_url=validate_base_url(record["base_url"]),
            context_limit=DEFAULT_CONTEXT_LIMIT,
            max_tokens=DEFAULT_SYNC_MAX_OUTPUT_TOKENS,
            provider=PROVIDER_NAME,
            api_key_env=record.get("api_key_env", ""),
            api_key_resolver=lambda: str(record.get("api_key", "")),
            catalog_provider=provider_id,
            provider_label=str(record["label"]),
            capabilities=frozenset({"streaming", "tools", "reasoning", "vision"}),
            reasoning_levels=GEMINI_4_LEVELS,
        )
    # By host, so that Custom with a global Kimi address (api.kimi.ai, api.moonshot.ai) gets it as well.
    if is_kimi_endpoint(record["base_url"]):
        return kimi_endpoint_profile(
            validate_base_url(record["base_url"]),
            api_key_env=record.get("api_key_env", ""),
            api_key_resolver=lambda: str(record.get("api_key", "")),
            provider_id=provider_id,
            label=str(record["label"]),
        )
    return ModelProfile(
        base_url=validate_base_url(record["base_url"]), context_limit=32_768,
        api_key_env=record.get("api_key_env", ""),
        api_key_resolver=lambda: str(record.get("api_key", "")),
        catalog_provider=provider_id, provider_label=str(record["label"]),
        capabilities=frozenset({"streaming"}),
    )


def review_connection_profile(provider_id: str, model: str) -> tuple[ModelProfile, str] | None:
    """Look up the named receiver. Only ModelProfile.api_key() supplies authentication to the caller."""
    from urllib.parse import unquote

    if not re.fullmatch(r"[\w.-]+", provider_id):
        raise ValueError("Invalid review connection identifier.")
    try:
        with (connections_path() / f"{provider_id}.json").open("rb") as stream:
            data = json.load(stream)
            stat = os.fstat(stream.fileno())
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("connection"), dict):
        raise ValueError("Invalid review connection.")
    record = data["connection"]
    profile = record_profile(provider_id, record)
    # A connection may contain a credential in a service path or model alias.
    # These fields would be displayed and persisted; reject them inside the credential store.
    saved = record.get("api_key")
    if saved:
        endpoint = unquote(profile.base_url)
        names = (model, provider_id, *re.split(r"[/.:]", endpoint))
        if saved in names or len(saved) >= 8 and any(saved in field for field in (model, provider_id, endpoint)):
            raise ValueError("The review receiver contains authentication material.")
    revision = data.get("review_destination_generation")
    if revision is None:
        revision = f"file-{stat.st_dev}-{stat.st_ino}-{stat.st_mtime_ns}"
    elif not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{32}", revision):
        raise ValueError("Invalid review connection revision.")
    return profile, revision


def save_connection(provider_id: str, record: dict) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", provider_id):
        raise ValueError("Invalid provider ID.")
    from agent.runtime.json_preferences import update_preferences
    from uuid import uuid4

    def save(data):
        old = data.get("connection")
        same = isinstance(old, dict) and all(old.get(k) == record.get(k) for k in ("route_id", "base_url"))
        if not same or not re.fullmatch(r"[0-9a-f]{32}", str(data.get("review_destination_generation", ""))):
            data["review_destination_generation"] = uuid4().hex
        data.update(version=1, connection=record)

    update_preferences(connections_path() / f"{provider_id}.json", save, keep_unreadable=False)


def connection_routes_event() -> list[dict]:
    return [{**asdict(route), "key_available": bool(os.getenv(route.api_key_env, "").strip())} for route in ROUTES]
