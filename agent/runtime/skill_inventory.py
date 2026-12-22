"""Local catalog previews and explicit user changes to scoped visibility."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Collection
from contextlib import nullcontext
from pathlib import Path

from .learning_scope import learning_scope, scope_key
from .skill_health import format_health, inspect_skills, skill_dependencies
from .skill_learning import LearnedSkills
from .skill_provenance import can_route, read_visibility, visibility_path
from .skills import SkillStore


def preview(store: SkillStore, workspace: Path, tools: Collection[str] | None,
            selected: list[str], task_db: Path | None = None) -> str:
    if not store.can_read(workspace):
        raise PermissionError("Project skills are disabled until the project is trusted")
    catalog, rows, skipped = inspect_skills(store, workspace, tools, task_db=task_db)
    items = {i["name"]: i for i in catalog if i["origin"] != "builtin"}
    choice = {store._validate_name(n) for n in selected}
    if not choice.issubset(items):
        raise ValueError("Choose only visible, non-builtin skills in this workspace.")
    scope = learning_scope(workspace)
    total = len(store.format_catalog(catalog))
    lines = [f"Read-only preview · {scope['platform']} · scope {scope_key(scope)[:12]} · {total} catalog chars",
             f"Excluded {len(catalog) - len(items)} built-in skill(s). User includes unverified ownership."]
    if skipped:
        lines.append("Skipped: " + ", ".join(f"{key} ({n})" for key, n in sorted(skipped.items())))
    if choice:
        remaining = len(store.format_catalog([i for i in catalog if i["name"] not in choice]))
        lines.append(f"If hidden: {total} -> {remaining} catalog chars (save {total - remaining}). No files changed.")
    else:
        lines.append("Use /skills health --preview <name> ... to estimate a specific selection.")
    affected = []
    for row in rows:
        item = items.get(row["name"])
        if not item:
            continue
        row["description"] = item["description"]
        row["catalog_chars"] = len(store.catalog_line(item)) + 1
        targets = choice.intersection(skill_dependencies(row.get("references", [])))
        if targets and row["name"] not in choice:
            affected.append(f"  {row['name']} references {', '.join(sorted(targets))}")
    if affected:
        lines.append("References from skills outside the selection:")
        lines.extend(affected)
    lines.append(format_health([r for r in rows if not choice or r["name"] in choice]))
    return "\n".join(lines)


def _summary(store: SkillStore, catalog: list[dict], entries: dict) -> str:
    active = []
    counts: Counter[str] = Counter()
    for item in catalog:
        entry = entries.get(item["name"], {})
        status = "broken" if entry.get("broken") else entry.get("visibility", "active")
        if item["origin"] != "builtin":
            counts[status] += 1
        if status == "active":
            active.append(item)
    states = ", ".join(f"{counts[key]} {key}" for key in ("active", "dormant", "archived", "broken"))
    return f"{states} · {len(store.format_catalog(active))} catalog chars"


def change_visibility(store: SkillStore, workspace: Path, action: str, args: list[str],
                      tools: Collection[str] | None = None) -> str:
    """Recompute the same plan under the maintenance lock. Never edit the skill tree."""
    marker = args.index("--confirm") if "--confirm" in args else len(args)
    if not marker or (marker < len(args) and marker + 2 != len(args)):
        raise ValueError("Select skills by name. Use the confirmation printed by the preview.")
    selected = sorted({store._validate_name(n) for n in args[:marker]})
    confirm = args[-1] if marker < len(args) else None
    if not store.can_read(workspace):
        raise PermissionError("Project skills are disabled until the project is trusted")
    scope = scope_key(learning_scope(workspace))
    learned = LearnedSkills(store, recover=False)
    with learned.locked() if confirm is not None else nullcontext():
        before = read_visibility(store.root, scope)
        after = dict(before)
        catalog, rows, skipped = inspect_skills(store, workspace, tools, management=True)
        checked = {row["name"]: row for row in rows if row.get("digest")}
        if invalid := set(selected) - checked.keys():
            raise ValueError(f"Cannot inspect {', '.join(sorted(invalid))}. Choose readable, unambiguous, "
                             "non-builtin skills in this workspace. Check /skills health --preview.")
        builtins = {item["name"] for item in catalog if item["origin"] == "builtin"}
        notes = []
        versions = {}
        for name in selected:
            row = checked[name]
            old = before.get(name, {})
            versions[name] = (row["origin"], row["digest"], old)
            notes.append(f"{name} [{row['origin']}] · version {row['digest'][:12]} · {len(row['attachments'])} attachments")
            if old and old["digest"] != row["digest"]:
                notes.append(f"{name} changed since selection · inspect the current files with /skills show {name}.")
            if action == "restore":
                after.pop(name, None)
            else:
                entry = {"visibility": old.get("visibility", "active"), "digest": row["digest"],
                         "broken": old.get("broken", False)}
                if old.get("background"):
                    entry["background"] = True
                if action == "broken":
                    entry["broken"] = True
                elif action == "archive":
                    entry["visibility"] = "archived"
                elif action == "dormant" and can_route(old):
                    entry["visibility"] = "dormant"
                else:
                    raise ValueError(f"Restore {name} before making it dormant.")
                after[name] = entry
        for row in rows:
            name = row["name"]
            if name not in checked:
                skipped["incomplete dependency check"] += 1
                continue
            refs = skill_dependencies(row.get("references", []))
            if name not in selected:
                if affected := refs.intersection(selected):
                    notes.append(f"{name} references {', '.join(sorted(affected))}")
                continue
            if refs:
                notes.append(f"{name} depends on {', '.join(sorted(refs))}")
            if action == "restore":
                missing = {ref for ref in refs - builtins if ref not in checked or not can_route(after.get(ref, {}))}
                missing.update(i["value"] for i in row["issues"] if i["kind"] == "missing_reference"
                               and i["value"].removeprefix("./").startswith(("references/", "templates/", "scripts/", "assets/")))
                if missing:
                    raise ValueError(f"Repair dependencies before restoring {name}: {', '.join(sorted(missing))}")
        plan = [str(store.root.resolve()), scope, action, versions, sorted(notes)]
        token = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()[:12]
        lines = [f"{action} · {', '.join(selected)}", f"Before · {_summary(store, catalog, before)}",
                 f"After · {_summary(store, catalog, after)}", *notes]
        if skipped:
            lines.append("Skipped: " + ", ".join(f"{key} ({n})" for key, n in sorted(skipped.items())))
        if confirm is not None and confirm != token:
            raise ValueError("The selection or its contents changed. Preview again. No changes applied.")
        if after == before:
            lines.append("Already in the requested state. No changes needed.")
        elif confirm is None:
            lines.append("Preview only. Confirm this selection with")
            lines.append(f"/skills {action} {' '.join(selected)} --confirm {token}")
        else:
            restored = [n for n in selected if action == "restore" and before.get(n, {}).get("background")]
            if restored:
                # A crash between files must leave the skill paused, never active and unprotected.
                index = learned._state()
                paused = index.setdefault("curation_paused", {}).setdefault(scope, {})
                paused.update(dict.fromkeys(restored, "restore"))
                learned._json(learned.home / "index.json", index)
                lines.extend(f"{n} 的后台整理已暂停。恢复请用 /learn background resume {n}" for n in restored)
            learned._json(visibility_path(store.root, scope), after)
            lines.append("Saved. The catalog updates in new conversations or with /guidance refresh --now.")
        return "\n".join(lines)
