"""Framed control connection to a persistent bubblewrap PTY, on Linux or through wsl.exe."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import sys
import uuid

from . import native_linux
from .wsl_pty import PersistentWslShell
from ..runtime.process_env import hidden_process_creationflags


class _Input:
    def __init__(self, stream):
        self.stream = stream

    def frame(self, data):
        self.stream.write(json.dumps(data, separators=(",", ":")).encode() + b"\n")

    def write(self, data):
        self.frame({"input": base64.b64encode(data).decode()})

    async def drain(self):
        await self.stream.drain()

    def close(self):
        self.stream.close()


class _Output(asyncio.StreamReader):
    def __init__(self):
        super().__init__()
        self.space = asyncio.Event()
        self.space.set()
        self.size = 0
        self.discard = False

    async def append(self, chunk):
        while not self.discard and self.size >= 131072:
            self.space.clear()
            await self.space.wait()
        if self.discard:
            return
        self.size += len(chunk)
        self.feed_data(chunk)

    async def read(self, n=-1):
        chunk = await super().read(n)
        self.size -= len(chunk)
        self.space.set()
        return chunk


class Terminal:
    def __init__(self, process, policy):
        self.proc = process
        self.policy = policy
        self.stdin = _Input(process.stdin)
        self.stdout = _Output()
        self.pending = {}
        self.started = asyncio.get_running_loop().create_future()
        self.reader = asyncio.create_task(self.receive())

    @property
    def returncode(self):
        return self.proc.returncode

    async def receive(self):
        try:
            while raw := await self.proc.stdout.readline():
                response = json.loads(raw)
                if "error" in response:
                    raise ValueError(str(response["error"]))
                if "ready" in response and not self.started.done():
                    self.started.set_result(response["ready"])
                elif "output" in response:
                    await self.stdout.append(base64.b64decode(response["output"], validate=True))
                elif response.get("query") in self.pending:
                    future = self.pending.pop(response["query"])
                    if not future.done():
                        future.set_result(response["cwd"])
                else:
                    raise ValueError("Unknown Native PTY control frame")
        except (ValueError, OSError) as exc:
            self.stdout.set_exception(exc)
            for fut in [self.started, *self.pending.values()]:
                if not fut.done():
                    fut.set_exception(exc)
        finally:
            for fut in [self.started, *self.pending.values()]:
                if not fut.done():
                    fut.set_exception(ValueError("Native PTY owner disconnected"))
            self.stdin.close()
            self.stdout.feed_eof()

    async def cwd(self):
        key = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[key] = future
        try:
            self.stdin.frame({"query": key})
            await self.stdin.drain()
            return await asyncio.wait_for(future, 5)
        finally:
            self.pending.pop(key, None)

    def kill(self):
        self.stdin.close()
        # Closing the caller's pipe tells the distro owner to kill and reap its verified namespace.
        self.stdout.discard = True
        self.stdout.space.set()

    async def wait(self) -> int:
        try:
            return await asyncio.wait_for(self.proc.wait(), 8)
        except TimeoutError:
            self.proc.kill()
            await self.proc.wait()
            raise RuntimeError("Native PTY cleanup was not acknowledged")
        finally:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)


class LinuxBash(PersistentWslShell):
    def __init__(self, owner):
        super().__init__(
            [],
            workdir=owner.workdir,
            timeout=owner.persistent_bash_timeout,
            max_output_bytes=owner.max_output_bytes,
            environment="wsl" if sys.platform == "win32" else "posix",
        )
        self.owner = owner
        self.resets = 0

    def close_nowait(self):
        self.resets += 1
        super().close_nowait()

    async def _start_process(self):
        epoch = self.resets
        policy = await asyncio.to_thread(self.owner.execution_policy)
        argv, prefix, env = native_linux._transport(policy.distro)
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
        terminal = Terminal(process, policy)
        try:
            assert process.stdin is not None
            process.stdin.write(
                native_linux._frame(
                    prefix,
                    {
                        **native_linux.request_for(policy),
                        "op": "terminal",
                        "cpu": self.owner.max_cpu_seconds,
                        "memory": self.owner.max_memory_mb * 1024**2 if self.owner.max_memory_mb else None,
                    },
                )
            )
            await process.stdin.drain()
            if await asyncio.wait_for(terminal.started, 10) != policy.launch_identity or self.resets != epoch:
                raise ValueError("Native PTY policy changed before dispatch")
            return terminal
        except BaseException:
            terminal.kill()
            await terminal.wait()
            raise

    async def _context_locked(self):
        if self._process is None or self._process.returncode is not None:
            await self._spawn()
        terminal = self._process
        if not isinstance(terminal, Terminal) or self._shell_pid != 1:
            raise ValueError("Cannot verify the Native PTY namespace owner")
        try:
            policy = await asyncio.to_thread(self.owner.execution_policy)
            if terminal.policy != policy:
                raise ValueError("Native PTY policy changed")
            await asyncio.to_thread(policy.verify_launch_inputs)
            cwd = await terminal.cwd()
            if not isinstance(cwd, str) or not cwd.startswith("/"):
                raise ValueError("Missing verified Native PTY working directory")
            return self._generation, cwd
        except (ValueError, OSError, TimeoutError):
            await self._terminate_locked()
            raise
