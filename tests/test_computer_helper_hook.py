"""The Computer Use helper pre-commit hook must compile-check, never re-install.

Replacing ``.astra/bin/AstraMacComputerHelper.app`` changes its cdhash, which silently
invalidates the macOS Screen Recording TCC grant for a live helper. A commit must never
cost the operator a manual permission re-grant, so the hook is only allowed to prove the
release build compiles.
"""

from __future__ import annotations

import functools
import os
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
HOOK_PATH = PROJECT_ROOT / "scripts" / "git-hooks" / "pre-commit"
LIVE_BUNDLE = PROJECT_ROOT / ".astra" / "bin" / "AstraMacComputerHelper.app"


def _bundle_state() -> tuple[float, float] | None:
    executable = LIVE_BUNDLE / "Contents" / "MacOS" / "AstraMacComputerHelper"
    if not executable.exists():
        return None
    stat = executable.stat()
    return (stat.st_mtime_ns, stat.st_size)


def test_hook_is_tracked_in_the_repository() -> None:
    assert HOOK_PATH.is_file(), "the helper hook must live in the repository, not .git/hooks"


@pytest.mark.skipif(os.name != "posix", reason="POSIX Git hook executable mode is not a Windows file contract")
def test_hook_is_executable_on_posix() -> None:
    assert os.access(HOOK_PATH, os.X_OK), "git requires the hook to be executable"


def test_hook_does_not_invoke_the_installing_build_script() -> None:
    # Comments may name the installer to explain why it is forbidden; only executable
    # lines decide whether the hook actually swaps the live bundle.
    commands = "\n".join(
        line
        for line in HOOK_PATH.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    assert "build_macos_computer_helper.sh" not in commands, (
        "the pre-commit hook must not run the script that swaps the live helper bundle"
    )


def test_hook_compile_checks_swift_changes_in_release_mode() -> None:
    body = HOOK_PATH.read_text(encoding="utf-8")
    assert "swift build" in body and "-c release" in body, (
        "the hook still has to prove release-mode compilation for helper changes"
    )


@pytest.mark.skipif(os.name != "posix", reason="native helper hook execution requires POSIX bash")
def test_running_the_hook_never_touches_the_live_helper_bundle() -> None:
    before = _bundle_state()
    environment = dict(os.environ, GIT_DIR=str(PROJECT_ROOT / ".git"))
    completed = subprocess.run(
        ["bash", str(HOOK_PATH)],
        cwd=PROJECT_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert _bundle_state() == before, "an empty commit must not rewrite the live helper binary"


# Records each call as "<arguments>|<GIT_DIR>|<GIT_INDEX_FILE>" and fails on request.
FAKE_SWIFT = """#!/bin/sh
printf '%s|%s|%s\\n' "$*" "${GIT_DIR-unset}" "${GIT_INDEX_FILE-unset}" >>"$FAKE_SWIFT_CALLS"
echo "fake swift build output"
exit "${FAKE_SWIFT_STATUS:-0}"
"""


def _fake_swift_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """An isolated Git environment whose PATH starts with FAKE_SWIFT; returns it and the call log."""
    bin_dir, temp_dir = tmp_path / "bin", tmp_path / "tmp"
    bin_dir.mkdir()
    temp_dir.mkdir()
    fake_swift = bin_dir / "swift"
    fake_swift.write_text(FAKE_SWIFT, encoding="utf-8")
    fake_swift.chmod(0o755)
    calls = tmp_path / "swift-calls.txt"
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
        TMPDIR=str(temp_dir),
        FAKE_SWIFT_CALLS=str(calls),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Hook Test",
        GIT_AUTHOR_EMAIL="hook@example.invalid",
        GIT_COMMITTER_NAME="Hook Test",
        GIT_COMMITTER_EMAIL="hook@example.invalid",
    )
    return env, calls


def _git(env: dict[str, str], cwd: Path, *args: str, status: str = "0") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=dict(env, FAKE_SWIFT_STATUS=status),
        capture_output=True, text=True, check=False,
    )


def _built(tree: Path) -> list[str]:
    # Git's repository-local variables must not reach SwiftPM's own git commands.
    return [f"build -c release --package-path {tree / 'native/macos-computer-helper'}|unset|unset"]


