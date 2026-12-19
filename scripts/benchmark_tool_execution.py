"""Offline paired benchmark. Run the same script against each checkout with --repo."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def summarize(samples):
    ordered = sorted(samples)
    return {"p50_ms": statistics.median(samples), "p95_ms": ordered[(95 * len(samples) - 1) // 100],
            "samples_ms": samples}


async def measure(root, rounds, phase):
    from agent.runtime.code_mode import register_run_code_tool
    from agent.runtime.react import ReActAgent
    from agent.runtime.tools.code import register_code_tools
    from agent.runtime.tools.registry import ToolDef, ToolRegistry
    from agent.sandbox.local import LocalSandbox

    tools = ToolRegistry(artifact_dir=root / "results")
    sandbox = LocalSandbox(timeout=30, workdir=str(root))
    manager = register_code_tools(tools, sandbox)
    agent = ReActAgent("bench", SimpleNamespace(), tools, code_mode="both", tool_concurrency=4)
    agent._sandbox = sandbox
    register_run_code_tool(tools, lambda: agent)
    active = 0
    peak = 0
    owners = []
    supervised = manager.start_supervised

    async def record_start(*args, **kwargs):
        process = await supervised(*args, **kwargs)
        owners.append(process.supervisor_handle)
        return process

    manager.start_supervised = record_start
    jobs = {}
    checks = {}
    metadata = {}
    calls = 0
    reads = 0
    completions = []

    async def invoke(name, **kwargs):
        nonlocal calls
        calls += 1
        result = await tools.execute(name, kwargs, call_id=f"bench-{calls}", task_id="benchmark")
        if result.get("error"):
            raise RuntimeError(str(result["error"])[:400])
        return result["output"]

    commands = ("git --version", "git branch --show-current", "git rev-parse --show-toplevel",
                "cd" if os.name == "nt" else "pwd")
    environment = "windows" if os.name == "nt" else "posix"

    async def query(cmd, **extra):
        return (await invoke("execute_shell", command=cmd, environment=environment, **extra)).strip()

    async def serial():
        return [await query(cmd) for cmd in commands]

    async def batch():
        items = [{"name": "execute_shell", "id": f"query-{i}",
                  "arguments": json.dumps(dict(command=cmd, environment=environment))}
                 for i, cmd in enumerate(commands)]
        events = await agent._execute_tool_calls(items)
        if any(event.get("error") for event in events):
            raise RuntimeError(str(events)[:500])
        return [event["output"].strip() for event in events]

    if phase in {"shell", "all"}:
        jobs.update(version=lambda: query(commands[0]), foreground=lambda: query(commands[0], foreground_yield_ms=0),
                    serial4=serial, batch4=batch)
    if phase == "control":
        jobs["foreground"] = lambda: query(commands[0], foreground_yield_ms=0)

    async def delay(i):
        nonlocal active, peak, reads
        reads += 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.12)
            return str(i)
        finally:
            active -= 1

    tools.register(ToolDef("bench_read", "fixed latency", {"type": "object", "properties": {"i": {"type": "integer"}}},
                           delay, cache_results=False, risk="read", group="core", **(
                               {"ptc_observation": True} if hasattr(ToolDef, "ptc_observation") else {}
                           )))
    params = tools.get("run_code").parameters["properties"]
    supports_yield = "yield_time_ms" in params

    async def program(code, **extra):
        return await invoke("run_code", code=code, description="measure fixed offline fixture", **extra)

    async def first_response():
        t0 = time.perf_counter()
        result = await program("return await tools.bench_read(i=42)", **({"yield_time_ms": 10} if supports_yield else {}))
        elapsed = (time.perf_counter() - t0) * 1000
        if supports_yield:
            item = json.loads(result)
            while item["status"] == "running":
                item = json.loads(await invoke("code_wait", execution_id=item["execution_id"], wait_ms=2000))
            assert item["status"] == "completed", item
            result = item["output"]
        assert json.loads(result) == "42", result
        completions.append(round((time.perf_counter() - t0) * 1000, 2))
        return elapsed

    async def pp():
        nonlocal peak
        peak = 0
        data = await program("return await tools.gather(*[tools.bench_read(i=i) for i in range(8)])")
        assert json.loads(data) == [str(i) for i in range(8)]
        metadata["ptc_read_peak"] = peak
        return data

    if phase in {"ptc", "all"}:
        jobs.update(ptc_noop=lambda: program("return 42"), ptc_reads=pp, first_response=first_response)
        jobs["ptc_shell4"] = lambda: program(
            f"return await tools.gather(*[tools.execute_shell(command=c, environment={environment!r}) "
            f"for c in {commands!r}])"
        )

    async def reuse():
        before = reads
        source = "v = int(await tools.bench_read(i=42))\nrows = [v + i for i in range(2048)]\n"
        first = await program(source + ("await store('rows', rows)\n" if supports_yield else "") + "return len(rows)")
        second = await program(("rows = await load('rows')\n" if supports_yield else source) + "return sum(rows)")
        assert json.loads(first) == 2048 and json.loads(second) == sum(range(42, 2090))
        metadata["reuse_read_count"] = reads - before
        assert reads - before == (1 if supports_yield else 2)
        return [first, second]

    if phase in {"state", "all", "latency"}:
        jobs["ptc_reuse"] = reuse
    if phase == "latency":
        jobs.update(ptc_noop=lambda: program("return 42"), first_response=first_response)

    series = {name: [] for name in jobs}
    supervisor_counts = {name: [] for name in jobs}
    for iteration in range(rounds + 1):
        for name in jobs:
            if name.startswith("ptc") or name == "first_response":
                # Identical gap simulates other work between programs. Excluded from latency.
                await asyncio.sleep(0.4)
            before = len(owners)
            t0 = time.perf_counter()
            result = await jobs[name]()
            elapsed = (time.perf_counter() - t0) * 1000
            if name == "first_response":
                elapsed, result = result, "42"
            if name == "ptc_shell4":
                result = [s.strip() for s in json.loads(result)]
            if name in {"serial4", "batch4", "ptc_shell4"}:
                assert result[0].startswith("git version ") and result[1] == "fixture", result
                assert all(Path(d).resolve() == root for d in result[2:]), result
                result = result[:2] + ["<root>", "<root>"]
            if name in {"version", "foreground"}:
                assert result.startswith("git version ")
            if name == "ptc_noop":
                assert json.loads(result) == 42
            key = hashlib.sha256(json.dumps(result).encode()).hexdigest()[:16]
            assert checks.setdefault(name, key) == key
            if iteration:
                series[name].append(round(elapsed, 2))
                supervisor_counts[name].append(len(owners) - before)
        print(f"sample {iteration}/{rounds}", file=sys.stderr, flush=True)
    for proc in owners:
        if proc is not None:
            await asyncio.to_thread(proc.wait, 5)
    if hasattr(agent, "code_runtime"):
        await agent.code_runtime.close()
    if completions:
        series["first_response_to_completion"] = completions[1:]
    return {"measures": {k: summarize(v) for k, v in series.items()}, "checksums": checks,
            "supervisor_counts": supervisor_counts, **metadata}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument("--phase", choices=("all", "shell", "ptc", "state", "latency", "control"), default="all")
    parser.add_argument("--no-prewarm", action="store_true")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--revision", help="Use agent/ from this local Git revision in a temporary directory.")
    source.add_argument("--snapshot", action="store_true", help="Stage working agent/ in the same layout as --revision.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    src = args.repo.resolve()
    output = args.output.resolve()
    repo = {"commit": git(src, "rev-parse", args.revision or "HEAD"), "python": platform.python_version(),
            "checkout": "archive" if args.revision else "snapshot" if args.snapshot else "working tree",
            "prewarm_disabled": args.no_prewarm,
            "os": platform.system(), "rounds": args.rounds, "phase": args.phase}
    previous = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="astra-tools-") as temp:
        root = Path(temp).resolve() / "fixture"
        root.mkdir()
        if args.revision:
            from zipfile import ZipFile
            archive = Path(temp) / "baseline.zip"
            subprocess.run(["git", "-C", str(src), "archive", "--format=zip", "-o", str(archive),
                            repo["commit"], "agent", "pyproject.toml"], check=True)
            src = Path(temp) / "snapshot"
            with ZipFile(archive) as handle:
                handle.extractall(src)
        elif args.snapshot:
            dest = Path(temp) / "snapshot"
            shutil.copytree(src / "agent", dest / "agent", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.copyfile(src / "pyproject.toml", dest / "pyproject.toml")
            src = dest
        sys.path.insert(0, str(src))
        try:
            os.chdir(root)
            for var in tuple(os.environ):
                if var.startswith(("ASTRA_", "RUN_CODE_", "AGENT_", "SANDBOX_", "GIT_")):
                    os.environ.pop(var)
            os.environ.update(ASTRA_HOME=str(root / "state"), ASTRA_ENV_FILE=str(root / "none.env"),
                              AGENT_LOG_DIR=str(root / "logs"), AGENT_SETTINGS_PATH=str(root / "settings.json"),
                              AGENT_SESSION_DIR=str(root / "sessions"), PYTHONPATH=str(src), PYTHONUTF8="1",
                              RUN_CODE_ALLOW_HOST="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
            if args.no_prewarm:
                os.environ["RUN_CODE_PREWARM"] = "0"
            git(root, "init", "-q", "-b", "fixture")
            data = asyncio.run(measure(root, args.rounds, args.phase))
        finally:
            os.chdir(previous)
    output.write_text(json.dumps({**repo, **data}, indent=2) + "\n", encoding="utf-8")
    print({key: item["p50_ms"] for key, item in data["measures"].items()})


if __name__ == "__main__":
    main()
