"""Local receipts for the two project files published by a session handoff.

Sessions can disappear before a data wipe. Each receipt holds only the absolute
file name and a fingerprint of the original file identity and bytes. A refused
file keeps its receipt so a later wipe can find it without the session archive.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .paths import state_path
from .workspace_artifacts import is_directory_link

LEGACY = re.compile(r"([A-Za-z0-9_.-]{1,120})_\d{8}-\d{6}\.md")
STAMPED = re.compile(r"[A-Za-z0-9_.-]{1,120}_\d{8}-\d{6}-[0-9a-f]{16}\.md")


def _receipts() -> Path:
    path = state_path("handoff-receipts")
    if is_directory_link(path):
        raise OSError(f"{path} is a link")
    return path


@contextmanager
def _staged(path: Path, data: bytes) -> Iterator[Path]:
    fd, name = tempfile.mkstemp(dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        yield tmp
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def fingerprint(path: Path) -> str:
    if is_directory_link(path) or not stat.S_ISREG(path.lstat().st_mode):
        return ""
    with path.open("rb") as handle:
        info = os.fstat(handle.fileno())
        digest = hashlib.file_digest(handle, "sha256")
    # A hand-edited document, or even a new copy with the same bytes, is no
    # longer proven to be the file we published.
    digest.update(f":{info.st_dev}:{info.st_ino}".encode("ascii"))
    return digest.hexdigest()


@dataclass(frozen=True)
class HandoffDocument:
    path: Path
    signature: str  # Empty records a refusal; it never authorizes deletion.
    aliases: tuple[HandoffDocument, ...] = ()

    @property
    def receipt(self) -> Path:
        key = hashlib.sha256(os.fsencode(self.path)).hexdigest()
        return _receipts() / f"{key}.json"

    def remember(self) -> None:
        receipt = self.receipt
        receipt.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _staged(receipt, json.dumps([str(self.path), self.signature]).encode("ascii")):
            pass

    def matches(self) -> bool:
        # A later publication may have replaced latest.md through another
        # spelling of the same directory. Only a matching receipt owns it.
        signatures = {doc.signature for doc in (self, *self.aliases) if doc.signature}
        return bool(signatures) and fingerprint(self.path) in signatures


def publish(folder: Path, stem: str, text: str) -> Path:
    """Mark new dated files distinctly so another installation cannot adopt them as legacy."""
    stamped = folder / f"{stem}-{uuid.uuid4().hex[:16]}.md"
    data = text.encode("utf-8")
    for path in (stamped, folder / "latest.md"):
        with _staged(path, data) as staged:
            HandoffDocument(Path(os.path.abspath(path)), fingerprint(staged)).remember()
    return stamped


def recorded_handoffs() -> dict[str, dict[Path, HandoffDocument]]:
    """Read only the private receipts. Project paths are checked by the caller before use."""
    folder = _receipts()
    try:
        entries = list(folder.iterdir())
    except FileNotFoundError:
        return {}
    # WindowsPath equality ignores case even on case-sensitive volumes.
    # Keep each spelling until the caller has verified directory identities.
    result: dict[str, dict[Path, HandoffDocument]] = {}
    for receipt in entries:
        if not re.fullmatch(r"[0-9a-f]{64}\.json", receipt.name):
            continue
        try:
            if is_directory_link(receipt) or not receipt.is_file():
                raise ValueError
            raw, signature = json.loads(receipt.read_text(encoding="ascii"))
            path = Path(raw)
            doc = HandoffDocument(path, signature)
            if (not path.is_absolute() or ".." in path.parts or "\0" in raw or doc.receipt != receipt
                    or path.parent.parts[-2:] != (".astra", "handoffs")
                    or not (path.name == "latest.md" or LEGACY.fullmatch(path.name) or STAMPED.fullmatch(path.name))
                    or signature != "" and not re.fullmatch("[0-9a-f]{64}", signature)):
                raise ValueError
        except (ValueError, TypeError, RecursionError) as exc:
            raise OSError(f"无法核对交接记录 {receipt}") from exc
        result.setdefault(str(path.parent), {})[path] = doc
    return result
