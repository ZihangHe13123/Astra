"""Whether this process still holds a file open, for tests that a store releases its database after use."""

from __future__ import annotations

import contextlib
import gc
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

requires_descriptor_listing = pytest.mark.skipif(
    not os.path.isdir("/dev/fd"), reason="lists this process's descriptors through /dev/fd"
)


def descriptors_open_on(path: str | Path) -> int:
    """How many of this process's descriptors refer to the file at ``path``."""
    identity = os.stat(path)
    held = 0
    for name in os.listdir("/dev/fd"):
        try:
            status = os.fstat(int(name))
        except OSError:
            continue  # The descriptor that listed the directory is already closed.
        held += (status.st_dev, status.st_ino) == (identity.st_dev, identity.st_ino)
    return held


@contextlib.contextmanager
def collection_paused() -> Iterator[None]:
    """Hold off cyclic garbage collection, which would otherwise close a forgotten connection at random.

    An unclosed SQLite connection is freed only by that collection, which a long-lived host may not run
    for a long time; pausing it makes a forgotten close visible every time instead of now and then.
    """
    collecting = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if collecting:
            gc.enable()
