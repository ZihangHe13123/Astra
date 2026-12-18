"""Turn-local continuations and one unused interpreter per agent. No durable jobs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import Context
from dataclasses import dataclass, field
import json
import os
import secrets
import time
from typing import Any

from .code_state import CodeState


def _cancel_once(task: asyncio.Task) -> None:
    # A second cancellation can interrupt the program's subprocess teardown.
    if not task.done() and not task.cancelling():
        task.cancel()


async def _drain(tasks) -> None:
    """Keep cleanup alive even when the caller waiting for it is stopped."""
    if not tasks:
        return
    interrupted = False
    while any(not task.done() for task in tasks):
        try:
            await asyncio.wait(tasks)
        except asyncio.CancelledError:
            interrupted = True
    if interrupted:
        raise asyncio.CancelledError


def scope_for(agent: Any) -> tuple:
    ctx = getattr(agent, "context", None)
    router = getattr(agent, "_sandbox", None)
    backend = getattr(router, "current", router)
    tools = getattr(agent, "tools", None)
    allow = getattr(agent, "tool_allowlist", None)
    rules = getattr(tools, "installation_rules", None)
    access = getattr(tools, "policy", None)
    return (id(ctx), getattr(ctx, "session_scope", ""), getattr(ctx, "session_path", ""),
            getattr(ctx, "branch_id", ""), getattr(ctx, "workspace", ""), id(tools),
            id(getattr(tools, "filesystem_policy", None)), getattr(getattr(tools, "filesystem_policy", None), "workspace", None),
            id(backend), getattr(backend, "workdir", ""), getattr(router, "selection_generation", 0),
            getattr(tools, "approval_generation", 0), getattr(agent, "code_mode", None),
            frozenset(allow) if allow is not None else None, getattr(rules, "_stamp", None),
            os.environ.get("RUN_CODE_ALLOW_HOST", ""), getattr(access, "mode", ""),
            frozenset(getattr(access, "denied_tools", ())), frozenset(getattr(access, "allowed_tools", ())),
            repr(getattr(access, "rules", ())))


@dataclass
class Execution:
    execution_id: str = field(default_factory=lambda: secrets.token_hex(12))
    started: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[str] = field(init=False)
    progress: str = ""
    notified: bool = False
    finished: float = 0

    def status(self) -> dict:
        info = {"execution_id": self.execution_id}
        if not self.task.done():
            return dict(info, status="running", partial_output=self.progress)
        if self.task.cancelled():
            return dict(info, status="cancelled")
        if self.task.exception():
            return dict(info, status="failed", error="Program terminated unexpectedly")
        result = self.task.result()
        if kind := getattr(result, "kind", None):
            return dict(info, status="failed", error=str(result), code=kind)
        return dict(info, status="completed", output=result)


class Standby:
    """A one-shot worker: only a never-used process can be handed off."""

    ttl = 20.0

    def __init__(self) -> None:
        self.key: tuple = ()
        self.idle: asyncio.Task | None = None
        self.ready = asyncio.Event()
        self.requested = asyncio.Event()
        self.worker: Any = None
        self.retiring: set[asyncio.Task] = set()

    def discard(self) -> None:
        self.ready.set()
        if self.idle is not None:
            task, self.idle = self.idle, None
            if not task.done():
                self.retiring.add(task)
                task.add_done_callback(self.retiring.discard)
                _cancel_once(task)
        self.worker = None

    async def acquire(self, key: tuple, spawn: Callable[[], Awaitable[Any]]) -> Any:
        if self.idle and self.key == key and not self.idle.done():
            self.requested.set()
            await self.ready.wait()
            if self.key == key and self.worker is not None and self.worker.returncode is None:
                proc, self.worker = self.worker, None
                setattr(proc, "_astra_claimed", True)
                self.discard()
                return proc
        self.discard()
        return await spawn()

    def prime(self, key: tuple, spawn: Callable[[], Awaitable[Any]],
              stop: Callable[[Any], Awaitable[None]]) -> None:
        if self.idle and not self.idle.done():
            return
        self.key, self.ready = key, asyncio.Event()
        ready = self.ready
        requested = self.requested = asyncio.Event()

        async def keep():
            # Give a finishing turn a chance to shut down without starting a child.
            try:
                async with asyncio.timeout(0.05):
                    await requested.wait()
            except TimeoutError:
                pass
            # Cancellation at process creation must still reap the new child.
            creating = asyncio.ensure_future(spawn())
            proc = None
            try:
                proc = await asyncio.shield(creating)
                self.worker = proc
                ready.set()
                await asyncio.sleep(self.ttl)
            except (OSError, RuntimeError, ValueError):
                pass  # A speculative launch is never required for execution.
            finally:
                ready.set()
                if proc is None:
                    result, = await asyncio.gather(creating, return_exceptions=True)
                    if not isinstance(result, BaseException):
                        await stop(result)
                elif not getattr(proc, "_astra_claimed", False):
                    if self.worker is proc:
                        self.worker = None
                    if self.idle is not None and self.idle is asyncio.current_task():
                        retiring, self.idle = self.idle, None
                        self.retiring.add(retiring)
                        retiring.add_done_callback(self.retiring.discard)
                    await stop(proc)

        # Do not retain a caller's approval, trace, task budget or execution context.
        self.idle = asyncio.create_task(keep(), context=Context())

    async def close(self) -> None:
        self.discard()
        retiring = tuple(self.retiring)
        if retiring:
            await _drain(retiring)
            # Awaiting an already-complete task need not run its done callback.
            self.retiring.difference_update(retiring)


class CodeRuntime:
    """The agent owns this object; every invocation still needs fresh authorization."""

    def __init__(self, agent: Any, *, managed: bool = False):
        self.agent = agent
        self.managed = managed
        self.scope: tuple | None = None
        self.running: dict[str, Execution] = {}
        self.retiring: set[asyncio.Task] = set()
        self.pool = Standby()
        self.state = CodeState()
        self.limit = 0
        self.slots = asyncio.Semaphore()
        self.batch_slots()

    def batch_slots(self) -> asyncio.Semaphore:
        limit = max(1, getattr(self.agent, "tool_concurrency", 4))
        if limit != self.limit and all(e.task.done() for e in self.running.values()):
            self.slots = asyncio.Semaphore(limit)
            self.limit = limit
        return self.slots

    def sync(self) -> tuple:
        scope = scope_for(self.agent)
        if scope != self.scope:
            self.invalidate()
            self.scope = scope
        for key, item in list(self.running.items()):
            if item.finished and item.finished + 300 < time.monotonic():
                self.running.pop(key)
        return scope

    def invalidate(self) -> None:
        self.scope = None
        self.state.clear()
        self.pool.discard()
        for item in self.running.values():
            if not item.task.done():
                self.retiring.add(item.task)
                item.task.add_done_callback(self.retiring.discard)
                _cancel_once(item.task)
        self.running.clear()

    async def start(self, run: Callable[[Execution], Awaitable[str]], wait_ms: int) -> str:
        self.sync()
        if sum(not item.task.done() for item in self.running.values()) >= 4:
            raise ValueError("Four programs already running. Wait for one or cancel it.")
        while len(self.running) >= 16:
            oldest = next((k for k, e in self.running.items() if e.notified and e.task.done()), None)
            if oldest is None:
                raise ValueError("Collect completed code results before starting another program.")
            self.running.pop(oldest)
        item = Execution()
        self.running[item.execution_id] = item

        async def tracked():
            try:
                return await run(item)
            finally:
                item.finished = time.monotonic()
                item.started.set()

        item.task = asyncio.create_task(tracked())
        item.task.add_done_callback(lambda _: item.started.set())
        try:
            # Never return a handle before preflight and stdin handoff.
            await item.started.wait()
            return await self.collect(item.execution_id, wait_ms)
        except BaseException:
            self.running.pop(item.execution_id, None)
            _cancel_once(item.task)
            await _drain([item.task])
            raise

    async def collect(self, key: str, wait_ms: int, *, cancel: bool = False) -> str:
        self.sync()
        item = self.running.get(key)
        if item is None:
            raise ValueError("Unknown or expired code execution in this conversation.")
        if cancel and not item.task.done():
            _cancel_once(item.task)
            await _drain([item.task])
        elif wait_ms and not item.task.done():
            await asyncio.wait({item.task}, timeout=wait_ms / 1000)
        self.sync()
        if self.running.get(key) is not item:
            raise ValueError("Execution scope changed.")
        if item.task.done():
            item.notified = True
        status = item.status()
        encoded = json.dumps(status, ensure_ascii=False)
        # The registry would otherwise cut the JSON envelope in half when
        # escaping printed text pushes a small enough result past its limit.
        limit = getattr(getattr(self.agent, "tools", None), "whole_result_chars", None)
        if limit and len(encoded) > limit():
            if not item.task.done():
                status["partial_output"] = ""
            else:
                status = dict(execution_id=key, status="failed", code="output_limit",
                              error="Encoded result too large. Return a shorter summary.")
            return json.dumps(status)
        return encoded

    async def join(self) -> None:
        pending = [e.task for e in self.running.values() if not e.task.done()]
        retiring = tuple(self.retiring)
        if pending or retiring:
            await asyncio.wait([*pending, *retiring])
            self.retiring.difference_update(retiring)

    def notices(self) -> list[str]:
        if not self.running:
            return []
        self.sync()
        messages = []
        for item in self.running.values():
            if not item.notified and item.task.done():
                messages.append(f"run_code {item.execution_id} {item.status()['status']}. "
                                f"Retrieve the result with code_wait(execution_id='{item.execution_id}').")
                item.notified = True
        return messages

    async def finish_turn(self) -> None:
        for item in self.running.values():
            if not item.task.done():
                _cancel_once(item.task)
        try:
            await _drain([*(item.task for item in self.running.values()), *self.retiring])
        finally:
            self.running.clear()
            # Finish spawning before a one-shot caller closes its event loop.
            if self.pool.idle and not self.pool.ready.is_set():
                await self.pool.close()

    async def close(self) -> None:
        self.invalidate()
        await self.join()
        await self.pool.close()
