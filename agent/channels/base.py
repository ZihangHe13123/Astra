"""Small, protocol-neutral channel contracts."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


@dataclass(frozen=True)
class ChannelImage:
    data_url: str
    name: str = "qq-image"
    source_url: str = field(default="", compare=False, repr=False)


@dataclass(frozen=True)
class ChannelMessage:
    """One normalized inbound message.

    ``conversation_id`` identifies the private peer or group. It is kept
    separate from ``sender_id`` so group members share group history while
    private conversations remain isolated.
    """

    channel: str
    conversation_id: str
    sender_id: str
    text: str
    is_group: bool = False
    message_id: str = ""
    sender_name: str = ""
    images: tuple[ChannelImage, ...] = ()
    # What came with the message but is not the person's own words: a quoted message, a placeholder for an
    # image, and what became of the files they sent (where each was saved, a short text file's text). The
    # model sees it beside ``text``; it is never taken as their words (a job's request, the task record, /new).
    attachments: str = ""
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    # Set only by the transport from explicit local configuration, never from message text.
    local_tools: bool = False


@dataclass(frozen=True)
class FilePolicy:
    """Whether channel_send_file may send a local file in a channel, to whom, and from where."""

    enabled: bool
    recipients: tuple[str, ...]
    roots: tuple[str, ...]
    max_bytes: int


ReplySink = Callable[[str], Awaitable[None]]
MessageHandler = Callable[[ChannelMessage, ReplySink | None], Awaitable[str]]


@dataclass(frozen=True)
class ProgressSink:
    """Send progress and optionally journal the completed answer before router teardown.

    Only the adapter dispatches the final message, after the handler returns.
    """

    send: ReplySink
    save_reply: ReplySink | None = None

    async def __call__(self, text: str) -> None:
        await self.send(text)


class ChannelAdapter(ABC):
    """Lifecycle owned by :class:`ChannelManager`."""

    name: str
    startup_error = ""  # A safe reason code for a failed start, cleared on retry.

    def __init__(self, handler: MessageHandler):
        self.handler = handler

    @abstractmethod
    async def start(self) -> None:
        ...

    @abstractmethod
    async def stop(self) -> None:
        ...

    @property
    @abstractmethod
    def running(self) -> bool:
        ...
