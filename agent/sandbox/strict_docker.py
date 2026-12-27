"""Docker transport for a transaction-private bounded workspace. No host bind mounts."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from agent.runtime.process_env import inherited_environment
from agent.sandbox.capabilities import PRIVATE_VOLUME
from agent.sandbox.strict_files import MAX_WIRE, Snapshot, within_directory

LABEL = "org.astra.strict-transaction"
FILE_HELPER = Path(__file__).with_name("strict_files.py")
OUTPUT_LIMIT = 64 * 1024
INPUT_LIMIT = 2 * 1024**2
VOLUME_OPTIONS = "size=32m,nr_inodes=1024,uid=65534,gid=65534,mode=0700"
SCRATCH_OPTIONS = "rw,nosuid,nodev,size=16m,nr_inodes=512,mode=1777"
ENV = ["-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "TMPDIR=/tmp", "PYTHONDONTWRITEBYTECODE=1"]
POLICY = {
    "version": 2,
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


def host_search_dirs(source: Path) -> list[str]:
    # Shells often add a project's bin directory to PATH. The strict control
    # process selects its programs independently of files under that project.
    source = source.resolve()
    return [p for p in os.get_exec_path() if os.path.isabs(p) and not within_directory(Path(p), source)]


def _docker_command(source: Path) -> tuple[str, dict[str, str]]:
    source = source.resolve()
    dirs = host_search_dirs(source)
    settings = os.environ.get("DOCKER_CONFIG", "").strip()
    config = Path(settings).expanduser() if settings else Path.home() / ".docker"
    if within_directory(config, source):
        raise PermissionError("strict tasks require the Docker CLI configuration outside the source workspace")
    for directory in dirs:
        candidate = shutil.which("docker", path=directory)
        if candidate:
            executable = Path(candidate).resolve()
            if not within_directory(Path(candidate), source):
                environment = {**inherited_environment(), "PATH": os.pathsep.join(dirs)}
                if settings:
                    environment["DOCKER_CONFIG"] = str(config.resolve())
                return str(executable), environment
    raise FileNotFoundError("strict tasks require a Docker CLI installed outside the source workspace")


async def docker(
    *args: str,
    data: bytes = b"",
    limit: int = OUTPUT_LIMIT,
    timeout: int = 15,
    source: Path | None = None,
) -> Response:
    executable, environment = _docker_command(source or Path(os.environ.get("ASTRA_WORKSPACE") or Path.cwd()))
    proc = await asyncio.create_subprocess_exec(
        executable,
        *args,
        env=environment,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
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


async def checked(*args: str, data: bytes = b"", limit: int = OUTPUT_LIMIT, source: Path | None = None) -> bytes:
    result = await docker(*args, data=data, limit=limit, source=source)
    if result.timed_out:
        raise EngineError("Docker control operation timed out")
    if result.code or result.truncated:
        reason = result.err.decode(errors="replace").strip()[:1000] or "incomplete Docker response"
        raise EngineError(reason)
    return result.out.strip()


def _host(endpoint: str) -> tuple[str, str]:
    if not endpoint.startswith("unix:///"):
        raise EngineError("strict tasks require a local Docker Unix socket")
    return "--host", endpoint


def call_input(name: str, args: dict) -> bytes:
    if name == "execute_shell":
        text = args["command"]
    elif name == "execute_python":
        text = args["code"]
    else:
        text = json.dumps(args, ensure_ascii=False)
    if len(text) > INPUT_LIMIT:
        raise ValueError("tool input exceeds the strict call limit")
    data = text.encode("utf-8")
    if len(data) > INPUT_LIMIT:
        raise ValueError("tool input exceeds the strict call limit")
    return data


async def _daemon_id(endpoint: str, source: Path | None) -> str:
    raw = (await checked(*_host(endpoint), "info", "--format", "{{.OSType}} {{.ID}}", source=source)).decode().split()
    if len(raw) != 2 or raw[0] != "linux":
        raise EngineError("strict transactions require a Linux Docker engine")
    return raw[1]


async def engine_id(source: Path | None = None) -> tuple[str, str]:
    endpoint = os.getenv("DOCKER_HOST", "").strip()
    if not endpoint or os.getenv("DOCKER_CONTEXT", "").strip():
        endpoint = (
            await checked("context", "inspect", "--format", "{{.Endpoints.docker.Host}}", source=source)
        ).decode()
    return endpoint, await _daemon_id(endpoint, source)


async def local_image(name: str, endpoint: str, source: Path | None = None) -> str:
    if not name or name.startswith("-"):
        raise ValueError("a preinstalled trusted image is required")
    raw = json.loads(await checked(*_host(endpoint), "image", "inspect", "--format", "{{json .}}", name, source=source))
    if raw["Os"] != "linux" or raw["Config"].get("Volumes"):
        raise EngineError("strict image must use Linux and declare no extra volumes")
    return raw["Id"]


class StrictDocker:
    capabilities = PRIVATE_VOLUME
    isolates_host_os = capabilities.isolates_host_os
    mounts_host_workspace = capabilities.mounts_host_workspace
    allows_network = capabilities.allows_network

    def __init__(
        self, txn_id: str, image_id: str, engine: str, endpoint: str | None = None, source: Path | None = None
    ):
        self.label = f"{LABEL}={txn_id}"
        self.prefix = "astra-strict-" + txn_id
        self.volume = self.prefix + "-work"
        self.image = image_id
        self.engine = engine
        self.endpoint = endpoint
        self.source = source

    async def check_engine(self):
        if self.endpoint is None:
            # Older tasks recorded the daemon ID alone. Recover only on that same local daemon.
            endpoint, identity = await engine_id(self.source)
        else:
            endpoint, identity = self.endpoint, await _daemon_id(self.endpoint, self.source)
        if identity != self.engine:
            raise EngineError("transaction belongs to a different Docker engine")
        self.endpoint = endpoint

    async def checked(self, *args: str, data: bytes = b"", limit: int = OUTPUT_LIMIT) -> bytes:
        if self.endpoint is None:
            await self.check_engine()
        assert self.endpoint is not None
        return await checked(*_host(self.endpoint), *args, data=data, limit=limit, source=self.source)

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
            "--ipc=private",
            "--cgroupns=private",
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
            "/tmp:" + SCRATCH_OPTIONS,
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
        await self.check_engine()
        await self.checked(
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
        vol = json.loads(await self.checked("volume", "inspect", "--format", "{{json .}}", self.volume))
        if (
            vol["Driver"] != "local"
            or vol["Labels"].get(LABEL) != self.label.split("=", 1)[1]
            or vol["Options"] != {"type": "tmpfs", "device": "tmpfs", "o": VOLUME_OPTIONS}
        ):
            raise EngineError("private bounded tmpfs volume is unavailable")
        holder = (await self.checked(*self.container("-holder", ["/bin/sleep", "86400"]))).decode()
        await self.checked("start", holder)
        info = await self.inspect(holder)
        self.verify_profile(info)
        await self.checked("exec", holder, "/usr/bin/timeout", "--version")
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
        self.verify_process_limits(limits)
        return {"id": holder, "started": info["State"]["StartedAt"], "measured_limits": limits}

    async def inspect(self, identity: str) -> dict:
        value = json.loads(await self.checked("container", "inspect", "--format", "{{json .}}", identity))
        if value["Config"]["Labels"].get(LABEL) != self.label.split("=", 1)[1]:
            raise EngineError("container is outside the transaction")
        return value

    def verify_profile(self, info: dict):
        host = info["HostConfig"]
        expected = {
            "NetworkMode": "none",
            "ReadonlyRootfs": True,
            "Privileged": False,
            "Memory": 256 * 1024**2,
            "MemorySwap": 256 * 1024**2,
            "PidsLimit": POLICY["pids"],
            "NanoCpus": POLICY["cpus"] * 10**9,
            "ShmSize": 4 * 1024**2,
            "Tmpfs": {"/tmp": SCRATCH_OPTIONS},
        }
        mounts = [(m["Type"], m.get("Name"), m["Destination"], m["RW"]) for m in info["Mounts"]]
        if (
            info["Image"] != self.image
            or info["Config"]["User"] != POLICY["user"]
            or any(host.get(k) != v for k, v in expected.items())
            or host.get("CapDrop") != ["ALL"]
            or host.get("CapAdd")
            or (host.get("LogConfig") or {}).get("Type") != "none"
            or "no-new-privileges:true" not in (host.get("SecurityOpt") or [])
            or host.get("PidMode") not in {"", "private"}
            or host.get("IpcMode") not in {"private", "shareable"}
            or mounts != [("volume", self.volume, "/workspace", True)]
        ):
            raise EngineError("Docker container does not match the strict execution profile")

    @staticmethod
    def verify_process_limits(limits: dict):
        cpu = limits.get("cpu_quota", -1)
        period = limits.get("cpu_period", -1)
        if not (
            0 < limits.get("memory_bytes", -1) <= 256 * 1024**2
            and limits.get("swap_bytes") == 0
            and 0 < limits.get("pids", -1) <= POLICY["pids"]
            and 0 < cpu <= period * POLICY["cpus"]
        ):
            raise EngineError("strict process limits could not be verified on this engine")

    async def helper(self, holder: str, action: str, data: object = None) -> bytes:
        # Trusted helper only. The task never executes in this PID or mount namespace.
        return await self.checked(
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
        self.verify_profile(info)
        if "cpu_quota" not in holder.get("measured_limits", {}):
            # Preserve valid active tasks from before runtime cgroup measurements were added.
            limits = json.loads(await self.helper(holder["id"], "limits"))
            self.verify_process_limits(limits)
            holder.setdefault("measured_limits", {}).update(limits)

    async def containers(self) -> list[str]:
        result = await self.checked("ps", "-aq", "--no-trunc", "--filter", "label=" + self.label)
        return result.decode().splitlines()

    async def clean(self, *, worker_only: bool = False):
        await self.check_engine()
        for identity in await self.containers():
            info = await self.inspect(identity)
            if not worker_only or info["Name"] == "/" + self.prefix + "-run":
                await self.checked("rm", "-f", identity)
        remaining = await self.containers()
        if worker_only:
            for identity in remaining:
                if (await self.inspect(identity))["Name"] != "/" + self.prefix + "-holder":
                    raise EngineError("worker cleanup is unverified")
            return
        if remaining:
            raise EngineError("container cleanup is unverified")
        owned = ("volume", "ls", "-q", "--filter", "label=" + self.label)
        if self.volume in (await self.checked(*owned)).decode().splitlines():
            await self.checked("volume", "rm", self.volume)
        if await self.checked(*owned):
            raise EngineError("volume cleanup is unverified")

    async def run(self, name: str, data: bytes, timeout: int) -> dict:
        if name == "execute_shell":
            command = ["/bin/sh", "-s"]
        elif name == "execute_python":
            command = ["python3", "-"]
        else:
            command = ["python3", "-I", "-S", "-c", FILE_HELPER.read_text(encoding="utf-8"), name]
        # Keep a daemon-side lifetime even if the host controller is killed. The
        # trusted image's timeout is PID 1; its exit ends the worker namespace.
        # The host deadline fires first during normal execution and owns the receipt.
        command = ["/usr/bin/timeout", "--kill-after=1s", f"{timeout + 2}s", *command]
        identity = (await self.checked(*self.container("-run", command))).decode()
        try:
            self.verify_profile(await self.inspect(identity))
            assert self.endpoint is not None
            result = await docker(
                *_host(self.endpoint),
                "start",
                "-ai",
                identity,
                data=data,
                timeout=timeout,
                source=self.source,
            )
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
