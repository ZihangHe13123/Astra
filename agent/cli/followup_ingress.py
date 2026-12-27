"""Persist accepted personal messages in order, outside the backend event loop."""

import asyncio
import logging
import time
from pathlib import Path

from agent.cli.followup_preferences import recording_revision
from agent.runtime.async_io import durable_io
from agent.runtime.followups.store import FollowupStore

logger = logging.getLogger(__name__)


class PersonalMessages:
    def __init__(self, home: Path):
        self.home = home
        self.pending: set[asyncio.Task] = set()
        self.lock = asyncio.Lock()

    def accept(self, place: str, text: str) -> None:
        revision = recording_revision()
        if revision is None:
            return
        task = asyncio.create_task(self._record(place, text, time.time(), revision), name="personal-message")
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def _record(self, place: str, text: str, at: float, revision: str) -> None:
        def write() -> None:
            FollowupStore(self.home).record_message(place, text, at=at, allowed=lambda: recording_revision() == revision)

        async with self.lock:
            try:
                await durable_io(write)
            except Exception as exc:
                logger.warning("Personal message write failed: %s", type(exc).__name__)

    async def drain(self) -> None:
        if self.pending:
            await asyncio.gather(*self.pending)
