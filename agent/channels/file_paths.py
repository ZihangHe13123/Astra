"""Shared outbound file selection policy."""

from pathlib import Path

from .base import FilePolicy

_SENSITIVE_NAMES = {
    "credentials",
    "credentials.json",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
    "cookies",
    "login data",
}
_SENSITIVE_SUFFIXES = {".key", ".pem", ".pfx", ".p12"}
# Application data on macOS and Windows: tokens and browser stores live there.
_PRIVATE_DIRS = {"library", "appdata"}


def sensitive_file(path: Path, root: Path) -> bool:
    """Below a send root: hidden files and folders (.ssh, .env, .git, Astra's own .astra with the
    channel logins), application data, and files named or shaped like credentials."""
    parts = path.relative_to(root).parts
    return (
        any(part.startswith(".") for part in parts)
        or any(part.lower() in _PRIVATE_DIRS for part in parts[:-1])
        or path.name.lower() in _SENSITIVE_NAMES
        or path.suffix.lower() in _SENSITIVE_SUFFIXES
    )


def permits_snapshot(policy: FilePolicy | None, recipient: str, path: Path, size: int) -> bool:
    if not policy or not policy.enabled or recipient not in policy.recipients or size > policy.max_bytes:
        return False
    for value in policy.roots:
        root = Path(value).expanduser().resolve()
        if path.is_relative_to(root):
            return not sensitive_file(path, root)
    return False
