"""Local, read-only skill inspection and usage evidence for manual review."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Collection
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote

from .instance_lock import InstanceAlreadyRunning, InstanceLock
from .learning_scope import learning_scope, scope_key
from .skill_learning import MAX_TREE_CHARS, LearnedSkills, _digest, _now
from .skills import SkillStore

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
    if not store.read_allowed:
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


def note_use(store: SkillStore, name: str, event: str, workspace: Path | None = None) -> None:
    def update(row: dict) -> None:
        row[event + "s"] = int(row.get(event + "s", 0)) + 1
        row["last_" + event] = _now()

    try:
        _update(store, store._validate_name(name), update, workspace)
    except (OSError, ValueError, TypeError, RuntimeError):
        logger.debug("Skill usage was not recorded", exc_info=True)


def mark_problem(store: SkillStore, name: str, note: str, *, file_path: str = "SKILL.md",
                 session: str = "", workspace: Path | None = None) -> str:
    name = store._validate_name(name)
    if not note.strip() or len(note) > 500:
        raise ValueError("A skill problem needs a note of 1 to 500 characters.")
    if not store.read_allowed or name not in {i["name"] for i in store.list(workspace=workspace, safe_paths=True) if i["origin"] != "builtin"}:
        raise ValueError("Choose a visible installed skill.")
    target = store._target(name, file_path)
    if target.resolve() != target.absolute() or not target.is_file():
        raise ValueError("Choose a file in the selected skill.")
    contents = store.view(name, file_path)
    issue = {"id": uuid.uuid4().hex[:12], "file": Path(file_path).as_posix(), "note": note.strip(),
             "digest": hashlib.sha256(contents.encode()).hexdigest(), "at": _now(), "session": session}

    def add(row: dict) -> None:
        flags = row.setdefault("flags", [])
        for flag in flags:
            if all(flag[key] == issue[key] for key in ("file", "note", "digest")):
                issue["id"] = flag["id"]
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


def _references(text: str, relative: str, folder: Path, workspace: Path, tools: Collection[str] | None) -> list[dict]:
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
            if _missing(value, folder / relative, folder, workspace):
                findings.append({"kind": "missing_reference", "file": relative, "line": number, "value": value})
        if tools is not None:
            for m in _TOOL.finditer(line):
                name = m[1] or m[2]
                if name not in tools:
                    findings.append({"kind": "missing_tool", "file": relative, "line": number, "value": name})
    return findings


def _prior_reads(path: Path, identities: dict[str, str], usage: dict, scope: str) -> dict[str, tuple[int, str]]:
    """Recover attributable, pre-ledger reads. Never create or migrate a task DB to inspect it."""
    counts: dict[str, tuple[int, str]] = {}
    if not identities or not path.is_file() or path.resolve() != path.absolute():
        return counts
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            for name, finished, output in db.execute("""SELECT json_extract(input_json,'$.name'),finished_at,
                    COALESCE(json_extract(output_json,'$.tool_output'),json_extract(output_json,'$.output'))
                    FROM steps WHERE name='skill_view' AND kind='tool' AND status='completed' AND finished_at IS NOT NULL
                    AND json_valid(input_json) AND json_valid(output_json)
                    AND COALESCE(json_extract(input_json,'$.file_path'),'SKILL.md')='SKILL.md'"""):
                if name not in identities or not isinstance(output, str) or not isinstance(finished, str):
                    continue
                cutoff = usage.get(name, {}).get("tracking_since")
                if cutoff and finished >= cutoff:
                    continue
                # Older receipts may have a maintainer notice before the YAML document.
                start = re.search(r"(?m)^---\r?$", output)
                if not start:
                    continue
                body = output[start.start():].replace("\r\n", "\n")
                end = body.find("\n---", 4)
                if end < 0:
                    continue
                header = body[:end].splitlines()
                if f"name: {name}" not in header:
                    continue
                if f"astra_learning_scope: {scope}" not in header and body.strip() != identities[name].strip():
                    continue
                n, last = counts.get(name, (0, ""))
                counts[name] = (n + 1, max(last, finished))
    except (OSError, sqlite3.Error):
        logger.debug("Historical skill reads unavailable", exc_info=True)
    return counts


def health_report(store: SkillStore, workspace: Path | None = None, tools: Collection[str] | None = None,
                  *, automatic_only: bool = False, task_db: Path | None = None, only_name: str = "") -> list[dict]:
    if not store.read_allowed:
        return []
    workspace = Path(workspace or Path.cwd()).resolve()
    learned = LearnedSkills(store, recover=False)
    scope = scope_key(learning_scope(workspace))
    state = learned._state()["skills"]
    usage_unknown = False
    try:
        usage = _usage(learned)["scopes"].get(scope, {})
    except (OSError, ValueError):
        usage, usage_unknown = {}, True
    installed = {i["name"]: i["origin"] for i in store.list(workspace=workspace, safe_paths=True) if i["origin"] != "builtin"}
    for name, meta in state.items():
        if isinstance(meta, dict) and meta.get("origin") == "auto" and meta.get("scope") == scope:
            installed.setdefault(name, "auto")
    rows = []
    identities = {}
    for name, origin in installed.items():
        if only_name and name != only_name:
            continue
        if (automatic_only and origin != "auto") or (origin == "auto" and state[name].get("scope") != scope):
            continue
        record = usage.get(name, {})
        issues = []
        try:
            folder = store._existing_skill_dir(name)
            if folder is None or folder.resolve() != folder.absolute():
                raise ValueError("Skill directory is absent or redirected")
            if origin == "auto":
                files = learned._snapshot(name)
                if _digest(files) != state[name].get("digest"):
                    issues.append({"kind": "external_change", "file": "SKILL.md"})
            else:
                files = {}
                size = 0
                for document in sorted(folder.rglob("*.md")):
                    if document.resolve() != document.absolute() or not document.is_file():
                        continue
                    size += document.stat().st_size
                    if size > MAX_TREE_CHARS:
                        raise ValueError("Skill exceeds inspection budget")
                    files[document.relative_to(folder).as_posix()] = document.read_text(encoding="utf-8")
            if "SKILL.md" in files:
                identities[name] = files["SKILL.md"]
            for flag in record.get("flags", []):
                body = files.get(flag["file"])
                if body is None and origin != "auto":
                    target = store._target(name, flag["file"])
                    if target.is_file() and target.resolve() == target.absolute():
                        body = store.view(name, flag["file"])
                if body is None or hashlib.sha256(body.encode()).hexdigest() == flag["digest"]:
                    issues.append({"kind": "flag", "file": flag["file"], "value": flag["note"], "id": flag["id"]})
            for path, body in files.items():
                if path.lower().endswith(".md"):
                    issues.extend(_references(body, path, folder, workspace, tools))
        except (OSError, ValueError, RuntimeError) as exc:
            issues.append({"kind": "unavailable", "file": "SKILL.md", "value": str(exc)[:200]})
        rows.append({"name": name, "origin": origin, "reads": record.get("reads", 0), "writes": record.get("writes", 0),
                     **({"usage_unavailable": True} if usage_unknown else {}),
                     "last_read": record.get("last_read", ""), "issues": issues})
    history = _prior_reads(task_db or store.root.absolute().parent / "tasks.db", identities, usage, scope)
    for row in rows:
        count, last = history.get(row["name"], (0, ""))
        row["reads"] += count
        row["last_read"] = max(last, row["last_read"])
    return sorted(rows, key=lambda r: (not any(i["kind"] == "flag" for i in r["issues"]), not bool(r["issues"]),
                                       -r["reads"], r["name"]))


def format_health(rows: list[dict]) -> str:
    lines = [f"Skills inspected: {len(rows)}. With findings: {sum(bool(r['issues']) for r in rows)}."]
    for row in rows:
        lines.append(f"{row['name']} [{row['origin']}] · reads {row['reads']} · writes {row['writes']}"
                     + (f" · last read {row['last_read']}" if row["last_read"] else "")
                     + (" · usage ledger unavailable" if row.get("usage_unavailable") else ""))
        for issue in row["issues"]:
            where = issue["file"] + (f":{issue['line']}" if "line" in issue else "")
            lines.append(f"  {where} · {issue['kind']} " + str(issue.get("value", ""))
                         + (f" [{issue['id']}]" if issue.get("id") else ""))
    return "\n".join(lines)
