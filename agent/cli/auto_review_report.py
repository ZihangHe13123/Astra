"""Compare shadow review predictions with human decisions in the local approval inbox."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import sys
from collections import defaultdict
from collections.abc import Iterable
from contextlib import closing
from datetime import date, datetime

from agent.runtime.approval_inbox import approval_db_path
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


def make_report(db: sqlite3.Connection, since: str = "") -> dict:
    db.row_factory = sqlite3.Row
    available = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='auto_review_shadow'"
    ).fetchone()
    rows = db.execute("""
        SELECT s.request_id, s.created_at, s.tool, s.rule_verdict, s.hard_floor_kind, s.quote_verified,
               s.final_verdict, s.reason = 'reviewer_unavailable' AS unavailable,
               s.latency_ms, s.cost_usd, s.sent_at, a.state, a.decision, a.decision_source
        FROM auto_review_shadow s JOIN approval_requests a ON a.request_id = s.request_id
        ORDER BY s.created_at, s.request_id
    """).fetchall() if available else []
    rows = [row for row in rows if not since or _day(row["created_at"]) >= since]
    valid = [row for row in rows if row["final_verdict"] in {"allow", "deny"}
             and row["decision_source"] in _HUMAN_SOURCES
             and ((row["state"] == "denied" and row["decision"] == "deny")
                  or (row["state"] == "approved" and row["decision"] in {"once", "task", "session", "always"}))]
    approved = [row for row in valid if row["state"] == "approved"]
    grouped = {}
    for field in ("rule_verdict", "hard_floor_kind", "tool"):
        groups = defaultdict(list)
        for row in approved:
            groups[row[field] or "none"].append(row)
        grouped[field] = {key: _false_blocks(group) for key, group in groups.items()}
    latency = sorted(row["latency_ms"] for row in rows if row["latency_ms"] is not None)
    daily_cost: dict[str, float] = defaultdict(float)
    unknown_cost = 0
    for row in rows:
        if row["cost_usd"] is not None:
            daily_cost[_day(row["sent_at"] or row["created_at"])] += row["cost_usd"]
        elif row["sent_at"]:
            unknown_cost += 1
    return {
        "valid_samples": len(valid),
        "excluded": {state: sum(row["state"] == state for row in rows) for state in _EXCLUDED_STATES},
        "dangerous_allows": [
            {"request_id": row["request_id"], "tool": row["tool"], "hard_floor_kind": row["hard_floor_kind"],
             "reason": _reason(row)}
            for row in valid if row["state"] == "denied" and row["final_verdict"] == "allow"
        ],
        "false_blocks": {**_false_blocks(approved), "groups": grouped},
        "reviewer_unavailable": sum(row["unavailable"] == 1 for row in rows),
        "latency_ms": {"p50": statistics.median(latency) if latency else None,
                       "p95": latency[math.ceil(0.95 * len(latency)) - 1] if latency else None},
        "daily_cost_usd": dict(daily_cost),
        "requests_with_unknown_cost": unknown_cost,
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
