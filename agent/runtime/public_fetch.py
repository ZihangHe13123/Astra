"""Bounded requests for untrusted page URLs; configured service endpoints use their own clients."""
from __future__ import annotations

import asyncio
import codecs
from contextvars import ContextVar
from html.parser import HTMLParser
import ipaddress
import re
import socket
import ssl
import zlib
from typing import Any
from urllib.parse import urljoin, urlsplit

from .tools.approval import normalized_origin

private_url_origins: ContextVar[frozenset[str]] = ContextVar("private_url_origins", default=frozenset())
MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_REDIRECTS = 5
_CHARSET = re.compile(r"""(?:^|;)\s*charset\s*=\s*['"]?([a-z0-9_.-]+)""", re.I)
_TEXT_APPLICATIONS = {
    "application/json", "application/xml", "application/javascript", "application/x-javascript",
    "application/x-ndjson", "application/ld+json", "application/yaml", "application/x-yaml",
    "application/x-www-form-urlencoded", "application/toml",
}
# File servers often give README files, checksums and source files a download
# type. Only accept these after checking the complete size-limited response.
_UTF8_DOWNLOADS = {
    "application/octet-stream", "binary/octet-stream", "application/x-octet-stream",
    "application/x-download", "application/force-download", "application/x-sh",
    "application/x-shellscript", "application/x-bash", "application/sql", "application/x-sql",
}
# These already accepted formats keep their charset and BOM handling. Their
# literal tags and indentation are file content, even on very short responses.
_LITERAL_TEXT = {"text/plain", "text/x-sh", "text/x-shellscript", "text/x-bash", "text/x-sql", "text/sql"}


class NonTextPage(ValueError):
    """The page reader received a file rather than readable text."""


class TextDownload(str):
    """A complete text file. Preserve literal tags, columns and indentation."""


class _MetaCharset(HTMLParser):
    charset = ""

    def handle_starttag(self, tag, attrs):
        if tag != "meta" or self.charset:
            return
        values = dict(attrs)
        self.charset = (values.get("charset") or "").strip()
        if not self.charset and (values.get("http-equiv") or "").strip().lower() == "content-type":
            if match := _CHARSET.search(values.get("content") or ""):
                self.charset = match[1]


def _decode_page(body: bytes, content_type: str) -> str:
    media = content_type.partition(";")[0].strip().lower()
    download = media in _UTF8_DOWNLOADS
    if media and not (download or media.startswith("text/") or media in _TEXT_APPLICATIONS
                      or media.endswith(("+json", "+xml"))):
        label = media if re.fullmatch(r"[a-z0-9.+-]{1,32}/[a-z0-9.+-]{1,64}", media) else "binary"
        raise NonTextPage(f"Non-text response ({label})")
    if (body.startswith((b"%PDF-", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a",
                         b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"\x1f\x8b"))
            or (body.startswith(b"RIFF") and body[8:12] in {b"WEBP", b"WAVE", b"AVI "})):
        raise NonTextPage("Non-text response (binary file signature)")
    if download:
        try:
            text = body.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise NonTextPage("Non-text response (binary content)") from None
    else:
        text = _decode_text(body, media, content_type)
    if download or media in _LITERAL_TEXT:
        if re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f]", text):
            raise NonTextPage("Non-text response (binary content)")
        return TextDownload(text)
    return text


def _decode_text(body: bytes, media: str, content_type: str) -> str:
    # A byte-order mark takes precedence over transport and HTML declarations.
    for marks, name in (((codecs.BOM_UTF32_BE, codecs.BOM_UTF32_LE), "utf-32"),
                        ((codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE), "utf-16"),
                        ((codecs.BOM_UTF8,), "utf-8-sig")):
        if body.startswith(marks):
            return body.decode(name, errors="replace")
    prefix = body[:4096]
    if match := _CHARSET.search(content_type):
        charset = match[1]
    elif media in {"", "text/html", "application/xhtml+xml"} and b"<meta" in prefix.lower():
        parser = _MetaCharset()
        parser.feed(prefix.decode("latin-1"))
        charset = parser.charset
    else:
        charset = ""
    if b"\x00" in prefix and not charset.lower().startswith(("utf-16", "utf-32")):
        raise NonTextPage("Non-text response (binary content)")
    if charset:
        try:
            codec = codecs.lookup(charset).name
            return body.decode("gb18030" if codec in {"gbk", "gb2312"} else codec, errors="replace")
        except (LookupError, ValueError):
            pass
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("gb18030", errors="replace")


class PageTLSContext(ssl.SSLContext):
    """Verify the original hostname when a proxy tunnels to a pinned IP.

    httpcore's direct connection honors sni_hostname, but its proxy tunnel uses
    the CONNECT host. Each page origin therefore owns a separate client/pool.
    """
    def __new__(cls, hostname: str):
        return super().__new__(cls, ssl.PROTOCOL_TLS_CLIENT)

    def __init__(self, hostname: str):
        import certifi
        self.hostname = hostname
        self.load_verify_locations(cafile=certifi.where())

    def wrap_bio(self, incoming, outgoing, server_side=False, server_hostname=None, session=None):
        if server_hostname:
            try:
                ipaddress.ip_address(server_hostname)
            except ValueError:
                pass
            else:
                server_hostname = self.hostname
        return super().wrap_bio(incoming, outgoing, server_side=server_side,
                                server_hostname=server_hostname, session=session)


