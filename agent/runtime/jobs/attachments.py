"""Exact workspace files selected for delivery, frozen once per job occurrence."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from agent.runtime.workspace_file import open_regular_file, relative_file

MAX_FILES = 8
MAX_TOTAL = 50 * 1024 * 1024
RECEIPT_FIELDS = "position,path,size,sha256,state,detail,confirmed_at"


def selected_files(values: object, targets: list[str]) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > MAX_FILES:
        raise ValueError(f"Choose at most {MAX_FILES} WeChat attachments.")
    paths = [relative_file(value) for value in values]
    if paths and "weixin" not in targets:
        raise ValueError("WeChat attachments require the weixin push target.")
    # Importing the channel package here would load the channels, approvals and session modules into every job worker.
    from agent.channels.file_paths import sensitive_file
    if len(paths) != len(set(paths)) or any(sensitive_file(Path(path), Path(".")) for path in paths):
        raise ValueError("Choose distinct, non-sensitive attachment paths.")
    return paths


def read_snapshot(path: Path, limit: int) -> bytes:
    with open_regular_file(path, single_link=True) as stream:
        info = os.fstat(stream.fileno())
        if info.st_size > limit:
            raise ValueError("Attachment exceeds the snapshot size limit.")
        data = stream.read(limit + 1)
        if len(data) > limit or (len(data), os.fstat(stream.fileno()).st_mtime_ns) != (info.st_size, info.st_mtime_ns):
            raise ValueError("Attachment changed while it was being captured.")
        return data


def snapshots(spec: dict) -> list[tuple]:
    records = []
    remaining = MAX_TOTAL
    for index, path in enumerate(selected_files(spec.get("attachments"), spec.get("targets", []))):
        try:
            data = read_snapshot(Path(spec["workdir"]) / path, remaining)
        except (OSError, ValueError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) else str(exc)
            records.append((index, path, 0, "", None, "failed", detail or type(exc).__name__))
        else:
            remaining -= len(data)
            records.append((index, path, len(data), hashlib.sha256(data).hexdigest(), data, "ready", ""))
    return records
