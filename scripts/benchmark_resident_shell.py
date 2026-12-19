"""Compare fresh and resident Local shell workers on a disposable repository.

An experiment only: no network listener, no general command input, no background
jobs. Only the interpreter and imports survive a request. Both paths construct
a fresh registry, approval, sandbox and shell process for every invocation.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
COMMANDS = ("git status --short", "git diff --stat", "git grep -n FIXTURE_HIT -- src", "node bench.cjs")
HASH = b"""const fs = require('node:fs'), crypto = require('node:crypto')
const h = crypto.createHash('sha256')
for (const f of fs.readdirSync('src').sort()) h.update(fs.readFileSync('src/'+f))
console.log(h.digest('hex'))
"""


def fixture(root: Path, env: dict) -> list[str]:
    def execute(*argv):
        return subprocess.check_output(argv, cwd=root, text=True, env=env).strip()

    execute("git", "init", "-q", "-b", "comparison")
    execute("git", "config", "core.autocrlf", "false")
    with (root / ".git/info/exclude").open("a", encoding="utf-8") as f:
        f.write("\n/.astra/\n")
    (root / "src").mkdir()
    for i in range(96):
        data = "".join(f"k{j:03d} = {1000*i+j}\n" for j in range(220))
        if i % 15 == 3:
            data += 'marker = "FIXTURE_HIT"\n'
        (root / "src" / f"unit{i:03d}.py").write_bytes(data.encode())
    (root / "bench.cjs").write_bytes(HASH)
    execute("git", "add", "src", "bench.cjs")
    execute("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "Offline fixture")
    for i in (3, 7, 88):
        with (root / "src" / f"unit{i:03d}.py").open("ab") as f:
            f.write(b"changed = True\n")
    return [digest(execute(*cmd.split())) for cmd in COMMANDS]


def digest(output: str) -> str:
    return hashlib.sha256(output.replace("\r\n", "\n").strip().encode()).hexdigest()


async def serve() -> None:
    sys.path.insert(0, str(ROOT))
    from agent.runtime.tools.code import register_code_tools
    from agent.runtime.tools.registry import ToolRegistry
    from agent.sandbox.local import LocalSandbox

    root = Path.cwd()
    if (root.name != "fixture" or not root.parent.name.startswith("astra-resident-")
            or root.parent.parent != Path(tempfile.gettempdir()).resolve()
            or os.getenv("ASTRA_HOME") is None
            or Path(os.environ["ASTRA_HOME"]).resolve() != root.parent / "state"):
        raise ValueError("Only the disposable benchmark workspace is supported")
    for raw in sys.stdin.buffer:
        request = raw.strip()
        deny = request == b"deny"
        if not deny and request not in (b"0", b"1", b"2", b"3"):
            raise ValueError("Only fixed benchmark operations are supported")
        command = COMMANDS[0 if deny else int(request)]
        if (root / "bench.cjs").read_bytes() != HASH:
            raise ValueError("Expected the disposable benchmark workspace")
        decisions = []

        async def decide(card, seen=decisions, reject=deny):
            seen.append(card)
            return "deny" if reject else "once"

        registry = ToolRegistry(artifact_dir=Path(os.environ["ASTRA_HOME"]) / "out")
        sandbox = LocalSandbox(workdir=str(root), timeout=15)
        try:
            register_code_tools(registry, sandbox)
            registry.set_approval_handler(decide)
            result = await registry.execute("execute_shell", {"command": command, "foreground_yield_ms": 0})
            if len(decisions) != 1 or (deny and result.get("error_type") != "approval_denied"):
                raise RuntimeError("Expected one independent approval for each operation")
            if not deny and result.get("error"):
                raise RuntimeError(result["error"][:200])
            reply = "denied" if deny else digest(result["output"])
        finally:
            await sandbox.close()
        print(reply, flush=True)


@asynccontextmanager
async def worker(root, env):
    from agent.runtime.process_env import direct_python_executable, hidden_process_creationflags

    private = env.copy()
    proc = await asyncio.create_subprocess_exec(
        direct_python_executable(private), "-I", str(Path(__file__).resolve()), "--worker",
        cwd=root, env=private, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        creationflags=hidden_process_creationflags(),
    )
    try:
        yield proc
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        if proc.returncode:
            raise RuntimeError(f"Benchmark worker exited with code {proc.returncode}")


async def invoke(proc, label, expected):
    proc.stdin.write(f"{label}\n".encode())
    await proc.stdin.drain()
    output = await asyncio.wait_for(proc.stdout.readline(), 30)
    if output.decode().strip() != expected:
        raise RuntimeError("Missing or mismatched worker response")


async def compare(root, env, rounds):
    expected = fixture(root, env)
    samples = {"fresh": [], "resident": []}
    start = time.perf_counter()
    async with worker(root, env) as ready:
        await invoke(ready, 0, expected[0])
        startup = time.perf_counter() - start
        await invoke(ready, "deny", "denied")
        for i in range(rounds + 1):
            for mode in (("fresh", "resident") if i % 2 else ("resident", "fresh")):
                start = time.perf_counter()
                for label, value in enumerate(expected):
                    if mode == "fresh":
                        async with worker(root, env) as proc:
                            await invoke(proc, label, value)
                    else:
                        await invoke(ready, label, value)
                if i:
                    samples[mode].append(round((time.perf_counter() - start) * 1000, 2))
        await invoke(ready, "deny", "denied")
    return {"rounds": rounds, "checksums": expected, "denial_probes": 2,
            "first_request_ms": round(startup * 1000, 2), "samples_ms": samples,
            "p50_ms": {k: statistics.median(v) for k, v in samples.items()}}


def main():
    if sys.argv[1:] == ["--worker"]:
        asyncio.run(serve())
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    sys.path.insert(0, str(ROOT))
    with tempfile.TemporaryDirectory(prefix="astra-resident-") as tmp:
        root = Path(tmp) / "fixture"
        root.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_", "ASTRA_", "GIT_", "RUN_CODE_"))}
        env.update(ASTRA_HOME=tmp + "/state", ASTRA_ENV_FILE=tmp + "/none.env",
                   AGENT_SETTINGS_PATH=tmp + "/settings.json", AGENT_LOG_DIR=tmp + "/logs",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONUTF8="1")
        data = asyncio.run(compare(root, env, args.rounds))
        args.output.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(data["p50_ms"])


if __name__ == "__main__":
    main()
