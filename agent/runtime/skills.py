"""Local, human-readable skills with conservative write boundaries."""

from __future__ import annotations

from agent.runtime.paths import state_path

import os
import re
import stat
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from .card_skill import CARD_SKILL_NAME, card_skill_content, card_skill_listed, card_skill_metadata
from .core_rules import CORE_SKILL_NAME, core_skill_content, core_skill_metadata
from .project_trust import ProjectTrust
from .learning_scope import learning_scope, scope_key
from .skill_provenance import AUTO_ORIGIN, can_route, read_learning_state, read_visibility


BUILTIN_SKILL_NAMES = frozenset({CORE_SKILL_NAME, CARD_SKILL_NAME})
_SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_CATEGORY_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_SUPPORT_DIRS = {"references", "templates", "scripts", "assets"}
_MAX_SKILL_FILE = 100_000


class SkillTooLarge(ValueError):
    """A document could not be inspected within the skill budget."""


def size_notice(content: str) -> dict[str, str]:
    if len(content) <= 6_000:
        return {}
    return {"size_notice": f"SKILL.md has {len(content):,} characters (suggested 6,000). "
            "Replace outdated steps and trim repetition before adding more. "
            "Consider moving dates, commit IDs and one-off examples to references/."}


def default_skills_path() -> Path:
    override = os.getenv("AGENT_SKILLS_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    return state_path("skills")


def read_skill_text(path: Path, relative: str) -> str:
    # The frontmatter parser consumes normalized Markdown. Attachment contents are also the
    # exact strings used for patches, learning digests, journal recovery and undo.
    with path.open(encoding="utf-8", newline=None if relative == "SKILL.md" else "") as stream:
        return stream.read()


class SkillStore:
    def __init__(self, root: str | Path | None = None):
        self._explicit_root = root is not None
        self.root = Path(root) if root is not None else default_skills_path()
        self.read_allowed = self._explicit_root or ProjectTrust.for_path(Path.cwd()).permits(self.root)

    def can_read(self, workspace: Path | None = None) -> bool:
        return self.read_allowed and (self._explicit_root or ProjectTrust.for_path(workspace or Path.cwd()).permits(self.root))

    @staticmethod
    def _validate_name(name: str) -> str:
        value = str(name).strip().lower()
        if not _SKILL_NAME.fullmatch(value):
            raise ValueError("Skill name must use lowercase letters, digits, and hyphens")
        return value

    @staticmethod
    def _validate_category(category: str | None) -> str:
        value = str(category or "").strip().lower()
        if not value:
            return ""
        if not _CATEGORY_NAME.fullmatch(value):
            raise ValueError("Skill category must use lowercase letters, digits, and hyphens")
        return value

    def _skill_dir(self, name: str, category: str | None = None) -> Path:
        skill_name = self._validate_name(name)
        category_name = self._validate_category(category)
        return self.root / category_name / skill_name if category_name else self.root / skill_name

    def _existing_skill_dir(self, name: str) -> Path | None:
        """Resolve a skill from the legacy root or the new one-level tree."""
        skill_name = self._validate_name(name)
        if skill_name == CORE_SKILL_NAME:
            raise ValueError("astra-core is a read-only built-in Skill; edit the packaged astra.md through development")
        if skill_name == CARD_SKILL_NAME:
            raise ValueError("interactive-cards is a read-only built-in Skill")
        candidates = [self.root / skill_name]
        candidates.extend(sorted(self.root.glob(f"*/{skill_name}")))
        existing = [path for path in candidates if (path / "SKILL.md").is_file()]
        if len(existing) > 1:
            raise ValueError(f"Skill name is ambiguous across categories: {skill_name}")
        return existing[0] if existing else None

    def _iter_skill_paths(self) -> list[Path]:
        paths = list(self.root.glob("*/SKILL.md"))
        paths.extend(self.root.glob("*/*/SKILL.md"))
        return sorted(set(path for path in paths if path.is_file()))

    def _target(self, name: str, file_path: str = "SKILL.md") -> Path:
        skill_dir = (self._existing_skill_dir(name) or self._skill_dir(name)).resolve()
        relative = Path(str(file_path).replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Skill file path must stay inside the skill directory")
        if any(":" in part for part in relative.parts):
            raise ValueError("Skill file path components cannot contain ':' (NTFS ADS protection)")
        if relative.as_posix() != "SKILL.md" and (not relative.parts or relative.parts[0] not in _SUPPORT_DIRS):
            raise ValueError("Supporting files must be under references/, templates/, scripts/, or assets/")
        target = (skill_dir / relative).resolve()
        if target != skill_dir and skill_dir not in target.parents:
            raise ValueError("Skill file path escapes the skill directory")
        return target

    @staticmethod
    def _frontmatter(content: str) -> dict[str, str]:
        if not content.startswith("---\n"):
            raise ValueError("SKILL.md must begin with YAML frontmatter")
        end = content.find("\n---", 4)
        if end < 0:
            raise ValueError("SKILL.md frontmatter is not closed")
        # Indented lines continue the previous key: folded (>) or literal (|)
        # blocks and wrapped plain values all become one line, as the catalog
        # shows each description on a single line.
        parts: dict[str, list[str]] = {}
        key = ""
        for line in content[4:end].splitlines():
            if not line.strip():
                continue
            if line[:1] in (" ", "\t"):
                if key:
                    parts[key].append(line.strip())
                continue
            if ":" not in line:
                key = ""
                continue
            key, value = (item.strip() for item in line.split(":", 1))
            parts[key] = [value]
        values: dict[str, str] = {}
        for key, (first, *rest) in parts.items():
            if re.fullmatch(r"[>|][1-9+-]{0,2}", first):
                values[key] = " ".join(rest)
            else:
                values[key] = " ".join([first, *rest]).strip().strip("\"'")
        if not values.get("name") or not values.get("description"):
            raise ValueError("SKILL.md frontmatter requires name and description")
        return values

    def _checked_frontmatter(self, content: str, name: str) -> dict[str, str]:
        meta = self._frontmatter(content)
        if self._validate_name(meta["name"]) != name:
            raise ValueError("Frontmatter name must match the skill directory name")
        return meta

    def _records(self) -> dict:
        try:
            return read_learning_state(self.root)["skills"]
        except (OSError, ValueError):
            return {}

    def _document(self, path: Path, scope: str, records: dict) -> tuple[str, dict[str, str]]:
        """The same document controls visibility of the description, body and attachments."""
        record = records.get(path.parent.name)
        if (isinstance(record, dict) and record.get("scope") and record["scope"] != scope
                and record.get("shared") is not True):
            raise PermissionError("Skill is not available in this workspace.")
        if path.resolve() != path.absolute():
            raise ValueError("Skill path is redirected")
        if path.stat().st_size > _MAX_SKILL_FILE * 4:
            raise SkillTooLarge("Skill exceeds the file budget")
        content = path.read_text(encoding="utf-8")
        if len(content) > _MAX_SKILL_FILE:
            raise SkillTooLarge(f"Skill file is too large (max {_MAX_SKILL_FILE} characters)")
        meta = self._checked_frontmatter(content, path.parent.name)
        if meta.get("astra_learning_scope") and meta["astra_learning_scope"] != scope:
            raise PermissionError("Skill is not available in this workspace.")
        return content, meta

    def list(self, *, workspace: Path | None = None, safe_paths: bool = False,
             include_dormant: bool = False, management: bool = False,
             skipped: Counter[str] | None = None) -> list[dict[str, Any]]:
        items = [core_skill_metadata()]
        if card_skill_listed():
            items.append(card_skill_metadata())
        if not self.can_read(workspace):
            return items
        current_scope = scope_key(learning_scope(workspace))
        records = self._records()
        skipped = skipped if skipped is not None else Counter()
        try:
            visibility = read_visibility(self.root, current_scope)
        except (OSError, ValueError):
            skipped["visibility unavailable"] += 1
            return items
        paths = self._iter_skill_paths()
        counts = Counter(path.parent.name for path in paths)
        for path in paths:
            try:
                name = path.parent.name
                if name in BUILTIN_SKILL_NAMES or counts[name] > 1:
                    skipped["reserved or duplicate name"] += 1
                    continue
                entry = visibility.get(name, {})
                if not management and (not can_route(entry) or
                                       (not include_dormant and entry.get("visibility") == "dormant")):
                    skipped["broken" if entry.get("broken") else entry["visibility"]] += 1
                    continue
                _, meta = self._document(path, current_scope, records)
                files = sum(1 for item in path.parent.rglob("*") if (not safe_paths or not item.is_symlink()) and item.is_file())
                category = path.parent.parent.name if path.parent.parent != self.root else ""
                record = records.get(name)
                auto = (isinstance(record, dict) and record.get("origin") == AUTO_ORIGIN
                        and record.get("category", "learned") == category
                        and (record.get("shared") is True or record.get("scope") == current_scope))
                items.append({
                    "name": name,
                    "description": meta["description"],
                    "files": files,
                    "category": category or "general",
                    "origin": AUTO_ORIGIN if auto else "user",
                    **({"visibility": entry.get("visibility", "active"), "broken": entry.get("broken", False)}
                       if management else {}),
                })
            except PermissionError:
                skipped["scope or access denied"] += 1
            except SkillTooLarge:
                skipped["over budget"] += 1
            except (OSError, ValueError, RuntimeError):
                skipped["invalid or unreadable"] += 1
        return items

    def catalog_prompt(self, *, workspace: Path | None = None) -> str:
        return self.format_catalog(self.list(workspace=workspace))

    @staticmethod
    def catalog_line(item: dict) -> str:
        return f"- {item['name']}: {item['description']} [origin: {item['origin']}]"

    @staticmethod
    def format_catalog(items: list[dict]) -> str:
        from .system_suffix import SKILL_CATALOG_INTRO

        if not items:
            return ""
        lines = [
            "<available-skills>",
            SKILL_CATALOG_INTRO,
        ]
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            grouped.setdefault(item["category"], []).append(item)
        for category, category_items in grouped.items():
            lines.append(f"[{category}]")
            lines.extend(SkillStore.catalog_line(item) for item in category_items)
        lines.append("</available-skills>")
        return "\n".join(lines)

    def view(self, name: str, file_path: str = "SKILL.md", *, workspace: Path | None = None,
             management: bool = False) -> str:
        name = self._validate_name(name)
        if name == CORE_SKILL_NAME:
            if file_path not in {"SKILL.md", "astra.md"}:
                raise ValueError("astra-core only exposes SKILL.md (alias: astra.md)")
            return core_skill_content()
        if name == CARD_SKILL_NAME:
            # Readable wherever a conversation that lists it is continued.
            if file_path != "SKILL.md":
                raise ValueError("interactive-cards only exposes SKILL.md")
            return card_skill_content()
        if not self.can_read(workspace):
            raise PermissionError("Project-local skills are disabled until the project is trusted")
        scope = scope_key(learning_scope(workspace))
        if not management and not can_route(read_visibility(self.root, scope).get(name, {})):
            raise PermissionError("Skill is unavailable. Review its status with /skills.")
        folder = self._existing_skill_dir(name)
        if folder is None:
            raise ValueError(f"Skill file not found: {name}/{file_path}")
        body, _ = self._document(folder / "SKILL.md", scope, self._records())
        if file_path == "SKILL.md":
            return body
        target = self._target(name, file_path)
        if not target.is_file():
            raise ValueError(f"Skill file not found: {name}/{file_path}")
        content = read_skill_text(target, file_path)
        if len(content) > _MAX_SKILL_FILE:
            raise ValueError(f"Skill file is too large (max {_MAX_SKILL_FILE} characters)")
        return content

    def create(self, name: str, content: str, category: str | None = None) -> dict[str, Any]:
        name = self._validate_name(name)
        category = self._validate_category(category) or None
        if self._existing_skill_dir(name) is not None:
            raise ValueError(f"Skill already exists: {name}")
        target = self._skill_dir(name, category) / "SKILL.md"
        text = str(content).replace("\r\n", "\n").strip() + "\n"
        if len(text) > _MAX_SKILL_FILE:
            raise ValueError("SKILL.md is too large")
        self._checked_frontmatter(text, name)
        self._atomic_write(target, text)
        return {"action": "created", "name": name, "file": "SKILL.md", "category": category or "general",
                **size_notice(text)}

    def patch(self, name: str, old_string: str, new_string: str, file_path: str = "SKILL.md") -> dict[str, Any]:
        file_path = Path(file_path.replace("\\", "/")).as_posix()
        target = self._target(name, file_path)
        if not target.is_file():
            raise ValueError(f"Skill file not found: {name}/{file_path}")
        old = str(old_string)
        if not old or old == new_string:
            raise ValueError("Patch requires distinct non-empty old_string and new_string")
        content = read_skill_text(target, file_path)
        count = content.count(old)
        if count != 1:
            raise ValueError(f"old_string must match exactly once (found {count})")
        updated = content.replace(old, str(new_string), 1)
        if len(updated) > _MAX_SKILL_FILE:
            raise ValueError("Updated skill file is too large")
        if file_path == "SKILL.md":
            self._checked_frontmatter(updated, self._validate_name(name))
        self._atomic_write(target, updated, script=file_path.startswith("scripts/"))
        return {"action": "patched", "name": self._validate_name(name), "file": file_path, "replacements": 1,
                **(size_notice(updated) if file_path == "SKILL.md" else {})}

    def write_file(self, name: str, file_path: str, content: str) -> dict[str, Any]:
        file_path = Path(file_path.replace("\\", "/")).as_posix()
        if file_path == "SKILL.md":
            raise ValueError("Use create or patch for SKILL.md")
        skill_dir = self._existing_skill_dir(name)
        if skill_dir is None:
            raise ValueError(f"Skill not found: {name}")
        target = self._target(name, file_path)
        text = str(content)
        if len(text) > _MAX_SKILL_FILE:
            raise ValueError("Supporting file is too large")
        existed = target.exists()
        self._atomic_write(target, text, script=file_path.startswith("scripts/"))
        return {"action": "updated" if existed else "created", "name": self._validate_name(name), "file": file_path}

    def raw_file(self, name: str, file_path: str, *, workspace: Path | None = None) -> str | None:
        target = self._target(name, file_path)
        return self.view(name, file_path, workspace=workspace) if target.is_file() else None

    def restore_file(self, name: str, file_path: str, content: str | None) -> None:
        target = self._target(name, file_path)
        if content is None:
            target.unlink(missing_ok=True)
            skill_dir = self._existing_skill_dir(name) or self._skill_dir(name)
            for directory in sorted((p for p in skill_dir.rglob("*") if p.is_dir()), reverse=True):
                try:
                    directory.rmdir()
                except OSError:
                    pass
            try:
                skill_dir.rmdir()
            except OSError:
                pass
            if skill_dir.parent != self.root:
                try:
                    skill_dir.parent.rmdir()
                except OSError:
                    pass
            return
        relative = Path(file_path.replace("\\", "/")).as_posix()
        self._atomic_write(target, content, script=relative.startswith("scripts/"))

    @staticmethod
    def _atomic_write(path: Path, content: str, *, private: bool = False, script: bool = False,
                      restored_mode: int | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Ordinary skill files follow the user's umask. The learning journal
        # and its managed writes have always been private.
        script_mode = None
        if script and os.name == "posix":
            try:
                previous = path.lstat()
            except FileNotFoundError:
                # Only a private journal may restore a removed script. New
                # scripts and old journals without permissions stay private.
                if private and type(restored_mode) is int:
                    script_mode = restored_mode & 0o700
            else:
                if not stat.S_ISREG(previous.st_mode):
                    raise ValueError("A skill script must be a regular file")
                # Keep only ordinary permissions. Never import special bits
                # or expose a managed write to the group or other users.
                script_mode = previous.st_mode & (0o700 if private else 0o777)
        temporary = path.with_name(f".learning-{uuid.uuid4().hex}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(temporary, flags, 0o600 if private or script_mode is not None else 0o666)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
                stream.write(content)
                stream.flush()
                if script_mode is not None and os.name == "posix":
                    os.fchmod(stream.fileno(), script_mode)
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
