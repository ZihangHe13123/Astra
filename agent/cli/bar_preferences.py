"""Persist the selected night-bar output mode."""

from __future__ import annotations

import json
from pathlib import Path

from agent.runtime.json_preferences import update_preferences

from .model_preferences import model_settings_path


BAR_OUTPUT_MODES = frozenset({"atomic", "stream"})
DEFAULT_BAR_OUTPUT_MODE = "atomic"


def load_bar_output_mode() -> str:
    """Return the saved mode, falling back safely for missing/corrupt settings."""
    path = model_settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_BAR_OUTPUT_MODE
    mode = data.get("bar_output_mode") if isinstance(data, dict) else None
    return mode if mode in BAR_OUTPUT_MODES else DEFAULT_BAR_OUTPUT_MODE


def save_bar_output_mode(mode: str) -> Path:
    """Persist a validated output mode without replacing other settings."""
    normalized = str(mode).strip().lower()
    if normalized not in BAR_OUTPUT_MODES:
        raise ValueError(f"Unknown bar output mode: {mode}")
    return update_preferences(model_settings_path(), lambda data: data.update(bar_output_mode=normalized))
