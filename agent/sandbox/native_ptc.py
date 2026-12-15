"""Asynchronous PTC process handles for verified Seatbelt and bubblewrap jobs."""

from __future__ import annotations

import asyncio
import base64
import json
import queue
import sys
import tempfile
import threading
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from agent.runtime.process_env import hidden_process_creationflags

from . import native_job, native_linux
from .native_probe import scratch_directory
from .native_seatbelt import LAUNCHER, child_environment, profile

if TYPE_CHECKING:
    from .native import NativeSandbox
    from .native_policy import NativeSandboxPolicy


class _RpcOutput(asyncio.StreamReader):
    def __init__(self, limit: int):
        super().__init__(limit=limit)
        self._owner_loop = asyncio.get_running_loop()
        self._capacity_lock = threading.Lock()
        self._capacity_limit = 2 * limit
        self._queued = 0
        self._space = asyncio.Event()
        self._discard = False

    def capacity(self) -> int:
        with self._capacity_lock:
            return self._capacity_limit - self._queued

    def _reserve(self, data: bytes) -> None:
        with self._capacity_lock:
            self._queued += len(data)

    def emit(self, data: bytes) -> None:
        self._reserve(data)
        self._owner_loop.call_soon_threadsafe(self.feed_data, data)

    async def append(self, data: bytes) -> None:
        while not self._discard and self.capacity() <= 0:
            self._space.clear()
            await self._space.wait()
        if not self._discard:
            self._reserve(data)
            self.feed_data(data)

    def discard(self) -> None:
        self._discard = True
        self._space.set()

    def _consumed(self, data: bytes) -> bytes:
        with self._capacity_lock:
            self._queued -= len(data)
        self._space.set()
        return data

    async def read(self, n: int = -1) -> bytes:
        data = await super().read(n)
        # The base class calls read(limit) repeatedly for read(-1).
        return self._consumed(data) if n >= 0 else data

    async def readuntil(self, separator=b"\n") -> bytes:
        # readline() also calls readuntil(), so both paths release capacity.
        try:
            return self._consumed(await super().readuntil(separator))
        except asyncio.IncompleteReadError as exc:
            self._consumed(exc.partial)
            raise


class _SeatbeltInput:
    def __init__(self):
        self.pending: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self.closed = False

    def write(self, data: bytes) -> None:
        if self.closed:
            raise BrokenPipeError("Native PTC input is closed")
        self.pending.put(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.pending.put(None)


class _SeatbeltProcess:
    def __init__(self, owner: NativeSandbox, policy: NativeSandboxPolicy, wrapper: str, limit: int):
        self.stdin = _SeatbeltInput()
        self.stderr = _RpcOutput(limit)
        self.returncode: int | None = None
        self.stopping = threading.Event()
        loop = asyncio.get_running_loop()
        self.started: asyncio.Future[None] = loop.create_future()
        self.channel = native_job.RpcChannel(
            self.stdin.pending, self.stderr.emit, self.stderr.capacity,
            lambda: loop.call_soon_threadsafe(self._mark_started),
        )
        self.task = asyncio.create_task(self._run(owner, policy, wrapper))

    def _mark_started(self) -> None:
        if not self.started.done():
            self.started.set_result(None)

    async def _run(self, owner: NativeSandbox, policy: NativeSandboxPolicy, wrapper: str) -> int:
        try:
            with (
                scratch_directory(policy) as scratch,
                tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=policy.control, suffix=".sb") as rules,
            ):
                rules.write(profile(policy, scratch))
                rules.flush()
                code, _, _, _ = await asyncio.to_thread(
                    native_job.run,
                    policy.control,
                    [LAUNCHER, "-f", rules.name, sys.executable, "-c", wrapper],
                    policy.workspace,
                    child_environment(scratch, Path(policy.workspace), policy.toolchain),
                    cpu=owner.max_cpu_seconds,
                    memory_mb=owner.max_memory_mb,
                    stop=self.stopping,
                    rpc=self.channel,
                    authorize=policy.verify_launch_inputs,
                )
            self.returncode = code
            return code
        except Exception as exc:
            self.returncode = -1
            if not self.started.done():
                self.started.set_exception(exc)
            elif not self.stopping.is_set():
                self.stderr.set_exception(exc)
            raise
        finally:
            self.stdin.close()
            self.stderr.feed_eof()

    def kill(self) -> None:
        self.stopping.set()

    async def wait(self) -> int:
        return await asyncio.shield(self.task)

    async def stop(self) -> None:
        self.kill()
        await self.wait()


