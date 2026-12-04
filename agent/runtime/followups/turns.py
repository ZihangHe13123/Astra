"""In-memory provenance for one model turn, including repeated prompt reads."""

import contextvars
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from agent.channels.base import ChannelMessage
from .timing import PLACES


@dataclass
class _Turn:
    place: str
    note: str | None = None


_current: contextvars.ContextVar[_Turn | None] = contextvars.ContextVar("followup_turn", default=None)


def personal_turn_place(original: bool, session: str) -> str:
    return "personal" if original and session == "personal" else ""


def weixin_turn_place(message: ChannelMessage, owner: str) -> str:
    return "weixin" if owner and message.channel == "weixin" and not message.is_group and message.sender_id == owner else ""


@contextmanager
def followup_turn(place: str) -> Iterator[None]:
    token = _current.set(_Turn(place) if place in PLACES else None)
    try:
        yield
    finally:
        _current.reset(token)
