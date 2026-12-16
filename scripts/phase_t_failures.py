"""Report Windows CI failures even when the job ends before pytest's summary."""

from pathlib import Path

import pytest


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if not report.failed:
        return
    # Parameter IDs, exception text and captured output can contain fixture data.
    name = report.nodeid.partition("[")[0]
    crash = getattr(report.longrepr, "reprcrash", None)
    if crash is not None:
        location = f"{Path(crash.path).name}:{crash.lineno}"
    else:
        path, line, _ = report.location
        location = Path(path).name
        if line is not None:
            location += f":{line + 1}"
    print(f"\n[Phase T] pytest {report.when} failed for {name} at {location}", flush=True)
