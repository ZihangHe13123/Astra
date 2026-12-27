"""Classify the logical and physical names actually used by file and review tools."""
from __future__ import annotations

import os
import unicodedata
from collections.abc import Iterable, Set
from functools import lru_cache
from pathlib import Path

from .paths import env_file, state_dir

_STATE_FILES = ("settings.json", "approvals.db", "filesystem.json", "grant-ledger.json",
                "grants.json", "tool-policy.env", ".env")
INSTRUCTION_NAMES = {"agents.md", "agents.override.md", "claude.md", "claude.local.md", ".cursorrules",
          ".windsurfrules", "gemini.md"}
PROJECT_CONFIG_FILES = {(".astra", "hooks.json"), (".astra", "mcp.json"), (".claude", "settings.json"),
           (".claude", "settings.local.json"), (".github", "copilot-instructions.md")}


PROJECT_RULE_DIRS = {(".astra", "rules"), (".agents", "rules"), (".cursor", "rules")}


def installation_paths(*extra: Path, home: Path | None = None) -> tuple[Path, ...]:
    from agent.cli.model_preferences import PROJECT_ROOT, model_settings_path
    from .approval_inbox import approval_db_path

    root = state_dir() if home is None else home
    return (*(root / name for name in _STATE_FILES), model_settings_path(), approval_db_path(),
            env_file(PROJECT_ROOT), Path(os.getenv("AGENT_MCP_CONFIG") or ".astra/mcp.json").expanduser(), *extra)


def _key(path: Path) -> tuple[str, ...]:
    return tuple(unicodedata.normalize("NFC", unicodedata.normalize("NFC", p).casefold()) for p in path.parts)


def safety_keys(paths: Iterable[Path]) -> set[tuple[str, ...]]:
    return {_key(name) for path in paths for name in (path.absolute(), path.resolve())}


@lru_cache(maxsize=64)
def resolved_safety_keys(paths: frozenset[Path]) -> frozenset[tuple[str, ...]]:
    """Pure normalization of names already resolved for this review."""
    return frozenset(_key(path) for path in paths)


def is_git_metadata(logical: Path, physical: Path) -> bool:
    return any(".git" in _key(path) for path in (logical, physical))


def protected_kind(logical: Path, physical: Path, settings: Set[tuple[str, ...]]) -> str | None:
    names = (_key(logical), _key(physical))
    if any(parts in settings for parts in names):
        return "astra_safety_settings"
    for parts in names:
        if not parts:
            continue
        if parts[-1] in INSTRUCTION_NAMES or parts[-2:] in PROJECT_CONFIG_FILES:
            return "protected_instruction_file"
        for owner, directory in zip(parts[:-2], parts[1:-1]):
            if (owner, directory) in PROJECT_RULE_DIRS and (owner == ".cursor" or parts[-1].endswith(".md")):
                return "protected_instruction_file"
    return None
