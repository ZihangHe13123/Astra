"""Execution properties of the bound backend and its live workspace mount."""

from __future__ import annotations

import os
from collections import deque
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath


@dataclass(frozen=True)
class WorkspaceMount:
    host: str
    guest: str = "/workspace"
    writable: bool = True

    def resolve(self, raw: str, cwd: PurePath | None):
        """Follow bind-mounted links in guest order, including '..' after a link.

        Outside the mount we know only the spelling. The execution-side check
        verifies that part in the container before allowing the program to run.
        """
        guest = PurePosixPath(self.guest)
        start = PurePosixPath(raw)
        if not start.is_absolute():
            if cwd is None:
                raise ValueError("Cannot determine the container working directory")
            start = PurePosixPath(cwd.as_posix()) / start
        current = PurePosixPath("/")
        pending = deque(start.parts[1:])
        links = []
        while pending:
            part = pending.popleft()
            if part == "..":
                current = current.parent
                continue
            current /= part
            if not current.is_relative_to(guest):
                continue
            host = Path(self.host).joinpath(*current.relative_to(guest).parts)
            if not host.is_symlink():
                continue
            info = host.lstat()
            link = os.readlink(host)
            links.append((str(current), link, info.st_dev, info.st_ino, info.st_ctime_ns))
            if len(links) > 40:
                raise ValueError("Container path has too many symlinks")
            dest = PurePosixPath(link)
            current = PurePosixPath("/") if dest.is_absolute() else current.parent
            pending.extendleft(reversed(dest.parts[1:] if dest.is_absolute() else dest.parts))
        mapped = Path(self.host).joinpath(*current.relative_to(guest).parts) if current.is_relative_to(guest) else None
        return start, current, mapped, tuple(links)


@dataclass(frozen=True)
class NativeWorkspaceMount(WorkspaceMount):
    """Translate operands only within the native backend's verified writable roots."""

    others: tuple[tuple[str, str], ...] = ()

    def views(self):
        return sorted(
            [WorkspaceMount(self.host, self.guest), *(WorkspaceMount(h, g) for h, g in self.others)],
            key=lambda m: len(PurePosixPath(m.guest).parts),
            reverse=True,
        )

    def resolve(self, raw, cwd):
        for view in self.views():
            logical, guest, host, links = view.resolve(raw, cwd)
            if links and host is None:
                raise ValueError("Cannot bind a WSL symlink across separately authorized roots")
            if host is not None:
                return logical, guest, host, links
        return super().resolve(raw, cwd)


@dataclass(frozen=True)
class SandboxCapabilities:
    isolates_host_os: bool
    allows_network: bool
    mount: WorkspaceMount | None = None

    direct_workspace: str | None = None
    allows_host_localhost: bool = False

    @property
    def mounts_host_workspace(self) -> bool:
        return self.mount is not None or self.direct_workspace is not None


LOCAL = SandboxCapabilities(False, True)
PRIVATE_VOLUME = SandboxCapabilities(True, False)


def capabilities_of(backend) -> SandboxCapabilities:
    # Legacy embedded executors without an isolation contract run as hosts.
    return getattr(backend, "capabilities", LOCAL)
