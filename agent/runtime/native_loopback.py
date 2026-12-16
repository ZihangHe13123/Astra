"""One approved HTTP exchange with an identified IPv4 loopback service."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import re
import socket

from agent.sandbox.native_listeners import LOOPBACK, check_port, listener_id
from . import approval_policy
from .native_http import Reply, json_body as json_body, send_request
from .unicode_guard import sensitive_approval_text

_LOCAL = re.compile(
    r"http://(127\.0\.0\.1|localhost):([1-9][0-9]{3,4})(/[a-zA-Z0-9._~/-]*(?:\?[a-zA-Z0-9._~=&+-]+)?)?"
)


class ServiceChanged(ValueError):
    pass


def address(url: str) -> tuple[int, str]:
    match = _LOCAL.fullmatch(url)
    if not match or len(url) > 1024:
        raise ValueError("Use an explicit http://127.0.0.1:PORT/path without credentials, fragments or encoded paths")
    port, target = int(match[2]), match[3] or "/"
    if "//" in target or any(part.startswith(".") for part in target.split("/")) or sensitive_approval_text(target):
        raise ValueError("Use a plain local API path without private parameters or dot segments")
    check_port(port)
    check_domains(port)
    return port, target


def check_domains(port: int) -> None:
    for host in (LOOPBACK, "localhost"):
        approval_policy.url_boundary(f"http://{host}:{port}/")


@dataclass(frozen=True)
class Endpoint:
    port: int
    target: str
    identity: str

    @classmethod
    def capture(cls, url: str, *, preview=False) -> Endpoint:
        port, target = address(url)
        if preview and ("?" in target or not target.startswith("/api/") or target == "/api/"):
            raise ValueError("Preview integration requires one exact /api/... path without a query")
        return cls(port, target, listener_id(port))

    @property
    def url(self):
        return f"http://{LOOPBACK}:{self.port}{self.target}"

    def verify(self):
        check_domains(self.port)
        try:
            if listener_id(self.port) == self.identity:
                return
        except (ValueError, OSError):
            pass
        raise ServiceChanged("The approved local service changed or stopped. Submit a new request for the current service.")


async def exchange(endpoint: Endpoint, method: str, body: bytes, check: Callable[[], None]) -> Reply:
    """Never resolve a hostname, forward incoming headers, follow redirects, retry or pool connections."""
    async with asyncio.timeout(8):
        check()
        await asyncio.to_thread(endpoint.verify)
        check()
        reader, writer = await asyncio.open_connection(LOOPBACK, endpoint.port, family=socket.AF_INET)
        try:
            # A service may have changed while connect was pending. No application data
            # crosses the socket until the new check succeeds on the same connection.
            if writer.get_extra_info("peername") != (LOOPBACK, endpoint.port):
                raise ServiceChanged("Local peer changed")
            await asyncio.to_thread(endpoint.verify)
            check()
            reply = await send_request(reader, writer, f"{LOOPBACK}:{endpoint.port}", endpoint.target, method, body)
            check()
            return reply
        finally:
            writer.close()
