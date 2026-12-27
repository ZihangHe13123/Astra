"""Read-only views for the desktop: scheduled jobs with their results, and what Astra did, day by day.

Both read the stores directly and never write: no migration, no marker, no session.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from agent.channels.approvals import hide_credentials
from agent.runtime.approval_inbox import approval_db_path
from agent.runtime.jobs.calendar import quiet_hours
from agent.runtime.jobs.store import PUSH_TARGETS, personal_result
from agent.runtime.task_store import task_db_path
from agent.runtime.tools.jobs import job_schedule_text

PREVIEW_CHARS = 280
# Tool steps shown on the activity page: those that change something, run something or act for the person.
EFFECT_RISKS = frozenset({"write", "execute"})
_SUMMARY_KEYS = ("path", "file_path", "command", "code", "url", "app", "target", "to", "name", "query", "title")


def _connect(path: Path) -> sqlite3.Connection | None:
    """A read-only connection, or None when the store does not exist yet."""
    if not path.is_file():
        return None
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    db.row_factory = sqlite3.Row
    return db


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}


def _clip(text: Any, limit: int = PREVIEW_CHARS) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _instant(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _default_model() -> str:
    """The model a check following the default would run with now, by its model name."""
    try:
        from agent.cli.jobs_commands import job_model_key
        from agent.cli.model_catalog import configured_model_catalog

        entry = configured_model_catalog().resolve_persisted(job_model_key(""))
        return entry.model_id if entry is not None else ""
    except Exception:  # noqa: BLE001 - only a label; the page still lists the jobs
        return ""


def jobs_overview(home: Path, *, inbox_limit: int = 50) -> dict[str, Any]:
    """Every job that is not removed, the latest results, and the quiet hours."""
    from agent.cli.followup_preferences import preferences
    from agent.runtime.followups.planner import pass_stats
    from agent.runtime.followups.store import FollowupStore
    from agent.runtime.followups.view import item_view

    db = _connect(Path(home) / "jobs" / "jobs.sqlite3")
    result: dict[str, Any] = {"jobs": [], "inbox": [], "quiet_hours": quiet_hours(home), "default_model": _default_model()}
    status = {**preferences(), "attempts_today": 0, "pushes_today": 0, "checks_today": 0, "research_today": 0, "open": 0,
              "attempt_limit": 24, "push_limit": 3, "last_pass": None}
    result["followups"] = {"status": status, "open": [], "closed": []}
    if db is None:
        return result
    with closing(db):
        db.execute("BEGIN")  # Counts and both lists describe the same instant.
        if _columns(db, "followups"):
            now = time.time()
            status.update(pass_stats(db, now))
            status.pop("latest_new")
            for group, items in FollowupStore.read_items(db, now).items():
                result["followups"][group] = [item_view(i) for i in items]
        job_columns = _columns(db, "jobs")
        for row in db.execute("SELECT jobs.*, (SELECT state FROM runs WHERE job_id=jobs.id ORDER BY created_at DESC,"
                              "rowid DESC LIMIT 1) AS last_outcome FROM jobs WHERE state!='removed' "
                              "AND json_extract(jobs.spec,'$.kind') IS NOT 'followup' ORDER BY created_at,id"):
            spec = json.loads(row["spec"])
            result["jobs"].append({
                "id": row["id"], "name": spec["name"], "kind": spec["kind"], "state": row["state"],
                "paused_reason": row["paused_reason"] if "paused_reason" in job_columns else "",
                "schedule": job_schedule_text(spec, row["interval_seconds"], row["next_at"]),
                "next_at": row["next_at"] if row["state"] == "enabled" and not spec.get("trigger") else None,
                "notify": spec.get("notify", "always"), "web": bool(spec.get("web")), "mail": bool(spec.get("mail")),
                "read_calendar": bool(spec.get("read_calendar")),
                "prompt": spec["prompt"],
                "targets": spec.get("targets", list(PUSH_TARGETS)), "last_outcome": row["last_outcome"] or "",
                # A catalog key, or "" for the default model at each run.
                "model": spec.get("model", ""),
            })
        run_columns = _columns(db, "runs")
        tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for row in db.execute("SELECT runs.*, inbox.received_at, inbox.read_at FROM inbox JOIN runs ON runs.id=inbox.run_id "
                              "WHERE json_extract(runs.spec,'$.kind') IS NOT 'followup' ORDER BY inbox.received_at DESC, runs.id DESC LIMIT ?", (max(1, min(200, inbox_limit)),)):
            spec = json.loads(row["spec"])
            sent = [push["target"] for push in db.execute(
                "SELECT target FROM pushes WHERE run_id=? AND state='sent' ORDER BY target", (row["id"],))] if "pushes" in tables else []
            result["inbox"].append({
                "id": row["id"], "job_id": row["job_id"], "name": spec["name"], "kind": spec["kind"],
                "state": row["state"], "quiet": bool(row["quiet"]) if "quiet" in run_columns else False,
                "output": row["output"], "detail": row["detail"], "skipped_count": row["skipped_count"],
                **({"attachments": [dict(a) for a in db.execute("SELECT path,state,size,detail,confirmed_at "
                    "FROM job_attachments WHERE run_id=? ORDER BY position", (row["id"],))]}
                    if spec.get("attachments") and "job_attachments" in tables else {}),
                "usage": json.loads(row["usage"]) if "usage" in run_columns and row["usage"] else {},
                "time": row["finished_at"] or row["created_at"], "read": row["read_at"] is not None, "sent": sent,
            })
    return result


# Match ui-core's credential shapes on the full input, before clipping or
# replacing a token that might overlap another token or a private key header.
_PREVIEW_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_PREVIEW_TOKENS = tuple(re.compile(r"(?<!\w)" + pattern, re.ASCII) for pattern in (
    r"(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_\w{22,}|npm_[A-Za-z0-9]{36,}|hf_[A-Za-z0-9]{30,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}(?!\w)|LTAI[A-Za-z0-9]{12,20}(?!\w)|AKID[A-Za-z0-9]{28,36}(?!\w)"
    r"|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9]{24,})",
    # A dash can put the beginning of a different format inside a token.
    r"glpat-[\w-]{20,}",
    r"xox[abprs]-[A-Za-z0-9-]{10,}",
    r"sk-(?=[\w-]{0,255}\d)[\w-]{20,}",
    # Leave overlapping fixed-length keys and later JWT segments searchable.
    r"(?=(AIza[\w-]{35}))",
    r"eyJ[\w-]{8,2048}(?=(\.eyJ[\w-]{8,}\.[\w-]{8,}))",
))


def _mask_preview_tokens(text: str) -> str:
    # Replacing the first match immediately can destroy a second token's
    # prefix, leaving its suffix readable. Join overlaps on the original text.
    spans = [(block.start(), block.end(), "[私钥]") for block in _PREVIEW_KEY_BLOCK.finditer(text)]
    for pattern in _PREVIEW_TOKENS:
        for match in pattern.finditer(text):
            if match[0].startswith("sk-") and not re.search(r"[A-Za-z0-9]{16}", match[0][3:]):
                continue
            spans.append((match.start(), match.end(match.lastindex or 0), text[match.start():match.start() + 8] + "…"))
    result, cursor = [], 0
    for start, end, replacement in sorted(spans):
        if start >= cursor:
            result.append(text[cursor:start] + replacement)
        cursor = max(cursor, end)
    return "".join(result) + text[cursor:]


def _activity_preview(value: Any, limit: int = PREVIEW_CHARS) -> str:
    # The chat scanner accepts a password with an empty username. The @ may fall outside the preview.
    text = re.sub(r"(?<=://:)[^\s/@?#]+(?=@)", "…", str(value or ""))
    return _clip(hide_credentials(_mask_preview_tokens(text)), limit)


def _turn_targets(scopes: set[str]) -> dict[str, dict[str, str]]:
    """Resolve the journal's exact storage scopes against the same conversations as the sidebar."""
    from agent.runtime.conversation_branches import ConversationBranches, branch_scope, conversation_scopes
    from agent.ui.queries import _session_path, list_sessions

    if not scopes:
        return {}
    try:
        sessions = list_sessions()
    except (OSError, ValueError):
        return {}
    by_prefix: dict[str, list[str]] = {}
    for scope in scopes:
        prefix, _, suffix = scope.rpartition("_")
        if prefix and suffix != "main":
            by_prefix.setdefault(prefix + "_", []).append(suffix)
    targets: dict[str, dict[str, str]] = {}
    for entry in sessions:
        name, mode = entry["name"], entry["mode"]
        try:
            path = _session_path(name, mode)
            main, others = conversation_scopes(path)
        except (OSError, ValueError):
            continue
        for branch in ["main", *by_prefix.get(others, [])]:
            try:
                scope = main
                if branch != "main":
                    ConversationBranches(path).resolve(branch)
                    scope = branch_scope(path, branch)
            except (OSError, ValueError):
                continue
            if scope in scopes:
                # Multiple modes can have an identically named main branch. Never guess between them.
                targets[scope] = {} if scope in targets else {"session": name, "mode": mode, "branch_id": branch}
    return targets


