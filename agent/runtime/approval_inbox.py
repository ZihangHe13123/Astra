"""Durable, frontend-safe approval requests for paused tool calls."""

from __future__ import annotations

from agent.runtime.computer_save_as_intent import valid_save_as_source_disclosure
from agent.runtime.instance_lock import InstanceAlreadyRunning, InstanceLock
from agent.runtime.paths import sessions_dir, state_path
from agent.runtime.session_store import SessionStore
from agent.runtime.sqlite_wal import enable_wal
from agent.runtime.tools.consequence import DRAFT_TEXT_FIELDS, draft_approval_choices, needs_exact_arguments, whole_exact_arguments

import hashlib
import json
import logging
import re
import os
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# Diagnostics are a closed vocabulary. Never derive labels from exceptions or arguments.
REVIEW_REASONS = frozenset({
    "script_chars", "script_bytes", "relative_path", "multiple_scripts", "interpreter",
    "input_structure", "script_unavailable", "privacy_match", "script_consent", "script_budget", "redaction",
})
LOCAL_CHECKS = frozenset({"hard_budget", "input_structure", "binding_incomplete", "snapshot_changed"})
# Why the reviewer denied, chosen by it from this list. Its own words are read for their form and then dropped.
UNSPECIFIED_REASON = "unspecified"
DENIAL_REASONS = {
    "no_request": "没看到用户要求",
    "out_of_scope": "超出任务范围",
    "private_data": "可能泄露私人内容",
    "unclear": "看不清要做什么",
    "destructive": "有破坏性",
}
TURN_ORIGINS = frozenset({"person", "peer_task", "peer_reply", "other"})
QUOTE_STATUSES = frozenset({"absent", "mismatch", "verified"})
# What the candidate rule for public web reads says of a call refused for its risk tags. It decides nothing.
WEB_READS = frozenset({"search_web", "web_extract"})
WEB_RULE_RESULTS = frozenset({"would_allow", "other_tool", "other_tag", "quote_mismatch", "arguments_incomplete"})


class ApprovalError(Exception):
    """A broker outcome that must reach the agent before either permission gate grants."""

    messages = {
        "auto_review_denied": "[auto 审查拒绝] 这次调用没有执行。",
        "approval_timeout": "用户在时限内未回复，并非拒绝，不要自动重试，等用户回来再问",
        "approval_already_closed": "这张审批已经结束，需要重新请求",
        "approval_pending_elsewhere": "这张审批正在另一个 Astra 里等待处理，请在那边作答。",
        "approval_storage_error": "审批记录未能确认，本次调用未执行",
    }

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(self.messages[code] if message is None else message)


PENDING_APPROVAL_STATES = frozenset({"pending"})
TERMINAL_APPROVAL_STATES = frozenset({"approved", "denied", "cancelled", "orphaned", "timed_out"})
APPROVAL_DECISIONS = frozenset({"once", "task", "session", "always", "deny"})
# A card offers "always" once the same request was approved this often, on this many days, and never refused.
RULE_APPROVALS = 5
RULE_DAYS = 2

_REQUEST_TEXT_FIELDS = (
    "call_id",
    "tool_name",
    "risk",
    "kind",
    "reason",
    "agent_reason",
    "reason_source",
    "detail",
    "target",
    "operation",
    "access",
    "approval_title",
    "approval_summary",
    "guard_summary",
    "approval_effect",
    "approval_boundary",
    "approval_question",
    "scope_kind",
    "scope",
    "session_scope_label",
    "workspace",
    "verifier",
    "preview",
    "grant_key",
    "grant_label",
    "consequential",
)
_REQUEST_BOOL_FIELDS = ("outside_workspace", "credential_outbound", "human_only")
_REQUEST_INT_FIELDS = ("compound_command_count",)
_TAKEOVER_TEXT_FIELDS = frozenset({
    "call_id",
    "tool_name",
    "risk",
    "kind",
})
_TAKEOVER_ARGUMENT_FIELDS = frozenset({
    "application", "window", "reason", "action_classes", "expected_effect", "present_result",
})
_TAKEOVER_ACTION_CLASSES = frozenset({"press", "text", "click", "double_click", "scroll", "drag"})
_TEXT_LIMITS = {
    "guard_summary": 24_000,
    "reason": 4_000,
    "agent_reason": 2_000,
    "approval_question": 2_000,
    "reason_source": 32,
    "detail": 8_000,
    "preview": 24_000,
}


