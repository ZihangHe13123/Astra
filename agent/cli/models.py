"""Configuration-backed model profiles shared by all frontends."""

from __future__ import annotations

from agent.runtime.paths import state_path

import os
import logging
import tempfile
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agent.runtime.deepseek import DEEPSEEK_FLASH, DEEPSEEK_VISION_MODELS, canonical_deepseek_model
from agent.runtime.json_preferences import preference_lock
# Re-exported for its callers here; the rule lives with the runtime, which subagents also use.
from agent.runtime.prompt_budget import prompt_token_budget as prompt_token_budget
from agent.runtime.vision_policy import VisionPreprocessPolicy, parse_vision_preprocess_policy

try:
    import yaml
except ModuleNotFoundError:  # pragma: no cover - dependency error is reported on use
    yaml = None


DEFAULT_CONTEXT_LIMIT = 128_000
VISION_PREPROCESS_MODEL = DEEPSEEK_FLASH
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODELS_PATH = PROJECT_ROOT / "config" / "models.yaml"
PACKAGED_MODELS_PATH = Path(__file__).resolve().parents[1] / "_data" / "models.yaml"
USER_MODELS_PATH = state_path("models.yaml", root=PROJECT_ROOT)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelProfile:
    base_url: str
    context_limit: int
    temperature: float | None = None
    max_tokens: int = 4096
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    presence_penalty: float | None = None
    repetition_penalty: float | None = None
    repetition_penalty_parameter: str | None = None
    provider: str = "openai-compatible"
    api_key_env: str = "LLM_API_KEY"
    capabilities: frozenset[str] = field(default_factory=frozenset)
    model_id: str = ""
    catalog_provider: str = "configured"
    provider_label: str = "Configured"
    vision_detail: str = "auto"
    reasoning_levels: tuple[str, ...] = ()
    vision_preprocess: VisionPreprocessPolicy | None = None
    api_key_resolver: Callable[[], str] | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    # Explicit local overrides; discovery must not reset these to server defaults.
    context_window: int | None = None
    auto_compact_token_limit: int | None = None

    def generation_settings(self) -> dict:
        settings = {
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "top_p": self.top_p,
            "top_k": self.top_k,
            "min_p": self.min_p,
            "presence_penalty": self.presence_penalty,
            "repetition_penalty": self.repetition_penalty,
        }
        if self.repetition_penalty_parameter:
            settings["repetition_penalty_parameter"] = self.repetition_penalty_parameter
        settings["vision_detail"] = self.vision_detail
        settings["vision_preprocess"] = self.vision_preprocess
        if self.auto_compact_token_limit is not None:
            settings["auto_compact_token_limit"] = self.auto_compact_token_limit
        if self.provider in {"openai-codex", "google-gemini", "anthropic-api"} or self.reasoning_levels:
            settings["reasoning_levels"] = self.reasoning_levels
        return settings

    def api_key(self) -> str:
        configured = os.getenv(self.api_key_env, "") if self.api_key_env else ""
        if configured:
            return configured
        if self.api_key_resolver is None:
            return ""
        try:
            return str(self.api_key_resolver() or "").strip()
        except Exception:
            return ""


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    if yaml is None:
        raise RuntimeError("PyYAML is required to load model profiles")
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(f"Invalid model config {path}: {exc}") from exc
    return loaded if isinstance(loaded, dict) else {}


