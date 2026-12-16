"""Host-private storage and the macOS management endpoints displayed by Native status."""

from __future__ import annotations

import os
import subprocess
import sys
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def control_directory() -> Path:
    if sys.platform == "win32":
        root = Path(os.environ.get("LOCALAPPDATA", ""))
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("Cannot identify Windows local application data")
        directory = root / "AstraNative" / "control"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.resolve() != directory or directory.stat().st_file_attributes & 0x400:
            raise ValueError("Unsafe Windows Native control directory")
        return directory
    if sys.platform == "darwin":
        path = subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_DIR"], text=True, timeout=3).strip()
        root = Path(path).resolve(strict=True)
    elif sys.platform == "linux":
        if os.geteuid() == 0:
            raise ValueError("Native requires an unprivileged Linux account")
        root = Path.home().resolve(strict=True) / ".local" / "state"
        # Check before creating anything, so a planted link is never followed.
        if root.resolve() != root:
            raise ValueError("Cannot pin the Linux Native control directory")
        root.mkdir(mode=0o700, exist_ok=True, parents=True)
    else:
        raise ValueError("Native execution is not available on this platform")
    if not root.is_absolute() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022:
        raise ValueError("Cannot identify the private Native user directory")
    controller = root / "org.astra.native"
    controller.mkdir(mode=0o700, exist_ok=True)
    if controller.is_symlink() or controller.stat().st_uid != os.getuid() or controller.stat().st_mode & 0o077:
        raise ValueError("Unsafe Native control directory")
    return controller


def configured_ports() -> tuple[int, ...]:
    # These are labels for the status screen and candidates for the trusted probe.
    # The shipping filter denies all host ports, including dynamically registered ones.
    ports = {
        8900,
        8901,
        8089,
        8930,
        int(os.getenv("ASTRA_API_PORT", "8900")),
        int(os.getenv("ASTRA_PHONE_PORT", "8930")),
    }
    if any(not 1 <= p <= 65535 for p in ports):
        raise ValueError("Native requires fixed management ports in 1..65535")
    return tuple(sorted(ports))
