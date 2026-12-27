"""In-memory provenance for one model turn, including repeated prompt reads."""

import contextvars
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from agent.channels.base import ChannelMessage
from .timing import PLACES


@dataclass
class _Turn:
    place: str
    note: str | None = None
    listed: set[tuple[Path, str]] | None = field(default_factory=set)


_current: contextvars.ContextVar[_Turn | None] = contextvars.ContextVar("followup_turn", default=None)


def personal_turn_place(original: bool, session: str, *, channel_host: bool, personal_thread: bool,
                        in_channel: bool, isolated: bool) -> str:
    """An isolated conversation can also be named personal."""
    if original and channel_host and personal_thread and not in_channel and not isolated and session == "personal":
        return "personal"
    return ""


def weixin_turn_place(message: ChannelMessage, owner: str) -> str:
    return "weixin" if owner and message.channel == "weixin" and not message.is_group and message.sender_id == owner else ""


@contextmanager
def followup_turn(place: str) -> Iterator[None]:
    turn = _Turn(place) if place in PLACES else None
    token = _current.set(turn)
    try:
        yield
    finally:
        if turn:
            # A copied async context must lose the grant when the turn ends too.
            turn.listed = None
        _current.reset(token)
