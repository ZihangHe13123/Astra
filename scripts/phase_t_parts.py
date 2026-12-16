"""Run one part of the Python tests when the release gate is split across runners.

Whole test files are dealt out in path order. Each part runs its files in one process in sequence, as the whole
suite does, and the parts of one platform together run every collected test exactly once.
"""

from __future__ import annotations

import argparse

import pytest

_SUMMARY = pytest.StashKey[str]()


def parse_part(value: str) -> tuple[int, int]:
    """Return (K, N) for a part written K/N, where 1 <= K <= N."""
    index, slash, count = value.partition("/")
    try:
        part = int(index), int(count)
    except ValueError:
        part = (0, 0)
    if slash and 1 <= part[0] <= part[1]:
        return part
    raise argparse.ArgumentTypeError(f"expected K/N with 1 <= K <= N, not {value!r}")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--phase-t-part", metavar="K/N", type=parse_part,
                     help="run only the test files dealt to part K of N")


@pytest.hookimpl(trylast=True)  # Deal out only what the other selections (such as -m) keep.
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    part = config.getoption("phase_t_part")
    if part is None:
        return
    index, count = part
    files = sorted({_file(item) for item in items})
    chosen = set(files[index - 1::count])
    kept = [item for item in items if _file(item) in chosen]
    if len(kept) < len(items):
        config.hook.pytest_deselected(items=[item for item in items if _file(item) not in chosen])
        items[:] = kept
    config.stash[_SUMMARY] = f"Phase T part {index}/{count}: {len(chosen)} of {len(files)} test files"


def pytest_report_collectionfinish(config: pytest.Config) -> str | None:
    return config.stash.get(_SUMMARY, None)


def _file(item: pytest.Item) -> str:
    return item.nodeid.split("::", 1)[0]