def _profile_from_data(name: str, raw: dict[str, Any]) -> ModelProfile:
    generation = raw.get("generation", {})
    if not isinstance(generation, dict):
        raise ValueError(f"Model '{name}' generation must be an object")
    base_url = str(raw.get("base_url", "")).strip()
    env_name = str(raw.get("base_url_env", "")).strip()
    if env_name:
        # Empty optional .env entries must not erase the configured endpoint.
        base_url = os.getenv(env_name, "").strip() or base_url
    if not base_url:
        raise ValueError(f"Model '{name}' is missing base_url")
    context_window = _positive_optional_tokens(name, raw, "context_window")
    auto_compact_token_limit = _positive_optional_tokens(name, raw, "auto_compact_token_limit")
    try:
        context_limit = context_window or int(raw.get("context_limit", DEFAULT_CONTEXT_LIMIT))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Model '{name}' has invalid context_limit") from exc
    if context_limit <= 0:
        raise ValueError(f"Model '{name}' context_limit must be positive")
    if auto_compact_token_limit is not None and auto_compact_token_limit > context_limit:
        raise ValueError(f"Model '{name}' auto_compact_token_limit exceeds its context window")

    capabilities = raw.get("capabilities", [])
    if not isinstance(capabilities, list) or not all(isinstance(item, str) for item in capabilities):
        raise ValueError(f"Model '{name}' capabilities must be a string list")
    raw_reasoning_levels = raw.get("reasoning_levels", [])
    if not isinstance(raw_reasoning_levels, list) or not all(
        isinstance(item, str) and item.strip() for item in raw_reasoning_levels
    ):
        raise ValueError(f"Model '{name}' reasoning_levels must be a string list")
    reasoning_levels = tuple(item.strip() for item in raw_reasoning_levels)
    vision_preprocess = parse_vision_preprocess_policy(name, raw.get("vision_preprocess"))
    if vision_preprocess is not None:
        if name not in DEEPSEEK_VISION_MODELS:
            raise ValueError(
                f"Model '{name}' vision_preprocess is only supported for "
                f"{VISION_PREPROCESS_MODEL}"
            )
        if "vision" not in capabilities:
            raise ValueError(f"Model '{name}' vision_preprocess requires the vision capability")

    model_id = str(raw.get("model_id", ""))
    migrated_id = canonical_deepseek_model(model_id or name, base_url)
    if migrated_id != (model_id or name):
        model_id = migrated_id
    return ModelProfile(
        base_url=base_url,
        context_limit=context_limit,
        context_window=context_window,
        auto_compact_token_limit=auto_compact_token_limit,
        provider=str(raw.get("provider", "openai-compatible")),
        api_key_env=str(raw.get("api_key_env", "LLM_API_KEY")),
        capabilities=frozenset(capabilities),
        model_id=model_id,
        catalog_provider=str(raw.get("catalog_provider", "configured")),
        provider_label=str(raw.get("provider_label", "Configured")),
        vision_detail=_vision_detail(raw.get("vision_detail", "auto")),
        reasoning_levels=reasoning_levels,
        vision_preprocess=vision_preprocess,
        temperature=_optional_float(generation.get("temperature")),
        max_tokens=int(generation.get("max_tokens", 4096)),
        top_p=_optional_float(generation.get("top_p")),
        top_k=_optional_int(generation.get("top_k")),
        min_p=_optional_float(generation.get("min_p")),
        presence_penalty=_optional_float(generation.get("presence_penalty")),
        repetition_penalty=_optional_float(generation.get("repetition_penalty")),
        repetition_penalty_parameter=_repetition_penalty_parameter(
            raw.get("repetition_penalty_parameter")
        ),
    )


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _positive_optional_tokens(name: str, raw: dict[str, Any], key: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"Model '{name}' {key} must be a positive integer")
    return value


def _repetition_penalty_parameter(value: Any) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    normalized = str(value).strip()
    if normalized not in {"repetition_penalty", "repeat_penalty"}:
        raise ValueError(
            "repetition_penalty_parameter must be repetition_penalty or repeat_penalty"
        )
    return normalized


def _vision_detail(value: Any) -> str:
    normalized = str(value or "auto").strip().lower()
    if normalized not in {"auto", "low", "high", "original"}:
        raise ValueError("vision_detail must be auto, low, high, or original")
    return normalized


def _optional_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _models_from_file(path: Path) -> dict[str, dict[str, Any]]:
    payload = _load_yaml(path)
    models = payload.get("models", {})
    if not isinstance(models, dict):
        raise ValueError(f"Model config {path} must contain a 'models' object")
    return {str(name): raw for name, raw in models.items() if isinstance(raw, dict)}


def _awaits_address(raw: dict[str, Any]) -> bool:
    """An optional preset for the user's own server, whose address they have not set: nothing to
    offer yet. Any other model without an address is a mistake in the file and is reported."""
    return (raw.get("optional") is True and not str(raw.get("base_url", "")).strip()
            and not os.getenv(str(raw.get("base_url_env", "")).strip(), "").strip())


def model_profiles() -> dict[str, ModelProfile]:
    """Load bundled profiles plus optional user overrides."""
    bundled = DEFAULT_MODELS_PATH if DEFAULT_MODELS_PATH.exists() else PACKAGED_MODELS_PATH
    configured = Path(os.getenv("AGENT_MODELS_FILE", str(bundled))).expanduser()
    raw_profiles = _models_from_file(configured)
    override = Path(os.getenv("AGENT_USER_MODELS_FILE", str(USER_MODELS_PATH))).expanduser()
    if override.resolve() != configured.resolve() and override.exists():
        try:
            raw_profiles.update(_models_from_file(override))
        except ValueError as exc:
            logger.warning("ignoring invalid user model config path=%s error=%s", override, exc)
    profiles = {name: _profile_from_data(name, raw) for name, raw in raw_profiles.items()
                if not _awaits_address(raw)}
    # Retired official user entries must not downgrade the canonical Flash
    # profile or reappear as duplicate choices. Custom endpoint IDs survive.
    return {
        name: profile for name, profile in profiles.items()
        if canonical_deepseek_model(name, profile.base_url) == name
        or canonical_deepseek_model(name, profile.base_url) not in profiles
    }