def _effect(row: sqlite3.Row) -> dict[str, Any]:
    try:
        arguments = json.loads(row["input_json"] or "{}")
    except ValueError:
        arguments = {}
    summary = ""
    if isinstance(arguments, dict):
        actions = arguments.get("actions")
        if isinstance(actions, list):
            summary = f"{len(actions)} 个操作"
        for key in _SUMMARY_KEYS:
            if not summary and isinstance(arguments.get(key), str) and arguments[key].strip():
                summary = arguments[key]
    return {"name": row["name"], "risk": row["risk"], "status": row["status"], "summary": _activity_preview(summary, 120)}


def activity(home: Path, *, days: int = 7, now: float | None = None, limit: int = 300) -> dict[str, Any]:
    """What Astra did in the last ``days``: conversation turns with their effects and approvals, and job runs."""
    now = time.time() if now is None else now
    since = now - max(1, min(90, days)) * 86400
    entries: list[dict[str, Any]] = []
    approvals: dict[str, list[dict[str, Any]]] = {}
    approval_db = _connect(approval_db_path())
    if approval_db is not None:
        with closing(approval_db):
            scope = "grant_scope" if "grant_scope" in _columns(approval_db, "approval_requests") else "NULL"
            for row in approval_db.execute(f"SELECT task_id, state, decision, request_json, created_at, {scope} AS grant_scope "
                                           "FROM approval_requests "
                                           "WHERE task_id!='' ORDER BY created_at"):
                if _instant(row["created_at"]) < since:
                    continue
                request = json.loads(row["request_json"] or "{}")
                approvals.setdefault(row["task_id"], []).append({
                    "title": _activity_preview(request.get("approval_title") or request.get("tool_name"), 120),
                    "decision": row["decision"] or row["state"],
                    **({"grant_scope": row["grant_scope"]} if row["grant_scope"] else {})})
    tasks = _connect(task_db_path())
    if tasks is not None:
        with closing(tasks):
            source = "source" if "source" in _columns(tasks, "task_runs") else "''"
            for run in tasks.execute(f"SELECT id, session_id, input_text, status, created_at, {source} AS source "
                                     "FROM task_runs WHERE parent_id IS NULL ORDER BY created_at DESC LIMIT ?", (limit,)):
                started = _instant(run["created_at"])
                if started < since:
                    continue
                effects = [_effect(step) for step in tasks.execute(
                    "SELECT name, risk, status, input_json FROM steps WHERE run_id=? AND kind='tool' AND risk IN "
                    f"({','.join('?' * len(EFFECT_RISKS))}) ORDER BY ordinal", (run["id"], *sorted(EFFECT_RISKS)))]
                entries.append({"kind": "turn", "id": run["id"], "source": run["source"] or "", "time": started,
                                "storage_scope": run["session_id"], "title": _activity_preview(run["input_text"], 120),
                                "status": run["status"], "effects": effects, "approvals": approvals.get(run["id"], [])})
        targets = _turn_targets({row["storage_scope"] for row in entries if row["storage_scope"]})
        for entry in entries:
            entry.update(targets.get(entry.pop("storage_scope"), {}))
    jobs = _connect(Path(home) / "jobs" / "jobs.sqlite3")
    if jobs is not None:
        with closing(jobs):
            quiet = "quiet" in _columns(jobs, "runs")
            for run in jobs.execute("SELECT * FROM runs WHERE created_at>=? ORDER BY created_at DESC LIMIT ?",
                                    (since, limit)):
                if run["state"] in {"claimed", "running"} or (run["state"] == "skipped" and run["skipped_count"]):
                    continue
                spec = json.loads(run["spec"])
                if personal_result(spec):
                    continue
                entries.append({"kind": "job", "id": run["id"], "source": "job", "time": run["created_at"],
                                "job_id": run["job_id"], "title": _activity_preview(spec["name"]), "status": run["state"],
                                "quiet": bool(run["quiet"]) if quiet else False,
                                "summary": _activity_preview(run["output"] or run["detail"])})
    entries.sort(key=lambda entry: entry["time"], reverse=True)
    return {"entries": entries[:limit], "since": since, "usage": _usage_today()}


def _usage_today() -> dict | None:
    """Today's model usage from the ledger, or None before any request was accounted."""
    from agent.runtime.usage import UsageLedger, UsagePreferences, default_settings_path, usage_db_path

    if not usage_db_path().exists():
        return None
    try:
        return UsageLedger(preferences=UsagePreferences(default_settings_path())).day()
    except (OSError, sqlite3.Error):
        return None
