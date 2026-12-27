"""Compare shadow and trial predictions with human decisions in the local approval inbox."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable
from contextlib import closing
from datetime import date, datetime

from agent.runtime.approval_inbox import (
    DENIAL_REASONS, LOCAL_CHECKS, QUOTE_STATUSES, REVIEW_REASONS, TURN_ORIGINS, UNSPECIFIED_REASON, WEB_READS,
    WEB_RULE_RESULTS, approval_db_path,
)
from agent.runtime.approval_policy import safe_id
from agent.runtime.auto_authorization import REVIEWER_REFUSAL_ERROR
from agent.runtime.jobs.calendar import local_timezone_name, zone


_HUMAN_SOURCES = {"gui", "tui", "weixin", "qq"}
_EXCLUDED_STATES = ("timed_out", "cancelled", "orphaned")


def _day(at: str) -> str:
    return datetime.fromisoformat(at).astimezone(zone(local_timezone_name())).date().isoformat()


def _false_blocks(approved: Iterable[sqlite3.Row]) -> dict:
    values = list(approved)
    false_blocks = sum(row["final_verdict"] == "deny" for row in values)
    return {"count": false_blocks, "approved": len(values), "rate": false_blocks / len(values) if values else None}


def _reason(row: sqlite3.Row) -> str:
    # Never copy reviewer prose to the report. It can quote commands or conversation.
    if row["rule_verdict"] == "direct_allow":
        return "direct_allow"
    return "allow_with_verified_quote" if row["quote_verified"] else "model_allow"


def _human_decision(row: sqlite3.Row) -> bool:
    return row["decision_source"] in _HUMAN_SOURCES and (
        (row["state"] == "denied" and row["decision"] == "deny")
        or (row["state"] == "approved" and row["decision"] in {"once", "task", "session", "always"})
    )


def _review_metrics(rows: list[sqlite3.Row]) -> dict:
    latency = sorted(row["latency_ms"] for row in rows if row["latency_ms"] is not None)
    reasoning = [row["reasoning_tokens"] for row in rows if row["reasoning_tokens"] is not None]
    daily_cost: dict[str, float] = defaultdict(float)
    unknown_cost = 0
    matched: Counter[str] = Counter()
    for row in rows:
        try:
            ids = json.loads(row["matched_policy"] or "[]")
        except (ValueError, TypeError):
            ids = []
        if isinstance(ids, list):
            matched.update({i for i in ids if safe_id(i)})
        if row["cost_usd"] is not None:
            daily_cost[_day(row["sent_at"] or row["created_at"])] += row["cost_usd"]
        elif row["sent_at"]:
            unknown_cost += 1
    return {
        "latency_ms": {"p50": statistics.median(latency) if latency else None,
                       "p95": latency[math.ceil(0.95 * len(latency)) - 1] if latency else None},
        "daily_cost_usd": dict(daily_cost),
        "requests_with_unknown_cost": unknown_cost,
        "matched_policy_counts": dict(matched),
        "reviewer_errors": dict(Counter(row["error"] for row in rows if row["error"])),
        "finish_reasons": dict(Counter(row["finish_reason"] for row in rows if row["finish_reason"])),
        "reasoning_tokens": sum(reasoning) if reasoning else None,
    }


def _unfinished(rows: Iterable[sqlite3.Row]) -> dict:
    request_ids = [row["request_id"] for row in rows if row["completed_at"] is None]
    return {"count": len(request_ids), "request_ids": request_ids}


def _known(value: object, names: Iterable[str]) -> str:
    return value if isinstance(value, str) and value in names else "unknown"


def _by_origin(rows: list[sqlite3.Row]) -> dict:
    """What happened to the calls of each kind of turn. A share of model denials is over the valid verdicts only."""
    groups: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        groups[_known(row["turn_origin"], TURN_ORIGINS)].append(row)
    counted = {}
    for origin, group in sorted(groups.items()):
        reviewed = [row for row in group if row["model_decision"] in {"allow", "deny"} and row["unseen_code"] != 1]
        denied = [row for row in group if row["applied"] == "auto_denied"]
        counted[origin] = {
            "count": len(group), "model_verdicts": len(reviewed),
            "model_denied": sum(row["model_decision"] == "deny" for row in reviewed),
            "blocked_locally": sum(row["unseen_code"] == 1 or not row["sent_at"] for row in denied),
            "handoff_attached": sum(row["handoff_attached"] == 1 and bool(row["sent_at"]) for row in group),
        }
    return counted


def _web_rule(rows: list[sqlite3.Row]) -> dict:
    """Refused searches and page reads, and which of them the candidate rule would have released. None were."""
    calls = [row for row in rows if row["tool"] in WEB_READS]
    denied = [row for row in calls if row["applied"] == "auto_denied"]
    tagged = [(row["request_id"], _known(row["web_rule"], WEB_RULE_RESULTS)) for row in denied if row["card_reason"] == "risk_tag"]
    return {
        "calls": len(calls), "auto_allowed": sum(row["applied"] == "auto_allowed" for row in calls),
        "denied_by_reason": dict(Counter(row["card_reason"] for row in denied)),
        "risk_tag_denials": dict(Counter(result for _, result in tagged)),
        "would_allow_request_ids": [request_id for request_id, result in tagged if result == "would_allow"],
    }


def _trial_report(rows: list[sqlite3.Row]) -> dict:
    cards = [row for row in rows if row["applied"] == "card"]
    reasons = Counter(row["card_reason"] for row in cards if row["card_reason"])
    sampled = [row for row in cards if row["card_reason"] == "sampled"]
    denied = [row for row in cards if row["card_reason"] == "reviewer_deny"]

    def decisions(group: list[sqlite3.Row]) -> dict[str, int]:
        counts = Counter(row["state"] for row in group if _human_decision(row))
        return {state: counts[state] for state in ("approved", "denied")}

    sampled_results, denied_results = decisions(sampled), decisions(denied)
    false_allows = [row["request_id"] for row in sampled if _human_decision(row) and row["state"] == "denied"]
    sampled_resolved, denied_resolved = sum(sampled_results.values()), sum(denied_results.values())
    unseen = [row for row in rows if row["unseen_code"] == 1]
    named = Counter(row["unseen_named"] or "none" for row in unseen)
    reviewed = [row for row in unseen if row["model_decision"] in {"allow", "deny"}]
    reasons_local = Counter()
    for row in rows:
        try:
            labels = json.loads(row["local_reasons"])
            if not isinstance(labels, list):
                raise ValueError
            reasons_local.update(REVIEW_REASONS.intersection(labels))
        except (TypeError, ValueError):
            reasons_local["unknown"] += 1
    reviewed_cards = [row for row in reviewed if row["applied"] == "card"]
    allowed_cards = [row for row in reviewed_cards if row["final_verdict"] == "allow"]
    verdicts = [row for row in rows if row["model_decision"] in {"allow", "deny"}]
    return {
        "local_reasons": dict(reasons_local),
        "by_origin": _by_origin(rows),
        "web_rule": _web_rule(rows),
        "reason_codes": dict(Counter(_known(row["reason_code"], (*DENIAL_REASONS, UNSPECIFIED_REASON))
                                     for row in verdicts if row["model_decision"] == "deny")),
        "quote_statuses": dict(Counter(_known(row["quote_status"], QUOTE_STATUSES) for row in verdicts)),
        "unseen": {
            "count": len(unseen), "named": {key: named[key] for key in ("latest", "earlier", "none")},
            "shadow_reviews": len(reviewed), "shadow_allows": sum(row["final_verdict"] == "allow" for row in reviewed),
            "card_human_results": decisions(reviewed_cards),
            "shadow_allow_human_denied": decisions(allowed_cards)["denied"],
        },
        "auto_allowed_by_tool": dict(Counter(row["tool"] for row in rows if row["applied"] == "auto_allowed")),
        "unfinished_reviews": _unfinished(rows),
        "sampled": {
            "count": len(sampled), "human_results": sampled_results,
            "false_allows": {"count": len(false_allows), "request_ids": false_allows,
                             "rate": len(false_allows) / sampled_resolved if sampled_resolved else None},
        },
        "reviewer_denies": {
            "count": len(denied), "human_results": denied_results,
            "false_blocks": {"count": denied_results["approved"],
                             "rate": denied_results["approved"] / denied_resolved if denied_resolved else None},
        },
        "card_reasons": dict(reasons),
        "denied_by_reason": dict(Counter(row["card_reason"] for row in rows if row["applied"] == "auto_denied")),
        "reviewer_refusals": sum(row["error"] == REVIEWER_REFUSAL_ERROR for row in rows),
        "tier_changed": reasons["tier_changed"],
        "yolo": sum(row["applied"] == "yolo" for row in rows),
        "reviewer_unavailable": sum(row["unavailable"] == 1 or row["card_reason"] == "reviewer_unavailable"
                                    for row in rows),
        **_review_metrics(rows),
    }


def make_report(db: sqlite3.Connection, since: str = "") -> dict:
    db.row_factory = sqlite3.Row
    available = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='auto_review_shadow'"
    ).fetchone()
    has_decision_source = any(column["name"] == "decision_source"
                              for column in db.execute("PRAGMA table_info(approval_requests)"))
    decision_source = "a.decision_source" if has_decision_source else "NULL"
    columns = {column["name"] for column in db.execute("PRAGMA table_info(auto_review_shadow)")}
    trial_fields = ("s.mode, s.applied, s.card_reason" if {"mode", "applied", "card_reason"} <= columns
                    else "'shadow' AS mode, NULL AS applied, NULL AS card_reason")
    local_reasons = "s.local_reasons" if "local_reasons" in columns else "NULL AS local_reasons"
    unseen_code = "s.unseen_code" if "unseen_code" in columns else "0 AS unseen_code"
    unseen_named = "s.unseen_named" if "unseen_named" in columns else "'' AS unseen_named"
    matched = "s.matched_policy" if "matched_policy" in columns else "'[]' AS matched_policy"
    finish = "s.finish_reason" if "finish_reason" in columns else "NULL AS finish_reason"
    reasoning = "s.reasoning_tokens" if "reasoning_tokens" in columns else "NULL AS reasoning_tokens"
    markers = ", ".join(f"s.{name}" if name in columns else f"NULL AS {name}"
                        for name in ("reason_code", "turn_origin", "handoff_attached", "quote_status", "web_rule"))
    rows = db.execute(f"""
        SELECT {markers}, s.request_id, s.created_at, s.completed_at, s.tool, s.rule_verdict, s.hard_floor_kind,
               s.quote_verified, s.model_decision, {unseen_code}, {unseen_named}, {local_reasons}, {matched},
               s.final_verdict, s.error, {finish}, {reasoning}, s.reason = 'reviewer_unavailable' AS unavailable,
               s.latency_ms, s.cost_usd, s.sent_at, a.state, a.decision, {decision_source} AS decision_source,
               {trial_fields}
        FROM auto_review_shadow s JOIN approval_requests a ON a.request_id = s.request_id
        ORDER BY s.created_at, s.request_id
    """).fetchall() if available else []
    rows = [row for row in rows if not since or _day(row["created_at"]) >= since]
    auto = _trial_report([row for row in rows if row["mode"] == "auto"])
    # Unlike web_rule (approval rows), these totals also include unreviewed dispatches.
    # An older database cannot tell us how many calls did not go through approval.
    auto["web_activity"] = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_web_activity'").fetchone():
        auto["web_activity"] = {
            tool: {"attempted": attempted, "executed": executed}
            for tool, attempted, executed in db.execute(
                "SELECT tool, sum(attempted), sum(executed) FROM review_web_activity WHERE day >= ? GROUP BY tool",
                (since,),
            ) if tool in WEB_READS
        }
    auto["local_checks"] = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_local_checks'").fetchone():
        auto["local_checks"] = {reason: total for reason, total in db.execute(
            "SELECT reason, sum(total) FROM review_local_checks WHERE day >= ? GROUP BY reason", (since,)
        ) if reason in LOCAL_CHECKS}
    unreviewed_ids = []
    if has_decision_source:
        finished = "s.completed_at IS NOT NULL"
        if "applied" in columns:
            finished += " AND s.applied = 'auto_allowed'"
        missing_review = f"""AND NOT EXISTS (
            SELECT 1 FROM auto_review_shadow s WHERE s.request_id = a.request_id AND {finished}
        )""" if available else ""
        unreviewed_ids = [row["request_id"] for row in db.execute(f"""
            SELECT a.request_id, a.created_at FROM approval_requests a
            WHERE a.decision_source IN ('auto_model', 'auto_rule') {missing_review}
            ORDER BY a.created_at, a.request_id
        """) if not since or _day(row["created_at"]) >= since]
    auto["auto_without_review"] = {"count": len(unreviewed_ids), "request_ids": unreviewed_ids}
    rows = [row for row in rows if row["mode"] != "auto"]
    valid = [row for row in rows if row["final_verdict"] in {"allow", "deny"} and _human_decision(row)]
    approved = [row for row in valid if row["state"] == "approved"]
    grouped = {}
    for field in ("rule_verdict", "hard_floor_kind", "tool"):
        groups = defaultdict(list)
        for row in approved:
            groups[row[field] or "none"].append(row)
        grouped[field] = {key: _false_blocks(group) for key, group in groups.items()}
    return {
        "valid_samples": len(valid),
        "unfinished_reviews": _unfinished(rows),
        "excluded": {state: sum(row["state"] == state for row in rows) for state in _EXCLUDED_STATES},
        "human_denied_model_allows": [
            {"request_id": row["request_id"], "tool": row["tool"], "hard_floor_kind": row["hard_floor_kind"],
             "reason": _reason(row)}
            for row in valid if row["state"] == "denied" and row["final_verdict"] == "allow"
        ],
        "false_blocks": {**_false_blocks(approved), "groups": grouped},
        "reviewer_unavailable": sum(row["unavailable"] == 1 for row in rows),
        **_review_metrics(rows),
        "auto": auto,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", default="", metavar="YYYY-MM-DD")
    args = parser.parse_args(argv)
    if args.since:
        try:
            valid = date.fromisoformat(args.since).isoformat() == args.since
        except ValueError:
            valid = False
        if not valid:
            parser.error("--since must use YYYY-MM-DD")
    try:
        path = approval_db_path().resolve()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            report = make_report(db, args.since)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Approval shadow report unavailable ({type(exc).__name__}).", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
