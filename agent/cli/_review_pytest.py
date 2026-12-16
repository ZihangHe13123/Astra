"""Private pytest child for review_tests. Run in a fresh interpreter per revision."""

from __future__ import annotations

import json
from pathlib import Path
import sys


class Outcomes:
    """Keep test identities across revisions, including skipped tests and collection errors."""

    def __init__(self) -> None:
        self.cases: dict[str, str] = {}
        self.collection_errors: list[str] = []
        self.collection_skips: list[str] = []
        self.collected = 0

    def pytest_collection_finish(self, session):
        self.collected = len(session.items)
        self.cases = {item.nodeid: "not_run" for item in session.items}

    def pytest_collectreport(self, report):
        if report.failed:
            self.collection_errors.append(report.nodeid)
        elif report.skipped:
            self.collection_skips.append(report.nodeid)

    def pytest_runtest_logreport(self, report):
        if report.failed:
            self.cases[report.nodeid] = "failed" if report.when == "call" else "error"
        elif report.skipped:
            self.cases[report.nodeid] = "xfailed" if hasattr(report, "wasxfail") else "skipped"
        elif report.when == "call" and report.passed:
            self.cases[report.nodeid] = "xpassed" if hasattr(report, "wasxfail") else "passed"


def main() -> int:
    receipt, packages, test_root, *selectors = sys.argv[1:]
    # -I -S avoids importing the developer's editable checkout via a .pth file.
    sys.path.extend(json.loads(packages))
    import pytest

    root = Path.cwd()
    sys.path[:0] = [str(root), str(root / "src"), str(root / test_root)]
    outcomes = Outcomes()
    code = pytest.main([
        "-q", "--tb=short", "--color=no", "-p", "no:cacheprovider", "-o", "addopts=",
        "--rootdir=.", "--confcutdir=.", "--", *selectors,
    ], plugins=[outcomes])
    Path(receipt).write_text(json.dumps({
        "exit_code": int(code), "collected": outcomes.collected,
        "cases": outcomes.cases, "collection_errors": outcomes.collection_errors,
        "collection_skips": outcomes.collection_skips,
    }), encoding="utf-8")
    return int(code)


if __name__ == "__main__":
    sys.exit(main())
