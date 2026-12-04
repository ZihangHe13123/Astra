"""The planner can share the current consolidation destination's grant or have its own."""

from __future__ import annotations

import uuid
from dataclasses import asdict

from agent.cli import memory_consolidation_preferences as memory
from agent.runtime.json_preferences import update_preferences
from agent.runtime.memory_proposals import ConsolidationRoute

_MODEL = "followups_model"
_EGRESS = "followups_egress"
INHERITED_NOTICE = "当前沿用记忆整理的授权；要停止跟进，请关闭跟进"


def _settings() -> dict:
    return memory._read_settings(memory.consolidation_settings_path())


def load_followups_mode() -> str:
    return "off" if _settings().get("followups") == "off" else "on"


def load_research_mode() -> str:
    return "off" if _settings().get("followups_research") == "off" else "on"


def load_reasoning() -> str:
    return "off" if _settings().get("followups_reasoning") == "off" else "high"


def _select(settings: dict):
    key = settings.get(_MODEL, memory._model_key(settings))
    grants = (_EGRESS,)
    if _MODEL not in settings or memory._selection(settings).consent:
        grants = (_EGRESS, memory._EGRESS)
    return memory._selection(settings, model_key=key if isinstance(key, str) else "", grants=grants)


def preferences() -> dict:
    settings = _settings()
    selected = _select(settings)
    grant_source = {memory._EGRESS: "consolidation", _EGRESS: "followups"}.get(selected.grant, "")
    return {"grant_source": grant_source, "mode": "off" if settings.get("followups") == "off" else "on",
            "research": "off" if settings.get("followups_research") == "off" else "on",
            "reasoning": "off" if settings.get("followups_reasoning") == "off" else "high",
            "following": _MODEL not in settings, "model": asdict(selected.status)}


def set_preference(action: str, value: str = "") -> None:
    def change(settings: dict) -> None:
        if action in ("on", "off"):
            settings["followups"] = action
        elif action == "research" and value in ("on", "off"):
            settings["followups_research"] = value
        elif action == "reasoning" and value in ("off", "high"):
            settings["followups_reasoning"] = value
        elif action == "model":
            if value == "default":
                settings.pop(_MODEL, None)
            else:
                dest = memory._require_destination(memory._selection(settings, model_key=value))
                settings[_MODEL] = dest.entry.key
            selected = _select(settings)
            if not selected.destination or not selected.destination.consent(settings, _EGRESS):
                settings.pop(_EGRESS, None)
        elif action == "allow":
            dest = memory._require_destination(_select(settings))
            if dest.identifier != value:
                raise ValueError("跟进目的地已经变化，请重新查看后再允许")
            if not dest.local:
                settings[_EGRESS] = {**dest.fields, "consent": uuid.uuid4().hex}
        elif action == "revoke":
            settings.pop(_EGRESS, None)
        else:
            raise ValueError("Invalid follow-ups setting.")

    update_preferences(memory.consolidation_settings_path(), change, keep_unreadable=True)


def followup_route() -> ConsolidationRoute:
    settings = _settings()
    if settings.get("followups") == "off":
        return None, "mode_off", ""
    selected = _select(settings)
    status, dest = selected.status, selected.destination
    if dest is None or status.reason:
        return None, status.reason, status.pause_text()

    def still_allowed() -> str:
        current = _settings()
        if current.get("followups") == "off":
            return "mode_off"
        key = current.get(_MODEL, memory._model_key(current))
        if key != status.model:
            return "model_changed"
        live = _select(current)
        if live.destination is None or live.destination.fields != dest.fields:
            return "model_changed"
        if not dest.local:
            if dest.consent(current, selected.grant) != selected.consent:
                return "consent_revoked"
            if selected.grant == memory._EGRESS and _MODEL in current:
                consolidation = memory._selection(current)
                if consolidation.destination is None or consolidation.destination.fields != dest.fields:
                    return "consent_revoked"
        return live.status.reason

    return memory._client(selected, dest), status.model_label, still_allowed
