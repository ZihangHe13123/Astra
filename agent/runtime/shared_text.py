"""Prove which repeated inline Python fragments are local paths or committed project text."""

from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path
import re
import subprocess
import time

from . import approval_policy, auto_review


def known_local_text(code: str, shared: set[str], root: Path | None) -> frozenset[str]:
    """Freeze exceptions for the current read set. Unverified fragments stay private."""
    deadline = time.monotonic() + 3
    if not shared:
        return frozenset()

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    try:
        workspace = auto_review._project_workspace(root)
        if workspace is None:
            return frozenset()

        def git(*args: str, patterns: bytes | None = None) -> bytes:
            result = auto_review.review_git(workspace, *args, timeout=remaining(), patterns=patterns)
            remaining()
            if args[0] == "grep" and result.returncode == 1:
                return b""  # No matching files.
            result.check_returncode()
            return result.stdout

        if git("rev-parse", "--is-inside-work-tree").strip() != b"true":
            return frozenset()

        # Record offsets, without replacing characters or joining text across a path.
        paths = bytearray(len(code))
        for match in re.finditer(r"[~\w./-]+", code):
            prefix = match[0]
            if "/" not in prefix or prefix.startswith("//"):
                # A URL's //host/path would probe a network share on Windows.
                continue
            while len(prefix) > 1:
                remaining()
                if os.path.lexists(os.path.join(workspace, os.path.expanduser(prefix))):
                    paths[match.start():match.start() + len(prefix)] = b"\1" * len(prefix)
                    break
                prefix = prefix.rstrip("/").rpartition("/")[0]

        local: set[str] = set()
        pending: set[str] = set()
        runs: list[tuple[int, int]] = []
        for i in range(len(code) - 23):
            fragment = code[i:i + 24]
            if fragment not in shared:
                continue
            if any(paths[i:i + 24]):
                local.add(fragment)
                continue
            pending.add(fragment)
            if runs and i <= runs[-1][1]:
                runs[-1] = (runs[-1][0], i + 24)
            else:
                runs.append((i, i + 24))
        # A path at one occurrence cannot excuse another occurrence outside a path.
        local.difference_update(pending)
        remaining()
        if not pending:
            return frozenset(local)

        # Use the original matching lines as evidence before limiting whole-file reads.
        lines = {line.strip() for start, end in runs for line in code[start:end].splitlines()
                 if len(line.strip()) >= 12}
        if not lines or len(lines) > 64:
            return frozenset()
        # Until verified, even the search lines are private. Keep them out of process arguments.
        patterns = "\n".join(sorted(lines)).encode("utf-8")
        found = git("grep", "-IzF", "--full-name", "-f", "-", "HEAD", "--", patterns=patterns)
        matches: dict[str, set[str]] = {}
        for record in BytesIO(found):
            remaining()
            name, separator, line = record[:-1].partition(b"\0")
            if not record.endswith(b"\n") or not separator or not line or b"\0" in line:
                return frozenset()
            ref = name.decode("utf-8")
            if not ref.startswith("HEAD:") or not ref[5:]:
                return frozenset()
            if auto_review._credential_filename(Path(ref[5:])):
                continue
            matches.setdefault(ref, set()).add(line.decode("utf-8"))

        across = {fragment for fragment in pending if "\n" in fragment}
        single = pending - across
        for line in {line for rows in matches.values() for line in rows}:
            if not single:
                break
            for fragment in single:
                remaining()
                if fragment in line:
                    local.add(fragment)
            single.difference_update(local)

        # Check sizes once, then read the same objects in bounded batches. Starting
        # two processes per candidate can consume the entire deadline under load.
        if not across or not matches:
            remaining()
            return frozenset(local)
        refs = sorted(matches, key=lambda name: (-len(matches[name]), name))[:64]
        sizes = git("cat-file", "--batch-check", patterns="\n".join(refs).encode("utf-8") + b"\n")
        headers = sizes.splitlines(keepends=True)
        if len(headers) != len(refs):
            return frozenset()
        blobs: list[tuple[bytes, bytes, int]] = []
        for header in headers:
            oid, kind, size = header.rstrip(b"\n").split(b" ")
            if kind != b"blob" or not size.isdigit() or not header.endswith(b"\n"):
                return frozenset()
            if int(size) <= 1024 * 1024:
                blobs.append((oid, header, int(size)))

        # A window spanning a newline must occur intact in one committed file.
        for start in range(0, len(blobs), 8):
            if not across:
                break
            batch = blobs[start:start + 8]
            objects = b"".join(oid + b"\n" for oid, _, _ in batch)
            stream = BytesIO(git("cat-file", "--batch", patterns=objects))
            for _, header, size in batch:
                if stream.readline() != header:
                    return frozenset()
                text = stream.read(size).decode("utf-8")
                if stream.read(1) != b"\n":
                    return frozenset()
                for fragment in across:
                    remaining()
                    if fragment in text:
                        local.add(fragment)
                across.difference_update(local)
            if stream.read(1):
                return frozenset()
        remaining()
        return frozenset(local)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, approval_policy.PolicyDenied):
        return frozenset()
