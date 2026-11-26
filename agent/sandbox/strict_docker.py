"""Docker transport for a transaction-private bounded workspace. No host bind mounts."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

from agent.sandbox.strict_files import MAX_WIRE, Snapshot

LABEL = "org.astra.strict-transaction"
FILE_HELPER = Path(__file__).with_name("strict_files.py")
OUTPUT_LIMIT = 64 * 1024
VOLUME_OPTIONS = "size=32m,nr_inodes=1024,uid=65534,gid=65534,mode=0700"
ENV = ["-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "TMPDIR=/tmp", "PYTHONDONTWRITEBYTECODE=1"]
POLICY = {
    "version": 1,
    "network": "none",
    "user": "65534:65534",
    "memory": "256m",
    "pids": 64,
    "cpus": 1,
    "workspace": VOLUME_OPTIONS,
    "tmp_bytes": 16 * 1024**2,
    "output_bytes_per_stream": OUTPUT_LIMIT,
}


class EngineError(RuntimeError):
    pass


@dataclass
class Response:
    code: int
    out: bytes
    err: bytes
    truncated: bool
    timed_out: bool = False


async def docker(*args: str, data: bytes = b"", limit: int = OUTPUT_LIMIT, timeout: int = 15) -> Response:
    proc = await asyncio.create_subprocess_exec(
        "docker", *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    writer = proc.stdin

    async def send():
        try:
            writer.write(data)
            await writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            writer.close()

    clipped = False
    stdout, stderr = bytearray(), bytearray()

    async def read(stream: asyncio.StreamReader, maximum: int, kept: bytearray):
        nonlocal clipped
        while part := await stream.read(16 * 1024):
            room = maximum - len(kept)
            kept.extend(part[:room])
            clipped |= len(part) > room

    tasks = [
        asyncio.create_task(send()),
        asyncio.create_task(read(proc.stdout, limit, stdout)),
        asyncio.create_task(read(proc.stderr, OUTPUT_LIMIT, stderr)),
    ]
    try:
        async with asyncio.timeout(timeout):
            await asyncio.gather(*tasks)
            code = await proc.wait()
        return Response(code, bytes(stdout), bytes(stderr), clipped)
    except TimeoutError:
        return Response(-1, bytes(stdout), bytes(stderr), clipped, timed_out=True)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        # Drain after killing the client even if the readers were cancelled with the caller.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await proc.communicate()


async def checked(*args: str, data: bytes = b"", limit: int = OUTPUT_LIMIT) -> bytes:
    result = await docker(*args, data=data, limit=limit)
    if result.timed_out:
        raise EngineError("Docker control operation timed out")
    if result.code or result.truncated:
        reason = result.err.decode(errors="replace").strip()[:1000] or "incomplete Docker response"
        raise EngineError(reason)
    return result.out.strip()


async def engine_id() -> str:
    endpoint = os.getenv("DOCKER_HOST", "").strip()
    if not endpoint or os.getenv("DOCKER_CONTEXT", "").strip():
        endpoint = (await checked("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")).decode()
    if not endpoint.startswith("unix:///"):
        raise EngineError("strict tasks require a local Docker Unix socket")
    raw = (await checked("info", "--format", "{{.OSType}} {{.ID}}")).decode().split()
    if len(raw) != 2 or raw[0] != "linux":
        raise EngineError("strict transactions require a Linux Docker engine")
    return raw[1]


async def local_image(name: str) -> str:
    if not name or name.startswith("-"):
        raise ValueError("a preinstalled trusted image is required")
    raw = json.loads(await checked("image", "inspect", "--format", "{{json .}}", name))
    if raw["Os"] != "linux" or raw["Config"].get("Volumes"):
        raise EngineError("strict image must use Linux and declare no extra volumes")
    return raw["Id"]


class StrictDocker:
    def __init__(self, txn_id: str, image_id: str, engine: str):
        self.label = f"{LABEL}={txn_id}"
        self.prefix = "astra-strict-" + txn_id
        self.volume = self.prefix + "-work"
        self.image = image_id
        self.engine = engine

    async def check_engine(self):
        if await engine_id() != self.engine:
            raise EngineError("transaction belongs to a different Docker engine")

    def container(self, suffix: str, args: list[str]) -> list[str]:
        return [
            "create",
            "--pull=never",
            "-i",
            "--name",
            self.prefix + suffix,
            "--label",
            self.label,
            "--network=none",
            "--read-only",
            "--user",
            POLICY["user"],
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--memory",
            POLICY["memory"],
            "--memory-swap",
            POLICY["memory"],
            "--cpus",
            str(POLICY["cpus"]),
            "--pids-limit",
            str(POLICY["pids"]),
            "--ulimit",
            "core=0",
            "--log-driver=none",
            "--no-healthcheck",
            "--shm-size=4m",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=16m,nr_inodes=512,mode=1777",
            "--mount",
            f"type=volume,source={self.volume},target=/workspace,volume-nocopy",
            "--workdir",
            "/workspace",
            "--entrypoint",
            "/usr/bin/env",
            self.image,
            *ENV,
            *args,
        ]

    async def setup(self, files: Snapshot) -> dict:
        await checked(
            "volume",
            "create",
            "--label",
            self.label,
            "--driver",
            "local",
            "--opt",
            "type=tmpfs",
            "--opt",
            "device=tmpfs",
            "--opt",
            "o=" + VOLUME_OPTIONS,
            self.volume,
        )
        vol = json.loads(await checked("volume", "inspect", "--format", "{{json .}}", self.volume))
        if (
            vol["Driver"] != "local"
            or vol["Labels"].get(LABEL) != self.label.split("=", 1)[1]
            or vol["Options"] != {"type": "tmpfs", "device": "tmpfs", "o": VOLUME_OPTIONS}
        ):
            raise EngineError("private bounded tmpfs volume is unavailable")
        holder = (await checked(*self.container("-holder", ["/bin/sleep", "86400"]))).decode()
        await checked("start", holder)
        info = await self.inspect(holder)
        await checked("exec", holder, "/usr/bin/timeout", "--version")
        limits = json.loads(await self.helper(holder, "seed", files))
        if (
            not limits["root_readonly"]
            or limits["uid"] != 65534
            or not 0 < limits["workspace_bytes"] <= 32 * 1024**2
            or not 0 < limits["workspace_inodes"] <= 1024
            or not 0 < limits["scratch_bytes"] <= POLICY["tmp_bytes"]
            or not 0 < limits["scratch_inodes"] <= 512
        ):
            raise EngineError("strict filesystem limits could not be verified on this engine")
        return {"id": holder, "started": info["State"]["StartedAt"], "measured_limits": limits}

    async def inspect(self, identity: str) -> dict:
        value = json.loads(await checked("container", "inspect", "--format", "{{json .}}", identity))
        if value["Config"]["Labels"].get(LABEL) != self.label.split("=", 1)[1]:
            raise EngineError("container is outside the transaction")
        return value

    async def helper(self, holder: str, action: str, data: object = None) -> bytes:
        # Trusted helper only. The task never executes in this PID or mount namespace.
        return await checked(
            "exec",
            "-i",
            holder,
            "/usr/bin/env",
            *ENV,
            "python3",
            "-I",
            "-S",
            "-c",
            FILE_HELPER.read_text(encoding="utf-8"),
            action,
            data=json.dumps(data).encode(),
            limit=MAX_WIRE,
        )

    async def ready(self, holder: dict):
        await self.check_engine()
        containers = await self.containers()
        if containers != [holder["id"]]:
            raise EngineError("transaction worker or holder has uncertain lifetime")
        info = await self.inspect(holder["id"])
        if not info["State"]["Running"] or info["State"]["Paused"] or info["State"]["StartedAt"] != holder["started"]:
            raise EngineError("work volume holder stopped or restarted")

    async def containers(self) -> list[str]:
        result = await checked("ps", "-aq", "--no-trunc", "--filter", "label=" + self.label)
        return result.decode().splitlines()

    async def clean(self, *, worker_only: bool = False):
        await self.check_engine()
        for identity in await self.containers():
            info = await self.inspect(identity)
            if not worker_only or info["Name"] == "/" + self.prefix + "-run":
                await checked("rm", "-f", identity)
        remaining = await self.containers()
        if worker_only:
            for identity in remaining:
                if (await self.inspect(identity))["Name"] != "/" + self.prefix + "-holder":
                    raise EngineError("worker cleanup is unverified")
            return
        if remaining:
            raise EngineError("container cleanup is unverified")
        owned = ("volume", "ls", "-q", "--filter", "label=" + self.label)
        if self.volume in (await checked(*owned)).decode().splitlines():
            await checked("volume", "rm", self.volume)
        if await checked(*owned):
            raise EngineError("volume cleanup is unverified")

    async def run(self, name: str, args: dict, timeout: int) -> dict:
        if name == "execute_shell":
            command, data = ["/bin/sh", "-s"], args["command"].encode()
        elif name == "execute_python":
            command, data = ["python3", "-"], args["code"].encode()
        else:
            command = ["python3", "-I", "-S", "-c", FILE_HELPER.read_text(encoding="utf-8"), name]
            data = json.dumps(args).encode()
        if len(data) > 2 * 1024**2:
            raise ValueError("tool input exceeds the strict call limit")
        # Keep a daemon-side lifetime even if the host controller is killed. The
        # trusted image's timeout is PID 1; its exit ends the worker namespace.
        # The host deadline fires first during normal execution and owns the receipt.
        command = ["/usr/bin/timeout", "--kill-after=1s", f"{timeout + 2}s", *command]
        identity = (await checked(*self.container("-run", command))).decode()
        try:
            result = await docker("start", "-ai", identity, data=data, timeout=timeout)
            if result.timed_out:
                return {
                    "status": "timed_out",
                    "exit_code": None,
                    "output": result.out.decode(errors="replace"),
                    "error": result.err.decode(errors="replace") + "\nstrict execution timed out",
                    "output_truncated": result.truncated,
                }
            info = (await self.inspect(identity))["State"]
            if info["Status"] != "exited" or info["Error"] or result.code != info["ExitCode"]:
                raise EngineError("Docker did not confirm terminal execution")
            return {
                "status": "completed",
                "exit_code": info["ExitCode"],
                "oom_killed": info["OOMKilled"],
                "output": result.out.decode(errors="replace"),
                "error": result.err.decode(errors="replace"),
                "output_truncated": result.truncated,
            }
        finally:
            await self.clean(worker_only=True)