@pytest.mark.skipif(sys.platform != "darwin", reason="the hook compile-checks the helper only on macOS")
def test_hook_builds_the_committing_tree_never_the_checkout_holding_the_hook(tmp_path: Path) -> None:
    # core.hooksPath is an absolute path into one checkout, shared by every linked worktree.
    # Here it points at this checkout while commits happen in a separate repository and its
    # linked worktree, so building anything but the committing tree shows up in the calls.
    env, calls = _fake_swift_env(tmp_path)
    temp_dir = Path(env["TMPDIR"])
    git = functools.partial(_git, env)

    main, worktree = (tmp_path / "main").resolve(), (tmp_path / "worktree").resolve()
    source = Path("native/macos-computer-helper/Sources/Helper.swift")
    (main / source).parent.mkdir(parents=True)
    (main / source).write_text("let value = 0\n", encoding="utf-8")
    (main / "README").write_text("readme\n", encoding="utf-8")
    for args in (("init", "-q"), ("add", "-A"), ("commit", "-q", "--no-verify", "-m", "init"),
                 ("worktree", "add", "-q", "--detach", str(worktree))):
        assert git(main, *args).returncode == 0

    def commit(tree: Path, path: Path, text: str, status: str = "0") -> tuple[subprocess.CompletedProcess[str], bool]:
        calls.unlink(missing_ok=True)
        (tree / path).write_text(text, encoding="utf-8")
        assert git(tree, "add", str(path)).returncode == 0
        before = git(tree, "rev-parse", "HEAD").stdout
        result = git(tree, "-c", f"core.hooksPath={HOOK_PATH.parent}", "commit", "-q", "-m", text, status=status)
        return result, git(tree, "rev-parse", "HEAD").stdout != before

    result, committed = commit(worktree, source, "let value = 1\n")
    assert result.returncode == 0 and committed, result.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == _built(worktree)

    result, committed = commit(worktree, source, "let value = 2\n", status="1")
    assert result.returncode != 0 and not committed
    assert calls.read_text(encoding="utf-8").splitlines() == _built(worktree)
    logs = sorted(temp_dir.glob("astra-precommit-build.*.log"))
    assert len(logs) == 1 and f"BLOCKED: the helper in {worktree} " in result.stderr
    assert f"log: {logs[0]} " in result.stderr and "fake swift build output" in result.stderr
    assert f"--package-path {worktree / 'native/macos-computer-helper'}\n" in logs[0].read_text(encoding="utf-8")
    assert git(worktree, "reset", "-q", "--hard").returncode == 0  # drop the blocked change

    result, committed = commit(main, source, "let value = 3\n")
    assert result.returncode == 0 and committed, result.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == _built(main)

    result, committed = commit(worktree, Path("README"), "changed\n")
    assert result.returncode == 0 and committed and not calls.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="the hook compile-checks the helper only on macOS")
def test_hook_checks_renames_deletions_and_appshot_core_changes(tmp_path: Path) -> None:
    # A rename, a deletion, or a change in the helper's path dependency can break the release
    # build as surely as an edit, so each one alone must trigger the compile check.
    env, calls = _fake_swift_env(tmp_path)
    git = functools.partial(_git, env)
    repo = (tmp_path / "repo").resolve()
    helper, core = Path("native/macos-computer-helper/Sources"), Path("native/appshot-core/Sources")
    for path in (helper / "First.swift", helper / "Second.swift", core / "Core.swift"):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("let value = 0\n", encoding="utf-8")
    for args in (("init", "-q"), ("add", "-A"), ("commit", "-q", "--no-verify", "-m", "init")):
        assert git(repo, *args).returncode == 0

    def commit_staged() -> list[str]:
        calls.unlink(missing_ok=True)
        before = git(repo, "rev-parse", "HEAD").stdout
        result = git(repo, "-c", f"core.hooksPath={HOOK_PATH.parent}", "commit", "-q", "-m", "change")
        assert result.returncode == 0 and git(repo, "rev-parse", "HEAD").stdout != before, result.stderr
        return calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []

    assert git(repo, "mv", str(helper / "First.swift"), str(helper / "Renamed.swift")).returncode == 0
    assert commit_staged() == _built(repo)
    assert git(repo, "rm", "-q", str(helper / "Second.swift")).returncode == 0
    assert commit_staged() == _built(repo)
    (repo / core / "Core.swift").write_text("let value = 1\n", encoding="utf-8")
    assert git(repo, "add", str(core / "Core.swift")).returncode == 0
    assert commit_staged() == _built(repo)


def _appshot_test_binary() -> Path:
    import sys
    import pytest

    if sys.platform != "darwin":
        pytest.skip("native Appshot CLI is macOS-only")
    binary = PROJECT_ROOT / "native/macos-computer-helper/.build/debug/AstraMacComputerHelper"
    if not binary.is_file():
        pytest.skip("build native helper before CLI integration tests")
    return binary


