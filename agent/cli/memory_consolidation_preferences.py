"""Persisted mode, model, and destination consent for idle memory consolidation."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from agent.cli import connections
from agent.runtime.json_preferences import read_preferences, update_preferences
from agent.runtime.memory_proposals import CONSOLIDATION_MODES, ConsolidationModelStatus, ConsolidationRoute, note_review_dispatch
from agent.runtime.paths import state_path

if TYPE_CHECKING:
    from agent.cli.model_catalog import CatalogEntry

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_MODEL = "memory_consolidation_model"
_EGRESS = "memory_consolidation_egress"
_RECENT_CHAT = "memory_recent_chat"
_RECENT_CHAT_NOTICED = "memory_recent_chat_noticed"
_UNSUPPORTED_PROVIDERS = frozenset({"openai-codex", "claude-code"})
_DESTINATION_CHANGED = "整理目的地已经变化，请重新查看后再允许"


def consolidation_settings_path() -> Path:
    override = os.getenv("AGENT_SETTINGS_PATH", "").strip()
    return Path(override).expanduser() if override else state_path("settings.json", root=PROJECT_ROOT)


def _read_settings(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _mode(settings: dict[str, Any]) -> str:
    value = settings.get("memory_consolidation", "review")
    if isinstance(value, bool):  # Saved as on/off before there were three modes.
        return "review" if value else "off"
    return value if value in CONSOLIDATION_MODES else "review"


def load_memory_consolidation_mode() -> str:
    """off, review or auto; review unless set, so the user accepts each change."""
    return _mode(_read_settings(consolidation_settings_path()))


def save_memory_consolidation_mode(mode: str) -> Path:
    if mode not in CONSOLIDATION_MODES:
        raise ValueError(f"memory consolidation mode must be one of {', '.join(CONSOLIDATION_MODES)}")
    return update_preferences(consolidation_settings_path(), lambda data: data.update(memory_consolidation=mode))


def load_memory_consolidation_reasoning() -> str:
    value = _read_settings(consolidation_settings_path()).get("memory_consolidation_reasoning")
    return "high" if value == "high" else "off"


def save_memory_consolidation_reasoning(value: str) -> Path:
    if value not in ("off", "high"):
        raise ValueError("memory consolidation reasoning must be off or high")
    return update_preferences(
        consolidation_settings_path(), lambda data: data.update(memory_consolidation_reasoning=value),
    )


def load_recent_chat() -> bool:
    """Whether the personal conversation and WeChat are given each other's recent chat: on unless switched
    off, and off while the settings cannot be read."""
    try:
        return read_preferences(consolidation_settings_path()).get(_RECENT_CHAT, True) is True
    except OSError:
        return False


def save_recent_chat(on: bool) -> Path:
    return update_preferences(consolidation_settings_path(), lambda data: data.update({_RECENT_CHAT: on}))


def recent_chat_notice_due() -> bool:
    """Whether the person still has to be told, once, that the two conversations see each other."""
    try:
        settings = read_preferences(consolidation_settings_path())
    except OSError:
        return False
    return settings.get(_RECENT_CHAT, True) is True and not settings.get(_RECENT_CHAT_NOTICED)


def save_recent_chat_noticed() -> Path:
    return update_preferences(consolidation_settings_path(), lambda data: data.update({_RECENT_CHAT_NOTICED: True}))


def _model_key(settings: dict[str, Any]) -> str:
    key = settings.get(_MODEL)
    return key.strip() if isinstance(key, str) else ""


@dataclass(frozen=True)
class _Destination:
    entry: CatalogEntry
    host: str
    local: bool

    @property
    def fields(self) -> dict[str, str]:
        return {"provider_id": self.entry.provider_id, "provider": self.entry.profile.provider,
                "base_url": self.entry.base_url}

    @property
    def identifier(self) -> str:
        return hashlib.sha256("\n".join(self.fields.values()).encode("utf-8")).hexdigest()[:12]

    def consent(self, settings: dict[str, Any], grant: str = _EGRESS) -> str:
        record = settings.get(grant)
        if not isinstance(record, dict) or any(record.get(key) != value for key, value in self.fields.items()):
            return ""
        generation = record.get("consent")
        return generation if isinstance(generation, str) and generation else ""


@dataclass(frozen=True)
class _Selection:
    status: ConsolidationModelStatus
    destination: _Destination | None = None
    api_key: str = field(default="", repr=False)
    consent: str = ""
    grant: str = ""


def _selection(settings: dict[str, Any], *, model_key: str | None = None,
               grants: tuple[str, ...] = (_EGRESS,), job_worker: bool = False) -> _Selection:
    from agent.cli.environment import load_project_env
    from agent.cli.model_catalog import configured_model_catalog
    from agent.cli.provider_connections import validate_base_url

    key = _model_key(settings) if model_key is None else model_key
    if not key:
        return _Selection(ConsolidationModelStatus(reason="no_model"))
    unavailable = _Selection(ConsolidationModelStatus(model=key, reason="model_unavailable"))
    try:
        load_project_env(PROJECT_ROOT)
        entry = configured_model_catalog().resolve_persisted(key)
        if entry is None:
            return unavailable
        profile = entry.profile
        label = f"{entry.provider_label} · {entry.model_id}"
        if profile.provider in _UNSUPPORTED_PROVIDERS and not job_worker:
            return _Selection(ConsolidationModelStatus(model=key, model_label=label, reason="model_unsupported"))
        # Models from a YAML file can predate the connection editor's URL validation.
        # Keep credentials and query parameters out of the persisted consent record.
        validate_base_url(entry.base_url)
        parsed = urlsplit(entry.base_url)
        host = parsed.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        destination = _Destination(entry, host, connections.is_local_url(entry.base_url))
    except (OSError, ValueError):
        return unavailable

    grant = next((g for g in grants if destination.consent(settings, g)), "")
    consent = destination.consent(settings, grant)
    api_key = profile.api_key() or ("local" if destination.local else "")
    reason = ""
    if not api_key:
        reason = "key_missing"
    elif not destination.local and not consent:
        reason = "consent_needed"
    return _Selection(
        ConsolidationModelStatus(
            model=key, model_label=label, destination="local" if destination.local else "cloud",
            endpoint_host=destination.host, destination_id=destination.identifier,
            egress="not_needed" if destination.local else ("allowed" if consent else "needed"),
            ready=not reason, reason=reason,
        ),
        destination, api_key, consent, grant,
    )


def consolidation_model_status(mode: str) -> ConsolidationModelStatus:
    status = _selection(_read_settings(consolidation_settings_path())).status
    return replace(status, ready=False, reason="mode_off") if mode == "off" else status


def _require_destination(selection: _Selection) -> _Destination:
    if selection.destination is None:
        raise ValueError(f"{selection.status.reason}: {selection.status.pause_text()}")
    return selection.destination


def save_consolidation_model(key: str) -> None:
    destination = None if key == "none" else _require_destination(_selection({_MODEL: key}))

    def save(settings: dict[str, Any]) -> None:
        if destination is None:
            settings.pop(_MODEL, None)
        else:
            settings[_MODEL] = destination.entry.key
        if destination is None or not destination.consent(settings):
            settings.pop(_EGRESS, None)

    update_preferences(consolidation_settings_path(), save, keep_unreadable=True)


class _LocalDestination(Exception):
    """The preference transaction can return without writing an authorization."""


def allow_consolidation_egress(destination_id: str) -> str:
    if not destination_id:
        raise ValueError(_DESTINATION_CHANGED)

    def allow(settings: dict[str, Any]) -> None:
        # Compare inside the same transaction that writes the grant. Another
        # backend can change the selected model after the UI rendered it.
        destination = _require_destination(_selection(settings))
        if destination.identifier != destination_id:
            raise ValueError(_DESTINATION_CHANGED)
        if destination.local:
            raise _LocalDestination
        settings[_EGRESS] = {**destination.fields, "consent": uuid.uuid4().hex}

    try:
        update_preferences(consolidation_settings_path(), allow, keep_unreadable=True)
    except _LocalDestination:
        return "Local endpoints do not require separate consent."
    return ""


def revoke_consolidation_egress() -> None:
    from agent.cli.followup_preferences import record_consolidation_withdrawal

    def revoke(settings: dict[str, Any]) -> None:
        record_consolidation_withdrawal(settings)
        settings.pop(_EGRESS, None)

    update_preferences(consolidation_settings_path(), revoke, keep_unreadable=True)


def _client(selection: _Selection, destination: _Destination, *, send_guard: Callable[[], str] | None = None):
    from agent.cli.mode_preferences import apply_reasoning_effort
    from agent.runtime.llm import LLMClient, LLMConfig

    entry = destination.entry
    profile = entry.profile
    config = LLMConfig(
        provider=profile.provider, model=entry.model_id, api_key=selection.api_key, base_url=entry.base_url,
        capabilities=profile.capabilities, follow_redirects=False, send_guard=send_guard, **profile.generation_settings(),
    )
    return LLMClient(apply_reasoning_effort(config, "high"))


def consolidation_route() -> ConsolidationRoute:
    """Resolve a fresh client and capture the settings it was authorized to use."""

    path = consolidation_settings_path()
    selection = _selection(_read_settings(path))
    status, destination = selection.status, selection.destination
    if destination is None or status.reason:
        return None, status.reason, status.pause_text()

    def still_allowed() -> str:
        current = _read_settings(path)
        if _mode(current) == "off":
            return "mode_off"
        if _model_key(current) != status.model:
            return "model_changed"
        if not destination.local and destination.consent(current) != selection.consent:
            return "consent_revoked"
        return ""

    def before_send() -> str:
        reason = still_allowed()
        if not reason:
            note_review_dispatch()
        return reason

    return _client(selection, destination, send_guard=before_send), status.model_label, still_allowed


def consolidation_client() -> ConsolidationRoute:
    return consolidation_route()
