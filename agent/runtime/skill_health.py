"""Local, read-only skill inspection and usage evidence for manual review."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from collections import Counter
from collections.abc import Callable, Collection
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote

from .instance_lock import InstanceAlreadyRunning, InstanceLock
from .learning_scope import learning_scope, scope_key
from .skill_learning import MAX_TREE_CHARS, LearnedSkills, _digest, _matches_version, _now, _old_text
from .skill_provenance import library_id
from .skills import SkillStore, SkillTooLarge, read_skill_text
from .sqlite_snapshot import preview_sqlite

logger = logging.getLogger(__name__)
_LINK = re.compile(r"\[[^\]\n]*\]\((?:<([^>]+)>|([^\s)]+))(?:\s+['\"][^)]*['\"])?\)")
_CODE_PATH = re.compile(r"\x60((?:\.{1,2}/|[\w.-]+/)[\w./ -]+\.[\w-]+)\x60")
_TOOL = re.compile(r"(?:\btool\s*[:=]?\s*|工具\s*[:：]?\s*)\x60([a-z][a-z0-9_]*)\x60|\btool://([a-z][a-z0-9_]*)")


def _usage(learned: LearnedSkills) -> dict:
    path = learned._state_path(learned.home / "usage.json")
    if not path.exists():
        return {"schema": 1, "scopes": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("scopes"), dict):
        raise ValueError("Unsupported skill usage ledger")
    for records in data["scopes"].values():
        if not isinstance(records, dict) or not all(isinstance(row, dict) for row in records.values()):
            raise ValueError("Invalid skill usage records")
        for row in records.values():
            if (any(type(row.get(k, 0)) is not int or row.get(k, 0) < 0 for k in ("reads", "writes"))
                    or any(not isinstance(row.get(k, ""), str) for k in ("tracking_since", "last_read", "last_write"))
                    or not isinstance(row.get("flags", []), list)
                    or any(not isinstance(flag, dict) or any(not isinstance(flag.get(k), str)
                           for k in ("id", "file", "note", "digest"))
                           for flag in row.get("flags", []))):
                raise ValueError("Invalid skill usage or issue")
    return data


def _update(store: SkillStore, name: str, change: Callable[[dict], None], workspace: Path | None = None) -> None:
    if not store.can_read(workspace):
        raise PermissionError("Project skills are disabled until the project is trusted")
    learned = LearnedSkills(store, recover=False)
    lock = InstanceLock(learned._state_path(learned.home / "usage.lock"))
    until = time.monotonic() + 0.8
    while True:
        try:
            lock.acquire()
            break
        except InstanceAlreadyRunning as exc:
            if time.monotonic() >= until:
                raise ValueError("The skill usage ledger is busy. Try again.") from exc
            time.sleep(0.01)
    try:
        data = _usage(learned)
        records = data["scopes"].setdefault(scope_key(learning_scope(workspace)), {})
        row = records.setdefault(name, {})
        row.setdefault("tracking_since", _now())
        change(row)
        learned._json(learned.home / "usage.json", data)
    finally:
        lock.release()


def note_use(store: SkillStore, name: str, event: str, workspace: Path | None = None, *,
             file_path: str | None = None, manual: bool = False) -> None:
    def update(row: dict) -> None:
        row[event + "s"] = int(row.get(event + "s", 0)) + 1
        row["last_" + event] = _now()
        if event == "read" and file_path is not None:
            key = "main_reads" if Path(file_path.replace("\\", "/")).as_posix() == "SKILL.md" else "attachment_reads"
            origin = "manual_reads" if manual else "view_reads"
            for counter in (key, origin):
                value = row.get(counter, 0)
                if type(value) is int and value >= 0:
                    row[counter] = value + 1

    try:
        _update(store, store._validate_name(name), update, workspace)
    except (OSError, ValueError, TypeError, RuntimeError):
        logger.debug("Skill usage was not recorded", exc_info=True)


def flag_matches(flag: dict, text: str) -> bool:
    if "exact_attachments" not in flag and not flag.get("review"):
        text = _old_text(text)
    return hashlib.sha256(text.encode()).hexdigest() == flag["digest"]


def mark_problem(store: SkillStore, name: str, note: str, *, file_path: str = "SKILL.md",
                 session: str = "", workspace: Path | None = None) -> str:
    name = store._validate_name(name)
    if not note.strip() or len(note) > 500:
        raise ValueError("A skill problem needs a note of 1 to 500 characters.")
    visible = store.list(workspace=workspace, safe_paths=True, include_dormant=True)
    if name not in {i["name"] for i in visible if i["origin"] != "builtin"}:
        raise ValueError("Choose a visible installed skill.")
    target = store._target(name, file_path)
    if target.resolve() != target.absolute() or not target.is_file():
        raise ValueError("Choose a file in the selected skill.")
    contents = store.view(name, file_path, workspace=workspace)
    issue = {"id": uuid.uuid4().hex[:12], "file": Path(file_path).as_posix(), "note": note.strip(),
             "digest": hashlib.sha256(contents.encode()).hexdigest(), "exact_attachments": True,
             "at": _now(), "session": session}

    def add(row: dict) -> None:
        flags = row.setdefault("flags", [])
        for flag in flags:
            if (not flag.get("review") and flag["file"] == issue["file"] and flag["note"] == issue["note"]
                    and flag_matches(flag, contents)):
                issue["id"] = flag["id"]
                flag.update(digest=issue["digest"], exact_attachments=True)
                return
        flags.append(issue)

    _update(store, name, add, workspace)
    return issue["id"]


def resolve_problem(store: SkillStore, name: str, identity: str, workspace: Path | None = None) -> None:
    def remove(row: dict) -> None:
        flags = row.get("flags", [])
        remaining = [f for f in flags if f["id"] != identity]
        if len(flags) == len(remaining):
            raise ValueError("Unknown skill problem ID.")
        row["flags"] = remaining
    _update(store, store._validate_name(name), remove, workspace)


def _missing(raw: str, document: Path, folder: Path, workspace: Path) -> bool:
    raw = unquote(raw.partition("#")[0])
    if (not raw or raw.startswith(("/", "~", "#")) or re.match(r"^[\w+.-]+:", raw)
            or any(c in raw for c in "*?{}[]<>$\x00\\") or raw.startswith(("//", "…"))):
        return False
    example = raw.lower().split("/")
    if any(p in {"...", "…", "placeholder"} for p in example) or "path/to/" in raw.lower():
        return False
    candidates = [document.parent / raw]
    if raw.startswith(("references/", "scripts/", "templates/", "assets/")):
        candidates.append(folder / raw)
    elif not raw.startswith("."):
        candidates.append(workspace / raw)
    permitted = []
    for path in candidates:
        try:
            resolved = path.resolve()
            if resolved.is_relative_to(folder) or resolved.is_relative_to(workspace):
                permitted.append(resolved)
        except (RuntimeError, OSError):
            continue
    return bool(permitted) and not any(p.exists() for p in permitted)


def _references(text: str, relative: str, folder: Path, workspace: Path, tools: Collection[str] | None,
                references: set[str] | None = None) -> list[dict]:
    findings = []
    fence = ""
    for number, line in enumerate(text.splitlines(), 1):
        marker = re.match(r"^\s{0,3}(\x60{3,}|~{3,})", line)
        if marker:
            token = marker[1]
            if not fence:
                fence = token
            elif token.startswith(fence):
                fence = ""
            continue
        if fence:
            continue
        for m in (*_LINK.finditer(line), *_CODE_PATH.finditer(line)):
            value = next(group for group in m.groups() if group)
            if references is not None and (value.startswith("skill://") or
                                           (not value.startswith(("#", "/", "~")) and ":" not in value)):
                references.add(value)
            if _missing(value, folder / relative, folder, workspace):
                findings.append({"kind": "missing_reference", "file": relative, "line": number, "value": value})
        for m in _TOOL.finditer(line):
            name = m[1] or m[2]
            if references is not None:
                references.add("tool://" + name)
            if tools is not None and name not in tools:
                findings.append({"kind": "missing_tool", "file": relative, "line": number, "value": name})
    return findings


def skill_dependencies(references: Collection[str]) -> set[str]:
    result = set()
    for ref in references:
        path = unquote(ref.partition("#")[0])
        if path.startswith("skill://"):
            result.add(path.removeprefix("skill://").partition("/")[0])
        elif path.startswith("../"):
            parts = Path(path).parts
            for i, part in enumerate(parts[1:], 1):
                if part in {"SKILL.md", "references", "scripts", "templates", "assets"} and parts[i - 1] != "..":
                    result.add(parts[i - 1])
                    break
    return result


def document_dependencies(files: dict[str, str], folder: Path, workspace: Path) -> set[str]:
    """Use the same Markdown links for proposed edits and saved revisions."""
    refs: set[str] = set()
    for path, text in files.items():
        if path.lower().endswith(".md"):
            _references(text, path, folder, workspace, None, refs)
    return skill_dependencies(refs)


def _task_reads(path: Path, names: set[str], usage: dict, scope: str, library: str,
                 *, skipped: Counter[str] | None = None) -> dict[str, tuple[int, str]]:
    """Count scoped tool receipts once, plus attributable reads from before the usage ledger."""
    counts: dict[str, tuple[int, str]] = {}
    if not names or not path.is_file():
        return counts
    if path.resolve() != path.absolute():
        if skipped is not None:
            skipped["redirected task history"] += 1
        return counts
    try:
        # Even mode=ro can create WAL sidecars. Isolate explicit previews without
        # copying a live task database on every routine status check.
        reader = (preview_sqlite(path.absolute()) if skipped is not None else
                  closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)))
        with reader as db:
            if db is None:
                return counts
            seen = set()
            for run, call, finished, stamp, name, output in db.execute("""
                    SELECT run_id, COALESCE(NULLIF(json_extract(output_json,'$.id'),''),id), finished_at,
                        json_extract(output_json,'$._skill_read'), json_extract(input_json,'$.name'),
                        CASE WHEN json_type(output_json,'$._skill_read') IS NULL
                            AND COALESCE(json_extract(input_json,'$.file_path'),'SKILL.md')='SKILL.md'
                            THEN COALESCE(json_extract(output_json,'$.tool_output'),json_extract(output_json,'$.output')) END
                    FROM steps WHERE name='skill_view' AND kind='tool' AND status='completed' AND finished_at IS NOT NULL
                    AND json_valid(input_json) AND json_valid(output_json) ORDER BY finished_at"""):
                if stamp:
                    read = json.loads(stamp)
                    if read["scope"] != scope or read["library"] != library:
                        continue
                    name = read["name"]
                    key = (run, call, name, read["file"], read["version"])
                    if key in seen:
                        continue
                    seen.add(key)
                else:
                    # Identical text alone cannot identify the workspace of a shared skill.
                    cutoff = usage.get(name, {}).get("tracking_since")
                    if not isinstance(output, str) or (cutoff and finished >= cutoff):
                        continue
                    if output.startswith("[技能 "):
                        output = output.partition("\n")[2]
                    try:
                        header = SkillStore._frontmatter(output.replace("\r\n", "\n"))
                    except ValueError:
                        continue
                    if header["name"] != name or header.get("astra_learning_scope") != scope:
                        continue
                if name not in names:
                    continue
                n, last = counts.get(name, (0, ""))
                counts[name] = (n + 1, max(last, finished))
    except (OSError, sqlite3.Error):
        logger.debug("Historical skill reads unavailable", exc_info=True)
        if skipped is not None:
            skipped["task history unavailable"] += 1
    return counts


def _user_documents(folder: Path, details: bool) -> tuple[dict[str, str], dict[str, str]]:
    """Read Markdown for link checks. Other assets need only a fingerprint."""
    files, assets = {}, {}
    size = 0
    for document in sorted(folder.rglob("*" if details else "*.md")):
        if document.resolve() != document.absolute():
            raise ValueError("Redirected skill file")
        if not document.is_file():
            continue
        size += document.stat().st_size
        if size > MAX_TREE_CHARS:
            raise SkillTooLarge("Skill exceeds inspection budget")
        key = document.relative_to(folder).as_posix()
        if document.suffix.lower() == ".md":
            files[key] = read_skill_text(document, key)
        else:
            assets[key] = hashlib.sha256(document.read_bytes()).hexdigest()
    return files, assets


def health_report(store: SkillStore, workspace: Path | None = None, tools: Collection[str] | None = None,
                  *, automatic_only: bool = False, task_db: Path | None = None, only_name: str = "") -> list[dict]:
    return inspect_skills(store, workspace, tools, automatic_only=automatic_only, task_db=task_db,
                          only_name=only_name, details=False)[1]


def inspect_skills(store: SkillStore, workspace: Path | None = None, tools: Collection[str] | None = None,
                   *, automatic_only: bool = False, task_db: Path | None = None, only_name: str = "",
                   details: bool = True, management: bool = False) -> tuple[list[dict], list[dict], Counter[str]]:
    """Collect preview metadata only for explicit inventory requests, never for review prompts."""
    skipped: Counter[str] = Counter()
    if not store.can_read(workspace):
        return [], [], Counter({"project not trusted": 1})
    workspace = Path(workspace or Path.cwd()).resolve()
    learned = LearnedSkills(store, recover=False)
    scope = scope_key(learning_scope(workspace))
    try:
        state = learned._state()["skills"]
    except (OSError, ValueError):
        state = {}
        skipped["ownership index unavailable"] += 1
    usage_unknown = False
    try:
        usage = _usage(learned)["scopes"].get(scope, {})
    except (OSError, ValueError):
        usage, usage_unknown = {}, True
    catalog = store.list(workspace=workspace, safe_paths=True, skipped=skipped,
                         include_dormant=automatic_only or not details, management=management)
    installed = {i["name"]: i["origin"] for i in catalog if i["origin"] != "builtin"}
    for name, meta in state.items():
        if name in installed or not isinstance(meta, dict) or meta.get("origin") != "auto" or meta.get("scope") != scope:
            continue
        try:
            if store._existing_skill_dir(name) is None:
                installed[name] = "auto"
        except (ValueError, OSError):
            skipped["invalid recorded path"] += 1
    rows = []
    inspected = set()
    for name, origin in installed.items():
        if only_name and name != only_name:
            continue
        meta = state.get(name)
        if not isinstance(meta, dict):
            meta = {}
        if automatic_only and (origin != "auto" or meta.get("scope") != scope):
            continue
        record = usage.get(name, {})
        issues = []
        extra = {}
        references: set[str] | None = set() if details else None
        try:
            folder = store._existing_skill_dir(name)
            if folder is None or folder.resolve() != folder.absolute():
                raise ValueError("Skill directory is absent or redirected")
            assets = {}
            if origin == "auto":
                files = learned._snapshot(name, category=meta.get("category", "learned"))
                digest = _digest(files)
                if not meta.get("digest") or not meta.get("scope") or not isinstance(meta.get("sources"), list):
                    issues.append({"kind": "incomplete_record", "file": "SKILL.md"})
                elif not _matches_version(files, meta, digest=digest):
                    issues.append({"kind": "external_change", "file": "SKILL.md"})
            else:
                files, assets = _user_documents(folder, details)
                digest = _digest({**files, **assets}) if details else ""
            if "SKILL.md" not in files:
                raise ValueError("Skill document is unavailable")
            inspected.add(name)
            if details:
                body = files["SKILL.md"]
                header = store._frontmatter(body)
                steps = body.split("\n---", 1)[1].strip()
                assets.update({path: hashlib.sha256(text.encode()).hexdigest()
                               for path, text in files.items() if path != "SKILL.md"})
                extra = {"digest": digest, "body_chars": len(steps),
                         "attachments": assets,
                         "scope": "local" if header.get("astra_learning_scope") or (
                             meta.get("scope") and not meta.get("shared")) else "shared",
                         "changeable": origin == "auto" and learned.changeable(name, workspace=workspace)}
            for flag in record.get("flags", []):
                if flag.get("review"):
                    continue  # Shown only by an explicit scoped skill_view.
                body = files.get(flag["file"])
                if body is None and origin != "auto":
                    target = store._target(name, flag["file"])
                    if target.is_file() and target.resolve() == target.absolute():
                        body = store.view(name, flag["file"], workspace=workspace, management=management)
                if body is None or flag_matches(flag, body):
                    issues.append({"kind": "flag", "file": flag["file"], "value": flag["note"], "id": flag["id"]})
            for path, body in files.items():
                if path.lower().endswith(".md"):
                    issues.extend(_references(body, path, folder, workspace, tools, references))
            if references is not None:
                extra["references"] = sorted(references)
        except SkillTooLarge as exc:
            issues.append({"kind": "over_budget", "file": "SKILL.md", "value": str(exc)})
        except (OSError, ValueError, RuntimeError) as exc:
            issues.append({"kind": "unavailable", "file": "SKILL.md", "value": str(exc)[:200]})
        rows.append({**extra, "name": name, "origin": origin, "reads": record.get("reads", 0), "writes": record.get("writes", 0),
                     **({"usage_unavailable": True} if usage_unknown else {}),
                     "tracking_since": record.get("tracking_since", ""), "last_write": record.get("last_write", ""),
                     "last_read": record.get("last_read", ""), "issues": issues})
    history = {} if management else _task_reads(
        task_db or store.root.absolute().parent / "tasks.db", inspected, usage, scope, library_id(store.root),
        skipped=skipped if details else None)
    for row in rows:
        count, last = history.get(row["name"], (0, ""))
        row["reads"] += count
        row["last_read"] = max(last, row["last_read"])
    rows.sort(key=lambda r: (not any(i["kind"] == "flag" for i in r["issues"]), not bool(r["issues"]),
                             -r["reads"], r["name"]))
    return catalog, rows, skipped


def format_health(rows: list[dict]) -> str:
    lines = [f"Skills inspected: {len(rows)}. With findings: {sum(bool(r['issues']) for r in rows)}."]
    for row in rows:
        tracked = bool(row.get("tracking_since"))
        reads = row["reads"] if tracked or row["reads"] else "unknown"
        writes = row["writes"] if tracked or row["writes"] else "unknown"
        lines.append(f"{row['name']} [{row['origin']}] · reads {reads} · writes {writes}"
                     + (f" · last read {row['last_read']}" if row["last_read"] else "")
                     + (f" · last write {row['last_write']}" if row.get("last_write") else "")
                     + (" · usage ledger unavailable" if row.get("usage_unavailable") else
                        f" · tracked since {row['tracking_since']}" if row.get("tracking_since") else
                        " · history only" if row["reads"] else " · untracked"))
        if "catalog_chars" in row:
            maintenance = "model-maintainable" if row.get("changeable") else "protected"
            lines.append(f"  {maintenance} · {row['catalog_chars']} catalog chars · {row['description']}")
        if row.get("digest"):
            lines.append(f"  {row['scope']} · version {row['digest'][:12]} · body {row['body_chars']} chars"
                         + (f" · files: {', '.join(sorted(row['attachments']))}" if row["attachments"] else ""))
            if row.get("references"):
                lines.append("  References: " + ", ".join(row["references"]))
        for issue in row["issues"]:
            where = issue["file"] + (f":{issue['line']}" if "line" in issue else "")
            lines.append(f"  {where} · {issue['kind']} " + str(issue.get("value", ""))
                         + (f" [{issue['id']}]" if issue.get("id") else ""))
    return "\n".join(lines)