def test_appshot_identity_cli_reports_only_actual_parent_and_native_clock() -> None:
    import json

    binary = _appshot_test_binary()
    first = subprocess.run([str(binary), "--appshot-client-identity"], input="",
                           capture_output=True, text=True, timeout=5)
    assert first.returncode == 0 and first.stderr == ""
    data = json.loads(first.stdout)
    assert set(data) == {"pid", "uid", "process_start", "monotonic_ns"}
    assert data["pid"] == os.getpid() and data["uid"] == os.getuid()
    for key in ("process_start", "monotonic_ns"):
        assert isinstance(data[key], str) and data[key].isascii() and data[key].isdecimal()
        assert str(int(data[key])) == data[key] and 0 < int(data[key]) < 2**64
    assert len(first.stdout.encode()) < 256
    second = subprocess.run([str(binary), "--appshot-client-identity"], input="",
                            capture_output=True, text=True, timeout=5)
    later = json.loads(second.stdout)
    assert later["process_start"] == data["process_start"]
    assert int(later["monotonic_ns"]) >= int(data["monotonic_ns"])


def test_appshot_cli_rejects_extra_and_malicious_arguments_without_dispatch() -> None:
    binary = _appshot_test_binary()
    for args in (("--appshot-daemon", "extra"), ("--appshot-client-identity", "--capture"),
                 ("--appshot-broker-identity", "123"), ("--appshot-broker-identity", "/tmp/other"),
                 ("--appshot-daemon=true",), ("--capture",), ("$(touch /tmp/forbidden)",)):
        result = subprocess.run([str(binary), *args], input="private source text\n",
                                capture_output=True, text=True, timeout=5)
        assert result.returncode == 64
        assert result.stdout == "" and result.stderr == "unsupported helper mode\n"
    result = subprocess.run([str(binary)], input="", capture_output=True, text=True, timeout=5)
    assert result.returncode == 0 and result.stdout == ""


def test_appshot_error_fixture_matches_native_vocabulary() -> None:
    import json
    import re

    native = PROJECT_ROOT / "native/macos-computer-helper"
    codes = json.loads((native / "Tests/Fixtures/appshot_error_codes_v1.json").read_text())
    source = (native / "Sources/AstraMacComputerHelper/AppshotHUD.swift").read_text()
    declared = re.findall(r'^  case \w+ = "([a-z_]+)"', source, re.MULTILINE)
    assert len(codes) == len(set(codes)) and set(codes) == set(declared)
    assert {"backend_busy", "submission_unknown", "settings_invalid", "settings_write_failed",
            "capture_timeout", "capture_cancelled", "protocol_invalid"} <= set(codes)
    assert "ok" not in codes and "settings_failed" not in codes


def test_appshot_hud_and_build_preserve_nonactivating_helper() -> None:
    native = PROJECT_ROOT / "native/macos-computer-helper/Sources/AstraMacComputerHelper"
    hud = (native / "AppshotHUD.swift").read_text()
    assert "[.borderless, .nonactivatingPanel]" in hud
    assert "override var canBecomeKey: Bool { false }" in hud
    assert "override var canBecomeMain: Bool { false }" in hud
    assert "panel.hidesOnDeactivate = false" in hud
    assert "panel.becomesKeyOnlyIfNeeded = false" in hud
    assert "panel.orderFrontRegardless()" in hud
    assert ".activate(" not in hud and "localizedDescription" not in hud
    script = (PROJECT_ROOT / "scripts/build_macos_computer_helper.sh").read_text()
    assert "--appshot-daemon" in script and "--appshot-client-identity" in script
    assert "plutil -extract LSUIElement raw" in script
    assert 'codesign --verify --deep --strict "$staging_bundle"' in script


def test_appshot_broker_identity_missing_runtime_is_read_only() -> None:
    import pytest

    binary = _appshot_test_binary()
    runtime = Path(f"/private/tmp/astra-appshot-{os.getuid()}")
    if runtime.exists() or runtime.is_symlink():
        pytest.skip("existing runtime belongs to the user; fixture native tests cover discovery")
    result = subprocess.run([str(binary), "--appshot-broker-identity"],
                            input="", capture_output=True, text=True, timeout=5)
    assert result.returncode == 69
    assert result.stdout == "" and result.stderr == "broker_unavailable\n"
    assert not runtime.exists() and not runtime.is_symlink()


def test_bundle_asserts_read_only_broker_identity_mode() -> None:
    script = (PROJECT_ROOT / "scripts/build_macos_computer_helper.sh").read_text()
    assert "'--appshot-broker-identity'" in script
