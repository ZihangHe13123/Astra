"""Small, immutable previews with a separate, optional one-route JSON integration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import Context, ContextVar
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import stat
from urllib.parse import quote, unquote

import h11

from agent.sandbox.native_listeners import LOOPBACK, check_port
from agent.sandbox.native_policy import NativeSandboxPolicy, directory_identity
from . import approval_policy
from .approval_time import continuous_now
from .native_inputs import read_input, visible
from .native_loopback import Endpoint, ServiceChanged, exchange
from .protected_files import installation_paths, protected_kind, safety_keys

_MAX_TOTAL = 64 * 1024 * 1024
_MAX_FILE = 16 * 1024 * 1024
_MAX_ENTRIES = 4096
_MIME = {
    ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".ico": "image/x-icon", ".webp": "image/webp", ".avif": "image/avif",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
    ".wasm": "application/wasm", ".webmanifest": "application/manifest+json",
}
_CSP = (
    "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; manifest-src 'self'; "
    "base-uri 'self'; frame-ancestors 'none'; form-action 'none'; worker-src 'none'; "
    "sandbox allow-scripts allow-same-origin"
)
_HEADERS = [
    (b"Cache-Control", b"no-store"), (b"X-Content-Type-Options", b"nosniff"),
    (b"Referrer-Policy", b"same-origin"), (b"Cross-Origin-Resource-Policy", b"same-origin"),
    (b"Content-Security-Policy", _CSP.encode()), (b"Connection", b"close"),
]


@dataclass(frozen=True)
class Snapshot:
    directory: Path
    identity: tuple[Path, int, int]
    files: dict[str, bytes]
    digest: str
    size: int


def snapshot(policy: NativeSandboxPolicy, directory: str, safety_paths=()) -> Snapshot:
    relative = Path(directory)
    if (not directory or not directory.isprintable() or relative.anchor or ".." in relative.parts
            or any(p.startswith(".") or p.lower() == "node_modules" for p in relative.parts)):
        raise ValueError("Select a visible workspace-relative build directory containing index.html")
    root = Path(policy.workspace) / relative
    visible(policy, root, tree=True)
    identity = directory_identity(root)
    if identity[0] != root:
        raise ValueError("Use the physical spelling of the build directory")
    protected = safety_keys(installation_paths(*safety_paths))
    pending = [root]
    files = {}
    size = scanned = 0
    while pending:
        folder = pending.pop()
        visible(policy, folder)
        if directory_identity(folder)[0] != folder:
            raise ValueError("Preview path changed during capture")
        with os.scandir(folder) as entries:
            for entry in entries:
                scanned += 1
                if scanned > _MAX_ENTRIES:
                    raise ValueError("Select a smaller build directory (at most 4,096 entries)")
                if (entry.name.startswith(".") or entry.name.casefold() == "node_modules"
                        or not entry.name.isprintable() or "\\" in entry.name or entry.is_symlink()):
                    continue
                path = Path(entry.path)
                info = entry.stat(follow_symlinks=False)
                if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or any(path.is_relative_to(p) for p in policy.private)
                        or protected_kind(path, path, protected)):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif path.suffix.lower() in _MIME and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    data = read_input(policy, path, limit=min(_MAX_FILE, _MAX_TOTAL - size))
                    files[path.relative_to(root).as_posix()] = data
                    size += len(data)
    if "index.html" not in files:
        raise ValueError("Missing ordinary index.html. Build Vite or React inside Native and preview its dist or build folder.")
    if directory_identity(root) != identity:
        raise ValueError("Preview directory changed during capture")
    manifest = [(name, hashlib.sha256(files[name]).hexdigest()) for name in sorted(files)]
    digest = hashlib.sha256(json.dumps(manifest).encode()).hexdigest()
    return Snapshot(root, identity, files, digest, size)


# A turn can spawn several tool tasks. Only an explicit, approved bounded session
# preview can outlive a successful reply. Interrupted turns always drop new leases.
_turn: ContextVar[list[Preview] | None] = ContextVar("native_preview_turn", default=None)


def begin_preview_turn():
    return _turn.set([])


def end_preview_turn(token, *, completed: bool) -> None:
    previews = _turn.get() or ()
    _turn.reset(token)
    for preview in previews:
        if not completed or preview.lifetime == "task":
            preview.close()


def _asset(raw: bytes) -> str:
    text = raw.decode("ascii").partition("?")[0]
    if not text.startswith("/") or "//" in text or "#" in text:
        raise ValueError("Invalid local path")
    decoded = unquote(text, errors="strict")
    if (not decoded.isprintable() or "\\" in decoded or "%" in decoded or "//" in decoded
            or any(part.startswith(".") for part in decoded.split("/"))):
        raise ValueError("Invalid local path")
    return decoded


class Preview:
    def __init__(self, store: PreviewStore, owner, snapshot: Snapshot, api: Endpoint | None, lifetime: str,
                 seconds: int, check: Callable[[], None], api_check: Callable[[], None]):
        self.store = store
        self.owner = owner
        self.snapshot = snapshot
        self.api = api
        self.lifetime = lifetime
        self.deadline = continuous_now() + seconds
        self.check = check
        self.api_check = api_check
        self.id = secrets.token_hex(8)
        self.prefix = "/" + secrets.token_urlsafe(24) + "/"
        self.server: asyncio.Server | None = None
        self.clients: set[asyncio.Task] = set()
        self.timer: asyncio.TimerHandle | None = None
        self.port = 0
        self.origin = ""
        self.closed = False
        self.loop = asyncio.get_running_loop()
        self.api_budget = 120

    def describe(self):
        return {
            "preview_id": self.id, "url": self.origin + self.prefix,
            "files": len(self.snapshot.files), "bytes": self.snapshot.size, "sha256": self.snapshot.digest,
            "lifetime": self.lifetime, "remaining_seconds": max(0, int(self.deadline - continuous_now())),
            "api": self.api.url if self.api else None,
        }

    async def open(self):
        # Use a clean callback context. In particular no per-call policy, grant,
        # foreground receipt or task-local sandbox binding may reach HTTP clients.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((LOOPBACK, 0))
            self.port = sock.getsockname()[1]
            check_port(self.port)
            self.origin = f"http://{LOOPBACK}:{self.port}"
            self.server = await self.loop.create_task(
                asyncio.start_server(self._accept, sock=sock, limit=16 * 1024), context=Context()
            )
            self._live()
            if len(self.store.active) >= 4:
                raise ValueError("Stop an existing preview before opening another")
            self.store.active[self.id] = self
            self.timer = self.loop.call_later(self.deadline - continuous_now(), self.close, context=Context())
            group = _turn.get()
            if group is not None:
                group.append(self)
            return self.describe()
        except BaseException:
            self.close()
            sock.close()
            raise

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.store.active.pop(self.id, None)
        if self.timer:
            self.timer.cancel()
        if self.server:
            self.server.close()
        for task in tuple(self.clients):
            if task is not asyncio.current_task(loop=self.loop):
                task.cancel()

    def _live(self):
        try:
            if self.closed or continuous_now() >= self.deadline:
                raise ValueError("Preview expired")
            check_port(self.port)
            self.check()
        except (OSError, ValueError, RuntimeError, approval_policy.PolicyDenied) as exc:
            self.close()
            raise ServiceChanged("Preview authorization changed or expired") from exc

    def _accept(self, reader, writer):
        if self.closed or len(self.clients) >= 12:
            writer.close()
            return
        task = self.loop.create_task(self._handle(reader, writer), context=Context())
        self.clients.add(task)
        task.add_done_callback(self.clients.discard)

    async def _handle(self, reader, writer):
        try:
            async with asyncio.timeout(12):
                raw = await reader.readuntil(b"\r\n\r\n")
                conn = h11.Connection(h11.SERVER)
                conn.receive_data(raw)
                event = conn.next_event()
                if not isinstance(event, h11.Request):
                    return
                try:
                    status, media, data, extra = await self._route(event)
                except (ServiceChanged, approval_policy.PolicyDenied):
                    self.close()
                    status, media, data, extra = 410, "text/plain", b"Local service changed", []
                except (ValueError, RecursionError):
                    status, media, data, extra = 404, "text/plain", b"Not found", []
                except (OSError, h11.ProtocolError):
                    status, media, data, extra = 502, "text/plain", b"Unavailable", []
                if status < 400:
                    self._live()
                headers = [*_HEADERS, *extra, (b"Content-Type", media.encode()), (b"Content-Length", str(len(data)).encode())]
                writer.write(conn.send(h11.Response(status_code=status, headers=headers)) or b"")
                if event.method != b"HEAD":
                    writer.write(conn.send(h11.Data(data=data)) or b"")
                writer.write(conn.send(h11.EndOfMessage()) or b"")
                await writer.drain()
        except (OSError, ValueError, h11.ProtocolError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    async def _route(self, request: h11.Request):
        headers = dict(request.headers)
        if (request.method not in (b"GET", b"HEAD") or request.http_version != b"1.1"
                or headers.get(b"host") != f"{LOOPBACK}:{self.port}".encode()
                or headers.get(b"origin", self.origin.encode()) != self.origin.encode()
                or b"transfer-encoding" in headers or b"service-worker" in headers
                or headers.get(b"content-length", b"0") != b"0"):
            return 403, "text/plain", b"Forbidden", []
        path = _asset(request.target)
        if not path.startswith(self.prefix):
            # Vite's default base is /. A request from the authenticated page
            # may redirect to a token-scoped asset. A bare path grants no access.
            referer = headers.get(b"referer", b"").decode("ascii")
            if (not referer.startswith(self.origin + self.prefix)
                    or path.startswith("/api/") and b"?" in request.target):
                raise ValueError("Missing preview capability")
            location = self.prefix + quote(path[1:], safe="/-._~")
            return 307, "text/plain", b"", [(b"Location", location.encode())]
        self._live()
        name = path[len(self.prefix):]
        if name.startswith("api/"):
            if (self.api is None or "/" + name != self.api.target or b"?" in request.target
                    or request.method != b"GET" or self.api_budget <= 0):
                raise ValueError("Unapproved API route")
            self.api_budget -= 1

            def check():
                self._live()
                self.api_check()

            reply = await exchange(self.api, "GET", b"", check)
            if reply.media != "application/json" and not reply.media.endswith("+json"):
                raise ValueError("The preview accepts only JSON")
            json.loads(reply.content.decode("utf-8"))
            return reply.status, "application/json", reply.content, []
        if not name or name.endswith("/"):
            name += "index.html"
        if name == "favicon.ico" and name not in self.snapshot.files:
            return 204, "image/x-icon", b"", []
        if name not in self.snapshot.files:
            if "text/html" in headers.get(b"accept", b"").decode("ascii") and not Path(name).suffix:
                name = "index.html"
            else:
                raise ValueError("Unknown asset")
        return 200, _MIME[Path(name).suffix.lower()], self.snapshot.files[name], []


class PreviewStore:
    def __init__(self):
        self.active: dict[str, Preview] = {}

    def for_owner(self, owner) -> dict[str, Preview]:
        available = {}
        for preview in tuple(self.active.values()):
            if preview.owner != owner:
                continue
            try:
                preview._live()
            except ServiceChanged:
                continue
            available[preview.id] = preview
        return available

    def close_all(self, *_args):
        for preview in tuple(self.active.values()):
            if preview.loop.is_closed():
                self.active.pop(preview.id, None)
            else:
                try:
                    current = asyncio.get_running_loop()
                except RuntimeError:
                    current = None
                if current is preview.loop:
                    preview.close()
                else:
                    preview.loop.call_soon_threadsafe(preview.close)
