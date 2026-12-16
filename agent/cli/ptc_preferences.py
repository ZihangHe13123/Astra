"""Persist the tool form for new conversations."""

from pathlib import Path

from agent.runtime.json_preferences import update_preferences

from .mode_preferences import REASONING_EFFORTS, _read_settings, _settings_path

PTC_MODES = ("native", "code", "both")
PTC_USAGE = "Usage: /ptc [native|code|both]"


def read_ptc_mode() -> str:
    try:
        mode = _read_settings().get("ptc_mode")
    except UnicodeDecodeError:
        return "native"
    return mode if mode in PTC_MODES else "native"


def save_ptc_mode(mode: str) -> Path:
    return update_preferences(_settings_path(), lambda data: data.update(ptc_mode=mode))


def legacy_mode_message(argument: str) -> str:
    message = "/mode is split: /effort sets reasoning effort, /ptc sets the tool form."
    if argument in REASONING_EFFORTS:
        message += f" Use /effort {argument}."
    elif argument in PTC_MODES:
        message += f" Use /ptc {argument}."
    return message
