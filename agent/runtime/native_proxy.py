"""A per-launch reverse proxy. Only the broker chooses the upstream authority."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import re
import secrets
import sys

import h11

from .approval_policy import PolicyDenied
from .native_public_http import PublicRequest, exchange_public

_MAX_HEAD = 8192
_FORBIDDEN = b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
_FAILED = b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"


async def route(permit, raw: bytes, *, prefix: str = "") -> bytes:
    """Parse exactly one origin-form read. Never forward guest headers, even on the same origin."""
    if len(raw) > _MAX_HEAD or not raw.endswith(b"\r\n\r\n"):
        return _FORBIDDEN
    try:
        conn = h11.Connection(h11.SERVER, max_incomplete_event_size=_MAX_HEAD)
        conn.receive_data(raw)
        first = conn.next_event()
        if (not isinstance(first, h11.Request) or first.method not in {b"GET", b"HEAD"}
                or not isinstance(conn.next_event(), h11.EndOfMessage) or conn.trailing_data[0]):
            return _FORBIDDEN
        headers = dict(first.headers)
        if (any(key in headers for key in (b"authorization", b"proxy-authorization", b"cookie", b"upgrade",
                                           b"transfer-encoding", b"expect", b"origin"))
                or headers.get(b"content-length", b"0") != b"0"):
            return _FORBIDDEN
        host = headers.get(b"host", b"")
        if prefix:
            if host != b"localhost":
                return _FORBIDDEN
        elif not re.fullmatch(rb"127\.0\.0\.1:[1-9][0-9]{0,4}", host):
            return _FORBIDDEN
        target = first.target.decode("ascii")
        if not target.startswith(prefix + "/"):
            return _FORBIDDEN
        request = PublicRequest.prepare(permit.origin + target[len(prefix):], first.method.decode("ascii"))
        permit.accept(request)

        def current():
            permit.check_request(request.url)

        reply = await exchange_public(request, current)
        current()
        media = reply.media if re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", reply.media) else "text/plain"
        head = h11.Response(status_code=reply.status, headers=[
            (b"Content-Type", media.encode("ascii")), (b"Cache-Control", b"no-store"),
            (b"Connection", b"close"), (b"Content-Length", str(len(reply.content)).encode()),
        ])
        return b"".join(conn.send(event) or b"" for event in (
            head, h11.Data(data=reply.content), h11.EndOfMessage(),
        ))
    except (ValueError, PolicyDenied, RuntimeError):
        return _FORBIDDEN
    except (OSError, h11.ProtocolError):
        return _FAILED


@asynccontextmanager
async def unix_proxy(permit, path):
    """Allow the macOS program tree to reach one filesystem socket, never a host TCP port."""
    if sys.platform != "darwin":
        raise ValueError("Native Unix proxy requires macOS")
    permit.check()
    prefix = "/" + secrets.token_urlsafe(24)
    active = set()
    closed = False

    async def serve(reader, writer):
        try:
            async with asyncio.timeout(3):
                head = await reader.readuntil(b"\r\n\r\n")
            result = await route(permit, head, prefix=prefix)
            writer.write(result)
            await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
            pass
        finally:
            writer.close()

    def connected(reader, writer):
        if closed or len(active) >= 4:
            writer.close()
            return
        task = asyncio.create_task(serve(reader, writer))
        active.add(task)
        task.add_done_callback(active.discard)

    server = await getattr(asyncio, "start_unix_server")(connected, path=str(path), limit=_MAX_HEAD, backlog=4)
    try:
        yield {"ASTRA_PROXY_URL": "http://localhost" + prefix, "ASTRA_PROXY_SOCKET": str(path),
               "ASTRA_PROXY_ORIGIN": permit.origin}
    finally:
        closed = True
        server.close()
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        await server.wait_closed()
