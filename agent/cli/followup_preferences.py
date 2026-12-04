"""Preferences for personal follow-ups."""

from agent.cli.memory_consolidation_preferences import _read_settings, consolidation_settings_path


def load_followups_mode() -> str:
    return "off" if _read_settings(consolidation_settings_path()).get("followups") == "off" else "on"
