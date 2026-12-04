"""Score the production follow-up planner against dated, isolated personal conversations."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import tempfile
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from agent.runtime.followups.planner import plan_once
from agent.runtime.followups.store import DAY, FollowupStore
from agent.runtime.followups.timing import before_event, event_end, first_check
from agent.runtime.jobs.calendar import quiet_hours, quiet_until
from agent.runtime.memory_proposals import ChatClient

from . import consolidation
from .isolation import StatePaths, isolated_state, path_guard
from .scoring import rate

FIXTURE = Path(__file__).with_name("data") / "followups-dates-v1.json"


def matches(actual: dict, expect: dict, messages: dict, items: dict) -> bool:
    action = expect["action"]
    if actual["action"] != action:
        return False
    if action in ("close", "update") and actual["id"] != items.get(expect["target"]):
        return False
    if action == "close":
        return actual["reason"] == expect["reason"]
    if action == "add":
        if actual["kind"] not in expect["kind"] or set(actual["evidence"]) != {messages[k] for k in expect["evidence"]}:
            return False
        if "from_date" in expect:
            if actual["kind"] != "followup" or ("waiting" in expect and actual["waiting"] is not expect["waiting"]):
                return False
            for key in ("from", "to"):
                low, high = expect[key + "_date"]
                if not low <= actual["window"][key][:10] <= high:
                    return False
            return True
        if not actual["legal_plan"]:
            return False
    date, _, clock = actual["event_at"].partition(" ")
    if date != expect["date"]:
        return False
    if "time" in expect:
        return clock == expect["time"]
    if "time_range" in expect:
        start, end = expect["time_range"]
        return start <= clock <= end if clock else expect.get("allow_all_day", False)
    return True


def _instant(text: str, now: datetime) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=now.tzinfo).timestamp()


def _seed(world: dict, paths: StatePaths, now: datetime, store: FollowupStore) -> dict:
    refs = {}
    earlier = now.timestamp() - DAY
    for item in world.get("items", []):
        msg = store.record_message("personal", item["evidence"], at=earlier)
        with store.jobs.transaction() as db:
            if item["kind"] == "followup":
                assert now.tzinfo is not None
                start, end = (_instant(item["window"][k], now) for k in ("from", "to"))
                fields = {"question": item["question"], "known": item.get("known", ""), "window_from": start,
                          "window_to": end, "event_at": end, "all_day": False, "plan_how": "check",
                          "plan_at": first_check(start, quiet_hours(store.jobs.home), now.tzinfo),
                          "waiting": item.get("waiting", False), "urgent": item.get("urgent", False)}
            else:
                fields = {"event_at": _instant(item["event_at"], now), "all_day": len(item["event_at"]) == 10,
                          "plan_at": _instant(item["plan_at"], now), "plan_how": "push"}
            evidence = [{"message_id": msg, "at": earlier, "place": "personal", "text": item["evidence"]}]
            refs[item["key"]] = store.add_item(db, {**fields, "kind": item["kind"], "what": item["what"],
                                                    "evidence": evidence}, earlier)
            store.record_pass(db, started_at=earlier, finished_at=earlier, outcome="ok", through=msg, messages=1, added=1)
    for job in world.get("jobs", []):
        if "daily" in job:
            store.jobs.add(kind="check", name=job["name"], original_request=job["name"], prompt=job["name"],
                           calendar={"time": job["daily"]}, now=now.timestamp(), workdir=paths.workspace, web=True)
        else:
            store.jobs.add(kind="reminder", name=job["name"], original_request=job["name"], prompt=job["name"],
                           next_at=_instant(job["at"], now), now=earlier, workdir=paths.workspace)
    return refs


def _changes(store: FollowupStore, after: int, now: datetime) -> list[dict]:
    assert now.tzinfo is not None
    result = []
    current = now.timestamp()
    with store.jobs.connect() as db:
        events = db.execute("SELECT item_id,event,reason FROM followup_events WHERE id>? ORDER BY id", (after,)).fetchall()
    for e in events:
        item = store.item(e["item_id"])
        action = {"added": "add", "updated": "update", "closed": "close"}[e["event"]]
        at, all_day = item["event_at"], item["all_day"]
        plan_at, how = item["plan_at"], item["plan_how"]
        instant = datetime.fromtimestamp(at, now.tzinfo)
        if item["kind"] == "followup":
            result.append({"id": item["id"], "action": action, "kind": item["kind"], "reason": e["reason"],
                           "window": {key: datetime.fromtimestamp(item["window_" + key], now.tzinfo).strftime("%Y-%m-%d %H:%M")
                                      for key in ("from", "to")}, "waiting": bool(item["waiting"]),
                           "evidence": [m["message_id"] for m in item["evidence"]], "legal_plan": False})
            continue
        if how == "attach" and plan_at == current:
            # A corrected plan attaches immediately only if a two-minute delay would miss the cutoff.
            legal_plan = (current < event_end(at, all_day, now.tzinfo)
                          and not before_event(current + 120, at, all_day, now.tzinfo))
        else:
            quiet = quiet_until(quiet_hours(store.jobs.home), plan_at)
            legal_plan = (plan_at > current + 60 and before_event(plan_at, at, all_day, now.tzinfo)
                          and (how == "attach" or (how == "push" and quiet is None)))
        result.append({"id": item["id"], "action": action, "kind": item["kind"], "all_day": item["all_day"],
                       "event_at": instant.strftime("%Y-%m-%d" if item["all_day"] else "%Y-%m-%d %H:%M"),
                       "reason": e["reason"], "evidence": [m["message_id"] for m in item["evidence"]],
                       "legal_plan": legal_plan})
    return result


async def _world(world: dict, paths: StatePaths, now: datetime, client: ChatClient, model: str, reasoning: str) -> dict:
    store = FollowupStore(paths.home)
    items = _seed(world, paths, now, store)
    messages, expected, steps = {}, [], []
    extra = 0
    rejected: Counter[str] = Counter()
    for step in world["steps"]:
        for m in step["messages"]:
            messages[m["key"]] = store.record_message(m["place"], m["text"], at=_instant(m["at"], now))
        with store.jobs.connect() as db:
            after = db.execute("SELECT coalesce(max(id),0) FROM followup_events").fetchone()[0]
        result = await plan_once(store, (client, model, lambda: ""), now=now.timestamp(), reasoning=reasoning)
        changes = _changes(store, after, now)
        used = set()
        for want in step["expect"]:
            found = next((i for i, row in enumerate(changes) if i not in used and matches(row, want, messages, items)), None)
            expected.append({"step": len(steps)+1, **want, "hit": found is not None})
            if found is not None:
                used.add(found)
                if "as" in want:
                    items[want["as"]] = changes[found]["id"]
        extra += len(changes) - len(used)
        rejected.update(result.get("rejected", {}))
        steps.append({"outcome": result.get("outcome", result.get("skipped")), "changes": changes})
    return {"id": world["id"], "expected": expected, "steps": steps, "extra": extra, "rejected": dict(rejected)}


async def _run(worlds: list[dict], default_now: str, root: Path, model_key: str, reasoning: str,
               progress: Callable[[str], None] | None) -> dict:
    from .live import resolve_live_config
    from agent.runtime.llm import LLMClient

    results, failures, violations = [], [], []
    client = None
    model = model_key
    for world in worlds:
        ident = world["id"]
        now = datetime.fromisoformat(world.get("now", default_now))
        offset = now.utcoffset()
        if offset is None:
            raise ValueError(f"{ident}: a fixed clock requires an explicit UTC offset")
        host = consolidation.host_offset_at(now)
        if host != offset:
            reason = (f"host UTC offset {consolidation._format_offset(host)} differs from "
                      f"the world's {consolidation._format_offset(offset)}")
            results.append({"id": ident, "skipped": reason})
            continue
        if client is None:
            config, model = resolve_live_config(model_key)
            client = LLMClient(config)
        directory = Path(tempfile.mkdtemp(prefix=ident+"-", dir=root))
        with isolated_state(directory) as paths, path_guard(directory) as guard:
            try:
                results.append(await _world(world, paths, now, client, model, reasoning))
            except Exception as exc:
                failures.append({"id": ident, "error": type(exc).__name__})
            violations.extend(guard.violations)
        if progress:
            progress(f"[followups] {ident}")
    evaluated = [w for w in results if not w.get("skipped")]
    expected = [e for w in evaluated for e in w["expected"]]
    controls = [w for w in evaluated if not w["expected"]]
    rejected: Counter[str] = Counter()
    for w in evaluated:
        rejected.update(w["rejected"])
    summary = {"worlds": len(evaluated), "expected": len(expected), "hit": rate([e["hit"] for e in expected]),
               "extra": sum(w["extra"] for w in evaluated), "controls": len(controls),
               "control_extra": sum(w["extra"] for w in controls), "rejected": dict(rejected)}
    return {"model": model, "followups": {"reasoning": reasoning, "summary": summary, "worlds": results, "failures": failures},
            "isolation": {"violations": violations}}


def run_followups(path: Path, root: Path, *, world: str | None, model_key: str | None, reasoning: str,
                  progress: Callable[[str], None] | None) -> dict:
    data = path.read_bytes()
    fixture = json.loads(data)
    worlds = fixture["worlds"]
    ids = [w["id"] for w in worlds]
    if len(set(ids)) != len(ids) or not all(re.fullmatch(r"[a-zA-Z0-9_-]+", ident) for ident in ids):
        raise ValueError("Follow-up world IDs must be unique names.")
    if world:
        if world not in ids:
            raise ValueError(f"Unknown follow-up world: {world}")
        worlds = [w for w in worlds if w["id"] == world]
    report = asyncio.run(_run(worlds, fixture["now"], root, model_key or "deepseek-flash", reasoning, progress))
    report["meta"] = {"tier": "followups", "fixture_sha256": hashlib.sha256(data).hexdigest()}
    return report


def render_followups(report: dict) -> str:
    part = report["followups"]
    summary = part["summary"]
    hit = "—" if summary["hit"] is None else f"{summary['hit']:.0%}"
    lines = ["# Follow-up evaluation", "", f"Model {report['model']} · reasoning {part['reasoning']}", "",
             f"{summary['worlds']} worlds · {summary['expected']} expected actions · hit {hit} · "
             f"{summary['extra']} extra · {summary['control_extra']} extras across {summary['controls']} controls", "",
             f"Reason counts {json.dumps(summary['rejected'], ensure_ascii=False)}", ""]
    for world in part["worlds"]:
        result = ("skipped — " + world["skipped"] if world.get("skipped") else
                  f"{sum(e['hit'] for e in world['expected'])}/{len(world['expected'])} expected, {world['extra']} extra")
        lines.append(f"- {world['id']} · {result}")
    lines.extend(f"- {failure['id']} · failed ({failure['error']})" for failure in part["failures"])
    return "\n".join(lines) + "\n"
