"""Read-only project evidence for the personal planner. Raw records never enter the jobs database."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

from agent.channels.approvals import hide_credentials
from agent.cli import followup_preferences as prefs
from agent.runtime.conversation_branches import ConversationBranches
from agent.runtime.context_index.session_source import content_fingerprint
from agent.runtime.learning_scope import scope_key
from agent.runtime.memory_records import holds_at
from agent.runtime.paths import sessions_dir, state_dir
from agent.runtime.session_store import SessionStore
from agent.runtime.skill_provenance import automatic_names, read_learning_state, learning_home
from agent.runtime.wiki.common import child
from agent.runtime.wiki.history import body, kind
from agent.runtime.wiki.read import readable_page
from agent.runtime.wiki.source import eligible_key

from .store import DAY
from .timing import local_zone

# Only labels from this vocabulary may be shared between workspaces. In particular, a
# repository name, file path, skill body or model-written project summary is never a common label.
_THEMES = ("跨平台兼容性检查", "发布前验证", "测试回归", "依赖与环境配置", "文档与交付检查",
           "数据迁移与备份", "论文与引用核对", "时间与任务安排")
_PRIVATE = re.compile(r"(?:https?://|[a-zA-Z]:[\\/]|(?:^|\s)[~/\\])\S+|[\w.+-]+@[\w.-]+\.\w+|"
                      r"\b[0-9a-f]{16,}\b|(?<!\d)\d{8,}(?!\d)", re.I)


def token(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _safe(text: str, root: str = "") -> str:
    if not text or hide_credentials(text) != text:
        return ""
    text = _PRIVATE.sub("…", text)
    name = Path(root).name
    if name and len(name) > 2:
        text = re.sub(re.escape(name), "该项目", text, flags=re.I)
    return " ".join(text.split())[:320]


def safe_output(value: str) -> bool:
    return not _PRIVATE.search(value) and hide_credentials(value) == value


def _paths(home: Path) -> tuple[Path, ...]:
    def path(key, name):
        return Path(os.getenv(key) or home / name).expanduser()
    directory = Path(os.environ["ASTRA_ASSISTANCE_SESSIONS"]) if os.getenv("ASTRA_ASSISTANCE_SESSIONS") else (
        sessions_dir() if os.getenv("AGENT_SESSION_DIR") or home == state_dir() else home / "sessions")
    return (path("ASTRA_SESSION_RECALL_DB", "sessions.db"), path("AGENT_MEMORY_PATH", "memory.db"),
            path("AGENT_TASK_DB", "tasks.db"), path("AGENT_SKILLS_PATH", "skills"), directory.resolve())


def _stamp(home: Path) -> str:
    archive, memory, tasks, skills, folder = _paths(home)
    stamps = []
    for path in (archive, memory, tasks, *(Path(str(p) + "-wal") for p in (archive, memory, tasks)),
                 learning_home(skills) / "index.json", folder):
        try:
            st = path.stat()
            stamps.append((st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            stamps.append(None)
    return token(stamps)


def _connect(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    return db


def _project_id(key):
    return "w" + token(os.path.normcase(key).casefold())[:20]


def _source_id(scope, kind, identity):
    return kind[0] + token((scope, kind, identity))[:20]


def _source(scope, kind, identity, text, revision, **extra):
    return {"id": _source_id(scope, kind, identity), "kind": kind, "text": text,
            "revision": token((revision, text, extra)), **extra}


def _human_messages(folder, session, files):
    """The archive can retain withdrawn turns. Require matching owner text on the active ordinary branch."""
    key = session["source_session_key"]
    if (not eligible_key(key) or key.casefold().startswith(
            ("channel_", "bar_", "minimal_", "writing_", "write_", "branch_")) or key.casefold() == "personal"):
        return None, set()
    try:
        path = child(folder, key + ".json")
        store = SessionStore(path)
        for file in (store.legacy_path, store.snapshot_path, store.jsonl_path, store.header_path,
                     ConversationBranches(path).manifest_path):
            child(folder, str(file))
            if files is not None:
                files[file] = SessionStore._file_signature(file)
        if not store.exists:
            return None, set()
        messages = store.load(readonly=True, allow_partial=False).get("messages", [])
    except (OSError, ValueError, RuntimeError):
        return None, set()
    return store.session_scope, {
        content_fingerprint(body(m)) for m in messages if isinstance(m, dict) and m.get("role") == "user"
        and not m.get("provenance") and kind(m) == "owner" and isinstance(m.get("metadata", {}), dict)
        and not any(m.get("metadata", {}).get(k) for k in ("source", "private", "imported"))
    }


def _messages(db, session, scope, sid, now, pins):
    # Only read older bodies for referenced IDs. Keep the same date and branch checks.
    query = "FROM messages WHERE role='user' AND session_id=? AND timestamp BETWEEN ? AND ? ORDER BY id DESC"
    params = (session["id"], now - 30 * DAY, now)
    recent = db.execute("SELECT id,content,timestamp " + query + " LIMIT 12", params).fetchall()
    yield from recent
    if len(recent) < 12 or not pins:
        return
    wanted = {k for k in pins if k.startswith("m")} - {_source_id(scope, "message", (sid, r["id"])) for r in recent}
    if not wanted:
        return
    for row in db.execute("SELECT id " + query + " LIMIT -1 OFFSET 12", params):
        key = _source_id(scope, "message", (sid, row["id"]))
        if key in wanted:
            yield db.execute("SELECT id,content,timestamp FROM messages WHERE id=?", (row["id"],)).fetchone()
            wanted.remove(key)
            if not wanted:
                break


def _conversations(path, folder, now, scopes, pins, files):
    projects = {}
    with closing(_connect(path)) as db:
        for session in db.execute("""SELECT id, source_session_key, workspace_key, workspace_root FROM sessions
                WHERE source_session_key IS NOT NULL AND workspace_key!='' AND workspace_root!=''
                AND EXISTS (SELECT 1 FROM messages WHERE session_id=sessions.id AND role='user' AND timestamp>=?)
                ORDER BY id""", (now - 30 * DAY,)):
            key, root = session["workspace_key"], session["workspace_root"]
            scope = _project_id(key)
            if (scopes is not None and scope not in scopes) or scope != _project_id(root):
                continue
            sid, owners = _human_messages(folder, session, files.setdefault(scope, {}) if files is not None else None)
            if not sid or not owners:
                continue
            for row in _messages(db, session, scope, sid, now, pins[scope]):
                text = row["content"].strip()
                if (not text or text.startswith((">", "/", "“", "「", "转发", "引用：", chr(96) * 3))
                        or content_fingerprint(text) not in owners or not (clean := _safe(text, root))):
                    continue
                p = projects.setdefault(scope, {"root": root, "sessions": set(), "messages": [], "facts": [], "pins": pins[scope]})
                p["sessions"].add(sid)
                p["messages"].append(_source(scope, "message", (sid, row["id"]), clean, row["timestamp"],
                                             conversation=token((scope, sid))[:16],
                                             at=row["timestamp"], closed=False))  # Keep pre-upgrade revision hashes.
    return projects


def _wiki(projects, path, now):
    if not path.is_file():
        return
    with closing(_connect(path)) as db:
        for row in db.execute("""SELECT id,metadata_json,valid_until FROM memory_records WHERE kind='page'
                AND status='active' ORDER BY last_confirmed_at DESC,id"""):
            meta = json.loads(row["metadata_json"])
            scope = _project_id(meta.get("workspace_key") or "")
            if (scope not in projects or meta.get("scope") != "project" or meta.get("private")
                    or meta.get("conflict_state") == "pending" or not readable_page(meta)
                    or not holds_at(row["valid_until"], now)):
                continue
            p = projects[scope]
            text = _safe(meta["summary"], p["root"])
            page = meta["page"]
            if text and (len(p["facts"]) < 5 or _source_id(scope, "wiki", page["id"]) in p["pins"]):
                p["facts"].append(_source(scope, "wiki", page["id"], text, [row["id"], page.get("version")]))


def _tasks(projects, path):
    if not path.is_file():
        return
    with closing(_connect(path)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for scope, p in projects.items():
            sessions = json.dumps(sorted(p["sessions"]))
            for table, label in (("session_goals", "goal"), ("task_runs", "task")):
                if table not in tables:
                    continue
                columns = "objective,workspace" if label == "goal" else "input_text"
                extra = "" if label == "goal" else "AND parent_id IS NULL AND source IN ('desktop','terminal')"
                pins = {k for k in p["pins"] if k.startswith(label[0])}
                rows = db.execute(f"""SELECT id,status,updated_at,{columns} FROM {table}
                        WHERE session_id IN (SELECT value FROM json_each(?)) {extra}
                        ORDER BY updated_at DESC,id LIMIT ?""", (sessions, -1 if pins else 6))
                for index, row in enumerate(rows):
                    if index >= 6 and _source_id(scope, label, row["id"]) not in pins:
                        continue
                    if label == "goal":
                        if row["workspace"] and _project_id(row["workspace"]) != scope:
                            continue
                        text = _safe(row["objective"], p["root"])
                    else:
                        text = _safe(row["input_text"], p["root"])
                        if not any(r["text"] == text for r in p["messages"]):
                            continue
                    if text:
                        p["facts"].append(_source(scope, label, row["id"], text, row["updated_at"], status=row["status"]))


def _skills(projects, root):
    state = read_learning_state(root)
    for scope, p in projects.items():
        proof = scope_key({"workspace": os.path.normcase(p["root"]), "platform": platform.system()})
        count = 0
        for name in automatic_names(state):
            record = state["skills"][name]
            if record.get("scope") != proof or not record.get("digest") or not re.fullmatch(r"[a-z0-9_-]{1,64}", name):
                continue
            # Only the learned name and revision. Never read SKILL.md, its examples or previous file snapshots.
            text = _safe(name, p["root"])
            if text and (count < 5 or _source_id(scope, "skill", name) in p["pins"]):
                p["facts"].append(_source(scope, "skill", name, text, record["digest"]))
                count += 1


def collect(home: Path, now: float, *, scopes=None, references=(), files=None):
    if home.resolve() != state_dir().resolve() or not prefs.project_epoch() or not prefs.assistance_epoch():
        return {}
    archive, memory, tasks, skills, folder = _paths(home)
    if not archive.is_file() or not folder.is_dir():
        return {}
    pins = defaultdict(set)
    for ref in references:
        for scope in ref["scopes"]:
            pins[scope].update(ref["refs"])
    try:
        projects = _conversations(archive, folder, now, scopes, pins, files)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        return {}
    if not projects:
        return {}
    for load, args in ((_wiki, (memory, now)), (_tasks, (tasks,)), (_skills, (skills,))):
        try:
            load(projects, *args)
        except (ValueError, OSError, sqlite3.Error, KeyError, TypeError):
            continue
    result = {}
    for scope, p in projects.items():
        recent = sorted(p["messages"], key=lambda r: r["at"], reverse=True)
        records = [r for i, r in enumerate(recent) if i < 10 or r["id"] in p["pins"]]
        records.extend(p["facts"])
        result[scope] = {r["id"]: r for r in records}
    return result


def _calendar(now):
    local = datetime.fromtimestamp(now, local_zone())
    year, week, _ = local.isocalendar()
    return local.date().isoformat(), f"{year}-{week:02d}"


def _signature(home, now):
    return token((_stamp(home), int(now // 10800), *_calendar(now), prefs.project_epoch()))


def pending(store, now):
    if not prefs.projects_enabled():
        store.project_scan = None
        return False
    with store.jobs.connect() as db:
        last = db.execute("SELECT version FROM assistance_reviews WHERE scope='scan'").fetchone()
    if last and last[0] == _signature(store.jobs.home, now):
        store.project_scan = None
        return False
    return True


def _shared(groups, theme, ids):
    # Only the approved label may leave the source workspace.
    return {k: {**r, "text": theme, "project": scope}
            for scope, records in groups.items() for k, r in records.items() if k in ids}


def _mark(db, scope, version, now, epoch):
    day, week = _calendar(now)
    db.execute("INSERT OR REPLACE INTO assistance_reviews VALUES(?,?,?,?,?,?)",
               (scope, version, now, day, week, epoch))


def select(store, now, *, due_scopes=(), tracked=()):
    epoch = prefs.project_epoch()
    if not epoch:
        store.project_scan = None
        return None
    signature = _signature(store.jobs.home, now)
    with store.jobs.connect() as db:
        prior = {r["scope"]: r for r in db.execute("SELECT * FROM assistance_reviews WHERE epoch=?", (epoch,))}
    if not due_scopes and prior.get("scan") and prior["scan"]["version"] == signature:
        store.project_scan = None
        return None
    # Share the source snapshot only while draining this scan. Scope decisions and
    # labels come from the latest committed reviews on every pass.
    cached = store.project_scan
    if cached and cached[0] == signature:
        _, groups, files = cached
    else:
        refs = [json.loads(g["evidence"])["project"] for g in tracked if g["scope"] != "personal"
                and g["state"] in ("open", "snoozed", "offered")]
        files = {}
        groups = collect(store.jobs.home, now, references=[r for r in refs if r["epoch"] == epoch], files=files)
        store.project_scan = (signature, groups, files)
    day, week = _calendar(now)
    versions = {scope: token(records) for scope, records in groups.items()}
    changed = {k for k, v in versions.items() if k not in prior or prior[k]["version"] != v}
    reviews = []
    # Each label is an observation of a particular revision, recorded by the scoped pass.
    themes = defaultdict(lambda: defaultdict(list))
    for key, mark in prior.items():
        if not key.startswith("theme:"):
            continue
        _, scope, source_id, theme = key.split(":")
        source = groups.get(scope, {}).get(source_id)
        if source and source["revision"] == mark["version"] and theme in _THEMES:
            themes[theme][scope].append(source_id)
    recurring = {s for members in themes.values() if len(members) == 1 for s, ids in members.items() if len(ids) > 1}

    def weekly(scope, version):
        last = prior.get("weekly-" + scope) or prior.get(scope)
        return not last or (last["week"] != week and last["version"] != version)

    for scope in sorted(groups, key=lambda s: prior[s]["reviewed"] if s in prior else 0):
        revisit = scope in recurring and weekly(scope, versions[scope])
        if scope in changed or scope in due_scopes or revisit:
            reviews.append((scope, "", [scope], groups[scope], revisit))
    for theme, members in themes.items():
        if len(members) < 2:
            continue
        key = "common-" + token(theme)[:16]
        signals = _shared(groups, theme, {k for ids in members.values() for k in ids})
        version = token(signals)
        if key not in prior or version != prior[key]["version"] or key in due_scopes or weekly(key, version):
            reviews.append((key, theme, sorted(members), signals, weekly(key, version)))
    # A source outside this projection is not proof that the goal was withdrawn.
    missing = set(due_scopes) - {r[0] for r in reviews}
    if missing:
        with store.jobs.transaction() as db:
            db.executemany("UPDATE assistance_goals SET due=expires WHERE scope=? AND state='open' AND due<=?",
                           [(k, now) for k in missing])
    if not reviews:
        store.project_scan = None
        with store.jobs.transaction() as db:
            _mark(db, "scan", signature, now, epoch)
        return None
    scope, theme, scopes, records, is_weekly = reviews[0]
    # A branch switch can leave the recall database untouched. Check only the selected
    # workspaces, without reading the conversations again or acknowledging stale work.
    if any(SessionStore._file_signature(path) != stamp for s in scopes for path, stamp in files[s].items()):
        store.project_scan = None
        return None
    marks = {scope: token(records)}
    if is_weekly:
        marks["weekly-" + scope] = marks[scope]
    if len(reviews) == 1:
        marks["scan"] = signature
    # Bound every packet even for a large installation. Keep human anchors from distinct projects first.
    ordered = sorted(records.values(), key=lambda r: (r["kind"] != "message", -r.get("at", 0)))
    if theme:
        representatives = [next(r for r in ordered if r.get("project") == s and r["kind"] == "message") for s in scopes]
        ordered = representatives + [r for r in ordered if r not in representatives]
    selected = {r["id"]: r for r in ordered[:28]}
    return {"scope": scope, "theme": theme, "epoch": epoch, "marks": marks, "scopes": scopes,
            "records": selected, "weekly": is_weekly, "day": day}


def project_payload(review):
    return {"scope": review["scope"], "shared_theme": review["theme"], "weekly": review["weekly"],
            "allowed_themes": [] if review["theme"] else list(_THEMES),
            "sources": [
                {k: v for k, v in r.items() if k not in ("revision", "conversation", "closed")}
                for r in review["records"].values()]}


def record_review(db, review, now, labels):
    if not review:
        return
    epoch = review["epoch"]
    for scope, version in review["marks"].items():
        _mark(db, scope, version, now, epoch)
    if not review["theme"]:
        prefix = "theme:" + review["scope"] + ":"
        db.execute("DELETE FROM assistance_reviews WHERE scope LIKE ?", (prefix + "%",))
        for key, label in labels.items() if isinstance(labels, dict) else ():
            row = review["records"].get(key)
            if row and row["kind"] == "message" and label in _THEMES:
                _mark(db, prefix + key + ":" + label, row["revision"], now, epoch)
                db.execute("DELETE FROM assistance_reviews WHERE scope='scan'")


def _task_conflict(records, anchors):
    requests = {records[k]["text"] for k in anchors if k in records}
    return any(r["kind"] == "task" and r.get("status") in {"running", "cancelled"} and r["text"] in requests
               for r in records.values())


def references(review, ids):
    if (not review or not isinstance(ids, list) or not 1 <= len(ids) <= 10
            or any(not isinstance(k, str) or k not in review["records"] for k in ids)):
        return None
    selected = {k: review["records"][k] for k in ids}
    owners = [r for r in selected.values() if r["kind"] == "message"]
    if not owners or any(r.get("status") in {"running", "active", "cleared", "cancelled"}
                         or (r["kind"] == "goal" and r.get("status") == "completed")
                         for r in selected.values()):
        return None
    anchors = [r["id"] for r in owners]
    if _task_conflict(review["records"], anchors):
        return None
    if review["theme"] and len({r["project"] for r in owners}) < 2:
        return None
    return {"scope": review["scope"], "theme": review["theme"], "epoch": review["epoch"],
            "scopes": sorted({r["project"] for r in owners}) if review["theme"] else review["scopes"],
            "anchors": anchors,
            "refs": {k: r["revision"] for k, r in selected.items()},
            "version": review["marks"][review["scope"]]}


def resolve(home, ref, now, *, cache=None):
    if ref["epoch"] != prefs.project_epoch():
        return None
    groups = {} if cache is None else cache
    cached = {k for s in ref["scopes"] for k in groups.get(s, {})}
    if not ref["refs"].keys() <= cached:
        groups.update(collect(home, now, scopes=ref["scopes"], references=[ref]))
    if any(s not in groups or _task_conflict(groups[s], ref["anchors"]) for s in ref["scopes"]):
        return None
    records = _shared(groups, ref["theme"], ref["refs"]) if ref["theme"] else groups[ref["scope"]]
    if any(k not in records or records[k]["revision"] != rev for k, rev in ref["refs"].items()):
        return None
    return [{"kind": records[k]["kind"], "text": records[k]["text"],
             **({"status": records[k]["status"]} if "status" in records[k] else {})} for k in ref["refs"]]
