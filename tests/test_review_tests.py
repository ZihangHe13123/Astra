"""Exercise the review CLI against real repositories and pytest children."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox

ROOT = Path(__file__).resolve().parents[1]


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Astra", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(repo):
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "fixture")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project 空格"
    root.mkdir()
    git(root, "init", "-q")
    (root / "tests").mkdir()
    (root / "lib.py").write_text("VALUE = 1\n")
    (root / "tests" / "test_example.py").write_text("def test_older_only(): assert False\n")
    commit(root)
    (root / "lib.py").write_text("VALUE = 2\n")
    (root / "tests" / "test_example.py").write_text(
        "from lib import VALUE\ndef test_value(): assert VALUE == 2\n"
        "def test_other(): assert VALUE > 0\n"
    )
    commit(root)
    return root


def run(repo, *args, expect=0):
    proc = subprocess.run(
        [sys.executable, "-m", "agent.cli.review_tests", "--repo", str(repo), *map(str, args)],
        cwd=ROOT, capture_output=True, text=True, timeout=40,
    )
    assert proc.returncode == expect, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


def test_same_suite_on_dirty_commits_includes_independent_cases_and_isolates_state(repo, tmp_path, monkeypatch):
    target, base = git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^")
    dirty = "raise AssertionError('working copy imported')"
    (repo / "lib.py").write_text(dirty)
    (repo / "tests" / "test_example.py").write_text("broken local test")
    git(repo, "add", "lib.py")
    (repo / "untracked.txt").write_text("leave alone")
    before = git(repo, "status", "--porcelain")
    extra = tmp_path / "my checks.py"
    extra.write_text("""
import json, os, sys
from pathlib import Path
from lib import VALUE

def test_private():
    assert VALUE in json.loads(Path(__file__).with_name("cases.json").read_text())
    assert not Path(".git").exists() and not Path("untracked.txt").exists()
    assert "AGENT_API_KEY" not in os.environ and "TEST_SECRET" not in os.environ
    assert not any((Path(d) / "untracked.txt").exists() for d in sys.path if d)
    for folder in [Path.home(), Path(os.environ["ASTRA_HOME"]), Path.cwd()]:
        with (folder / "scratch").open("x") as handle:
            handle.write("new")
""")
    data = tmp_path / "cases.json"
    data.write_text("[1, 2]")
    monkeypatch.setenv("AGENT_API_KEY", "not-for-tests")
    monkeypatch.setenv("PYTHONPATH", str(repo))
    monkeypatch.setenv("TEST_SECRET", "not-for-tests")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "fake"))
    result = run(repo, "--base", base[:12], "--target", "HEAD", "tests", "--extra-test", extra, "--data", data)
    monkeypatch.delenv("GIT_DIR")
    assert result["base"]["commit"] == base and result["target"]["commit"] == target
    assert result["base"]["counts"] == {"failed": 1, "passed": 2}
    assert result["target"]["counts"] == {"passed": 3}
    assert result["comparison"]["comparable"] and result["comparison"]["changed"] == [
        {"test": "tests/test_example.py::test_value", "base": "failed", "target": "passed"}
    ]
    assert result["extra_sha256"][data.name] == hashlib.sha256(data.read_bytes()).hexdigest()
    assert git(repo, "status", "--porcelain") == before
    assert (repo / "lib.py").read_text() == dirty
    assert not (repo / "scratch").exists()


@pytest.mark.parametrize(("body", "status", "code"), [
    ("def test_bad(): assert False", "failed", 1),
    ("def syntax(: pass", "collection_error", 2),
    ("x = 3", "no_tests", 2),
    ("import os; os._exit(0)", "incomplete", 2),
    ("import pytest\ndef test_skip(): pytest.skip('no device')", "incomplete", 2),
    ("def test_missing_fixture(not_a_real_fixture): pass", "incomplete", 2),
    ("import time; time.sleep(60)", "timeout", 2),
])
def test_incomplete_or_failed_run_never_passes(repo, tmp_path, body, status, code):
    test = tmp_path / "outside.py"
    test.write_text(body)
    wait = "1" if status == "timeout" else "15"
    result = run(repo, "--timeout", wait, "--extra-test", test, expect=code)
    assert result["status"] == status == result["target"]["status"]
    if status == "collection_error":
        assert result["target"]["collection_errors"]
    if status == "failed":
        assert "assert False" in result["target"]["output_tail"]


def test_different_collections_are_not_counted_as_fixes(repo, tmp_path):
    test = tmp_path / "independent.py"
    test.write_text("""
from lib import VALUE
def test_present(): pass
if VALUE == 1:
    def test_only_old(): assert False
