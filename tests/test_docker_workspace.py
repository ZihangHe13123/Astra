"""Linux bind identity and a real, offline workspace probe when a local image is available."""
import asyncio
import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from agent.sandbox import docker, router
from agent.sandbox.local import LocalSandbox


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_bind_user_applies_to_both_container_lifecycles(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(docker, "sys", SimpleNamespace(platform=platform), raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1234, raising=False)
    monkeypatch.setattr(os, "getegid", lambda: 2345, raising=False)
    sandbox = docker.DockerSandbox(workdir=str(tmp_path))
    for args in (sandbox._build_args("pwd"), sandbox._build_start_args()):
        if platform == "linux":
            assert "--user" in args and args[args.index("--user") + 1] == "1234:2345"
        else:
            assert "--user" not in args
        assert args[args.index("--cap-drop") + 1] == "ALL"
        assert args[args.index("--network") + 1] == "none"
        assert "no-new-privileges:true" in args


def test_root_host_keeps_the_images_default_user(tmp_path, monkeypatch):
    monkeypatch.setattr(docker, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    sandbox = docker.DockerSandbox(workdir=str(tmp_path))
    assert "--user" not in sandbox._container_options()


def test_reused_linux_container_must_match_the_launch_user(tmp_path, monkeypatch):
    monkeypatch.setattr(docker, "sys", SimpleNamespace(platform="linux"), raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1234, raising=False)
    monkeypatch.setattr(os, "getegid", lambda: 2345, raising=False)
    sandbox = docker.DockerSandbox(workdir=str(tmp_path), reuse_container=True)
    item = {
        "Id": "fixture",
        "Config": {"Labels": {"org.astra.mount-owner": sandbox._owner}, "WorkingDir": "/workspace",
                   "Image": sandbox.image, "User": "1234:2345"},
        "Mounts": [{"Type": "bind", "Source": str(tmp_path.resolve()), "Destination": "/workspace", "RW": True}],
        "HostConfig": {"NetworkMode": "none"}, "State": {"Running": True},
    }
    assert sandbox._verified_container_id(item) == "fixture"
    item["Config"]["User"] = "0:0"
    with pytest.raises(RuntimeError):
        sandbox._verified_container_id(item)


def test_linux_auto_rejects_a_python_image_with_an_unusable_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(router, "sys", SimpleNamespace(platform="linux"))
    log = []

    async def available():
        return True

    class Unusable(docker.DockerSandbox):
        async def execute_python(self, code):
            return {"exit_code": 0, "output": "ok"}

        async def probe_workspace(self):
            log.append("probe")
            return {"exit_code": 1, "error": "Permission denied"}

    monkeypatch.setattr(router, "_docker_available", available)
    backend = router.SandboxRouter(None, workdir=str(tmp_path),
                                   local_factory=lambda: LocalSandbox(workdir=str(tmp_path)),
                                   docker_factory=lambda: Unusable(workdir=str(tmp_path)))

    async def scenario():
        try:
            assert isinstance(await backend.resolve(), LocalSandbox)
            assert log == ["probe"]
        finally:
            await backend.close()

    asyncio.run(scenario())


@pytest.fixture
def installed_image():
    if not shutil.which("docker"):
        pytest.skip("requires a local Docker CLI")
    tag = os.getenv("ASTRA_RUN_MOUNT_IMAGE", "astra-sandbox:agent-system-dev")
    image = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", tag], capture_output=True, text=True)
    if image.returncode:
        pytest.skip("requires a local development image")
    return image.stdout.strip()


@pytest.mark.skipif(os.name != "posix", reason="POSIX UID/GID")
@pytest.mark.parametrize("reuse,readonly", [(False, False), (True, False), (False, True)])
def test_linux_bind_access_with_an_installed_image(tmp_path, monkeypatch, reuse, readonly, installed_image):
    monkeypatch.setattr(docker, "sys", SimpleNamespace(platform="linux"), raising=False)
    root = tmp_path / "project"
    root.mkdir(mode=0o700)
    sample = root / "sample.txt"
    sample.write_text("fixture")
    sample.chmod(0o600)
    sandbox = docker.DockerSandbox(workdir=str(root), image=installed_image, network=False,
                                   reuse_container=reuse, workspace_read_only=readonly)

    async def scenario():
        try:
            identity = await sandbox.execute_shell("id -u; id -g")
            assert identity["output"].splitlines() == [str(os.geteuid()), str(os.getegid())]
            probe = await sandbox.probe_workspace()
            assert probe["exit_code"] == 0, probe
            assert list(root.iterdir()) == [sample]
            program = "import json,os; print(json.dumps([os.geteuid(),os.getegid(),open('sample.txt').read()]))"
            if not readonly:
                program += "; open('created.txt','w').write('new')"
            result = await sandbox.execute_python(program)
            assert not result["error"] and result["exit_code"] == 0, result
            assert json.loads(result["output"]) == [os.geteuid(), os.getegid(), "fixture"]
            if not readonly:
                created = root / "created.txt"
                assert created.read_text() == "new"
                # The host volume may assign the parent directory's group to
                # new files. Compare it with a host-created sibling.
                assert (created.stat().st_uid, created.stat().st_gid) == (sample.stat().st_uid, sample.stat().st_gid)
        finally:
            await sandbox.close()

    asyncio.run(scenario())


@pytest.mark.skipif(os.name != "posix", reason="requires Linux containers")
def test_writable_probe_detects_an_actually_readonly_bind(tmp_path, monkeypatch, installed_image):
    sandbox = docker.DockerSandbox(workdir=str(tmp_path), image=installed_image)
    options = sandbox._container_options()
    options[options.index("--mount") + 1] += ",readonly"
    monkeypatch.setattr(sandbox, "_container_options", lambda: options)
    probe = asyncio.run(sandbox.probe_workspace())
    assert probe["exit_code"] != 0 and "Read-only file system" in probe["error"]
    assert not list(tmp_path.iterdir())
