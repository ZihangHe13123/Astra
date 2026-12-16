"""The planner can share the current consolidation destination's grant or have its own."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import asdict

from agent.cli import memory_consolidation_preferences as memory
from agent.runtime.json_preferences import update_preferences
from agent.runtime.memory_proposals import ConsolidationRoute

_MODEL = "followups_model"
_EGRESS = "followups_egress"
_EXECUTOR = "assistance_executor"
_GRANT = "assistance_egress"
LEVELS = {"low": (1, 12), "active": (2, 4), "high": (4, 2)}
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


def assistance_level(settings: dict | None = None) -> str:
    settings = _settings() if settings is None else settings
    level = settings.get("assistance")
    return level if isinstance(level, str) and level in LEVELS else "off"


def assistance_epoch(settings: dict | None = None) -> str:
    """Invalidate unposted work even when permission is withdrawn and granted again."""
    settings = _settings() if settings is None else settings
    if settings.get("followups") == "off" or assistance_level(settings) == "off":
        return ""
    selected = _select(settings)
    if not selected.status.ready:
        return ""
    fields = (settings.get("assistance_revision"), selected.status.model, selected.status.destination_id,
              selected.consent, settings.get("assistance_web"))
    return hashlib.sha256(repr(fields).encode()).hexdigest()


def executor(settings: dict | None = None, *, started_model: str = ""):
    from agent.cli.jobs_commands import job_model_key

    settings = _settings() if settings is None else settings
    key = started_model or settings.get(_EXECUTOR)
    if not key:
        try:
            key = job_model_key("")
        except (ValueError, OSError):
            key = ""
    return memory._selection(settings, model_key=key, grants=(_GRANT,), job_worker=True)


def web_enabled() -> bool:
    return _settings().get("assistance_web") == "on"


def projects_enabled(settings: dict | None = None) -> bool:
    settings = _settings() if settings is None else settings
    return settings.get("assistance_projects") == "on"


def project_epoch() -> str:
    settings = _settings()
    if not projects_enabled(settings):
        return ""
    return str(settings.get("assistance_project_revision") or "")


def preferences() -> dict:
    settings = _settings()
    selected = _select(settings)
    grant_source = {memory._EGRESS: "consolidation", _EGRESS: "followups"}.get(selected.grant, "")
    return {"grant_source": grant_source, "mode": "off" if settings.get("followups") == "off" else "on",
            "research": "off" if settings.get("followups_research") == "off" else "on",
            "reasoning": "off" if settings.get("followups_reasoning") == "off" else "high",
            "following": _MODEL not in settings, "model": asdict(selected.status),
            "assistance": {"level": assistance_level(settings), "web": settings.get("assistance_web") == "on",
                           "projects": projects_enabled(settings),
                           "following": _EXECUTOR not in settings, "model": asdict(executor(settings).status)}}


def set_preference(action: str, value: str = "") -> None:
    def change(settings: dict) -> None:
        if action == "assistance" and value in (*LEVELS, "off"):
            if value == "off" or assistance_level(settings) == "off":
                settings["assistance_revision"] = uuid.uuid4().hex
            settings["assistance"] = value
        elif action == "assistance-web" and value in ("on", "off"):
            settings["assistance_web"] = value
        elif action == "assistance-projects" and value in ("on", "off"):
            if settings.get("assistance_projects") == value and settings.get("assistance_project_revision"):
                return
            settings["assistance_projects"] = value
            settings["assistance_project_revision"] = uuid.uuid4().hex
        elif action == "executor":
            if value == "default":
                settings.pop(_EXECUTOR, None)
            else:
                dest = memory._require_destination(executor(settings, started_model=value))
                settings[_EXECUTOR] = dest.entry.key
            dest = executor(settings).destination
            if not dest or not dest.consent(settings, _GRANT):
                settings.pop(_GRANT, None)
        elif action == "executor-allow":
            dest = memory._require_destination(executor(settings))
            if dest.identifier != value:
                raise ValueError("执行模型目的地已经变化，请重新查看后再允许")
            if not dest.local:
                settings[_GRANT] = {**dest.fields, "consent": uuid.uuid4().hex}
        elif action == "executor-revoke":
            settings.pop(_GRANT, None)
        elif action in ("on", "off"):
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
        if action in ("off", "model", "revoke", "executor", "executor-allow", "executor-revoke", "assistance-web"):
            settings["assistance_revision"] = uuid.uuid4().hex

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
        if (current.get("assistance_revision") != settings.get("assistance_revision")
                or current.get("assistance_project_revision") != settings.get("assistance_project_revision")):
            return "permission_changed"
        return live.status.reason

    return memory._client(selected, dest, send_guard=still_allowed), status.model_label, still_allowed
