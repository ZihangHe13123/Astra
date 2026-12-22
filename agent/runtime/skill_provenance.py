"""Read skill provenance independently of skill text or catalog categories."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from .learning_scope import learning_scope, scope_key

AUTO_ORIGIN = "auto"


def library_id(root: Path) -> str:
    return hashlib.sha256(os.fsencode(os.path.normcase(root.resolve()))).hexdigest()[:16]


def skill_scope(root: Path, workspace: Path | None) -> dict[str, str]:
    scope = learning_scope(workspace)
    return {"library": library_id(root), "scope": scope_key(scope), "platform": scope["platform"]}


def maintenance_scope_issue(root: Path, meta: dict, current: dict[str, str]) -> str:
    """Check a trusted automatic entry. Scope still identifies the original ledger."""
    ledger = meta.get("scope")
    if not isinstance(ledger, str) or not re.fullmatch("[0-9a-f]{64}", ledger):
        return "incomplete"
    local = ledger == scope_key(current)
    if meta.get("shared") is not True:
        return "" if local else "workspace"
    system = current["platform"]
    if not system:
        return "platform"
    if "platform" in meta:
        # Includes invalid values and a contradiction even in the granting workspace.
        return "" if meta["platform"] == system else "platform"
    if local:
        return ""
    # For legacy grants the hash is the only proof. Only a standard Git library
    # identifies another candidate checkout, never infer one from a custom path.
    checkout = root.parent.parent
    if (root == checkout / ".astra" / "skills" and (checkout / ".git").exists()
            and scope_key(learning_scope(checkout)) == ledger):
        return ""
    return "unconfirmed"


def shared_sources(meta: dict, source: dict, run_id: str) -> list[dict]:
    """Keep foreign references separate from the granting ledger's evidence window."""
    ledger = meta["scope"]
    writer = source["scope"]
    local = writer == ledger
    entry = source if local else {"scope": writer, "run_id": run_id}
    recent, retained = [], []
    for previous in meta["sources"]:
        same_ledger = previous.get("scope", ledger) == ledger
        if same_ledger == local:
            recent.append(previous)
        else:
            retained.append(previous)
    return retained + recent[-7:] + [entry]


def skill_stamp(root: Path, workspace: Path, name: str, path: str, version: str) -> dict:
    """Name the observed file relative to the skill, without copying its contents."""
    return {
        **skill_scope(root, workspace),
        "name": name,
        "file": Path(path.replace("\\", "/")).as_posix(),
        "version": version,
    }


def context_changes(current: list[dict], steps: list[dict]) -> list[dict]:
    """A repeated injection of a known version is not another independent read."""
    pending = {stamp["name"]: stamp for stamp in current}
    changed = []
    for step in reversed(steps):
        if not pending:
            break
        if step["kind"] == "llm":
            previous = step["input"].get("skill_context", [])
        elif step["name"] == "skill_view" and isinstance(step.get("output"), dict):
            previous = [step["output"].get("_skill_read")]
        else:
            continue
        for old in previous:
            if not old or old["file"] != "SKILL.md" or old["name"] not in pending:
                continue
            stamp = pending.pop(old["name"])
            if any(stamp[k] != old[k] for k in ("scope", "library", "version")):
                changed.append(stamp)
    return [*changed, *pending.values()]


def learning_home(root: Path) -> Path:
    root = root.absolute()
    return root.parent / (root.name + "-learning")


def visibility_path(root: Path, scope: str) -> Path:
    return learning_home(root) / "visibility" / f"{scope}.json"


def read_visibility(root: Path, scope: str) -> dict[str, dict]:
    """Only explicit exceptions are stored. Ownership stays in the learning index."""
    path = visibility_path(root, scope)
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise ValueError("Skill visibility cannot use symlinks")
    if not path.exists():
        return {}
    entries = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(entries, dict) or any(
        not isinstance(entry, dict) or entry.get("visibility") not in ("active", "dormant", "archived")
        or not isinstance(entry.get("broken"), bool) or not isinstance(entry.get("digest"), str)
        for entry in entries.values()
    ):
        raise ValueError("Invalid skill visibility record")
    return entries


def can_route(entry: dict) -> bool:
    return not entry.get("broken") and entry.get("visibility") != "archived"


def read_learning_state(root: Path) -> dict:
    path = learning_home(root) / "index.json"
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise ValueError("Learning state cannot use symlinks")
    if not path.exists():
        return {"schema": 1, "skills": {}, "cursor": "", "last_review": None}
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or state.get("schema") != 1 or not isinstance(state.get("skills"), dict):
        raise ValueError("Invalid learning state; original files were preserved")
    return state


def automatic_names(state: dict) -> list[str]:
    # An unknown origin never grants permission to modify a user's files.
    return sorted(name for name, item in state["skills"].items()
                  if isinstance(item, dict) and item.get("origin") == AUTO_ORIGIN)