def _profile_bytes(target: Path, before: bytes | None, name: str, profile: ModelProfile) -> bytes:
    if not name.strip() or any(ch.isspace() for ch in name):
        raise ValueError("Model profile name must be non-empty and contain no spaces")
    if yaml is None:
        raise RuntimeError("PyYAML is required to save model profiles")
    # Build from the bytes captured before the probe, never an intermediate editor save.
    try:
        payload = yaml.safe_load(before.decode("utf-8")) if before and before.strip() else {}
    except (UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(f"Invalid model config {target}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Model config {target} must contain a mapping")
    models = payload.setdefault("models", {})
    if not isinstance(models, dict):
        raise ValueError(f"Model config {target} must contain a 'models' object")
    data = asdict(profile)
    data.pop("api_key_resolver", None)
    data["capabilities"] = sorted(profile.capabilities)
    generation = {
        key: data.pop(key)
        for key in (
            "temperature", "max_tokens", "top_p", "top_k", "min_p",
            "presence_penalty", "repetition_penalty",
        )
        if data.get(key) is not None
    }
    data["generation"] = generation
    models[name] = data
    payload.setdefault("version", 1)
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False).encode("utf-8")


def profile_snapshot(path: Path | None = None) -> tuple[Path, bytes | None]:
    target = (path or Path(os.getenv("AGENT_USER_MODELS_FILE", str(USER_MODELS_PATH)))).expanduser().resolve()
    try:
        return target, target.read_bytes()
    except FileNotFoundError:
        return target, None


def _stage_profile(stack: ExitStack, target: Path, contents: bytes) -> Path:
    fd, filename = tempfile.mkstemp(prefix=f".{target.name}-", dir=target.parent)
    staged = Path(filename)
    stack.callback(staged.unlink, missing_ok=True)
    with os.fdopen(fd, "wb") as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())
    return staged


@contextmanager
def installing_profile(name: str, profile: ModelProfile, snapshot: tuple[Path, bytes | None]):
    """Keep the previous bytes ready until the live switch and startup selection both succeed."""
    target, before = snapshot
    target.parent.mkdir(parents=True, exist_ok=True)
    with preference_lock(target), ExitStack() as stack:
        updated = _profile_bytes(target, before, name, profile)
        staged = _stage_profile(stack, target, updated)
        restore = _stage_profile(stack, target, before) if before is not None else None
        if profile_snapshot(target) != snapshot:
            raise OSError(f"Model configuration changed during connection setup. Retry after checking {target}.")
        staged.replace(target)
        try:
            yield target
        except BaseException:
            try:
                unchanged = profile_snapshot(target) == (target, updated)
                if unchanged:
                    if restore is None:
                        target.unlink()
                    else:
                        restore.replace(target)
            except OSError as exc:
                if restore is not None:
                    stack.pop_all()  # Leave the recovery copy for the user, with mode 0600.
                    raise OSError(f"Could not restore {target}. The previous file is at {restore}.") from exc
                raise OSError(f"Could not restore the previous model configuration. Check {target}.") from exc
            if not unchanged:
                raise OSError(f"Model configuration was edited during the save. Check {target}.")
            raise


def save_model_profile(name: str, profile: ModelProfile, path: Path | None = None) -> Path:
    """Persist a user-defined connection without storing its secret value."""
    with installing_profile(name, profile, profile_snapshot(path)) as target:
        return target


def context_limit_for_model(model: str) -> int:
    profiles = model_profiles()
    profile = profiles.get(resolve_profile_key(model, profiles))
    return profile.context_limit if profile else DEFAULT_CONTEXT_LIMIT


def resolve_profile_key(value: str, profiles: dict[str, ModelProfile]) -> str:
    """Accept saved official V4 selectors while retaining custom profile keys."""
    if value in profiles:
        return value
    provider_id, _, model_id = value.rpartition("::")
    model_id = model_id or value
    eligible = {
        name: profile for name, profile in profiles.items()
        if not provider_id or provider_id in {"configured", profile.catalog_provider}
    }
    exact = [name for name, profile in eligible.items() if (profile.model_id or name) == model_id]
    if exact:
        return exact[0] if len(exact) == 1 else value
    matches = []
    for name, profile in eligible.items():
        migrated = canonical_deepseek_model(model_id, profile.base_url)
        if migrated == (profile.model_id or name):
            if name == migrated:
                return name
            matches.append(name)
    return matches[0] if len(matches) == 1 else value


