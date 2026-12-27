"""Read-only Git tools and turn tracking must not run repository-provided helpers."""
import asyncio
import os
import shlex
import subprocess
from types import SimpleNamespace

import pytest

from agent.runtime.react import ReActAgent
from agent.runtime.tools.git import register_git_tools
from agent.runtime.tools.registry import ToolRegistry


def git(root, *args, data=None):
    return subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
        cwd=root, input=data, check=True, capture_output=True,
    ).stdout


def init(root, attributes=""):
    root.mkdir()
    git(root, "init", "-q")
    (root / "sample.txt").write_bytes(b"aaaa\n")
    if attributes:
        (root / ".gitattributes").write_text(attributes + "\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "first version")


def change(root):
    path = root / "sample.txt"
    stamp = path.stat().st_mtime - 60
    path.write_bytes(b"zzzz\n")
    os.utime(path, (stamp, stamp))


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_CONFIG_COUNT", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    marker = tmp_path / "invoked"
    program = tmp_path / "mark.sh"
    program.write_bytes(("#!/bin/sh\n: > " + shlex.quote(marker.as_posix()) + "\n").encode())
    program.chmod(0o755)
    return tmp_path / "project", marker, program.as_posix()


def read(root, tool):
    reg = ToolRegistry()
    register_git_tools(reg, workdir=str(root))
    result = asyncio.run(reg.execute(tool, {}))
    assert not result.get("error"), result
    return result["output"]


@pytest.mark.parametrize("helper,tool", [
    ("core.fsmonitor", "git_status"), ("filter.x.clean", "git_status"), ("filter.x.process", "git_diff"),
    ("diff.x.textconv", "git_diff"), ("diff.external", "git_diff"),
    ("filter.a=b.clean", "git_diff"), ("filter.a.b.clean", "git_status"),
    ("include", "git_status"), ("worktree", "git_diff"), ("required", "git_status"),
])
def test_repository_helper_never_runs(project, helper, tool):
    root, marker, program = project
    name = helper.split(".", 1)[1].rsplit(".", 1)[0] if helper.startswith("filter.") else "x"
    init(root, f"sample.txt filter={name} diff=x")
    command = shlex.quote(program)
    if helper == "include":
        extra = root.parent / "included.cfg"
        git(root, "config", "--file", str(extra), "filter.x.clean", command)
        git(root, "config", "include.path", str(extra))
    elif helper == "worktree":
        git(root, "config", "extensions.worktreeConfig", "true")
        git(root, "config", "--worktree", "filter.x.clean", command)
    elif helper == "required":
        git(root, "config", "filter.x.clean", command)
        git(root, "config", "filter.x.required", "true")
    else:
        git(root, "config", helper, command)
    change(root)
    output = read(root, tool)
    assert not marker.exists()
    assert "sample.txt" in output
    if tool == "git_diff":
        assert "-aaaa" in output and "+zzzz" in output


@pytest.mark.parametrize("tool", ["git_log", "git_show"])
def test_signature_helpers_not_invoked(project, tool):
    root, marker, program = project
    init(root)
    header, body = git(root, "cat-file", "commit", "HEAD").split(b"\n\n", 1)
    signature = b"\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----"
    oid = git(root, "hash-object", "-t", "commit", "-w", "--stdin", data=header + signature + b"\n\n" + body)
    git(root, "update-ref", "HEAD", oid.decode().strip())
    git(root, "config", "gpg.program", program)
    git(root, "config", "format.pretty", "%G? %s")
    git(root, "config", "log.showSignature", "true")
    assert "first version" in read(root, tool)
    assert not marker.exists()


@pytest.mark.parametrize("helper", ["filter.x.clean", "core.fsmonitor"])
def test_submodule_helpers_not_invoked(project, helper):
    root, marker, program = project
    sub = root.parent / "source"
    init(sub, "sample.txt filter=x")
    init(root)
    git(root, "submodule", "add", "-q", str(sub), "child")
    git(root, "commit", "-qm", "add submodule")
    git(root / "child", "config", helper, shlex.quote(program))
    change(root / "child")
    change(root)
    for tool in ("git_status", "git_diff"):
        assert "sample.txt" in read(root, tool)
        assert not marker.exists()


def test_global_filter_still_runs(project):
    root, marker, program = project
    init(root, "sample.txt filter=x")
    git(root, "config", "--global", "filter.x.clean", shlex.quote(program))
    change(root)
    assert "sample.txt" in read(root, "git_status")
    assert marker.exists()


def test_existing_config_count_is_preserved(project, monkeypatch):
    root, marker, program = project
    init(root, "sample.txt filter=local")
    git(root, "config", "filter.local.clean", shlex.quote(program))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "status.showUntrackedFiles")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "no")
    (root / "untracked").touch()
    change(root)
    output = read(root, "git_status")
    assert "sample.txt" in output and "untracked" not in output
    assert not marker.exists()