""")
    result = run(repo, "--base", "HEAD^", "--extra-test", test, expect=2)
    assert result["target"]["status"] == "passed"
    assert result["status"] == "incomplete" and not result["comparison"]["comparable"]
    assert result["comparison"]["missing"] == ["_review_cases/independent.py::test_only_old"]


def test_empty_extra_is_not_hidden_by_a_passing_suite(repo, tmp_path):
    extra = tmp_path / "empty.py"
    extra.write_text("def helper(): pass")
    report = run(repo, "tests", "--extra-test", extra, expect=2)
    assert report["target"]["counts"] == {"passed": 2}
    assert report["target"]["unmatched"] == ["_review_cases/empty.py"]


def test_skipped_module_cannot_count_as_fixed(repo):
    (repo / "tests/test_other.py").write_text(
        "import pytest\nfrom lib import VALUE\n"
        "if VALUE == 1: pytest.skip('skipping module', allow_module_level=True)\n"
        "def test_extra(): pass\n"
    )
    commit(repo)
    report = run(repo, "--base", "HEAD~2", "tests", expect=2)
    assert report["base"]["collection_skips"] == ["tests/test_other.py"]
    assert report["target"]["status"] == "passed"
    assert not report["comparison"]["comparable"]


def test_baseline_fixture_error_is_not_a_reproduced_failure(repo, tmp_path):
    extra = tmp_path / "setup.py"
    extra.write_text("""
import pytest
from lib import VALUE

@pytest.fixture
def number():
    if VALUE == 1:
        raise RuntimeError("fixture unavailable")
    return VALUE

def test_value(number):
    assert number == 2
""")
    report = run(repo, "--base", "HEAD^", "--extra-test", extra, expect=2)
    assert report["base"]["counts"] == {"error": 1}
    assert report["target"]["status"] == "passed"
    assert not report["comparison"]["comparable"]


def test_git_export_preserves_literal_brackets_in_both_revisions(repo):
    route = repo / "app/posts/[id]/page.tsx"
    neighbor = repo / "app/posts/i/page.tsx"
    for path in (route, neighbor):
        path.parent.mkdir(parents=True)
    route.write_bytes(b"old")
    neighbor.write_bytes(b"static")
    base = commit(repo)
    route.write_bytes(b"new")
    (repo / "tests/test_routes.py").write_text("""
from pathlib import Path
def test_paths():
    assert Path("app/posts/[id]/page.tsx").read_bytes() in (b"old", b"new")
    assert Path("app/posts/i/page.tsx").read_bytes() == b"static"
def test_change():
    assert Path("app/posts/[id]/page.tsx").read_bytes() == b"new"
""")
    commit(repo)
    route.write_bytes(b"uncommitted")
    report = run(repo, "--base", base, "tests/test_routes.py")
    assert report["comparison"]["comparable"]
    assert report["comparison"]["changed"] == [
        {"test": "tests/test_routes.py::test_change", "base": "failed", "target": "passed"}
    ]


def test_invalid_inputs_do_not_launch_tests(repo, tmp_path):
    for args in ((), ("tests/../lib.py",), ("tests/test_[ab].py",), ("--target=--help", "tests"),
                 ("--test-root", "..", "tests"), ("--extra-test", repo / "lib.py", "--extra-test", repo / "lib.py")):
        assert run(repo, *args, expect=2)["status"] == "error"


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink")
def test_links_do_not_import_or_write_outside_snapshot(repo, tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("def test_main(): assert True")
    link = repo / "bad.py"
    link.symlink_to(outside)
    assert run(repo, "--extra-test", link, expect=2)["status"] == "error"
    commit(repo)
    assert run(repo, "tests", expect=2)["status"] == "error"
    assert outside.read_text() == "def test_main(): assert True"


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell quoting")
def test_review_command_via_real_local_shell_keeps_exit_code(repo):
    async def scenario():
        sandbox = LocalSandbox(workdir=str(ROOT), timeout=25)
        registry = ToolRegistry()
        register_code_tools(registry, sandbox)
        try:
            for selector, expected in (("tests/test_example.py::test_value", 0), ("tests/missing.py", 2)):
                command = shlex.join([sys.executable, "-m", "agent.cli.review_tests", "--repo", str(repo), selector])
                result = await registry.execute("execute_shell", {"command": command, "foreground_yield_ms": 0})
                assert result["execution"]["exit_code"] == expected, result
                if expected == 0:
                    assert json.loads(result["output"])["target"]["counts"] == {"passed": 1}
                else:
                    assert result["error"] and "incomplete" in result["error"]
        finally:
            await sandbox.close()
    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Native sandbox")
def test_native_review_reads_only_the_requested_scratch_input_directory(repo, tmp_path, monkeypatch):
    # /Users and other parent directories are not general read grants in Native.
    # Use a disposable project with the CLI installed beside a clean Git fixture.
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "state"))
    monkeypatch.setattr("agent.sandbox.native.control_directory", lambda: control)
    (repo / ".venv").symlink_to(Path(sys.prefix).resolve(), target_is_directory=True)
    shutil.copytree(ROOT / "agent", repo / "agent", ignore=shutil.ignore_patterns("__pycache__"))
    scratch = repo / "scratch"
    scratch.mkdir()
    (scratch / "review.py").write_text("from lib import VALUE\ndef test_fixed(): assert VALUE == 2\n")

    async def scenario():
        native = NativeSandbox(workdir=repo, control=control)
        registry = ToolRegistry()
        register_code_tools(registry, native)
        try:
            result = await registry.execute("execute_shell", {
                "command": ".venv/bin/python -m agent.cli.review_tests --base HEAD~1 --extra-test scratch/review.py",
                "foreground_yield_ms": 0,
            })
            assert not result["error"] and result["execution"]["exit_code"] == 0, result
            report = json.loads(result["output"])
            assert report["comparison"]["transitions"] == {"failed -> passed": 1}
        finally:
            await native.close()

    asyncio.run(scenario())