def approval_db_path() -> Path:
    configured = os.getenv("ASTRA_APPROVAL_DB", "").strip()
    if configured:
        return Path(configured).expanduser()
    return state_path("approvals.db")


def approval_owner_dir(db: Path) -> Path:
    return db.with_name(f".{db.name}.owners")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _bounded_text(value: Any, limit: int = 2_000) -> str:
    text = str(value or "")
    return text if len(text) <= limit else f"{text[:limit]}…"


def safe_approval_request(request: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only the already-redacted frontend contract and bound its size."""
    result: dict[str, Any] = {}
    takeover = request.get("kind") == "computer_foreground_takeover"
    if isinstance(request.get("choices"), (list, tuple)):
        result["choices"] = list(dict.fromkeys(
            choice for choice in request["choices"]
            if isinstance(choice, str) and choice in APPROVAL_DECISIONS
        ))
    for key in _REQUEST_TEXT_FIELDS:
        if key in request and (not takeover or key in _TAKEOVER_TEXT_FIELDS):
            result[key] = _bounded_text(request[key], _TEXT_LIMITS.get(key, 2_000))

    for key in (() if takeover else _REQUEST_BOOL_FIELDS):
        if key in request and isinstance(request[key], bool):
            result[key] = request[key]

    for key in (() if takeover else _REQUEST_INT_FIELDS):
        if (
            key in request
            and isinstance(request[key], int)
            and not isinstance(request[key], bool)
            and request[key] >= 0
        ):
            result[key] = request[key]

    arguments = request.get("arguments")
    if isinstance(arguments, Mapping):
        safe_arguments: dict[str, Any] = {}
        for raw_key, value in list(arguments.items())[:50]:
            key = _bounded_text(raw_key, 120)
            if takeover and key == "save_as_intent":
                fields = {"source", "directory", "filename"}
                if (isinstance(value, Mapping) and set(value) == fields and all(
                        isinstance(item, str) and 0 < len(item) <= 4096 and item.isprintable()
                        for item in value.values()) and valid_save_as_source_disclosure(value["source"])
                        and value["directory"].startswith("/") and "/" not in value["filename"]):
                    safe_arguments[key] = dict(value)
                    if "approval_boundary" in request:
                        result["approval_boundary"] = _bounded_text(request["approval_boundary"])
                else:
                    safe_arguments[key] = {}
                    result["choices"] = ["deny"]
                continue
            if takeover and key not in _TAKEOVER_ARGUMENT_FIELDS:
                continue
            if takeover and key == "present_result":
                if isinstance(value, bool):
                    safe_arguments[key] = value
            elif takeover and key == "action_classes":
                if not isinstance(value, (list, tuple)):
                    continue
                safe_arguments[key] = list(dict.fromkeys(
                    item for item in value
                    if isinstance(item, str) and item in _TAKEOVER_ACTION_CLASSES
                ))[: len(_TAKEOVER_ACTION_CLASSES)]
            else:
                safe_arguments[key] = _bounded_text(value, 4_000)
        result["arguments"] = safe_arguments

    scopes = request.get("scopes")
    if not takeover and isinstance(scopes, (list, tuple)):
        result["scopes"] = [_bounded_text(value, 500) for value in scopes[:50]]

    targets = request.get("targets")
    if not takeover and isinstance(targets, (list, tuple)):
        result["targets"] = [_bounded_text(value, 2_000) for value in targets[:50]]

    compound_commands = request.get("compound_commands")
    if not takeover and isinstance(compound_commands, (list, tuple)):
        result["compound_commands"] = [
            _bounded_text(value, 2_000) for value in compound_commands[:16]
        ]

    draft = request.get("draft")
    if "draft" in request and (takeover or request.get("risk") == "secret" or not isinstance(draft, Mapping)):
        # Preserve the need to review a withheld/unsupported draft, not its contents.
        result["draft"] = {"truncated": True}
    elif isinstance(draft, Mapping):
        safe_draft: dict[str, str | bool] = {}
        fields = DRAFT_TEXT_FIELDS
        truncated = draft.get("truncated", False) is not False or any(key not in (*fields, "truncated") for key in draft)
        for key in fields:
            if key not in draft:
                continue
            value = draft[key]
            if not isinstance(value, str):
                truncated = True
                continue
            limit = 8_000 if key == "text" else 500
            truncated = truncated or len(value) > limit
            safe_draft[key] = _bounded_text(value, limit)
        if truncated:
            safe_draft["truncated"] = True
        result["draft"] = safe_draft

    if result.get("kind") == "mcp_side_effect":
        whole = whole_exact_arguments(request)
        result["exact_arguments"] = [dict(item) for item in request["exact_arguments"]] if whole else []
        result["arguments_complete"] = whole
        result["body_required"] = request.get("body_required") is not False
    if "draft" in result or needs_exact_arguments(result):
        # Sanitizing a malformed offer must not turn it into a legacy card with no offer.
        result["choices"] = draft_approval_choices({**result, "choices": request.get("choices")})

    change_summary = request.get("change_summary")
    if not takeover and isinstance(change_summary, Mapping):
        result["change_summary"] = {
            key: change_summary[key]
            for key in ("kind", "files", "additions", "deletions")
            if key in change_summary
        }
    return result


@dataclass(frozen=True)
class ApprovalRecord:
    request_id: str
    session_id: str
    task_id: str
    surface: str
    channel: str
    state: str
    decision: str
    request: dict[str, Any]
    created_at: str
    updated_at: str
    resolved_at: str | None
    # Choices on the live backend card. Replay uses only the redacted request.
    offered_choices: tuple[str, ...] | None = None

    owner_instance_id: str | None = None
    owner_file_id: str | None = None
    decision_source: str | None = None
    timeout_seconds: float | None = None
    audit_session: str | None = None
    audit_branch: str | None = None

    def public(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "surface": self.surface,
            "channel": self.channel,
            "state": self.state,
            "decision": self.decision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "resolved_at": self.resolved_at,
            **self.request,
        }


class ApprovalInbox:
    """SQLite inbox whose rows never contain raw tool arguments."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else approval_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.owner_id = uuid.uuid4().hex
        self._owners = self.path.resolve().parent / approval_owner_dir(self.path).name
        self._owner_lock: InstanceLock | None = None
        self._initialize()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._lock, self._connection() as db:
            enable_wal(db)
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS approval_requests (
                    request_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL DEFAULT '',
                    task_id TEXT NOT NULL DEFAULT '',
                    surface TEXT NOT NULL DEFAULT 'tui',
                    channel TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    decision TEXT NOT NULL DEFAULT '',
                    request_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                CREATE TABLE IF NOT EXISTS review_local_checks (
                    day TEXT NOT NULL, reason TEXT NOT NULL, total INTEGER NOT NULL,
                    PRIMARY KEY (day, reason)
                );
                CREATE TABLE IF NOT EXISTS review_web_activity (
                    day TEXT NOT NULL, tool TEXT NOT NULL, attempted INTEGER NOT NULL, executed INTEGER NOT NULL,
                    PRIMARY KEY (day, tool)
                );
                CREATE INDEX IF NOT EXISTS idx_approval_state_created
                    ON approval_requests(state, created_at DESC);
                """
            )

            # A legacy writer uses an explicit column list. Leave each existing row untouched.
            additions = {"owner_instance_id": "TEXT", "owner_file_id": "TEXT", "decision_source": "TEXT",
                         "timeout_seconds": "REAL", "audit_session": "TEXT", "audit_branch": "TEXT",
                         "grant_scope": "TEXT"}
            review_additions = {
                "finish_reason": "TEXT",
                "reasoning_tokens": "INTEGER",
                "review_provider": "TEXT",
                "review_protocol": "TEXT",
                "review_purpose": "TEXT",
                "consent_generation": "TEXT",
                "review_destination_id": "TEXT",
                "matched_policy": "TEXT NOT NULL DEFAULT '[]'",
                "policy_version": "TEXT",
                "deny_rule_id": "TEXT",
                "mode": "TEXT NOT NULL DEFAULT 'shadow'",
                "applied": "TEXT",
                "card_reason": "TEXT",
                "sampled": "INTEGER NOT NULL DEFAULT 0",
                "local_reasons": "TEXT",
                "unseen_code": "INTEGER NOT NULL DEFAULT 0",
                "unseen_named": "TEXT NOT NULL DEFAULT ''",
                "unseen_terms": "TEXT NOT NULL DEFAULT '[]'",
                "reason_code": "TEXT",
                "turn_origin": "TEXT",
                "handoff_attached": "INTEGER",
                "quote_status": "TEXT",
                "web_rule": "TEXT",
            }
            shadow_exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='auto_review_shadow'"
            ).fetchone()
            if not shadow_exists or not review_additions.keys() <= {
                col["name"] for col in db.execute("PRAGMA table_info(auto_review_shadow)")
            } or not additions.keys() <= {
                col["name"] for col in db.execute("PRAGMA table_info(approval_requests)")
            }:
                db.execute("BEGIN IMMEDIATE")
                present = {col["name"] for col in db.execute("PRAGMA table_info(approval_requests)")}
                for name, sql_type in additions.items():
                    if name not in present:
                        db.execute(f"ALTER TABLE approval_requests ADD COLUMN {name} {sql_type}")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS auto_review_shadow (
                        request_id TEXT PRIMARY KEY REFERENCES approval_requests(request_id),
                        created_at TEXT NOT NULL,
                        tool TEXT NOT NULL,
                        rule_verdict TEXT NOT NULL,
                        hard_floor_kind TEXT,
                        model_id TEXT,
                        prompt_version TEXT,
                        model_decision TEXT,
                        reason TEXT,
                        quote TEXT,
                        quote_verified INTEGER NOT NULL DEFAULT 0,
                        risk_tags TEXT NOT NULL DEFAULT '[]',
                        final_verdict TEXT,
                        skip_reason TEXT,
                        error TEXT,
                        snippet_metadata TEXT NOT NULL DEFAULT '[]',
                        redaction_counts TEXT NOT NULL DEFAULT '{}',
                        input_chars INTEGER NOT NULL DEFAULT 0,
                        latency_ms REAL,
                        input_tokens INTEGER,
                        output_tokens INTEGER,
                        cost_usd REAL,
                        retry_count INTEGER NOT NULL DEFAULT 0,
                        sent_at TEXT,
                        completed_at TEXT
                    )
                """)
                present = {col["name"] for col in db.execute("PRAGMA table_info(auto_review_shadow)")}
                for name, sql_type in review_additions.items():
                    if name not in present:
                        db.execute(f"ALTER TABLE auto_review_shadow ADD COLUMN {name} {sql_type}")

    def count_local_check(self, reason: str) -> None:
        """Count preflight/dispatch failures separately. No approval event is implied."""
        if reason not in LOCAL_CHECKS:
            return
        with self._connection() as db:
            db.execute(
                "INSERT INTO review_local_checks VALUES (?, ?, 1) "
                "ON CONFLICT(day, reason) DO UPDATE SET total=total+1",
                (datetime.now().date().isoformat(), reason),
            )

    def count_web_read(self, tool: str, started_at: float, executed: bool) -> None:
        """Count builtin dispatches, including calls that never needed an approval. No request data."""
        if tool not in WEB_READS:
            return
        from .jobs.calendar import local_timezone_name, zone

        day = datetime.fromtimestamp(started_at, zone(local_timezone_name())).date().isoformat()
        with self._connection() as db:
            db.execute(
                "INSERT INTO review_web_activity(day,tool,attempted,executed) VALUES (?,?,1,?) "
                "ON CONFLICT(day,tool) DO UPDATE SET attempted=attempted+1, executed=executed+excluded.executed",
                (day, tool, int(executed)),
            )

    def start_shadow_review(self, request_id: str, created_at: str, tool: str, *,
                            rule_verdict: str, hard_floor_kind: str | None, prompt_version: str,
                            snippet_metadata: str, redaction_counts: str, input_chars: int,
                            mode: str = "shadow", unseen_code: bool = False, unseen_named: str = "",
                            unseen_terms: str = "[]", local_reasons: tuple[str, ...] = (), turn_origin: str = "") -> bool:
        """Reserve a review once, without rewriting the human approval row."""
        with self._connection() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO auto_review_shadow (request_id, created_at, tool, rule_verdict, "
                "hard_floor_kind, prompt_version, snippet_metadata, redaction_counts, input_chars, mode, "
                "unseen_code, unseen_named, unseen_terms, local_reasons, turn_origin) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (request_id, created_at, tool, rule_verdict, hard_floor_kind, prompt_version,
                 snippet_metadata, redaction_counts, input_chars, mode, int(unseen_code), unseen_named, unseen_terms,
                 json.dumps(sorted(REVIEW_REASONS.intersection(local_reasons))),
                 turn_origin if turn_origin in TURN_ORIGINS else None),
            )
            return cursor.rowcount == 1

    def finish_shadow_review(self, request_id: str, outcome: Mapping[str, Any]) -> None:
        """Categories only: neither the reviewer's words nor the ones it quoted are kept. Rows from before keep theirs."""
        def known(field: str, values) -> str | None:
            value = outcome.get(field)
            return value if isinstance(value, str) and value in values else None

        outcome = {
            **outcome, "quote": None, "reason": known("reason", {"reviewer_unavailable"}),
            "reason_code": known("reason_code", {*DENIAL_REASONS, UNSPECIFIED_REASON}),
            "quote_status": known("quote_status", QUOTE_STATUSES),
            "web_rule": known("web_rule", WEB_RULE_RESULTS),
        }
        fields = ("matched_policy", "policy_version", "deny_rule_id", "review_provider", "review_protocol", "review_purpose", "consent_generation", "review_destination_id", "model_id", "model_decision", "reason", "quote", "quote_verified", "risk_tags", "final_verdict",
                  "skip_reason", "error", "finish_reason", "latency_ms", "input_tokens", "output_tokens", "reasoning_tokens", "cost_usd",
                  "retry_count", "sent_at", "applied", "card_reason", "sampled", "reason_code", "handoff_attached", "quote_status",
                  "web_rule")
        defaults: dict[str, Any] = {"matched_policy": "[]", "quote_verified": False, "risk_tags": "[]", "retry_count": 0, "sampled": 0,
                                    "handoff_attached": False}
        with self._connection() as db:
            db.execute(
                f"UPDATE auto_review_shadow SET {', '.join(field + '=?' for field in fields)}, prompt_version=COALESCE(?,prompt_version), "
                "input_chars=COALESCE(?,input_chars), completed_at=? "
                "WHERE request_id=? AND completed_at IS NULL",
                (*[outcome.get(field, defaults.get(field)) for field in fields], outcome.get("prompt_version"),
                 outcome.get("input_chars"), _now(), request_id),
            )

    def _lease(self) -> InstanceLock:
        if self._owner_lock is None:
            lock = InstanceLock(self._owners / f"{self.owner_id}.lock")
            lock.acquire(marker=self.owner_id)
            self._owner_lock = lock
        return self._owner_lock

    def close(self) -> None:
        with self._lock:
            if self._owner_lock is not None:
                lease, self._owner_lock = self._owner_lock, None
                try:
                    self._release_lease(lease, self.owner_id)
                finally:
                    # A later caller cannot take over an abandoned waiter by reusing this instance.
                    self.owner_id = uuid.uuid4().hex

    def _release_lease(self, lease: InstanceLock, owner: str) -> None:
        try:
            with self._connection() as db:
                pending = db.execute("SELECT 1 FROM approval_requests WHERE owner_instance_id=? "
                                     "AND state='pending' LIMIT 1", (owner,)).fetchone()
        finally:
            lease.release()
        if pending is None:
            try:
                lease.path.unlink(missing_ok=True)
            except OSError:
                logger.debug("Could not remove retired approval lease", exc_info=True)

    @staticmethod
    def _record(row: sqlite3.Row) -> ApprovalRecord:
        request = json.loads(row["request_json"])
        offered_choices = request.pop("offered_choices", None)
        if needs_exact_arguments(request):
            request = safe_approval_request(request)
            if offered_choices is not None:
                offered_choices = [c for c in request["choices"] if c == "deny" or c in offered_choices]
        return ApprovalRecord(
            request_id=str(row["request_id"]),
            session_id=str(row["session_id"]),
            task_id=str(row["task_id"]),
            surface=str(row["surface"]),
            channel=str(row["channel"]),
            state=str(row["state"]),
            decision=str(row["decision"]),
            request=request,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            resolved_at=str(row["resolved_at"]) if row["resolved_at"] else None,
            offered_choices=tuple(offered_choices) if offered_choices is not None else None,
            owner_instance_id=row["owner_instance_id"], owner_file_id=row["owner_file_id"],
            decision_source=row["decision_source"], timeout_seconds=row["timeout_seconds"],
            audit_session=row["audit_session"], audit_branch=row["audit_branch"],
        )

    def create(
        self,
        request: Mapping[str, Any],
        *,
        request_id: str | None = None,
        session_id: str = "",
        task_id: str = "",
        surface: str = "tui",
        channel: str = "",
        offered_choices: list[str] | None = None,
        timeout_seconds: float | None = None,
        session_path: str = "",
        branch_id: str = "main",
        require_new: bool = False,
    ) -> ApprovalRecord:
        resolved_id = str(request_id or request.get("request_id") or uuid.uuid4().hex)
        stored = safe_approval_request(request)
        if offered_choices is not None:
            stored["offered_choices"] = list(dict.fromkeys(
                choice for choice in offered_choices if choice in APPROVAL_DECISIONS
            ))
        payload = json.dumps(stored, ensure_ascii=False, separators=(",", ":"))
        now = _now()
        audit_session = None
        if session_path:
            location = Path(session_path).resolve()
            if location.is_relative_to(root := sessions_dir().resolve()):
                audit_session = str(location.relative_to(root))
        with self._lock, self._connection() as db:
            lease = self._lease()
            inserted = db.execute(
                """INSERT OR IGNORE INTO approval_requests
                   (request_id, session_id, task_id, surface, channel, state, request_json, created_at, updated_at,
                    owner_instance_id, owner_file_id, timeout_seconds, audit_session, audit_branch)
                   VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (resolved_id, str(session_id), str(task_id), str(surface), str(channel), payload, now, now,
                 self.owner_id, lease.file_identity(), timeout_seconds, audit_session, branch_id),
            )
            row = db.execute("SELECT * FROM approval_requests WHERE request_id=?", (resolved_id,)).fetchone()
            assert row is not None
            if require_new and inserted.rowcount != 1:
                raise ApprovalError("approval_already_closed" if row["state"] in TERMINAL_APPROVAL_STATES
                                    else "approval_storage_error")
        return self._record(row)

    def get(self, request_id: str) -> ApprovalRecord | None:
        with self._lock, self._connection() as db:
            row = db.execute(
                "SELECT * FROM approval_requests WHERE request_id=?",
                (str(request_id),),
            ).fetchone()
        return self._record(row) if row is not None else None

    def list(self, *, states: set[str] | None = None, limit: int = 100) -> list[ApprovalRecord]:
        bounded_limit = max(1, min(int(limit), 500))
        with self._lock, self._connection() as db:
            if states:
                normalized = sorted(str(state) for state in states)
                placeholders = ",".join("?" for _ in normalized)
                rows = db.execute(
                    f"""SELECT * FROM approval_requests
                        WHERE state IN ({placeholders})
                        ORDER BY created_at DESC LIMIT ?""",
                    [*normalized, bounded_limit],
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM approval_requests ORDER BY created_at DESC LIMIT ?",
                    (bounded_limit,),
                ).fetchall()
        return [self._record(row) for row in rows]

    def resolve(self, request_id: str, decision: str, *, source: str = "", timeout: bool = False) -> ApprovalRecord | None:
        normalized = decision if decision in APPROVAL_DECISIONS else "deny"
        state = "timed_out" if timeout else ("denied" if normalized == "deny" else "approved")
        with self._lock, self._connection() as db:
            if self._owner_lock is None:
                return None
            return self._transition_pending(db, request_id, self.owner_id, self._owner_lock.file_identity(),
                                            state, "" if timeout else normalized, "timer" if timeout else source)

    def record_grant_scope(self, request_id: str, scope: str) -> str | None:
        """The user's choice is immutable. Record what the ledger actually saved separately."""
        if scope not in {"always", "session"}:
            raise ValueError("Unknown standing approval outcome")
        with self._lock, self._connection() as db:
            if self._owner_lock is None:
                return None
            row = db.execute("""UPDATE approval_requests SET grant_scope=?
                                 WHERE request_id=? AND owner_instance_id=? AND owner_file_id=?
                                 AND state='approved' AND decision='always' AND grant_scope IS NULL
                                 RETURNING session_id""",
                             (scope, request_id, self.owner_id, self._owner_lock.file_identity())).fetchone()
            return row["session_id"] if row else None

    def rule_eligible(self, grant_key: str) -> bool:
        """Whether the person approved this kind of request often enough, on separate days, and never refused it."""
        if not grant_key:
            return False
        with self._lock, self._connection() as db:
            rows = db.execute(
                """SELECT state, substr(created_at, 1, 10) AS day FROM approval_requests
                   WHERE json_extract(request_json, '$.grant_key')=? AND state IN ('approved', 'denied')
                     AND COALESCE(decision_source, '') NOT IN ('auto_model', 'auto_rule', 'auto_deny')""",
                (str(grant_key),),
            ).fetchall()
        if any(row["state"] == "denied" for row in rows):
            return False
        return len(rows) >= RULE_APPROVALS and len({row["day"] for row in rows}) >= RULE_DAYS

    def cancel(self, request_id: str) -> ApprovalRecord | None:
        with self._lock, self._connection() as db:
            if self._owner_lock is None:
                return None
            return self._transition_pending(db, request_id, self.owner_id, self._owner_lock.file_identity(),
                                            "cancelled", "", "backend")

    def recover_orphaned(self, *, session_id: str | None = None) -> list[ApprovalRecord]:
        """A session selects candidates. Only the original, released kernel lease proves abandonment."""
        with self._connection() as db:
            rows = db.execute(
                "SELECT request_id,owner_instance_id,owner_file_id FROM approval_requests WHERE state='pending'"
                + (" AND session_id=?" if session_id is not None else ""),
                (session_id,) if session_id is not None else (),
            ).fetchall()
        recovered = []
        for row in rows:
            owner, identity = row["owner_instance_id"], row["owner_file_id"]
            if not identity or not isinstance(owner, str) or not re.fullmatch(r"[0-9a-f]{32}", owner):
                logger.info("approval_recovery_deferred request_id=%s reason=unknown_owner", row["request_id"])
                continue
            lease = InstanceLock(self._owners / f"{owner}.lock")
            try:
                lease.acquire(existing=True)
            except InstanceAlreadyRunning:
                continue
            except OSError as exc:
                logger.warning("approval_recovery_deferred request_id=%s reason=%s", row["request_id"], type(exc).__name__)
                continue
            try:
                if lease.file_identity() != identity:
                    logger.warning("approval_recovery_deferred request_id=%s reason=lease_replaced", row["request_id"])
                    continue
                with self._connection() as db:
                    changed = self._transition_pending(db, row["request_id"], owner, identity, "orphaned", "", "recovery")
                if changed is not None:
                    recovered.append(changed)
                    self._release_lease(lease, owner)
            except OSError:
                logger.warning("Could not verify approval lease for %s", row["request_id"])
            finally:
                lease.release()
        return recovered

    def _transition_pending(self, db: sqlite3.Connection, request_id: str, owner: str, identity: str,
                            state: str, decision: str, source: str) -> ApprovalRecord | None:
        now = _now()
        changed = db.execute(
            """UPDATE approval_requests SET state=?,decision=?,decision_source=?,updated_at=?,resolved_at=?
               WHERE request_id=? AND owner_instance_id=? AND owner_file_id=? AND state='pending'""",
            (state, decision, source, now, now, request_id, owner, identity),
        )
        if changed.rowcount != 1:
            return None
        row = db.execute("SELECT * FROM approval_requests WHERE request_id=?", (request_id,)).fetchone()
        assert row is not None
        return self._record(row)

    def audit_late_response(self, request_id: str, choice: str, source: str, received_at: float,
                            delivery_id: str = "") -> ApprovalRecord | None:
        """Record a rejected receipt in the originating branch, including after its runtime exited."""
        if len(delivery_id) > 200:
            delivery_id = "sha256:" + hashlib.sha256(delivery_id.encode()).hexdigest()
        with self._lock, self._connection() as db:
            # Serialize only rare late receipts, including deduplication across backend instances.
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM approval_requests WHERE request_id=?", (request_id,)).fetchone()
            if row is None or row["state"] not in TERMINAL_APPROVAL_STATES:
                return None
            record = self._record(row)
            root = sessions_dir().resolve()
            relative = record.audit_session or f"{record.session_id}.json"
            path = (root / relative).resolve()
            if not record.session_id or not path.is_relative_to(root) or path.suffix != ".json":
                return record
            store = SessionStore(path, branch_id=record.audit_branch or "main")
            if delivery_id and store.approval_audit_path.is_file():
                with store.approval_audit_path.open(encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            entry = json.loads(line)
                        except ValueError:
                            continue
                        if (isinstance(entry, dict) and entry.get("type") == "approval_late_response_rejected"
                                and entry.get("request_id") == request_id and entry.get("source") == source
                                and entry.get("delivery_id") == delivery_id):
                            return record
            event = {"type": "approval_late_response_rejected", "request_id": request_id,
                     "call_id": record.request.get("call_id", ""), "tool_name": record.request.get("tool_name", ""),
                     "source": source, "attempted_choice": choice if choice in APPROVAL_DECISIONS else "invalid",
                     "received_at": received_at, "state": record.state}
            if delivery_id:
                event["delivery_id"] = delivery_id
            store.append_approval_audit(event)
            return record