@pytest.mark.parametrize("tool", ["git_status", "git_diff", "git_show"])
def test_read_tools_display_non_ascii_paths(project, tool):
    root, _, _ = project
    init(root)
    name = "示例 脚本.py"
    (root / name).write_bytes(b"original\n")
    git(root, "add", name)
    git(root, "commit", "-qm", "fixture")
    (root / name).write_bytes(b"updated\n")
    assert name in read(root, tool)


def test_tracking_reads_worktree_without_filter(project):
    root, marker, program = project
    init(root, "sample.txt filter=x")
    git(root, "config", "filter.x.clean", shlex.quote(program))
    change(root)
    agent = ReActAgent("test", SimpleNamespace(config=SimpleNamespace(model="fake", capabilities=frozenset())),
                       ToolRegistry(), system_prompt="fixture")
    agent._sandbox = SimpleNamespace(workdir=str(root))
    changed = asyncio.run(agent._git_worktree_snapshot())
    assert changed and "sample.txt" in changed
    assert not marker.exists()


@pytest.mark.parametrize("timeout", [False, True])
def test_config_failure_blocks_status(project, monkeypatch, timeout):
    root, _, _ = project
    init(root)
    reg = ToolRegistry()
    register_git_tools(reg, workdir=str(root))
    real_run, real_popen = subprocess.run, subprocess.Popen
    commands = []

    def fail_query(argv, **kwargs):
        if "config" not in argv:
            return real_run(argv, **kwargs)
        assert kwargs["timeout"] == 5
        if timeout:
            raise subprocess.TimeoutExpired(argv, 5)
        return subprocess.CompletedProcess(argv, 2, b"", b"cannot read filters")

    def record(argv, **kwargs):
        commands.append(argv)
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_query)
    monkeypatch.setattr(subprocess, "Popen", record)
    result = asyncio.run(reg.execute("git_status", {}))
    assert not any("status" in cmd for cmd in commands)
    assert result.get("error")


@pytest.mark.parametrize("where,args", [
    ("plain folder", {"target": "/dev/null", "files": ["OUTSIDE"]}),
    ("plain folder", {"target": "OUTSIDE", "files": ["/dev/null"]}),
    ("plain folder", {"target": "HEAD", "files": ["OUTSIDE"]}),
    ("repository", {"target": "/dev/null", "files": ["OUTSIDE"]}),
    ("repository", {"target": "--staged", "files": ["/dev/null", "OUTSIDE"]}),
    ("repository", {"target": "HEAD", "files": ["/dev/null", "OUTSIDE"]}),
])
def test_diff_never_compares_files_outside_a_repository(project, where, args):
    """Git compares any two files when it has no repository, which would skip the approval of a file read."""
    root, _, _ = project
    outside = root.parent / "outside.txt"
    outside.write_text("OUTSIDE_TEXT")
    if where == "repository":
        init(root)
    else:
        root.mkdir()

    def place(value):
        return [place(item) for item in value] if isinstance(value, list) else value.replace("OUTSIDE", str(outside))

    reg = ToolRegistry()
    register_git_tools(reg, workdir=str(root))
    result = asyncio.run(reg.execute("git_diff", {key: place(value) for key, value in args.items()}))
    assert result["code"] == "git_failed"
    assert "OUTSIDE_TEXT" not in str(result)
