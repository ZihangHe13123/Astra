"""One authorized public HTTPS exchange. No proxy, cookies, credentials, redirects or retries."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import ipaddress
import re
import socket

import h11

from . import approval_policy
from .native_http import Reply, json_body, send_request
from .public_fetch import PageTLSContext, resolve_page_target
from .unicode_guard import find_hidden_unicode, sensitive_approval_text

_URL = re.compile(
    r"https://([a-z0-9.-]+)(?::(443|8443))?(/[a-zA-Z0-9._~/-]*(?:\?[a-zA-Z0-9._~=&+-]+)?)?"
)
_PRIVATE_FIELD = re.compile(r'(?i)(?:[?&"])(?:auth(?:orization)?|cookie|session(?:id)?|key|sig(?:nature)?|jwt|pwd)(?:=|":)')
_READ = {"GET", "HEAD"}


class PublicTargetRejected(ValueError):
    """The requested origin could not be validated as a public HTTPS endpoint."""


@dataclass(frozen=True)
class PublicRequest:
    url: str
    host: str
    port: int
    target: str
    method: str
    body: bytes

    @classmethod
    def prepare(cls, url: str, method: str = "GET", body: dict | None = None) -> PublicRequest:
        # Parse once, without DNS or any other network activity before the user decides.
        match = _URL.fullmatch(url) if len(url) <= 512 else None
        if not match:
            raise ValueError("Use https://domain/path on port 443 or 8443 with a plain path and no credentials.")
        host, port, target = match.groups()
        target = target or "/"
        if (not re.search(r"\.[a-z]{2,63}$", host) or approval_policy.hostname(host) != host
                or host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".arpa", ".onion"))
                or any(label.startswith("xn--") for label in host.split("."))):
            raise ValueError("Use a public ASCII domain name, without an IP literal or local suffix.")
        if ("//" in target or any(part.startswith(".") or sensitive_approval_text(part) for part in target.split("/"))
                or sensitive_approval_text(host) or _PRIVATE_FIELD.search(target)):
            raise ValueError("Use a plain public API address without private parameters or dot segments.")
        data = json_body(method, body, limit=1024)
        text = data.decode()
        if _PRIVATE_FIELD.search(text) or find_hidden_unicode(text) or (text and not text.isprintable()):
            raise ValueError("Use a visible, credential-free JSON object of at most 1024 bytes.")
        return cls(url, host, int(port or "443"), target, method, data)

    @property
    def reviewable(self) -> bool:
        return self.method in _READ and self.port == 443 and "?" not in self.target and not self.body

    def named_in(self, message: str) -> bool:
        # A prefix of another URL (including a port, query, or userinfo) is insufficient.
        return bool(re.search(
            r"""(?<![a-zA-Z0-9_./:@?&#=%+~-])""" + re.escape(self.url)
            + r"""(?=$|[\s"'<>」』】）)，。！？、；,)\]\x60])""", message,
        ))


def public_arguments(args: dict) -> dict:
    """Only a validated plain read can be part of durable arguments or Auto evidence."""
    try:
        request = PublicRequest.prepare(args["url"], args.get("method", "GET"))
        if request.reviewable and "body" not in args:
            return {"url": request.url, "method": request.method}
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return {"request_local_placeholder": True}


class UnknownOutcome(ConnectionError):
    """A modifying request may already have arrived. Let the registry mark it non-replayable."""


async def exchange_public(request: PublicRequest, check: Callable[[], None]) -> Reply:
    sent = False
    try:
        async with asyncio.timeout(12):
            check()
            try:
                address, authority = await resolve_page_target(request.url, public_only=True)
            except ValueError as exc:
                raise PublicTargetRejected("The hostname must resolve exclusively to public addresses.") from exc
            ip = ipaddress.ip_address(address)
            family = socket.AF_INET if ip.version == 4 else socket.AF_INET6
            literal = f"[{ip}]" if ip.version == 6 else str(ip)
            pinned_url = f"https://{literal}:{request.port}/"
            approval_policy.url_boundary(pinned_url)
            tls = PageTLSContext(request.host)
            check()
            reader, writer = await asyncio.open_connection(
                address, request.port, family=family, flags=socket.AI_NUMERICHOST,
                ssl=tls, server_hostname=request.host,
            )
            try:
                peer = writer.get_extra_info("peername")
                if not peer or ipaddress.ip_address(peer[0]) != ip or peer[1] != request.port:
                    raise PublicTargetRejected("Unexpected HTTPS peer")
                # Recheck after TLS negotiation and immediately before writing any HTTP bytes.
                approval_policy.url_boundary(pinned_url)
                check()
                sent = True
                reply = await send_request(reader, writer, authority, request.target, request.method, request.body, public=True)
                check()
                return reply
            finally:
                writer.close()
    except (OSError, h11.ProtocolError, ValueError, RuntimeError, approval_policy.PolicyDenied) as exc:
        if sent and request.method not in _READ:
            raise UnknownOutcome("The public API write was sent but its result could not be confirmed.") from exc
        raise
