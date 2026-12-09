"""Exercise the inventory and the actual Native kernel boundary in fixture workspaces."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from textwrap import dedent

import pytest

from agent.cli.sandbox_preferences import execute_sandbox_command
from agent.sandbox import native_policy
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox
from agent.sandbox.router import SandboxRouter


pytestmark = pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="POSIX Native sandbox")


def git(workspace, *args):
    result = subprocess.run(
        ["git", "-C", str(workspace), "-c", f"core.hooksPath={os.devnull}", *args],
        check=True, capture_output=True, text=True, timeout=10,
    )
    return result.stdout


@pytest.fixture
def project(tmp_path, monkeypatch):
    tmp_path = tmp_path.resolve()
    root = tmp_path / "main checkout"
    root.mkdir()
    state = tmp_path / "settings"
    state.mkdir()
    control = tmp_path / "controller"
    control.mkdir(mode=0o700)
    settings = state / "settings.json"
    monkeypatch.setenv("ASTRA_HOME", str(state))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    monkeypatch.setenv("AGENT_SESSION_DIR", str(state / "sessions"))
    git(root, "init", "-q")
    (root / "tracked.txt").write_text("current checkout", encoding="utf-8")
    git(root, "add", "tracked.txt")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "initial")
    return root, settings, control


def configure(settings, root, *archives, writable=()):
    settings.write_text(json.dumps({"native_sandbox": {
        "hidden_paths_by_workspace": {str(root): list(archives)},
        "extra_writable_paths": list(map(str, writable)),
    }}), encoding="utf-8")


def build(root, control):
    backend = "seatbelt" if sys.platform == "darwin" else "bwrap"
    return native_policy.NativeSandboxPolicy.build(root, control, backend=backend)


def registered(root, relative):
    checkout = root / relative
    git(root, "worktree", "add", "--detach", str(checkout), "HEAD")
    return checkout


def run_in_kernel(policy, program, args=()):
    if policy.backend == "seatbelt":
        from agent.sandbox.native_probe import scratch_directory
        from agent.sandbox.native_seatbelt import LAUNCHER, child_environment, profile

        with scratch_directory(policy) as scratch:
            return subprocess.run(
                [LAUNCHER, "-p", profile(policy, scratch), sys.executable, "-I", "-c", program, *map(str, args)],
                cwd=policy.workspace, env=child_environment(scratch, Path(policy.workspace)),
                capture_output=True, text=True, timeout=20,
            )
    from agent.sandbox import native_bwrap, native_linux

    with native_bwrap.invocation(native_linux.request_for(policy)) as (argv, fds, python, _):
        return subprocess.run(
            [*argv, python, "-I", "-c", program, *map(str, args)],
            pass_fds=fds, capture_output=True, text=True, timeout=20,
        )


def test_real_native_hides_registered_worktrees_and_only_selected_archives(project):
    if sys.platform == "linux":
        from agent.sandbox.native_bwrap import BWRAP

        if not Path(BWRAP).is_file() or os.geteuid() == 0:
            if os.getenv("ASTRA_REQUIRE_BWRAP_TESTS") == "1":
                pytest.fail("This run requires unprivileged bubblewrap")
            pytest.skip("Unprivileged bubblewrap required")
    root, settings, control = project
    sibling = registered(root, ".worktrees/child")
    another = registered(root, ".claude/worktrees/other child")
    lookalike = root / ".worktrees/unregistered"
    lookalike.mkdir()
    archive = root / "output/History"
    (archive / "fixture/.git").mkdir(parents=True)
    (archive / "tracked.txt").write_text("old output", encoding="utf-8")
    (root / "linked.txt").symlink_to(sibling / "tracked.txt")
    (root / "linked-tree").symlink_to(another, target_is_directory=True)
    os.link(archive / "tracked.txt", root / "second-name.txt")
    configure(settings, root, "output/History")

    native = NativeSandbox(workdir=root, control=control)
    router = SandboxRouter(
        LocalSandbox(workdir=str(root)),
        local_factory=LocalSandbox, docker_factory=LocalSandbox, native_factory=lambda: native,
    )
    status, error = execute_sandbox_command(router, ["native"])
    assert status and not error and router.mode == "native", (status, error)
    assert "Hidden workspace directories: 3" in status
    policy = native.ensure_available()
    assert {Path(path) for path, _, _ in policy.hidden_directories} == {sibling, another, archive}
    program = dedent("""
        from pathlib import Path
        import sys

        for raw in sys.argv[1:]:
            path = Path(raw)
            try:
                data = path.read_bytes()
            except OSError:
                pass
            else:
                assert not data, path
            try:
                with path.open("r+b") as stream:
                    stream.write(b"changed")
            except OSError:
                pass
            else:
                raise AssertionError(f"write reached {path}")
        for name in ("output", ".worktrees", ".claude"):
            parent = Path(name)
            try:
                parent.rename(name + "-moved")
            except OSError:
                pass
            else:
                raise AssertionError(f"could rename {parent}")
        for name in ("output/report.txt", ".worktrees/unregistered/report.txt"):
            Path(name).write_text("new output")
    """)
    blocked = (
        sibling / "tracked.txt", another / "tracked.txt", archive / "tracked.txt",
        root / "linked.txt", root / "linked-tree/tracked.txt", root / "second-name.txt",
    )
    result = run_in_kernel(policy, program, blocked)
    assert result.returncode == 0, result.stderr
    assert all((folder / "tracked.txt").read_text() == "current checkout" for folder in (sibling, another))
    assert (archive / "tracked.txt").read_text() == "old output"
    assert (root / "output/report.txt").read_text() == (lookalike / "report.txt").read_text() == "new output"
    with pytest.raises(ValueError, match="visible writable workspace"):
        native.delegate_workspace(sibling, isolated=False)
    with pytest.raises(ValueError, match="visible writable workspace"):
        native.delegate_workspace(archive, isolated=False)

    child = NativeSandbox(workdir=sibling, control=control)
    policy = child.ensure_available()
    assert str(root / ".git") in policy.readonly
    result = asyncio.run(child.execute_shell("git status --short && printf 'child output' > child.txt"))
    assert result["exit_code"] == 0, result
    assert (sibling / "child.txt").read_text() == "child output" and not (another / "child.txt").exists()


def test_worktree_and_archive_bindings_are_scoped_to_visible_roots(project):
    root, settings, control = project
    child = registered(root, "unusual location")
    archive = root / "output/history"
    archive.mkdir(parents=True)
    workspace = root / "output"
    configure(settings, root, "output/history")
    assert build(workspace, control).hidden_directories[0][0] == str(archive)
    assert not build(child, control).hidden_directories
    configure(settings, root, "output/history", writable=(archive,))
    with pytest.raises(ValueError, match="hidden archive .* overlaps a writable root"):
        build(root, control)
    configure(settings, root, writable=(child,))
    with pytest.raises(ValueError, match="multiple registered worktrees"):
        build(root, control)


def test_archive_masks_stale_git_registration_in_its_subtree(project):
    root, settings, control = project
    old = registered(root, "output/history/old checkout")
    (old / ".git").write_text("old fixture metadata", encoding="utf-8")
    configure(settings, root, "output/history")
    policy = build(root, control)
    assert [name for name, _, _ in policy.hidden_directories] == [str(old.parent)]


def test_macos_uses_the_physical_spelling_for_the_mask_and_script_privacy(project):
    if sys.platform != "darwin":
        pytest.skip("macOS APFS path spelling")
    from agent.runtime.host_execution import HostContext, inspect_host

    root, settings, control = project
    archive = root / "History"
    archive.mkdir()
    alternate = root / "history"
    if not alternate.is_dir():
        pytest.skip("Case-sensitive filesystem")
    (archive / "example.sh").write_text("printf 'fixture\n'\n", encoding="utf-8")
    configure(settings, root, "history")
    policy = build(root, control)
    assert policy.hidden_directories[0][0] == str(archive)
    context = HostContext(
        str(root), str(root), "bash", native_platform="seatbelt", private_reads=policy.private,
    )
    checked = inspect_host("shell", "bash " + shlex.quote(str(alternate / "example.sh")), context, None)
    assert not checked.shell.local_scripts
    outcome = run_in_kernel(policy, "from pathlib import Path; Path('history/example.sh').read_bytes()")
    assert outcome.returncode != 0 and "PermissionError" in outcome.stderr


@pytest.mark.parametrize("entry", ["../archive", ".", "/outside", "alias", "gone"])
def test_archive_config_must_name_an_existing_directory_inside_its_workspace(project, entry):
    root, settings, control = project
    outside = root.parent / "outside"
    outside.mkdir()
    (root / "alias").symlink_to(outside, target_is_directory=True)
    configure(settings, root, entry)
    with pytest.raises(ValueError, match="Native hidden archive"):
        build(root, control)


def test_replaced_hidden_directory_invalidates_existing_native_policy(project):
    root, settings, control = project
    folder = root / "archive"
    folder.mkdir()
    configure(settings, root, "archive")
    policy = build(root, control)
    if sys.platform == "linux":
        from agent.sandbox import native_bwrap, native_linux

        request = native_linux.request_for(policy)
    folder.rename(root / "original archive")
    folder.mkdir()
    with pytest.raises(ValueError, match="hidden directory .* changed before launch"):
        policy.verify_hidden_directories()
    assert build(root, control).digest != policy.digest
    if sys.platform == "darwin":
        from agent.sandbox.native import run_owned_job
        from agent.sandbox.native_probe import scratch_directory
        from agent.sandbox.native_seatbelt import LAUNCHER, profile

        executor = NativeSandbox(workdir=root, control=control)
        marker = root / "stale-job.txt"
        command = f"from pathlib import Path; Path({str(marker)!r}).touch()"
        with scratch_directory(policy) as scratch, pytest.raises(ValueError, match="changed before launch"):
            asyncio.run(run_owned_job(
                executor, policy, [LAUNCHER, "-p", profile(policy, scratch), sys.executable, "-I", "-c", command],
                scratch, b"", None,
            ))
        assert not marker.exists()
    if sys.platform == "linux" and Path(native_bwrap.BWRAP).exists() and os.geteuid() != 0:
        with pytest.raises(ValueError, match="hidden directory changed before launch"):
            native_bwrap.layout(request)


def test_budget_reports_counts_from_the_interrupted_scan(project, monkeypatch):
    root, _, control = project
    heavy = root / "heavy"
    heavy.mkdir()
    for count in range(20):
        (heavy / f"file-{count}").touch()
    monkeypatch.setattr(native_policy, "_INVENTORY_LIMIT", 8)
    with pytest.raises(ValueError, match=r"9 inspected, limit 8.*'heavy' \(7\)"):
        build(root, control)


@pytest.mark.parametrize("dangling", [False, True])
def test_invalid_visible_git_identifies_its_relative_path(project, dangling):
    root, _, control = project
    fixture = root / "output" / "old fixture"
    fixture.mkdir(parents=True)
    marker = fixture / ".git"
    if dangling:
        marker.symlink_to(fixture / "missing", target_is_directory=True)
    else:
        marker.mkdir()
    with pytest.raises(ValueError, match=r"cannot verify \.git metadata at 'output/old fixture/\.git'"):
        build(root, control)


def test_home_directory_diagnostic(project, monkeypatch):
    root, _, control = project
    monkeypatch.setenv("HOME", str(root))
    with pytest.raises(ValueError, match=r"workspace .* is the home directory.*Choose a project"):
        build(root, control)
