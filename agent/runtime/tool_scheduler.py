"""Bounded tool overlap without crossing ordered-operation barriers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
import json
from typing import TypeVar

Call = TypeVar("Call")
Result = TypeVar("Result")

# Do not let an argument transform or backend change promote a scheduled
# observation into an arbitrary shell operation.
overlapping: ContextVar[bool] = ContextVar("overlapping_tool", default=False)


def can_overlap(tool, arguments) -> bool:
    if tool is None:
        return False
    if tool.name != "execute_shell":
        return tool.risk == "read" or tool.parallel_safe
    if tool.shell_query is None:
        return False
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            return False
    return isinstance(arguments, dict) and tool.shell_query(arguments)


def can_run_in_background(tool, arguments) -> bool:
    """Read risk alone permits some controls that launch or stop other work."""
    if tool is None:
        return False
    if tool.name == "execute_shell":
        return can_overlap(tool, arguments)
    return (tool.risk == "read" and tool.ptc_observation) or (
        tool.risk in ("network", "read") and tool.parallel_safe and tool.idempotent
    )


async def execute_ordered(
    calls: Sequence[Call],
    execute: Callable[[Call], Awaitable[Result]],
    can_overlap: Callable[[Call], bool],
    limit: int,
) -> list[Result]:
    """Reclassify each unstarted call; return results in original model order."""
    pending: dict[asyncio.Task[Result], int] = {}
    results: dict[int, Result] = {}
    position = 0

    async def invoke(call: Call) -> Result:
        # A delegate may start its own ordered batch in this task's context.
        overlapping.set(isinstance(call, dict) and call.get("name") == "execute_shell")
        return await execute(call)

    try:
        while position < len(calls) or pending:
            # An exclusive call stays at the front until all predecessors
            # finish. Later reads cannot leapfrog it into the current pool.
            if not pending and position < len(calls) and not can_overlap(calls[position]):
                results[position] = await execute(calls[position])
                position += 1
                continue
            while position < len(calls) and len(pending) < max(1, limit):
                if not can_overlap(calls[position]):
                    break
                pending[asyncio.create_task(invoke(calls[position]))] = position
                position += 1
            if pending:
                completed, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in sorted(completed, key=pending.__getitem__):
                    results[pending.pop(task)] = task.result()
    finally:
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            # Repeated cancellation must not orphan an already-started call.
            drain = asyncio.gather(*pending, return_exceptions=True)
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError:
                    for task in pending:
                        if not task.done():
                            task.cancel()
    return [results[index] for index in range(len(calls))]
