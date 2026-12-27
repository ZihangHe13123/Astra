"""Run the actual OCR and wait commands without taking a screen capture."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "scripts/cu-tools"
pytestmark = pytest.mark.skipif(os.name != "posix", reason="cu-tools uses Bash")


@pytest.fixture
def commands(tmp_path):
    # The test PATH has no real screen capture or OCR binaries.
    for name in ("awk", "bash", "date", "dirname", "head", "mktemp", "rm", "sleep", "tr"):
        executable = shutil.which(name)
        if executable is None:
            pytest.skip(f"Missing {name}")
        (tmp_path / name).symlink_to(executable)

    def stub(name, script):
        path = tmp_path / name
        path.write_text("#!/bin/bash\nset -eu\n" + script + "\n", encoding="utf-8")
        path.chmod(0o700)

    stub("screencapture", 'echo fixture > "${!#}"')
    stub("tesseract", r"""
        [ "${FAIL_OCR:-0}" = 0 ] || exit 6
        echo heading
        for ((i=1;i<=180;i++)); do
            printf '5\t1\t1\t1\t1\t%d\t20\t50\t60\t30\t97\tItem%d\n' "$i" "$i"
        done
    """)

    def run(*args, failure=False):
        return subprocess.run(
            ["/bin/bash", str(TOOLS / args[0]), *args[1:]], cwd=tmp_path, timeout=5,
            env={"HOME": str(tmp_path), "PATH": str(tmp_path), "TMPDIR": str(tmp_path),
                 "LC_ALL": "C", "FAIL_OCR": str(int(failure))},
            capture_output=True, text=True,
        )
    return run


def test_ocr_keeps_late_words_and_their_global_coordinates(commands):
    output = commands("cuocr", "10", "20", "800", "600")
    assert output.returncode == 0
    assert output.stdout.splitlines() == [f"Item{i}\t97\t20,45,30,15" for i in range(1, 181)]


@pytest.mark.parametrize(("query", "present"), [("Item59", True), ("Item180", True), ("missing", False)])
def test_found_and_absent_check_the_same_complete_ocr_result(commands, query, present):
    found = commands("cuwait", query, "--timeout", "0")
    absent = commands("cuwait", query, "--absent", "--timeout", "0")
    assert (found.returncode, absent.returncode) == ((0, 1) if present else (1, 0))


def test_failed_ocr_is_not_evidence_of_absence(commands):
    result = commands("cuwait", "missing", "--absent", "--timeout", "0", failure=True)
    assert result.returncode != 0 and "ok absent" not in result.stdout
