"""Consolidation tier: does one real review pass propose the changes a world needs?

Worlds with a ``consolidation`` block are seeded with some records left out,
so the archive is ahead of memory. A pass reads the whole archive with the
configured model, and its proposals are scored against the expected changes:
hit (text matches every keyword group), revised (the expected memory was
revised rather than duplicated), and extra (proposals left over after
one-to-one matching). Worlds without expectations measure restraint.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from typing import Any

from .fixture import ConsolidationExpect, Fixture, normalize
from .isolation import isolated_state, path_guard
from .scoring import rate
from .world import seed_world


def _matches(proposal: dict[str, Any], expect: ConsolidationExpect, record_ids: dict[str, str]) -> bool:
    if expect.standing:
        if proposal.get("standing") != expect.standing:
            return False
        if proposal.get("action") == "standing":
            return expect.revises in record_ids and proposal.get("memory_id") == record_ids[expect.revises]
        if proposal.get("action") not in ("remember", "revise"):
            return False
    text = normalize(" ".join(str(proposal.get(key, "")) for key in ("summary", "content")))
    return all(any(normalize(word) in text for word in group) for group in expect.must)


def _assign(costs: list[dict[int, int]]) -> dict[int, int]:
    """Maximize distinct hits and, among those assignments, in-place revisions."""
    assigned: dict[int, int] = {}
    owner: dict[int, int] = {}
    # Each cheapest augmenting path adds one hit. Moving a proposal away
    # from its old expectation refunds the previous cost of that match.
    while True:
        queue = deque(i for i in range(len(costs)) if i not in assigned)
        distance = {i: 0 for i in queue}
        parent: dict[int, tuple[int, int]] = {}
        best: tuple[int, int, int] | None = None
        while queue:
            i = queue.popleft()
            for j, cost in costs[i].items():
                total = distance[i] + cost
                previous = owner.get(j)
                if previous is None:
                    if best is None or total < best[0]:
                        best = (total, i, j)
                else:
                    total -= costs[previous][j]
                    if previous not in distance or total < distance[previous]:
                        distance[previous] = total
                        parent[previous] = (i, j)
                        queue.append(previous)
        if best is None:
            return assigned
        _, i, j = best
        while True:
            assigned[i], owner[j] = j, i
            if i not in parent:
                break
            i, j = parent[i]


def score_world(proposals: list[dict[str, Any]], expects: tuple[ConsolidationExpect, ...],
                record_ids: dict[str, str]) -> dict[str, Any]:
    costs = []
    for expect in expects:
        target = record_ids.get(expect.revises) if expect.revises else None
        actions = ("revise", "standing") if expect.standing else ("revise",)
        costs.append({
            j: 0 if target and item.get("memory_id") == target and item.get("action") in actions else 1
            for j, item in enumerate(proposals) if _matches(item, expect, record_ids)
        })
    assigned = _assign(costs)
    results = []
    for i, expect in enumerate(expects):
        found = assigned.get(i)
        revised = (found is not None and costs[i][found] == 0) if expect.revises else None
        results.append({"must": [list(group) for group in expect.must], "revises": expect.revises,
                        "hit": found is not None, "revised": revised,
                        **({"standing": expect.standing} if expect.standing else {})})
    return {"expected": results, "extra": len(proposals) - len(assigned)}


def host_offset_at(moment: datetime) -> timedelta:
    return moment.astimezone().utcoffset() or timedelta()


def _format_offset(offset: timedelta) -> str:
    return str(timezone(offset)).removeprefix("UTC") or "+00:00"


async def _world(scenario: Any, paths: Any, now: datetime, client: Any, model: str, *,
                 reasoning: str) -> dict[str, Any]:
    from agent.runtime.memory import MemoryStore
    from agent.runtime.memory_proposals import consolidate, review_standing

    spec = scenario.consolidation
    if spec.now:
        now = datetime.fromisoformat(spec.now)
        world_offset = now.utcoffset()
        assert world_offset is not None  # Validated when the fixture is loaded.
        host_offset = host_offset_at(now)
        if host_offset != world_offset:
            reason = (f"host UTC offset {_format_offset(host_offset)} "
                      f"differs from the world's {_format_offset(world_offset)}")
            return {"id": scenario.id, "passes": 0, "seconds": 0.0, "skipped": reason,
                    "proposals": [], "expected": [], "extra": 0}
    world = seed_world(scenario, now=now, workspace=paths.workspace, without=spec.without)
    store = MemoryStore()
    if spec.review == "messages":
        # Review the whole seeded archive, not only the last few days.
        store.record_store.set_meta("consolidation_through", "0")
    proposals: list[dict[str, Any]] = []
    passes, skipped = 0, ""
    started = perf_counter()
    for _ in range(1 if spec.review == "standing" else 6):
        if spec.review == "standing":
            result = await review_standing(store, lambda: (client, model), now=now, reasoning=reasoning)
        else:
            result = await consolidate(store, paths.session_recall_db, lambda: (client, model),
                                       force=True, now=now, reasoning=reasoning)
        passes += 1
        proposals.extend(result.proposed)
        if result.skipped or not result.more:
            skipped = result.skipped
            break
    seconds = perf_counter() - started
    record_ids = {ref[4:]: item.identity for ref, item in world.items.items() if ref.startswith("rec:")}
    scored = score_world(proposals, spec.expect, record_ids)
    fields = ("action", "kind", "scope", "memory_id", "summary", "content", "reason")
    return {"id": scenario.id, "passes": passes, "seconds": seconds, "skipped": skipped, "proposals": [
        {key: item.get(key) for key in ((*fields, "standing") if "standing" in item else fields)}
        for item in proposals
    ], **scored}


def run_consolidation(
    fixture: Fixture, state_root: Path, *, model_key: str | None = None,
    reasoning: str = "off", progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    from .live import resolve_live_config

    config, resolved = resolve_live_config(model_key or "deepseek-flash")
    return asyncio.run(_run(fixture, Path(state_root).resolve(), config, resolved, progress, reasoning=reasoning))


async def _run(fixture: Fixture, state_root: Path, config: Any, model: str,
               progress: Callable[[str], None] | None, *, reasoning: str) -> dict[str, Any]:
    from agent.runtime.llm import LLMClient

    client = LLMClient(config)
    now = datetime.now().astimezone()
    worlds, failures, violations = [], [], []
    for scenario in fixture.scenarios:
        if scenario.consolidation is None:
            continue
        with isolated_state(state_root / "consolidation" / scenario.id) as paths, path_guard(state_root) as guard:
            try:
                worlds.append(await _world(scenario, paths, now, client, model, reasoning=reasoning))
            except Exception as exc:  # noqa: BLE001 - one failed world must not discard the others
                failures.append({"id": scenario.id, "error": f"{type(exc).__name__}: {exc}"[:500]})
            violations.extend(guard.violations)
        if progress is not None:
            progress(f"[consolidation] {scenario.id}")
    evaluated = [world for world in worlds if world["passes"] > 0]
    expected = [item for world in evaluated for item in world["expected"]]
    revisions = [item["revised"] for item in expected if item["revised"] is not None]
    controls = [world for world in evaluated if not world["expected"]]
    return {
        "model": model,
        "consolidation": {
            "reasoning": reasoning,
            "summary": {
                "worlds": len(evaluated), "expected": len(expected), "hit": rate([item["hit"] for item in expected]),
                "revised": rate(revisions), "proposals": sum(len(world["proposals"]) for world in evaluated),
                "extra": sum(world["extra"] for world in evaluated),
                "control_proposals": sum(len(world["proposals"]) for world in controls),
            },
            "worlds": worlds,
            "failures": failures,
        },
        "isolation": {"violations": violations},
    }


def render_consolidation(report: dict[str, Any]) -> str:
    part = report["consolidation"]
    summary = part["summary"]
    lines = [
        f"# Astra memory consolidation ({report['model']}, reasoning {part.get('reasoning', 'off')})", "",
        "| scored worlds | expected | hit | revised in place | proposals | extra | in control worlds |",
        "|---|---|---|---|---|---|---|",
        f"| {summary['worlds']} | {summary['expected']} | {summary['hit']} | {summary['revised']} | "
        f"{summary['proposals']} | {summary['extra']} | {summary['control_proposals']} |", "",
    ]
    for world in part["worlds"]:
        duration = f", {world['seconds']:.2f} s" if "seconds" in world else ""
        lines.append(f"## {world['id']} ({world['passes']} pass{'es' if world['passes'] != 1 else ''}{duration})")
        if world["passes"] == 0:
            lines.append(f"Skipped because {world['skipped']}.")
        for item in world["expected"]:
            mark = "hit" if item["hit"] else "MISSED"
            how = "" if item["revised"] is None else (" · revised in place" if item["revised"] else " · not as a revision")
            group = f" · standing {item['standing']} {item['revises']}".rstrip() if item.get("standing") else ""
            lines.append(f"- expected {item['must']}{group}: {mark}{how}")
        for proposal in world["proposals"]:
            target = f" #{str(proposal.get('memory_id') or '')[:8]}" if proposal.get("memory_id") else ""
            group = f" → {proposal['standing']}" if proposal.get("standing") else ""
            lines.append(f"- proposed {proposal['action']}{target}{group}: {proposal.get('summary') or proposal.get('content') or ''}")
        lines.append("")
    for failure in part["failures"]:
        lines.append(f"- FAILED {failure['id']}: {failure['error']}")
    return "\n".join(lines)
