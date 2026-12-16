"""Temporary process settings for isolated, in-process evaluations."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import os


def _set(name: str, value: str | None) -> None:
    if value is None:
        os.environ.pop(name, None)
    elif os.environ.get(name) != value:
        os.environ[name] = value
        if os.name == "nt" and not value:
            # The Windows CRT treats an empty assignment as removal. Keep the
            # native block inherited by subprocesses consistent with Python.
            import ctypes

            if not ctypes.windll.kernel32.SetEnvironmentVariableW(name, ""):
                raise ctypes.WinError()


@contextmanager
def temporary_environment(
    values: Mapping[str, str], *, clear_prefixes: tuple[str, ...] = ()
) -> Iterator[None]:
    """Restore only the requested settings, including missing vs empty values."""
    names = {key for key in os.environ if key.startswith(clear_prefixes)}
    previous = {name: os.environ.get(name) for name in names.union(values)}
    try:
        for name in previous:
            _set(name, values.get(name))
        yield
    finally:
        for name, value in previous.items():
            _set(name, value)
