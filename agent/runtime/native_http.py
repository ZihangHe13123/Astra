"""Bounded HTTP/1.1 messages for a single already-verified Native connection."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json

import h11

from .unicode_guard import sensitive_approval_text

MAX_BODY = 16 * 1024
MAX_REPLY = 1024 * 1024


def json_body(method: str, body: dict | None, *, limit: int = MAX_BODY) -> bytes:
    if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}:
        raise ValueError("Unsupported HTTP method")
    if body is None:
        return b""
    if method not in {"POST", "PUT", "PATCH"} or not isinstance(body, dict):
        raise ValueError("Only POST, PUT and PATCH accept a JSON object")
    data = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    encoded = data.encode()
    if len(encoded) > limit or sensitive_approval_text(data):
        raise ValueError(f"Use a small JSON object without credentials (maximum {limit} bytes)")
    return encoded


@dataclass(frozen=True)
class Reply:
    status: int
    media: str
    content: bytes


class ResponseRejected(ValueError):
    """A response arrived but cannot be returned through the Native API boundary."""


async def _response(reader: asyncio.StreamReader, conn: h11.Connection) -> Reply:
    content = bytearray()
    received = 0
    status = 0
    media = ""
    while True:
        event = conn.next_event()
        if event is h11.NEED_DATA:
            data = await reader.read(64 * 1024)
            received += len(data)
            if received > MAX_REPLY + 64 * 1024:
                raise ResponseRejected("HTTP response exceeds the byte limit")
            conn.receive_data(data)
        elif isinstance(event, h11.Response):
            status = event.status_code
            if 300 <= status < 400:
                raise ResponseRejected(f"Service returned HTTP {status}. Redirects are disabled.")
            names = [name for name, _ in event.headers]
            if any(names.count(name) > 1 for name in (b"content-type", b"content-encoding")):
                raise ResponseRejected("Ambiguous HTTP response headers")
            headers = dict(event.headers)
            if headers.get(b"content-encoding", b"identity").lower() != b"identity":
                raise ResponseRejected("Only uncompressed responses are supported")
            media = headers.get(b"content-type", b"").decode("ascii").partition(";")[0].lower().strip()
        elif isinstance(event, h11.Data):
            content.extend(event.data)
            if len(content) > MAX_REPLY:
                raise ResponseRejected("HTTP response exceeds 1 MiB")
        elif isinstance(event, h11.EndOfMessage) and status:
            if content and not (media.startswith("text/") or media == "application/json" or media.endswith("+json")):
                raise ResponseRejected("Only text and JSON HTTP responses are supported")
            return Reply(status, media, bytes(content))
        else:
            raise ResponseRejected("Unsupported response from the HTTP service")


async def send_request(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                       authority: str, target: str, method: str, body: bytes, *, public: bool = False) -> Reply:
    """Use origin form and fixed headers. No caller-supplied credentials or automatic redirects."""
    headers = [
        (b"Host", authority.encode("ascii")),
        (b"Connection", b"close"), (b"Accept-Encoding", b"identity"),
    ]
    if public:
        headers.append((b"User-Agent", b"Astra-Native"))
    if body:
        headers.extend([(b"Content-Type", b"application/json"), (b"Content-Length", str(len(body)).encode())])
    conn = h11.Connection(h11.CLIENT, max_incomplete_event_size=16 * 1024)
    writer.write(conn.send(h11.Request(method=method.encode(), target=target.encode("ascii"), headers=headers)) or b"")
    if body:
        writer.write(conn.send(h11.Data(data=body)) or b"")
    writer.write(conn.send(h11.EndOfMessage()) or b"")
    await writer.drain()
    return await _response(reader, conn)
