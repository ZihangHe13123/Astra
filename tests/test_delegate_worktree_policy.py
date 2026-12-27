"""Synthetic Git configuration and Docker bind records. No child processes."""
import csv
import os
import subprocess
from types import SimpleNamespace

import pytest

from agent.runtime import delegate_worktree, host_execution
from agent.runtime.shell_hardline import HardlineDenied
from agent.runtime.tools import delegate
from agent.sandbox.docker import DockerSandbox


def test_automatic_checkouts_and_inspection_share_git_controls(monkeypatch, tmp_path):
    calls = []
    config = b"local\0filter.Project.a=b.clean\0worktree\0filter.Extra.process\0"

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, config if "config" in argv else b"", b"")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "fixture.local")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "keep")
    path = delegate._create_detached_worktree(SimpleNamespace(workdir=tmp_path), "worker")
    delegate_worktree._git(path, "status", "--porcelain=v2")
    assert [("config" in argv) for argv, _ in calls] == [True, False, True, False]
    for (query, lookup), (argv, options), directory in zip(calls[::2], calls[1::2], (tmp_path, path), strict=True):
        assert "--name-only" in query and "--show-scope" in query and "--includes" in query
        assert str(lookup["cwd"]) == str(directory)
        assert argv[argv.index("-C") + 1] == str(directory)
        for command in (query, argv):
            assert "core.fsmonitor=false" in command and "submodule.recurse=false" in command
            assert f"core.hooksPath={os.devnull}" in command
        assert options["stdin"] == subprocess.DEVNULL and lookup["stdin"] == subprocess.DEVNULL
        env = options["env"]
        assert env["GIT_ALLOW_PROTOCOL"] == "" and env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GIT_NO_LAZY_FETCH"] == "1"
        values = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
        assert values.pop("fixture.local") == "keep"
        assert values == {f"filter.{driver}.{field}": "false" if field == "required" else ""
                          for driver in ("Project.a=b", "Extra") for field in ("clean", "smudge", "process", "required")}
    assert calls[1][0][-5:] == ["worktree", "add", "--detach", str(path), "HEAD"]
    assert calls[3][0][-2:] == ["status", "--porcelain=v2"]
    assert os.environ["GIT_CONFIG_COUNT"] == "1"


def test_unknown_filter_configuration_stops_before_creating_checkout(monkeypatch, tmp_path):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if kwargs.get("encoding"):
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 2, b"", b"configuration unavailable")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(OSError, match="filter lookup failed"):
        delegate._create_detached_worktree(SimpleNamespace(workdir=tmp_path), "worker")
    assert len(calls) == 1 and "config" in calls[0]
    assert not (tmp_path / ".astra").exists()


def _mounts(argv):
    return [next(csv.reader([argv[index + 1]])) for index, argument in enumerate(argv) if argument == "--mount"]


@pytest.mark.parametrize("linked", [False, True])
def test_normal_and_delegated_workspace_keep_git_readonly(tmp_path, linked):
    root = tmp_path / "worker,project"
    root.mkdir()
    metadata = root / ".git"
    if linked:
        metadata.write_text("gitdir: ../fixture/admin\n")
        sandbox = delegate._workspace_sandbox(DockerSandbox(workdir=str(tmp_path)), root, isolated=True)
    else:
        metadata.mkdir()
        sandbox = DockerSandbox(workdir=str(root))
    expected = [
        ["type=bind", f"source={root.resolve()}", "target=/workspace"],
        ["type=bind", f"source={metadata}", "target=/workspace/.git", "readonly"],
    ]
    for argv in (sandbox._build_args("pwd"), sandbox._build_start_args(), sandbox._container_options()):
        assert _mounts(argv) == expected
    assert list(root.iterdir()) == [metadata]
    readonly = DockerSandbox(workdir=str(root), workspace_read_only=True)
    assert _mounts(readonly._container_options()) == [[*expected[0], "readonly"]]


def test_reused_container_verifies_both_bindings(tmp_path):
    metadata = tmp_path / ".git"
    metadata.mkdir()
    sandbox = DockerSandbox(workdir=str(tmp_path), reuse_container=True)
    item = {
        "Id": "fixture",
        "Config": {"Labels": {"org.astra.mount-owner": sandbox._owner}, "WorkingDir": "/workspace",
                   "Image": sandbox.image, "User": sandbox._bind_user},
        "Mounts": [
            {"Type": "bind", "Source": str(metadata), "Destination": "/workspace/.git", "RW": False},
            {"Type": "bind", "Source": str(tmp_path), "Destination": "/workspace", "RW": True},
        ],
        "HostConfig": {"NetworkMode": "none"}, "State": {"Running": True},
    }
    assert sandbox._verified_container_id(item) == "fixture"
    first, second = item["Mounts"]
    for changed in ([second], [first, second, first], [dict(first, RW=True), second],
                    [dict(first, Source=str(tmp_path)), second], [dict(first, Destination="/other"), second]):
        with pytest.raises(RuntimeError):
            sandbox._verified_container_id(dict(item, Mounts=changed))
    sandbox._container_id = item["Id"]
    metadata.rename(tmp_path / "previous")
    metadata.mkdir()
    with pytest.raises(RuntimeError, match=r"\.git"):
        sandbox._verified_container_id(item)


def test_git_mount_identity_changes_invalidate_approval(tmp_path, monkeypatch):
    monkeypatch.setattr("agent.sandbox.docker_endpoint.socket_identity", lambda _endpoint: None)
    sandbox = DockerSandbox(workdir=str(tmp_path))
    initial = host_execution.context_for(sandbox)
    assert len(_mounts(sandbox._container_options())) == 1
    assert not list(tmp_path.iterdir())
    metadata = tmp_path / ".git"
    metadata.mkdir()
    with pytest.raises(HardlineDenied):
        host_execution.verify_mounted_backend(sandbox, initial)
    approved = host_execution.context_for(sandbox)
    metadata.rename(tmp_path / "before")
    metadata.mkdir()
    with pytest.raises(HardlineDenied):
        host_execution.verify_mounted_backend(sandbox, approved)


def test_git_overlay_requires_an_ordinary_directory_or_pointer_file(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    try:
        (tmp_path / ".git").symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    sandbox = DockerSandbox(workdir=str(tmp_path))
    with pytest.raises((ValueError, OSError, RuntimeError), match=r"\.git"):
        sandbox._container_options()