class _BwrapInput:
    def __init__(self, stream: asyncio.StreamWriter):
        self.stream = stream
        self.closed = False

    def _frame(self, frame: dict) -> None:
        self.stream.write(json.dumps(frame, separators=(",", ":")).encode("ascii") + b"\n")

    def write(self, data: bytes) -> None:
        if self.closed:
            raise BrokenPipeError("Native PTC input is closed")
        self._frame({"input": base64.b64encode(data).decode("ascii")})

    async def drain(self) -> None:
        await self.stream.drain()

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            if not self.stream.is_closing():
                self._frame({"eof": True})


async def _controller_frame(reader: asyncio.StreamReader) -> dict:
    raw = await reader.readline()
    if not raw:
        raise RuntimeError("Native PTC controller disconnected")
    frame = json.loads(raw)
    if not isinstance(frame, dict):
        raise ValueError("Invalid Native PTC controller frame")
    if "error" in frame:
        raise RuntimeError(str(frame["error"]))
    return frame


async def _close_controller(process: asyncio.subprocess.Process) -> None:
    assert process.stdin is not None
    process.stdin.close()
    try:
        await asyncio.wait_for(process.wait(), 8)
    except TimeoutError as exc:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise RuntimeError("Native PTC controller did not confirm cleanup") from exc


class _BwrapProcess:
    def __init__(self, process: asyncio.subprocess.Process, limit: int):
        assert process.stdin is not None and process.stdout is not None
        self.process = process
        self.stdin = _BwrapInput(process.stdin)
        self.stderr = _RpcOutput(limit)
        self.returncode: int | None = None
        self.reader = asyncio.create_task(self._receive(process.stdout))

    async def _receive(self, reader: asyncio.StreamReader) -> int:
        try:
            while True:
                frame = await _controller_frame(reader)
                if set(frame) == {"stderr"} and isinstance(frame["stderr"], str):
                    await self.stderr.append(base64.b64decode(frame["stderr"], validate=True))
                elif set(frame) == {"exit"} and type(frame["exit"]) is int:
                    code = frame["exit"]
                    break
                else:
                    raise ValueError("Invalid Native PTC controller frame")
            if await self.process.wait():
                raise RuntimeError("Native PTC controller failed after reporting the program's exit")
            self.returncode = code
            return code
        except Exception as exc:
            self.returncode = -1
            self.stderr.set_exception(exc)
            raise
        finally:
            self.stdin.stream.close()
            self.stderr.feed_eof()

    def kill(self) -> None:
        self.stdin.stream.close()
        self.stderr.discard()

    async def wait(self) -> int:
        return await asyncio.shield(self.reader)

    async def stop(self) -> None:
        self.kill()
        try:
            await _close_controller(self.process)
        finally:
            await asyncio.gather(self.reader, return_exceptions=True)


NativePtcProcess = _SeatbeltProcess | _BwrapProcess


async def start_native_ptc(
    owner: NativeSandbox,
    policy: NativeSandboxPolicy,
    wrapper: str,
    *,
    message_limit: int,
) -> NativePtcProcess:
    if policy.backend == "seatbelt":
        job = _SeatbeltProcess(owner, policy, wrapper, message_limit)
        try:
            await asyncio.shield(job.started)
        except BaseException:
            job.started.cancel()
            await asyncio.gather(job.stop(), return_exceptions=True)
            raise
        return job
    if policy.backend not in {"bwrap", "wsl2-bwrap"}:
        raise ValueError("Unknown Native PTC backend")

    await asyncio.to_thread(policy.verify_launch_inputs)
    argv, prefix, env = native_linux._transport(policy.distro)
    frame = native_linux._frame(prefix, {
        **native_linux.request_for(policy),
        "op": "ptc",
        "wrapper": wrapper,
        "cpu": owner.max_cpu_seconds,
        "memory": owner.max_memory_mb * 1024**2 if owner.max_memory_mb else None,
    })
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
        cwd=Path(sys.executable).parent,
        close_fds=True,
        creationflags=hidden_process_creationflags(),
    )
    assert process.stdin is not None and process.stdout is not None
    try:
        async with asyncio.timeout(10):
            process.stdin.write(frame)
            await process.stdin.drain()
            ready = await _controller_frame(process.stdout)
        if not policy.launch_identity or ready != {"ready": policy.launch_identity}:
            raise ValueError("Native PTC policy changed before dispatch")
    except BaseException:
        await _close_controller(process)
        raise
    return _BwrapProcess(process, message_limit)