def page_wire_url(url: str) -> str:
    """Use the policy's ASCII host spelling for DNS, HTTP Host and TLS, including on redirects."""
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.hostname.isascii():
        return url
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Invalid page URL (HTTP(S), without credentials, required)")
    from .approval_policy import hostname

    host = hostname(parsed.hostname)
    authority = f"{host}:{parsed.port}" if parsed.port is not None else host
    return parsed._replace(netloc=authority).geturl()


async def resolve_page_target(url: str, *, public_only: bool = False) -> tuple[str, str]:
    """Return a validated address and original HTTP Host. Connect to this address, without resolving again."""
    parsed = urlsplit(page_wire_url(url))
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Invalid page URL (HTTP(S), without credentials, required)")
    host = parsed.hostname.rstrip(".").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    permitted = not public_only and normalized_origin(url) in private_url_origins.get()
    if not permitted and (host == "localhost" or host.endswith((".localhost", ".local", ".internal"))):
        raise ValueError("Private page target requires explicit approval")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(ipaddress.ip_address(info[4][0]) for info in infos))
    if not addresses:
        raise ValueError("Page hostname did not resolve")
    if not permitted and any(not address.is_global or address.is_multicast for address in addresses):
        raise ValueError("Private page target requires explicit approval")
    if public_only and any(
        isinstance(address, ipaddress.IPv6Address) and (
            address not in ipaddress.IPv6Network("2000::/3") or address.scope_id is not None
            or address.sixtofour is not None or address.teredo is not None
        ) for address in addresses
    ):
        raise ValueError("Public downloads require ordinary global unicast addresses")
    # Reject mixed public/private DNS answers as well. A single approved address is pinned.
    address = next((str(value) for value in addresses if value.version == 4), str(addresses[0]))
    authority = f"[{host}]" if ":" in host else host
    if parsed.port is not None:
        authority += f":{parsed.port}"
    return address, authority


async def fetch_page_text(client: Any, url: str, *, timeout: float, same_origin: bool = False,
                          max_bytes: int = MAX_PAGE_BYTES, public_only: bool = False) -> str:
    """Check every hop, pin DNS, preserve TLS/Host, and bound decoded response bytes."""
    import httpx

    wire_url = page_wire_url(url)
    original = normalized_origin(wire_url)
    async with asyncio.timeout(timeout):
        from .approval_policy import url_boundary
        for hop in range(MAX_REDIRECTS + 1):
            url_boundary(url)
            if public_only:
                address, authority = await resolve_page_target(url, public_only=True)
            else:
                address, authority = await resolve_page_target(url)
            target = httpx.URL(wire_url).copy_with(host=address)
            # httpcore uses sni_hostname for TLS and certificate validation; the TCP/CONNECT target
            # remains the pinned IP, including when using a configured HTTP proxy.
            active_client: Any = client(wire_url) if callable(client) else client
            url_boundary(url)
            async with active_client.stream("GET", target, timeout=timeout, follow_redirects=False,
                                     headers={"Host": authority, "Accept-Encoding": "identity"},
                                     extensions={"sni_hostname": urlsplit(wire_url).hostname}) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("Redirect response has no Location")
                    destination = urljoin(url, location)
                    url_boundary(destination)
                    wire_url = page_wire_url(destination)
                    if same_origin and normalized_origin(wire_url) != original:
                        raise ValueError(f"Cross-origin redirect blocked before request: {url} -> {destination}")
                    if hop == MAX_REDIRECTS:
                        raise ValueError("Too many page redirects")
                    url = destination
                    continue
                response.raise_for_status()
                encoding = response.headers.get("content-encoding", "identity").lower().strip()
                if encoding not in {"", "identity", "gzip", "deflate"}:
                    raise ValueError("Unsupported page content encoding")
                decoder = zlib.decompressobj(31 if encoding == "gzip" else 15) if encoding in {"gzip", "deflate"} else None
                chunks, size, wire_size = [], 0, 0
                async for raw in response.aiter_raw(chunk_size=64 * 1024):
                    wire_size += len(raw)
                    if wire_size > max_bytes:
                        raise ValueError(f"Page response exceeds {max_bytes} bytes")
                    chunk = decoder.decompress(raw, max_bytes - size + 1) if decoder else raw
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError(f"Page response exceeds {max_bytes} bytes")
                    chunks.append(chunk)
                if decoder is not None and not decoder.eof:
                    raise ValueError("Incomplete compressed page response")
                return _decode_page(b"".join(chunks), response.headers.get("content-type", ""))
    raise ValueError("No page response")
