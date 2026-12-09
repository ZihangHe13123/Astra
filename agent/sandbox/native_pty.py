"""A persistent macOS PTY whose shell and children stay in a verified Native job."""

from __future__ import annotations

import asyncio
import queue
import sys
import tempfile
import threading
from pathlib import Path

if sys.platform != "darwin":
    raise ImportError("The Seatbelt PTY requires macOS")

from . import native_job
from .native_probe import scratch_directory
from .native_seatbelt import LAUNCHER, child_environment, profile
from .wsl_pty import PersistentWslShell


class _Input:
    def __init__(self):
        self.pending = queue.Queue()
        self.stopped = threading.Event()

    def write(self, data):
        if self.stopped.is_set():
            raise BrokenPipeError("Native PTY has closed")
        self.pending.put(data)

    async def drain(self):
        return None

    def close(self):
        self.stopped.set()


class _TerminalOutput(asyncio.StreamReader):
    """Bound in-flight bytes even when the persistent terminal currently has no reader."""

    def __init__(self, loop):
        super().__init__()
        self.loop = loop
        self.queued = 0
        self.lock = threading.Lock()

    def capacity(self):
        with self.lock:
            return 131072 - self.queued

    def emit(self, data):
        with self.lock:
            self.queued += len(data)
        self.loop.call_soon_threadsafe(self.feed_data, data)

    async def read(self, n=-1):
        data = await super().read(n)
        with self.lock:
            self.queued -= len(data)
        return data


class _Terminal:
    def __init__(self, owner, policy):
        self.stdin = _Input()
        self.stdout = _TerminalOutput(asyncio.get_running_loop())
        self.returncode: int | None = None
        self.policy = policy
        self.channel = native_job.TerminalChannel(self.stdin.pending, self.stdout.emit, self.stdout.capacity)
        self.task = asyncio.create_task(self._run(owner))

    async def _run(self, owner) -> int:
        try:
            with (
                scratch_directory(self.policy) as scratch,
                tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.policy.control, suffix=".sb") as rules,
            ):
                rules.write(profile(self.policy, scratch))
                rules.flush()
                argv = [LAUNCHER, "-f", rules.name, "/bin/bash", "--noprofile", "--norc", "--noediting", "-i"]
                code, _, _, _ = await asyncio.to_thread(
                    native_job.run,
                    self.policy.control,
                    argv,
                    self.policy.workspace,
                    child_environment(scratch, Path(self.policy.workspace)),
                    cpu=owner.max_cpu_seconds,
                    memory_mb=owner.max_memory_mb,
                    stop=self.stdin.stopped,
                    terminal=self.channel,
                    authorize=self.policy.verify_launch_inputs,
                )
                self.returncode = code
        except Exception as exc:
            self.returncode = -1
            if not self.stdin.stopped.is_set():
                self.stdout.set_exception(exc)
        finally:
            self.stdin.close()
            self.stdout.feed_eof()
        assert self.returncode is not None
        return self.returncode

    def kill(self):
        self.stdin.close()

    async def wait(self):
        return await asyncio.shield(self.task)


class NativeBash(PersistentWslShell):
    def __init__(self, owner):
        super().__init__(
            [],
            workdir=owner.workdir,
            timeout=owner.persistent_bash_timeout,
            max_output_bytes=owner.max_output_bytes,
            environment="posix",
        )
        self.owner = owner
        self.resets = 0

    def close_nowait(self):
        self.resets += 1
        super().close_nowait()

    async def _start_process(self):
        epoch = self.resets
        policy = await asyncio.to_thread(self.owner.execution_policy)
        if epoch != self.resets:
            raise ValueError("Native PTY was reset before it started")
        return _Terminal(self.owner, policy)

    async def _context_locked(self):
        if isinstance(self._process, _Terminal):
            policy = await asyncio.to_thread(self.owner.execution_policy)
            try:
                if self._process.policy != policy:
                    raise ValueError("Native PTY policy changed; request a new call")
                await asyncio.to_thread(policy.verify_launch_inputs)
            except (OSError, ValueError):
                await self._terminate_locked()
                raise
        generation, cwd = await super()._context_locked()
        process = self._process
        if (
            not isinstance(process, _Terminal)
            or not process.channel.coalition
            or not cwd
            or native_job.DarwinProcesses().coalition(self._shell_pid) != process.channel.coalition
        ):
            await self._terminate_locked()
            raise ValueError("Cannot verify the owner and working directory of the Native PTY")
        return generation, cwd
