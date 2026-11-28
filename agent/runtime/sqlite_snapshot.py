"""SQLite previews without source-file writes and backups that include committed WAL data."""

import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path


def _signature(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@contextmanager
def preview_sqlite(path: Path) -> Iterator[sqlite3.Connection | None]:
    if not path.exists():
        yield None
        return
    files = [path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-journal")]
    versions = [_signature(file) for file in files]
    if all(version is None or version[2] == 0 for version in versions[1:]):
        # Opening a closed WAL database with mode=ro alone can create sidecars.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            yield db
        return

    # SQLite can write to the source's shared-memory file in read-only mode.
    # Let it recover the copied WAL or journal in a private temporary directory.
    with tempfile.TemporaryDirectory(prefix="astra-sqlite-preview-") as directory:
        for file, version in zip(files, versions, strict=True):
            if version is not None:
                shutil.copyfile(file, Path(directory) / file.name)
        if [_signature(file) for file in files] != versions:
            raise sqlite3.OperationalError("database changed during preview snapshot")
        with closing(sqlite3.connect(Path(directory) / path.name)) as db:
            yield db


def backup_sqlite(path: Path, *, label: str, allow_missing: bool = False) -> Path:
    if allow_missing:
        path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup = path.with_name(f"{path.name}.bak-{label}-{stamp}")
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        source = ":memory:" if allow_missing and not path.exists() else path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(source, uri=True)) as original, closing(sqlite3.connect(backup)) as destination:
            original.backup(destination)
    except (OSError, sqlite3.Error):
        backup.unlink(missing_ok=True)
        raise
    return backup
