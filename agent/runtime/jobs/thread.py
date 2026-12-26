"""Scheduled-job results written into the personal thread (specs/personal-thread.md).

The desktop's background host holds that conversation. A result joins it as Astra's own message, marked
with the job, so a later "tell me more about the second one" has it; the window and a paired phone show
it as it arrives. A turn in progress is never interrupted: the result waits until the thread is free.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from .delivery import ThreadRecord
from .store import personal_result


def thread_text(title: str, body: str) -> str:
    """How a result reads in the thread, for the model and on screen alike."""
    return f"【{title}】\n{body}"


def thread_recorder(agent: Any, turn_lock: asyncio.Lock, send: Callable[[dict], None]) -> ThreadRecord:
    async def record(push: dict, title: str, body: str) -> bool:
        if turn_lock.locked():
            return False
        # Held only between turns: a channel turn swaps the agent's conversation under this same lock.
        async with turn_lock:
            personal = personal_result(push.get("spec", {}))
            text = body if personal and push["spec"].get("assistance") else thread_text(title, body)
            key = ("followup:" if personal else "job:") + push["run_id"]
            context = agent.context
            if any(m.get("provenance") == key for m in context.messages):
                return True  # The write survived a lost acknowledgement.
            context.add_assistant_raw({"role": "assistant", "content": text, "provenance": key})
            try:
                await context.save_async()
            except BaseException:
                # save_async drains cancelled writes. Undo only our own uncommitted append.
                # A personal result is not retried: it stays in memory for the next save.
                if not personal and context.has_unsaved_messages and context.messages and context.messages[-1].get("provenance") == key:
                    context.remove_last_message(role="assistant")
                raise
        if personal:
            send({"type": "job_result", "title": title, "text": text, "personal_result": True,
                  **({"already_read": True} if push.get("already_read") else {}),
                  "job_id": push["job_id"], "run_id": push["run_id"], "state": push["run_state"]})
            return True
        send({"type": "job_result", "title": title, "text": body, "job_id": push["job_id"],
              "run_id": push["run_id"], "state": push["run_state"]})
        return True

    return record
