"""Real Seatbelt execution and parity with the portable directory inventory."""

import asyncio
from dataclasses import asdict
import json
import os
from pathlib import Path
import shlex
import sys

import pytest

from agent.cli.sandbox_preferences import execute_sandbox_command
from agent.sandbox import native_darwin
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native_policy import NativeSandboxPolicy
from agent.sandbox.router import SandboxRouter
from test_native_ptc import ptc as ptc
from test_native_seatbelt import native_fixture as native_fixture, raw, registry_for
from test_native_workspace_inventory import build, git, project as project_fixture, registered


pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS Native")
project = project_fixture


def program(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def install(tmp_path, monkeypatch):
    home = tmp_path.resolve() / "fixture home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    node = program(home / "distribution/bin/node", 'printf "node-one\\n"')
    (bin_dir / "node").symlink_to(node)
    package = home / "distribution/lib/node_modules/npm"
    cli = program(package / "bin/npm-cli.js", f"node && cat {shlex.quote(str(package / 'package.json'))}")
    (package / "package.json").write_text('{"name":"fixture"}')
    (bin_dir / "npm").symlink_to(cli)
    program(bin_dir / "uv", 'printf "uv-fixture\\n"')
    (bin_dir / "unrelated").write_text("unrelated")
    (home / "distribution/bin/other").write_text("other")
    (home / ".npmrc").write_text("fixture")
    return home, bin_dir, node


def test_toolchain_runs_with_private_home_and_narrow_reads(native, install, monkeypatch):
    home, bin_dir, node = install
    monkeypatch.setenv("NPM_TOKEN", "test-only")
    monkeypatch.setenv("NODE_OPTIONS", "test-only")
    router = SandboxRouter(native, local_factory=LocalSandbox, docker_factory=LocalSandbox)
    message, error = execute_sandbox_command(router, ["native"])
    assert not error and "Native PATH" in message
    assert "node" in message and "npm" in message and str(home) not in message
    registry = registry_for(router)
    registry.yolo = True

    async def run():
        result = await registry.execute("execute_shell", {"command": "npm && uv", "foreground_yield_ms": 0})
        assert not result["error"] and 'node-one\n{"name":"fixture"}uv-fixture' in result["output"], result
        denied = [home / ".npmrc", bin_dir / "unrelated", node.parent / "other"]
        check = """
import os, subprocess, pathlib
assert "NPM_TOKEN" not in os.environ and "NODE_OPTIONS" not in os.environ
assert os.environ["HOME"] == os.environ["TMPDIR"]
assert subprocess.check_output(["node"]).strip() == b"node-one"
print("isolated")
"""
        result = await registry.execute("execute_python", {"code": check, "foreground_yield_ms": 0})
        assert not result["error"] and "isolated" in result["output"], result
        # The kernel test is independent of the runtime's preflight checks.
        outcome = raw(
            native.ensure_available(),
            f"""
import pathlib
for name in {list(map(str, denied))!r}:
    try: pathlib.Path(name).read_text()
    except PermissionError: continue
    raise AssertionError(name)
for name in {[str(node), str(bin_dir / "uv")]!r}:
    try: open(name,"r+b").close()
    except PermissionError: continue
    raise AssertionError(name)
""",
        )
        assert outcome.returncode == 0, outcome.stderr
        await router.close()

    asyncio.run(run())


def test_approved_tool_identity_survives_serialization_but_not_replacement(native, install):
    home, bin_dir, _ = install
    first = native.ensure_available()
    restored = NativeSandboxPolicy.from_launch_record(json.loads(json.dumps(asdict(first))))
    assert restored == first
    restored.verify_launch_inputs()
    (bin_dir / "node").unlink()
    (bin_dir / "node").symlink_to(program(home / "new/bin/node", "echo node-two"))
    with pytest.raises(ValueError, match="toolchain changed"):
        restored.verify_launch_inputs()
    assert native.ensure_available().digest != first.digest
    assert asyncio.run(native.execute_shell("node"))["output"].strip() == "node-two"


def test_supervised_and_persistent_commands_use_the_same_installation(native, install):
    registry = registry_for(native)
    registry.yolo = True

    async def run():
        try:
            for entry in ("execute_shell", "bash"):
                result = await registry.execute(entry, {"command": "node"})
                assert not result["error"] and "node-one" in result["output"], result
        finally:
            await native.close()

    asyncio.run(run())


def test_code_mode_inherits_the_toolchain(ptc, install):
    result = asyncio.run(
        ptc.execute(
            "run_code",
            {
                "description": "Find the fixture executable inside Native",
                "code": 'import shutil\nreturn bool(shutil.which("uv")) and bool(shutil.which("node"))',
            },
        )
    )
    assert not result["error"] and json.loads(result["output"]) is True, result


def test_untrusted_paths_and_private_files_do_not_become_tool_grants(native, install, monkeypatch):
    home, bin_dir, _ = install
    root = Path(native.workdir)
    other = home / "unexpected/bin"
    program(other / "uvx", "echo bad")
    monkeypatch.setenv("PATH", f"{other}:{os.environ['PATH']}")
    (bin_dir / "uv").unlink()
    (bin_dir / "uv").symlink_to(program(home / ".ssh/bin/uv", "echo bad"))
    (bin_dir / "node").unlink()
    (bin_dir / "node").symlink_to(program(root / "bin/node", "echo bad"))
    (bin_dir / "npm").unlink()
    (bin_dir / "npm").symlink_to(program(home / "arbitrary/bin/npm-cli.js", "echo bad"))
    policy = native.ensure_available()
    assert not {str(tool.executable) for tool in policy.toolchain}.intersection(
        {
            str(other / "uvx"),
            str(home / ".ssh/bin/uv"),
            str(root / "bin/node"),
            str(home / "arbitrary/bin/npm-cli.js"),
        }
    )
    assert "Host only" in native.description


def test_disabled_global_git_config_allows_status_but_real_config_stays_private(native, monkeypatch):
    root = Path(native.workdir)
    git(root, "init", "-q")
    (root / "check.txt").write_text("fixture")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    status = asyncio.run(native.execute_shell("git status --short"))
    assert status["exit_code"] == 0 and "check.txt" in status["output"], status
    config = root / "private-config"
    config.write_text("# fixture")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    assert asyncio.run(native.execute_shell("cat private-config"))["exit_code"] != 0


def test_bulk_scan_matches_portable_inventory_and_rechecks_hardlinks(project, monkeypatch):
    root, _, control = project
    nested = root / "nested"
    nested.mkdir()
    git(nested, "init", "-q")
    (root / "alias").symlink_to(root / "tracked.txt")
    (nested / "AGENTS.md").symlink_to(root / "tracked.txt")
    # Exercise both the parallel batches and the sequential small-tree path.
    for index in range(48):
        subtree = root / f"subtree-{index}"
        subtree.mkdir()
        (subtree / "data").touch()
    (root / "subtree-23" / "AGENTS.md").write_text("instructions")
    large = root / "large"
    large.mkdir()
    for i in range(1200):
        (large / f"entry with spaces and unicode β-{i}.txt").touch()
    probe = large / "tail"
    probe.write_text("keep")
    os.mkfifo(root / "fifo")
    reader = native_darwin.BulkReader()
    assert {name for name, _ in reader.entries(large, 5000)} == set(os.listdir(large))
    initial = build(root, control)
    assert str(probe) not in initial.private
    os.link(probe, root.parent / "external")
    changed = build(root, control)
    assert str(probe) in changed.private
    assert str(root / "subtree-23" / "AGENTS.md") in changed.readonly
    assert str(root / "fifo") in changed.private
    assert str(root / "tracked.txt") in changed.readonly
    monkeypatch.setattr(native_darwin.BulkReader, "entries", lambda *_: None)
    assert build(root, control) == changed


def test_linked_checkout_revalidated_after_pointer_change(project):
    root, _, control = project
    child = registered(root, "other checkout")
    assert str(child) in build(root, control).private
    (child / ".git").write_text("invalid metadata\n")
    with pytest.raises(ValueError, match="cannot verify .git metadata"):
        build(root, control)
