"""Private per-project blobs. Only verified copies ever enter an offline Native install."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat
import tempfile

import httpx

from . import approval_policy, public_fetch
from .native_locks import MAX_FILE, MAX_TOTAL, NPM, PYPI, Artifact


class ArtifactError(ValueError):
    pass


def _check_size(item: Artifact, size: int) -> None:
    if not 0 < size <= MAX_FILE or item.size is not None and size != item.size:
        raise ArtifactError(f"Unexpected package size for {item.label}")


def _check_digest(item: Artifact, digest: str) -> None:
    if digest != item.digest:
        raise ArtifactError(f"Integrity check failed for {item.label}. No install was started.")


def _verified_copy(path: Path, item: Artifact, destination: Path | None = None) -> int:
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ArtifactError(f"Unsafe cached package for {item.label}")
    _check_size(item, before.st_size)
    digest = hashlib.new(item.algorithm)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as source:
        if not os.path.samestat(before, os.fstat(fd)):
            raise ArtifactError("Cached file changed during verification")
        output = destination.open("xb") if destination else None
        try:
            size = 0
            while chunk := source.read(256 * 1024):
                size += len(chunk)
                if size > before.st_size:
                    raise ArtifactError("Cached file changed during verification")
                digest.update(chunk)
                if output:
                    output.write(chunk)
        finally:
            if output:
                output.close()
    _check_size(item, size)
    _check_digest(item, digest.hexdigest())
    return size


@dataclass(frozen=True)
class Cache:
    control: Path
    project: str
    origin: str

    def folder(self, *, create=False) -> Path:
        folder = self.control
        for component in ("dependencies-v1", self.project, self.origin):
            folder /= component
            if create:
                folder.mkdir(mode=0o700, exist_ok=True)
            if os.path.lexists(folder):
                info = folder.lstat()
                if (not stat.S_ISDIR(info.st_mode) or folder.resolve(strict=True) != folder
                        or os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077)):
                    raise ArtifactError("Unsafe Native dependency cache directory")
        return folder

    def inspect(self, items: tuple[Artifact, ...]) -> tuple[tuple[Artifact, ...], int]:
        folder = self.folder()
        missing = []
        total = 0
        for item in items:
            path = folder / item.digest
            if not os.path.lexists(path):
                missing.append(item)
            else:
                total += _verified_copy(path, item)
            if total > MAX_TOTAL:
                raise ArtifactError("Cached packages exceed the per-install limit")
        return tuple(missing), total

    def stage(self, items: tuple[Artifact, ...], target: Path) -> None:
        folder = self.folder()
        total = 0
        copied = set()
        for item in items:
            if item.filename in copied:
                continue
            total += _verified_copy(folder / item.digest, item, target / item.filename)
            if total > MAX_TOTAL:
                raise ArtifactError("Staged packages exceed the per-install limit")
            copied.add(item.filename)
        if self.origin == PYPI:
            (target / "requirements.txt").write_text("".join(
                f"{a.name}=={a.version} --hash=sha256:{a.digest}\n" for a in items
            ), encoding="ascii")

    async def download(self, missing: tuple[Artifact, ...], cached_bytes: int, check: Callable[[], None]) -> None:
        if not missing:
            return
        if self.origin not in {NPM, PYPI}:
            raise ArtifactError("Unsupported package registry")
        for item in missing:
            if not item.url.startswith(f"https://{self.origin}/"):
                raise ArtifactError("Package origin differs from the approved registry")
            approval_policy.url_boundary(item.url)
        check()
        folder = self.folder(create=True)
        # Pin a single public endpoint for this origin and batch. Never inherit page approvals,
        # proxy settings, ambient credentials, cookies or project registry configuration.
        address, authority = await public_fetch.resolve_page_target(missing[0].url, public_only=True)
        context = public_fetch.PageTLSContext(self.origin)
        budget = MAX_TOTAL - cached_bytes
        gate = asyncio.Semaphore(4)

        async def transfer(client: httpx.AsyncClient, item: Artifact):
            nonlocal budget
            async with gate:
                check()
                approval_policy.url_boundary(item.url)
                request = httpx.Request(
                    "GET", httpx.URL(item.url).copy_with(host=address),
                    headers={"Host": authority, "Accept-Encoding": "identity"},
                    extensions={"sni_hostname": self.origin},
                )
                response = await client.send(request, stream=True, follow_redirects=False)
                temporary = None
                try:
                    if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                        raise ArtifactError(f"{item.label} unavailable (HTTP {response.status_code}). Redirects are disabled.")
                    declared = response.headers.get("content-length")
                    if declared is not None:
                        _check_size(item, int(declared))
                    digest = hashlib.new(item.algorithm)
                    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as output:
                        temporary = Path(output.name)
                        size = 0
                        async for chunk in response.aiter_bytes(128 * 1024):
                            budget -= len(chunk)
                            size += len(chunk)
                            if budget < 0 or size > MAX_FILE or item.size is not None and size > item.size:
                                raise ArtifactError(f"Download limit exceeded for {item.label}")
                            digest.update(chunk)
                            output.write(chunk)
                    _check_size(item, size)
                    _check_digest(item, digest.hexdigest())
                    check()
                    approval_policy.url_boundary(item.url)
                    os.replace(temporary, folder / item.digest)
                    temporary = None
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
                    await response.aclose()

        async with httpx.AsyncClient(verify=context, trust_env=False, timeout=25) as client:
            try:
                async with asyncio.TaskGroup() as group:
                    for item in missing:
                        group.create_task(transfer(client, item))
            except ExceptionGroup as exc:
                # TaskGroup has cancelled and drained siblings, including their partial files.
                raise exc.exceptions[0] from None
