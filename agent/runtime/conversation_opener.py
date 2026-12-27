"""The personal thread asks the desktop to open a conversation in a project, to hand it a task.

Only the desktop opens conversations (each is a backend it starts), so the personal thread's backend
names a folder (a path, or a project's name as the desktop lists it) and the desktop answers with the
new conversation's session, or why it could not (specs/personal-thread.md D6). It can also name a saved
session, which the desktop opens again with its history. The task itself then goes through the local
mailbox (agent/runtime/peer_link.py) like any other.

For an agent outside Astra (agent/runtime/external_agents.py) it asks for a copy of the project alone, and no
conversation opens.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable

OPEN_TIMEOUT_SECONDS = 30.0
# A copy of the project is checked out first; a large repository takes a while.
COPY_TIMEOUT_SECONDS = 150.0
# How long the new conversation's backend may take to start and join the mailbox.
OPENED_JOIN_SECONDS = 45.0


class ConversationOpenError(RuntimeError):
    pass


class ConversationOpener:
    """Pairs each request to open a conversation with the desktop's answer to it."""

    def __init__(self, send: Callable[[dict], None], *, timeout: float = OPEN_TIMEOUT_SECONDS) -> None:
        self._send = send
        self._timeout = timeout
        self._pending: dict[str, asyncio.Future[dict]] = {}
        self._copies: set[str] = set()  # the requests among them for a copy alone

    async def request(self, where: str = "", *, session: str = "", isolated: bool = False, model: str = "",
                      copy_only: bool = False) -> dict:
        """Ask the desktop to open a conversation in ``where``, or the saved ``session`` again. Returns its
        ``session`` and ``workspace``, and with ``isolated`` the ``branch`` of the copy it works in.
        ``copy_only``: only make such a copy. Returns its ``workspace`` and ``branch``, and the ``project`` it is of."""
        where = str(where or "").strip()
        if not session and (not where or len(where) > 1000):
            raise ConversationOpenError("Name the project folder: a path, or a project's name as the desktop lists it.")
        request_id = uuid.uuid4().hex
        future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        if copy_only:
            self._copies.add(request_id)
        try:
            self._send({"type": "open_conversation_request", "request_id": request_id, "where": where,
                        **({"session": session} if session else {}), **({"isolated": True} if isolated else {}),
                        **({"model": model} if model else {}), **({"copy_only": True} if copy_only else {})})
            return await asyncio.wait_for(future, COPY_TIMEOUT_SECONDS if isolated or copy_only else self._timeout)
        except asyncio.TimeoutError:
            raise ConversationOpenError(
                "The desktop did not finish the copy of the project in time, so nothing was started. The copy may still appear "
                "on a branch astra/…." if copy_only else "The desktop did not open the conversation in time.") from None
        finally:
            self._pending.pop(request_id, None)
            self._copies.discard(request_id)

    def resolve(self, command: dict) -> bool:
        """Settle the request the desktop's answer names. False when nothing is waiting for it."""
        request_id = str(command.get("request_id") or "")
        future = self._pending.get(request_id)
        if future is None or future.done():
            return False
        error, session, workspace = command.get("error"), command.get("session"), command.get("workspace")
        if isinstance(error, str) and error.strip():
            future.set_exception(ConversationOpenError(error.strip()[:500]))
        elif request_id in self._copies:
            copy = {key: str(command.get(key) or "") for key in ("workspace", "branch", "project")}
            if all(copy.values()):
                future.set_result(copy)
            else:
                future.set_exception(ConversationOpenError("The desktop's answer named no copy of the project."))
        elif isinstance(session, str) and session.strip():
            future.set_result({"session": session.strip(), "workspace": str(workspace or ""),
                               "branch": str(command.get("branch") or "")})
        else:
            future.set_exception(ConversationOpenError("The desktop's answer named no conversation."))
        return True
