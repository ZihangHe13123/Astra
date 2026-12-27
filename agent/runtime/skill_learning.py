"""Direct skill learning with ownership checks, a small journal, and undo.

New skills go in learned/. Explicit transfers keep their original directory.
The journal lives outside the skill catalog.
There is no scheduler, trial protocol, or automatic quality score.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .instance_lock import InstanceAlreadyRunning, InstanceLock
from .learning_scope import learning_scope, scope_key
from .skill_provenance import (
    AUTO_ORIGIN, can_route, learning_home, maintenance_scope_issue, read_learning_state, read_visibility,
    shared_sources, visibility_path,
)
from .skills import SkillStore, SkillTooLarge, read_skill_text, size_notice

MAX_TREE_CHARS = 200_000


@dataclass(frozen=True)
class Maintenance:
    owner: str
    changeable: bool
    reason: str = ""
    shared: bool = False


class MaintenanceDenied(ValueError):
    """Stable refusal code for tools, independent of the diagnostic wording."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_run_id() -> str:
    return "sl_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid.uuid4().hex[:8]


def _digest(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _file_version(files: dict[str, str]) -> dict:
    return {"digest": _digest(files), "exact_attachments": True}


def _old_text(text: str) -> str:
    """Match the universal-newline reader used by legacy snapshots."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _matches_version(files: dict[str, str], meta: dict, *, digest: str = "") -> bool:
    if (digest or _digest(files)) == meta.get("digest"):
        return True
    if "exact_attachments" in meta or not meta.get("digest"):
        return False
    changed = [path for path, text in files.items() if "\r" in text]
    if not changed:
        return False
    old = {path: _old_text(text) for path, text in files.items()}
    if _digest(old) == meta["digest"]:
        return True
    # A legacy save read the existing files with universal newlines, then
    # recorded just the one edited attachment exactly as it was written.
    return len(changed) > 1 and any(
        _digest({**old, path: files[path]}) == meta["digest"] for path in changed
    )


def _keep_legacy_attachments(record: dict, name: str, current: dict[str, str], *, recovering: bool = False) -> None:
    """An old transfer or unrelated edit never rewrote the attachment's line endings."""
    if "exact_attachments" in record:
        return
    before, after = record["before"][name], record["after"][name]
    for path, text in current.items():
        if path == "SKILL.md" or "\r" not in text or before.get(path) != _old_text(text):
            continue
        if before[path] == after.get(path):
            before[path] = after[path] = text
        elif recovering:
            # The process stopped after journaling but before replacing this file.
            before[path] = text


def _category(name: str, before: dict, after: dict) -> str:
    # Archives and undo can remove the index entry. Bind writes and recovery to
    # the recorded location, never to a different skill found by name later.
    meta = before["skills"].get(name) or after["skills"].get(name, {})
    return meta.get("category", "learned")


class LearnedSkills:
    def __init__(self, skills: SkillStore, *, recover: bool = True):
        self.skills = skills
        self.root = skills.root.absolute()
        self.home = learning_home(self.root)
        if recover and self.skills.read_allowed and (self.home / "journal.json").exists():
            try:
                with self.locked():
                    pass  # Recover file writes only; never restart a model task.
            except InstanceAlreadyRunning:
                pass  # A live writer owns its own transaction.

    def _state_path(self, path: Path) -> Path:
        if not path.is_relative_to(self.home) or ".." in path.parts:
            raise ValueError("Invalid learning state path")
        if any(parent.is_symlink() for parent in (path, *path.parents)):
            raise ValueError("Learning state cannot use symlinks")
        return path

    def _path(self, name: str, relative: str = "SKILL.md", *, category: str | None = None) -> Path:
        name = self.skills._validate_name(name)
        parts = Path(relative.replace("\\", "/"))
        if (parts.is_absolute() or ".." in parts.parts or any(":" in p for p in parts.parts)
                or (parts.as_posix() != "SKILL.md" and (not parts.parts or parts.parts[0] not in
                    {"references", "templates", "scripts", "assets"}))):
            raise ValueError(
                "Invalid learned skill path: use SKILL.md or a relative path under "
                "references/, templates/, scripts/ or assets/"
            )
        if category is None:
            category = self._state()["skills"].get(name, {}).get("category", "learned")
        path = self.skills._skill_dir(name, category).absolute() / parts
        # Do not follow a user-provided symlink, including the learned root.
        for parent in (path, *path.parents):
            if parent.is_symlink():
                raise ValueError("Learning does not write through symlinks")
        return path

    def _snapshot(self, name: str, *, category: str | None = None) -> dict[str, str]:
        directory = self._path(name, category=category).parent
        if not directory.exists():
            return {}
        result: dict[str, str] = {}
        size = 0
        for path in sorted(directory.rglob("*")):
            if path.is_symlink():
                raise ValueError("Learning does not follow skill symlinks")
            if path.is_file():
                relative = path.relative_to(directory).as_posix()
                self._path(name, relative, category=category)
                if path.stat().st_size > MAX_TREE_CHARS * 4:
                    raise SkillTooLarge("Skill is too large for safe maintenance")
                result[relative] = read_skill_text(path, relative)
                size += len(result[relative])
                if size > MAX_TREE_CHARS:
                    raise SkillTooLarge("Skill is too large for safe maintenance")
        return result

    def _state(self) -> dict[str, Any]:
        return read_learning_state(self.root)

    def _json(self, path: Path, data: Any) -> None:
        SkillStore._atomic_write(self._state_path(path), json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                                 private=True)

    @contextmanager
    def locked(self) -> Iterator[None]:
        if not self.skills.read_allowed:
            raise PermissionError("Project skills are disabled until the project is trusted")
        for path in (self.home, *self.home.parents):
            if path.is_symlink():
                raise ValueError("Learning state cannot be stored through symlinks")
        with InstanceLock(self.home / "maintenance.lock"):
            self._recover()
            yield

    def _replace(self, name: str, files: dict[str, str], *, category: str | None = None,
                 restore_modes: dict[str, int] | None = None) -> None:
        current = self._snapshot(name, category=category)
        for relative, content in files.items():
            if current.get(relative) != content:
                SkillStore._atomic_write(self._path(name, relative, category=category), content, private=True,
                                         script=relative.startswith("scripts/"),
                                         restored_mode=(restore_modes or {}).get(relative))
        for relative in current.keys() - files.keys():
            self._path(name, relative, category=category).unlink()
        directory = self._path(name, category=category).parent
        if directory.exists():
            for path in sorted((p for p in directory.rglob("*") if p.is_dir()), reverse=True):
                if not any(path.iterdir()):
                    path.rmdir()
            if not any(directory.iterdir()):
                directory.rmdir()

    def _visibility(self, change: dict | None, *, rollback: bool = False) -> None:
        """Apply only the affected names. A visibility file is replaced atomically."""
        if not change:
            return
        scope = change["scope"]
        if not re.fullmatch("[0-9a-f]{64}", scope):
            raise ValueError("Invalid visibility scope")
        entries = read_visibility(self.root, scope)
        before, after = change["before"], change["after"]
        current = {name: entries.get(name) for name in before}
        if rollback and current == before:
            return
        if current != (after if rollback else before):
            raise ValueError("Skill visibility changed during maintenance. No newer selection was overwritten.")
        if before == after:
            return
        for name, entry in (before if rollback else after).items():
            if entry is None:
                entries.pop(name, None)
            else:
                entries[name] = entry
        self._json(visibility_path(self.root, scope), entries)

    def _recover(self) -> None:
        path = self._state_path(self.home / "journal.json")
        if not path.exists():
            return
        record = json.loads(path.read_text(encoding="utf-8"))
        if not re.fullmatch(r"sl_\d{8}T\d{6}_[0-9a-f]{8}", str(record.get("id", ""))):
            raise ValueError("Invalid learning journal ID")
        if record["status"] == "applied":
            self._json(self.home / "runs" / (record["id"] + ".json"), record)
            path.unlink()
            return
        # A crash can leave a mixture of old/new files. A later user edit is
        # never overwritten, even during recovery of a partial transaction.
        categories = {n: _category(n, record["state_before"], record["state_after"]) for n in record["before"]}
        for name, before in record["before"].items():
            after = record["after"][name]
            current = self._snapshot(name, category=categories[name])
            _keep_legacy_attachments(record, name, current, recovering=True)
            for relative in before.keys() | after.keys() | current.keys():
                if current.get(relative) not in (before.get(relative), after.get(relative)):
                    raise ValueError(f"Recovery conflict in {name}/{relative}; original versions are in {path}")
        self._visibility(record.get("visibility"), rollback=True)
        for name, before in record["before"].items():
            if before != record["after"][name]:
                self._replace(name, before, category=categories[name],
                              restore_modes=record.get("removed_script_modes", {}).get(name))
        self._json(self.home / "index.json", record["state_before"])
        record["status"] = "interrupted"
        self._json(self.home / "runs" / (record["id"] + ".json"), record)
        path.unlink()

    def commit(self, *, kind: str, state: dict, after: dict[str, dict[str, str]],
               actions: list[dict], source: dict | None = None,
               expected: dict[str, dict[str, str]] | None = None, visibility: dict | None = None,
               run_id: str = "", ledger_scope: str = "", expected_state: dict | None = None,
               restore_modes: dict[str, dict[str, int]] | None = None) -> dict:
        """Commit under locked(); recover all files together on failure."""
        original = self._state()
        if expected_state is not None and original != expected_state:
            raise ValueError("Skill index changed before commit; nothing was overwritten")
        categories = {n: _category(n, original, state) for n in after}
        before = {name: self._snapshot(name, category=categories[name]) for name in after}
        if expected is not None and before != expected:
            raise ValueError("Skill files changed before commit; nothing was overwritten")
        if run_id and not re.fullmatch(r"sl_\d{8}T\d{6}_[0-9a-f]{8}", run_id):
            raise ValueError("Invalid learning run ID")
        record = {"id": run_id or new_run_id(), "exact_attachments": True,
                  "time": _now(), "kind": kind, "status": "applying", "actions": actions,
                  "source": source or {}, "before": before, "after": after,
                  "state_before": original, "state_after": state}
        # Edits keep the live mode. Deletions need a private copy of the old
        # owner bits so both undo and crash recovery can recreate the script.
        if os.name == "posix":
            for name, files in before.items():
                removed = {
                    rel: self._path(name, rel, category=categories[name]).lstat().st_mode & 0o700
                    for rel in files.keys() - after[name].keys() if rel.startswith("scripts/")
                }
                if removed:
                    record.setdefault("removed_script_modes", {})[name] = removed
        if ledger_scope:
            # Reviews and migrations can have no affected files to identify their ledger.
            record["ledger_scope"] = ledger_scope
        if visibility:
            record["visibility"] = visibility
        journal = self.home / "journal.json"
        self._json(journal, record)
        try:
            for name, files in after.items():
                if self._snapshot(name, category=categories[name]) != before[name]:
                    raise ValueError(f"{name} changed during commit; preserving the newer files")
                if files != before[name]:
                    self._replace(name, files, category=categories[name], restore_modes=(restore_modes or {}).get(name))
            self._visibility(visibility)
            self._json(self.home / "index.json", state)
            record["status"] = "applied"
            self._json(journal, record)
            self._json(self.home / "runs" / (record["id"] + ".json"), record)
            journal.unlink()
        except BaseException:
            self._recover()
            raise
        return record

    def maintenance(self, name: str, *, workspace: Path | None = None) -> Maintenance:
        """Read-only structural decision. Foreground tools also check the learning setting."""
        owner = "unknown"
        try:
            state = self._state()
            meta = state["skills"].get(name, {})
            if not isinstance(meta, dict):
                return Maintenance(owner, False, "unknown")
            if meta.get("origin") != AUTO_ORIGIN:
                return Maintenance("user", False, "user")
            owner = AUTO_ORIGIN
            self.owned(name, state, workspace=workspace)
            return Maintenance(owner, True, shared=meta.get("shared") is True)
        except MaintenanceDenied as exc:
            return Maintenance(owner, False, exc.reason)
        except (KeyError, TypeError, ValueError, OSError, RuntimeError):
            return Maintenance(owner, False, "unknown")

    def changeable(self, name: str, *, workspace: Path | None = None) -> bool:
        return self.maintenance(name, workspace=workspace).changeable

    def transfer_maintenance(self, selected: dict[str, str], *, workspace: Path) -> dict:
        """Accept explicitly selected file-tree digests in place. Never exposed as a model tool."""
        with self.locked():
            state = self._state()
            current = learning_scope(workspace)
            scope = scope_key(current)
            visible = {i["name"] for i in self.skills.list(workspace=workspace, safe_paths=True)
                       if i["origin"] != "builtin"}
            files, actions = {}, []
            for name, digest in selected.items():
                folder = self.skills._existing_skill_dir(name) if name in visible else None
                if folder is None:
                    raise ValueError(f"Select an active installed skill: {name}")
                category = "" if folder.parent == self.skills.root else folder.parent.name
                old = state["skills"].get(name, {})
                if (old and old.get("scope") != scope) or old.get("category", category) != category:
                    raise ValueError(f"Maintenance location changed for {name}")
                tree = self._snapshot(name, category=category)
                if not digest or _digest(tree) != digest:
                    raise ValueError(f"Files changed before transfer: {name}")
                header = self.skills._frontmatter(tree["SKILL.md"])
                if header.get("pinned", "").lower() in {"true", "yes", "1"}:
                    raise ValueError(f"{name} is pinned")
                if old.get("shared") is True and maintenance_scope_issue(self.root, old, current):
                    raise ValueError("Cannot transfer a skill with conflicting platform metadata")
                shared = not header.get("astra_learning_scope") and (not old or old.get("shared") is True)
                if shared and not current["platform"]:
                    raise ValueError("Cannot confirm the maintenance platform")
                if old.get("origin") == AUTO_ORIGIN and old.get("digest") == digest:
                    if not shared or "platform" in old:
                        continue
                    # Explicitly confirm a legacy grant without changing its sources.
                    self.owned(name, state, workspace=workspace)
                    old["platform"] = current["platform"]
                else:
                    state["skills"][name] = {
                        **old, "category": category, "origin": AUTO_ORIGIN,
                        "scope": scope, "shared": shared, "digest": digest, "exact_attachments": True,
                        **({"platform": current["platform"]} if shared else {}),
                        "sources": [*old.get("sources", []), {"origin": "user_transfer"}],
                    }
                files[name] = tree
                actions.append({"action": "transfer_maintenance", "name": name, "category": category})
            if not files:
                return {}
            return self.commit(kind="transfer_maintenance", state=state, after=files,
                               actions=actions, expected=files)

    def owned(self, name: str, state: dict, *, workspace: Path | None = None) -> dict[str, str]:
        meta = state["skills"].get(name)
        if not isinstance(meta, dict) or meta.get("origin") != AUTO_ORIGIN:
            raise ValueError(f"{name} is not a model-owned learned skill; use explicit /skills maintenance")
        current = learning_scope(workspace)
        if not self.skills.can_read(workspace):
            raise MaintenanceDenied("untrusted", "Project skills are disabled until the project is trusted")
        if issue := maintenance_scope_issue(self.root, meta, current):
            raise MaintenanceDenied(issue, "Skill ownership is incomplete or belongs to another workspace/platform")
        scope = scope_key(current)
        if not can_route(read_visibility(self.root, scope).get(name, {})):
            raise MaintenanceDenied("hidden", "Skill is archived or marked broken")
        category = meta.get("category", "learned")
        try:
            folder = self.skills._existing_skill_dir(name)
            if folder is None or folder.absolute() != self._path(name, category=category).parent:
                raise ValueError("Location changed")
        except ValueError as exc:
            raise MaintenanceDenied("location", "Conflicting skill location") from exc
        files = self._snapshot(name, category=category)
        if (not meta.get("digest") or not isinstance(meta.get("sources"), list) or not meta["sources"]
                or not all(isinstance(entry, dict) for entry in meta["sources"])):
            raise MaintenanceDenied("incomplete", f"{name} has incomplete provenance")
        if "SKILL.md" not in files or not _matches_version(files, meta):
            raise MaintenanceDenied("external", f"{name} was edited outside learning; preserving your changes")
        header = self.skills._frontmatter(files["SKILL.md"])
        if header.get("astra_learning_scope") and (
            header["astra_learning_scope"] != scope or meta.get("shared") is True
        ):
            raise MaintenanceDenied("workspace", "Skill belongs to another workspace/platform")
        if header.get("pinned", "").lower() in {"true", "1", "yes"}:
            raise MaintenanceDenied("pinned", f"{name} is pinned")
        return files

    def validate(self, name: str, text: str, *, workspace: Path | None = None, shared: bool = False) -> str:
        text = text.replace("\r\n", "\n").strip() + "\n"
        header = self.skills._frontmatter(text)
        if self.skills._validate_name(header["name"]) != name:
            raise ValueError(f"Frontmatter name must remain {name}; the review cannot rename skills")
        if len(text) > 100_000:
            raise ValueError("Skill is too large")
        # Model-supplied metadata cannot widen the installation/workspace scope.
        end = text.find("\n---", 4)
        lines = [line for line in text[4:end].splitlines()
                 if not line.startswith(("astra_learning_scope:", "pinned:"))]
        if not shared:
            lines.append("astra_learning_scope: " + scope_key(learning_scope(workspace)))
        return "---\n" + "\n".join(lines) + text[end:]

    def manage(self, action: str, name: str, *, content: str = "", file_path: str = "SKILL.md",
               old_string: str = "", new_string: str = "", source: dict | Callable[[str], dict] | None = None,
               workspace: Path | None = None,
               learning_issue: Callable[[], str] | None = None) -> dict:
        name = self.skills._validate_name(name)
        file_path = Path(file_path.replace("\\", "/")).as_posix()
        with self.locked():
            checked = self._state()
            state = {**checked, "skills": dict(checked["skills"])}
            files = {} if action == "create" else self.owned(name, state, workspace=workspace)
            if learning_issue and (issue := learning_issue()):
                raise MaintenanceDenied(issue, "Learning is off or its setting is unavailable")
            if action == "create":
                if name in state["skills"] or self.skills._existing_skill_dir(name) is not None or self._snapshot(name):
                    raise ValueError(f"Skill already exists: {name}; read it and patch if model-owned")
                files = {"SKILL.md": self.validate(name, content, workspace=workspace)}
                original = {}
                meta = {}
            else:
                original = dict(files)
                meta = dict(state["skills"][name])
                self._path(name, file_path)
                if action == "patch":
                    if not old_string or old_string == new_string:
                        raise ValueError("Patch requires distinct non-empty old_string and new_string")
                    if file_path not in files:
                        raise ValueError(f"Skill file not found: {name}/{file_path}")
                    count = files[file_path].count(old_string)
                    if count != 1:
                        raise ValueError(f"old_string must match exactly once (found {count})")
                    content = files[file_path].replace(old_string, new_string, 1)
                elif action != "write_file" or file_path == "SKILL.md":
                    raise ValueError("Use create/patch for SKILL.md; write_file is for supporting files")
                if file_path == "SKILL.md":
                    content = self.validate(name, content, workspace=workspace, shared=meta.get("shared") is True)
                files[file_path] = content
            if sum(map(len, files.values())) > MAX_TREE_CHARS:
                raise ValueError("Skill is too large for safe maintenance")
            current = learning_scope(workspace)
            writer = scope_key(current)
            shared = meta.get("shared") is True
            run_id = new_run_id()
            # Select excerpts against the exact writer scope used by this commit.
            if callable(source):
                source = source(writer)
            entry = source or {"origin": "skill_manage"}
            if shared:
                meta["platform"] = current["platform"]
                source = {**entry, "scope": writer}
                sources = shared_sources(meta, source, run_id)
            else:
                meta["scope"] = writer
                sources = [*meta.get("sources", [])[-7:], entry]
            state["skills"][name] = {**meta, "origin": AUTO_ORIGIN, **_file_version(files), "sources": sources}
            record = self.commit(kind="save", run_id=run_id, state=state, after={name: files},
                                 actions=[{"action": action, "name": name, "file": file_path}], source=source,
                                 expected={name: original}, expected_state=checked)
            return {"name": name, "status": "saved", "origin": AUTO_ORIGIN,
                    "category": meta.get("category", "learned") or "general", "run_id": record["id"],
                    **size_notice(files["SKILL.md"]),
                    "notice": "Available through skill_view now. Saved experience is not independently verified."}

    def history(self, run_id: str = "", limit: int = 20, *, workspace: Path | None = None) -> list[dict]:
        """Workspace callers get a projection only. Unscoped local maintenance retains raw access."""
        records = self._history(run_id, limit, workspace=workspace, shared_saves=True)
        if workspace is None:
            return records
        scope = scope_key(learning_scope(workspace))
        return [self._display(record, scope) for record in records]

    @staticmethod
    def _display(record: dict, scope: str) -> dict:
        result = {key: record[key] for key in ("id", "time", "status")}
        if record["kind"] == "save":
            # Unmarked saves predate cross-workspace writes. Only an established
            # original scope may see their evidence.
            source = record["source"]
            if "scope" in source:
                local = source["scope"] == scope
            else:
                # A missing writer on a platform-stamped save is ambiguous.
                entries = record["state_after"]["skills"]
                local = LearnedSkills._in_scope(record, scope) and not any(
                    entries[n].get("shared") is True and "platform" in entries[n] for n in record["after"]
                )
            if not local:
                actions = []
                for item in record["actions"]:
                    action = {"action": item["action"], "name": item["name"]}
                    file = item.get("file", "")
                    if (file in record["after"].get(item["name"], {}) and not Path(file).is_absolute()
                            and ".." not in Path(file).parts and ":" not in file and "\\" not in file):
                        action["file"] = file
                    actions.append(action)
                result["actions"] = actions
                return result
        result.update({k: record[k] for k in ("kind", "actions", "source")})
        return result

    def _history(self, run_id: str, limit: int = 20, *, workspace: Path | None,
                 shared_saves: bool = False) -> list[dict]:
        """Protected records for conflict checks, undo and crash recovery."""
        if run_id and not re.fullmatch(r"sl_\d{8}T\d{6}_[0-9a-f]{8}", run_id):
            raise ValueError("Invalid learning run ID")
        if workspace is not None and not self.skills.can_read(workspace):
            raise PermissionError("Project skills are disabled until the project is trusted")
        scope = scope_key(learning_scope(workspace)) if workspace is not None else None
        runs = self.home / "runs"
        paths = [runs / (run_id + ".json")] if run_id else sorted(runs.glob("sl_*.json"), reverse=True)
        records = []
        for path in paths:
            if not run_id and len(records) >= limit:
                break
            record = json.loads(self._state_path(path).read_text(encoding="utf-8"))
            if (workspace is not None and scope is not None and not self._in_scope(record, scope)
                    and not (shared_saves and self._shared_save(record, workspace))):
                if run_id:
                    raise ValueError("Change unavailable in this workspace or platform.")
                continue
            records.append(record)
        return records

    @staticmethod
    def _in_scope(record: dict, scope: str) -> bool:
        # The journal also contains unrelated index entries. Only the affected names
        # establish the scope, including keep decisions and skills removed in a merge.
        if record.get("ledger_scope", scope) != scope or record.get("visibility", {}).get("scope", scope) != scope:
            return False
        names = set(record["before"]) | set(record["after"])
        for action in record["actions"]:
            names.update(action.get("names", []))
            if "name" in action:
                names.add(action["name"])
        if not names:
            return record.get("ledger_scope") == scope
        for name in names:
            entries = [record[key]["skills"][name] for key in ("state_before", "state_after")
                       if name in record[key]["skills"]]
            if not entries or any(meta.get("scope") != scope for meta in entries):
                return False
        return True

    def _shared_save(self, record: dict, workspace: Path) -> bool:
        """Only one ordinary edit may cross ledgers. Never authorize a batch by one member."""
        if (record["kind"] != "save" or "visibility" in record or "ledger_scope" in record
                or len(record["actions"]) != 1):
            return False
        action, = record["actions"]
        name, file = action.get("name"), action.get("file")
        if (action.get("action") not in ("patch", "write_file") or "names" in action
                or not isinstance(name, str) or not isinstance(file, str)
                or set(record["before"]) != {name} or set(record["after"]) != {name}):
            return False
        before, after = record["before"][name], record["after"][name]
        if ("SKILL.md" not in before or "SKILL.md" not in after or file not in after
                or (action["action"] == "patch" and file not in before)
                or (action["action"] == "write_file" and file == "SKILL.md")
                or {k: v for k, v in before.items() if k != file} != {k: v for k, v in after.items() if k != file}):
            return False
        old, new = record["state_before"], record["state_after"]
        prior, saved = old["skills"].get(name, {}), new["skills"].get(name, {})
        if (old != {**new, "skills": {**new["skills"], name: prior}}
                or not _matches_version(before, prior) or not _matches_version(after, saved)):
            return False
        current = learning_scope(workspace)
        live = self._state()["skills"].get(name, {})
        for meta in (prior, saved, live):
            if (meta.get("origin") != AUTO_ORIGIN or meta.get("shared") is not True
                    or meta.get("scope") != saved.get("scope") or meta.get("category") != saved.get("category")
                    or not isinstance(meta.get("sources"), list)):
                return False
            # The first ordinary save can itself have confirmed a legacy platform.
            if meta is prior and "platform" not in prior and "platform" in saved:
                continue
            if maintenance_scope_issue(self.root, meta, current):
                return False
        try:
            for tree in (before, after):
                header = self.skills._frontmatter(tree["SKILL.md"])
                if (self.skills._validate_name(header["name"]) != name or header.get("astra_learning_scope")
                        or header.get("pinned", "").lower() in {"true", "1", "yes"}):
                    return False
            category = saved.get("category", "learned")
            self._path(name, file, category=category)
            if self.skills._existing_skill_dir(name) != self.skills._skill_dir(name, category):
                return False
            self.skills.view(name, workspace=workspace)
        except (ValueError, OSError):
            return False
        return True

    def _independent_revision(self, record: dict, name: str, workspace: Path) -> None:
        from .skill_health import document_dependencies

        if record["kind"] == "transfer_maintenance" and name in record["after"]:
            return  # Only the per-skill index entry changed.
        if record["kind"] not in {"review", "background_review"} or name not in record["after"] or not any(
            item["action"] == "rewrite" and item["names"] == [name] for item in record["actions"]
        ):
            raise ValueError("Only an independent rewrite or maintenance transfer can be undone by name. "
                             "Use the whole change ID otherwise.")
        if record["state_after"]["skills"][name].get("scope") != scope_key(learning_scope(workspace)):
            raise ValueError("This revision belongs to another workspace or platform.")
        others = set(record["after"]) - {name}
        for key in ("before", "after"):
            for target, files in record[key].items():
                links = document_dependencies(files, self._path(target).parent, workspace)
                if links.intersection(others if target == name else {name}):
                    raise ValueError("Linked revisions must be undone together.")

    def undo(self, run_id: str, skill: str = "", *, workspace: Path | None = None) -> dict:
        with self.locked():
            workspace = workspace or Path.cwd()
            record = self._history(run_id, workspace=workspace, shared_saves=True)[0]
            if record["status"] != "applied":
                raise ValueError("Only completed learning changes can be undone")
            before, after = record["before"], record["after"]
            action: dict[str, Any] = {"action": "undo", "run_id": run_id}
            if skill:
                skill = self.skills._validate_name(skill)
                self._independent_revision(record, skill, workspace)
                before, after = {skill: before[skill]}, {skill: after[skill]}
                action["name"] = skill
            checked = self._state()
            state = copy.deepcopy(checked)
            legacy_before = record["state_before"].get("legacy_migrations", {})
            legacy_after = record["state_after"].get("legacy_migrations", {})
            changed_legacy = {key for key in legacy_before.keys() | legacy_after.keys()
                              if legacy_before.get(key) != legacy_after.get(key)}
            for key in changed_legacy:
                if state.get("legacy_migrations", {}).get(key) != legacy_after.get(key):
                    raise ValueError("Undo conflict: legacy migration record changed; nothing was overwritten")
            reverse = None
            current = {}
            if change := record.get("visibility"):
                scope = change["scope"]
                current = read_visibility(self.root, scope)
                reverse = {"scope": scope, "before": {n: change["after"][n] for n in after},
                           "after": {n: change["before"][n] for n in after}}
            conflicts = []
            for name, expected in after.items():
                category = _category(name, record["state_before"], record["state_after"])
                actual = self._snapshot(name, category=category)
                _keep_legacy_attachments(record, name, actual)
                if actual != expected or (
                    not expected and self.skills._existing_skill_dir(name) is not None
                ):
                    conflicts.append(f"{name} (files)")
                if state["skills"].get(name) != record["state_after"]["skills"].get(name):
                    conflicts.append(f"{name} (index)")
                if reverse and current.get(name) != reverse["before"][name]:
                    conflicts.append(f"{name} (visibility)")
            if conflicts:
                show = " and ".join(f"/skills show {name}" for name in after)
                raise ValueError(f"Undo conflict: {', '.join(conflicts)} changed. Nothing was overwritten. "
                                 f"Compare /learn history {run_id} with {show}. "
                                 "Reconcile the current skills manually or restore the recorded state before retrying.")
            if record["kind"] == "save":
                for name in after:
                    if state["skills"][name].get("shared") is True:
                        self.owned(name, state, workspace=workspace)
            if record["kind"] == "background_review":
                paused = state.setdefault("curation_paused", {}).setdefault(record["visibility"]["scope"], {})
                paused.update(dict.fromkeys(after, run_id))
                action["paused"] = list(after)
            for name in before:
                previous = record["state_before"]["skills"].get(name)
                if previous is None:
                    state["skills"].pop(name, None)
                else:
                    state["skills"][name] = copy.deepcopy(previous)
            for key in changed_legacy:
                if key in legacy_before:
                    state.setdefault("legacy_migrations", {})[key] = copy.deepcopy(legacy_before[key])
                else:
                    state.get("legacy_migrations", {}).pop(key, None)
            # Undo does not rewind other sessions' progress or unrelated skills.
            result = self.commit(kind="undo", state=state, after=before, actions=[action], expected=after,
                                 visibility=reverse, ledger_scope=record.get("ledger_scope", ""), expected_state=checked,
                                 restore_modes=record.get("removed_script_modes"))
            return self._display(result, scope_key(learning_scope(workspace)))
