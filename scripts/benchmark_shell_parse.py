"""Measure the same local shell preflight corpus in a Phase 1 or Phase 2 checkout.

Run this script in a fresh interpreter for each checkout to isolate imports and
process-local caches. No fixture is executed, and no review transport is used.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import statistics
import sys
import tempfile
import time
from pathlib import Path


def corpus() -> dict[str, str]:
    return {
        "short": "git status --short && printf '%s' 'ready'",
        "project": "\n".join(f"printf '%s\\n' 'line {i}'" for i in range(160)),
        "step_limit": "if " * 2600 + "true",
        "review_depth": "printf '%s' " + "$(printf " * 4 + "fixture" + ")" * 4,
    }


async def measure(source, scan, clear, samples):
    """One lexical cold run, one warm-up and N warm samples, plus a 1 ms loop heartbeat."""
    running = True
    intervals = []

    async def heartbeat():
        last = time.perf_counter()
        while running:
            await asyncio.sleep(0.001)
            now = time.perf_counter()
            intervals.append((now - last) * 1000)
            last = now

    task = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.002)
    times = []
    clear()
    try:
        for _ in range(samples + 2):
            started = time.perf_counter()
            outcome = await scan(source)
            times.append((time.perf_counter() - started) * 1000)
            await asyncio.sleep(0.002)
    finally:
        running = False
        await task
    warm = sorted(times[2:])
    return {
        "bytes": len(source.encode()),
        "samples": len(warm),
        "cold_ms": round(times[0], 3),
        "p50_ms": round(statistics.median(warm), 3),
        "p95_ms": round(warm[math.ceil(0.95 * len(warm)) - 1], 3),
        "max_ms": round(warm[-1], 3),
        "heartbeat_max_gap_ms": round(max(intervals), 3),
        **outcome,
    }


async def run(checkout: Path, workspace: Path, samples: int, cache: bool):
    sys.path.insert(0, str(checkout))
    from agent.runtime import auto_review

    if not Path(auto_review.__file__).resolve().is_relative_to(checkout):
        raise RuntimeError("The benchmark imported a different checkout")
    bounded = (checkout / "agent/runtime/shell_parse.py").is_file()
    if bounded:
        from agent.runtime.shell_parse import ParserBudgetExceeded, clear_shell_cache
        from agent.runtime.shell_preflight import assess_shell
        from agent.runtime.shell_scripts import ScriptWorkspace

        namespace = ScriptWorkspace.host(workspace, workspace)

        def analyze(source):
            try:
                checks = assess_shell(source, "bash", namespace, cache=cache)
            except ParserBudgetExceeded as issue:
                return {"outcome": f"hard/{issue.reason}", "hard_steps": issue.used, "review_steps": None}
            issue = checks.review_limit
            return {
                "outcome": f"review/{issue.reason}" if issue else "complete",
                "hard_steps": checks.hard_steps,
                "review_steps": checks.review_steps,
            }

        async def scan(source):
            return await asyncio.to_thread(analyze, source)

        clear = clear_shell_cache
    else:

        async def scan(source):
            # These ran synchronously while the original backend assembled an approval snapshot.
            evidence = auto_review._review_shell(source, workspace)
            auto_review._shell_floor(source, workspace, frozenset(), _review=evidence)
            auto_review.unseen_objects(source, _review=evidence)
            return {"outcome": "legacy", "hard_steps": None, "review_steps": None}

        def clear():
            pass

    return {
        "system": platform.platform(),
        "machine": platform.machine(),
        "python": sys.version.split()[0],
        "path": "bounded" if bounded else "legacy",
        "lexical_cache": cache if bounded else None,
        "cases": {name: await measure(source, scan, clear, samples) for name, source in corpus().items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--samples", type=int, default=21)
    parser.add_argument("--no-cache", action="store_true")
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    with tempfile.TemporaryDirectory(prefix="astra-shell-bench-") as tmp:
        root = Path(tmp)
        os.environ["ASTRA_HOME"] = str(root / "state")
        workspace = root / "project"
        workspace.mkdir()
        print(
            json.dumps(asyncio.run(run(args.checkout.resolve(), workspace, args.samples, not args.no_cache)), indent=2)
        )


if __name__ == "__main__":
    main()
