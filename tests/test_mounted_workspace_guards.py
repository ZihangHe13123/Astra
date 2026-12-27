"""Phase 4 acceptance against bound, disposable workspaces. No external recipients."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from agent.runtime import host_execution
from agent.runtime.auto_review import build_input
from agent.runtime.code_mode import register_run_code_tool
from agent.runtime.mounted_execution import MountedPaths
from agent.runtime.shell_hardline import Findings, HardlineDenied, HardlineIncomplete
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.disclosure import CODE_CONTROLS
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.capabilities import WorkspaceMount
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.local import LocalSandbox
from agent.sandbox.strict_docker import StrictDocker
from test_code_mode import WORKSPACE_IMPORT_PROBE, write_shadow_modules


def test_windows_file_witness_compares_each_clock_and_rechecks_name(monkeypatch):
    from agent.runtime.approved_file_write import _windows_read_stable

    def sample(clock, **changes):
        info = dict(st_dev=7, st_ino=10, st_size=123, st_mode=0o100666, st_ctime_ns=clock, st_mtime_ns=42)
        return SimpleNamespace(**{**info, **changes})

    info, opened = sample(1), sample(2)
    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", lambda *a, **kw: current)
        current = info
        assert _windows_read_stable("file", info, opened, opened)
        assert not _windows_read_stable("file", info, opened, sample(3))
        for key in ("st_ino", "st_dev", "st_mtime_ns", "st_size", "st_mode", "st_ctime_ns"):
            current = sample(1, **{key: 99})
            assert not _windows_read_stable("file", info, opened, opened)


@pytest.mark.skipif(os.name == "nt", reason="Non-Windows host")
def test_windows_mode_query_rejects_a_non_windows_host():
    from agent.runtime import mount_guest

    with pytest.raises(OSError, match="Windows host"):
        mount_guest._windows_guest_mode(-1)


@pytest.mark.skipif(os.name != "nt", reason="Windows drive projection")
def test_mounted_tree_binds_projected_execute_bit_and_fails_closed(tmp_path, monkeypatch):
    from agent.runtime import mount_guest

    (tmp_path / "entry").write_bytes(b"same bytes")
    mode = 0o100644
    monkeypatch.setattr(mount_guest, "_windows_guest_mode", lambda fd: mode)
    plain, local, _ = mount_guest.tree_snapshot(tmp_path, git=False)
    mode = 0o100755
    executable, changed, _ = mount_guest.tree_snapshot(tmp_path, git=False)
    assert plain != executable and local != changed

    def unavailable(fd):
        raise ValueError("Cannot read mounted file mode")

    monkeypatch.setattr(mount_guest, "_windows_guest_mode", unavailable)
    with pytest.raises(ValueError, match="Cannot read mounted file mode"):
        mount_guest.tree_snapshot(tmp_path, git=False)


def test_mounted_write_distinguishes_parent_path_from_an_external_link(tmp_path, monkeypatch):
    root = tmp_path / "work"
    root.mkdir()
    alias = root / "alias"
    alias.touch()
    is_symlink = Path.is_symlink
    readlink = os.readlink
    # Supply a POSIX link target without relying on Windows symlink privileges.
    monkeypatch.setattr(Path, "is_symlink", lambda path: path == alias or is_symlink(path))
    monkeypatch.setattr(os, "readlink", lambda path: "../outside" if Path(path) == alias else readlink(path))

    paths = MountedPaths(WorkspaceMount(str(root)), ())
    cwd = PurePosixPath("/workspace")
    paths.target(Findings(), "../outside", cwd, "bash", None, "write")
    assert paths.checks["paths"]["/workspace/../outside"] == [None, False]
    with pytest.raises(HardlineIncomplete, match="symlink leaves the bind"):
        paths.target(Findings(), "alias", cwd, "bash", None, "write")


@pytest.fixture
def image():
    tag = os.environ.get("ASTRA_RUN_MOUNT_IMAGE", "astra-sandbox:agent-system-dev")
    if (
        not shutil.which("docker")
        or subprocess.run(["docker", "image", "inspect", tag], capture_output=True).returncode
    ):
        pytest.skip("requires a local Docker daemon and the development image")
    return tag


def setup(root, monkeypatch, *, image="", **options):
    import nbformat

    monkeypatch.setenv("ASTRA_HOME", str(root.parent / "control"))
    root.mkdir(exist_ok=True)
    backend = DockerSandbox(workdir=str(root), image=image, **options)
    registry = ToolRegistry()
    register_code_tools(registry, backend)
    agent = SimpleNamespace(_sandbox=backend, tools=registry)
    register_run_code_tool(registry, lambda: agent)

    def arguments(tool, shell, python, *, output="out.ipynb", selected=True):
        if tool == "run_code":
            return {"description": "exercise temporary workspace", "code": python}
        if tool == "notebook_execute":
            cells = [
                nbformat.v4.new_markdown_cell("fixture"),
                nbformat.v4.new_code_cell("raise RuntimeError('skipped fixture')"),
                nbformat.v4.new_code_cell(python),
            ]
            nbformat.write(nbformat.v4.new_notebook(cells=cells), root / "case.ipynb")
            return {
                "path": "/workspace/case.ipynb",
                "output_path": output,
                "start_cell": 2,
                "skip_cells": [2] if selected else [],
                "foreground_yield_ms": 0,
            }
        key = "command" if tool == "execute_shell" else "code"
        return {key: shell if key == "command" else python, "foreground_yield_ms": 0}

    return registry, backend, arguments


def working_tree(root):
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


def assert_ok(result):
    assert not result["error"] and result.get("execution", {}).get("exit_code", 0) == 0, result


@pytest.mark.parametrize("tool", ["execute_shell", "execute_python", "notebook_execute", "run_code"])
def test_live_entrypoints_normal_protected_bulk_and_whole_workspace(tmp_path, monkeypatch, image, tool):
    if tool == "notebook_execute":
        image = os.environ.get("ASTRA_RUN_NOTEBOOK_IMAGE", image)
        if subprocess.run(
            ["docker", "run", "--rm", "--network", "none", image, "python", "-c", "import nbclient,nbformat,ipykernel"],
            capture_output=True,
        ).returncode:
            if os.getenv("ASTRA_RUN_NOTEBOOK_IMAGE"):
                pytest.fail("Configured Docker fixture has no working Jupyter kernel packages")
            pytest.skip("requires a Docker image with Jupyter; set ASTRA_RUN_NOTEBOOK_IMAGE")
    root = tmp_path / "project"
    registry, backend, args_for = setup(root, monkeypatch, image=image)

    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)

    git("init", "-q")
    (root / "keep.txt").write_text("committed")
    git("add", "keep.txt")
    git("-c", "user.name=fixture", "-c", "user.email=fixture@invalid", "commit", "-qm", "fixture")
    (root / "keep.txt").write_text("local edits")
    cards = []
    answer = "deny"

    async def decide(card):
        cards.append(card)
        return answer

    registry.set_approval_handler(decide)

    async def run():
        nonlocal answer
        normal = args_for(
            tool,
            "pwd && cat keep.txt > artifact.txt",
            "from pathlib import Path\nassert str(Path.cwd()) == '/workspace'\n"
            "Path('artifact.txt').write_text(Path('keep.txt').read_text())",
            output="normal.ipynb",
        )
        assert_ok(await registry.execute(tool, normal))
        assert (root / "artifact.txt").read_text() == "local edits" and not cards
        bulk = args_for(
            tool,
            "git reset --hard HEAD",
            "import subprocess\nsubprocess.run(['git','reset','--hard','HEAD'],check=True)",
            output="bulk.ipynb",
        )
        # The mounted index is read-only, including after manual approval.
        # Reject an operation that needs its lock before showing a useless card.
        before = working_tree(root)
        refused = await registry.execute(tool, bulk)
        assert refused["code"] == "shell_hardline_denied" and ".git" in refused["error"], refused
        assert working_tree(root) == before and not cards

        # A reviewed bulk operation on ordinary workspace files still works.
        scratch = root / "scratch"
        scratch.mkdir()
        (scratch / "generated.txt").write_text("fixture")
        cleanup = args_for(
            tool,
            "git clean -fd -- scratch/",
            "import subprocess\nsubprocess.run(['git','clean','-fd','--','scratch/'],check=True)",
            output="cleanup.ipynb",
        )
        git_before = working_tree(root / ".git")
        before = working_tree(root)
        assert (await registry.execute(tool, cleanup))["code"] == "approval_denied"
        assert working_tree(root) == before
        assert cards[-1]["kind"] == "mounted_workspace_execution" and cards[-1]["human_only"]
        answer = "once"
        assert_ok(await registry.execute(tool, cleanup))
        assert not (scratch / "generated.txt").exists()
        assert (root / "keep.txt").read_text() == "local edits"
        assert working_tree(root / ".git") == git_before

        answer = "deny"
        protected = args_for(
            tool, "printf reviewed > AGENTS.md", "open('AGENTS.md','w').write('reviewed')", output="guard.ipynb"
        )
        before = working_tree(root)
        assert (await registry.execute(tool, protected))["code"] == "approval_denied"
        assert working_tree(root) == before and cards[-1]["choices"] == ["once", "deny"]
        assert cards[-1]["human_only"] and "AGENTS.md" in cards[-1]["guard_summary"]
        answer = "once"
        assert_ok(await registry.execute(tool, protected))
        assert (root / "AGENTS.md").read_bytes() == b"reviewed"
        if tool == "notebook_execute":
            import nbformat

            nb = nbformat.read(root / "guard.ipynb", 4)
            assert nb.cells[1].execution_count is None and nb.cells[2].execution_count == 1
            assert nb.cells[2].source == "open('AGENTS.md','w').write('reviewed')"
        whole = args_for(tool, "rm -r /workspace", "import shutil\nshutil.rmtree('/workspace')", output="refused.ipynb")
        before = working_tree(root)

        # A refused input can never reach a user transport, including if the guard regresses.
        async def refuse_transport(*_, **__):
            pytest.fail("hard refusal reached the dispatch boundary")

        monkeypatch.setattr(backend, "_exec", refuse_transport)
        monkeypatch.setattr("agent.runtime.code_mode._spawn_program", refuse_transport)
        monkeypatch.setattr("agent.runtime.tools.processes.ProcessManager.start_supervised", refuse_transport)
        result = await registry.execute(tool, whole)
        assert result["code"] == "shell_hardline_denied", result
        assert working_tree(root) == before and len(cards) == 4

    asyncio.run(run())


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_mounted_floor_across_tiers_and_direct_api(tmp_path, monkeypatch, tier):
    root = tmp_path / "project"
    r, s, _ = setup(root, monkeypatch)
    r.approval_tier = tier
    events = []

    async def reject(card):
        events.append((card["kind"], card["choices"], card["human_only"]))
        return "deny"

    r.set_approval_handler(reject)

    async def never(*_, **__):
        pytest.fail("denied call attempted Docker dispatch")

    monkeypatch.setattr(s, "_ensure_image", never)

    async def run():
        for cmd in ["git clean -fd", "printf ok > AGENTS.md"]:
            assert (await r.execute("execute_shell", {"command": cmd}))["code"] == "approval_denied"
            with pytest.raises(HardlineDenied):
                await s.execute_shell(cmd)
        with pytest.raises(HardlineDenied):
            await s.execute_python("open('AGENTS.md','w').write('x')")

    asyncio.run(run())
    assert events == [
        (k, ["once", "deny"], True) for k in ["mounted_workspace_execution", "protected_instruction_file"]
    ]


def test_desktop_sandbox_selection_matches_registered_shell_and_read_only_mount(tmp_path, monkeypatch, image):
    from agent.cli.desktop_permissions import DesktopPermissions
    from agent.cli.sandbox_preferences import execute_sandbox_command
    from agent.sandbox.router import SandboxRouter

    project = tmp_path / "workspace"
    _, docker, _ = setup(project, monkeypatch, image=image, workspace_read_only=True)
    settings = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(settings))
    local = LocalSandbox(workdir=str(project))
    router = SandboxRouter(local, local_factory=lambda: local, docker_factory=lambda: docker)
    panel = DesktopPermissions(router, settings)
    registry = ToolRegistry()
    register_code_tools(registry, router)
    def call(action, **fields):
        return panel.handle({"action": action, "scope": "desktop", **fields}, scope="desktop", sandbox_allowed=True)
    selected = call("sandbox", value="docker", version=call("overview")["sandbox"]["version"])["sandbox"]
    assert selected["active"] == selected["saved"] == "docker"
    assert any("只读" in line for line in selected["detail"])
    assert "DockerSandbox" in execute_sandbox_command(router, ["status"])[0]
    result = asyncio.run(registry.execute("execute_shell", {"command":"pwd", "foreground_yield_ms":0}))
    assert_ok(result)
    assert "/workspace" in result["output"]
    info = asyncio.run(docker.execute_shell("cat /proc/self/mountinfo"))["output"]
    workspace = next(line.split() for line in info.splitlines() if line.split()[4] == "/workspace")
    assert "ro" in workspace[5].split(",")
    assert not execute_sandbox_command(router, ["off"])[1]
    restored = call("overview")["sandbox"]
    assert restored["active"] == restored["saved"] == "local"


def test_capabilities_actual_read_only_mount_and_private_volume(tmp_path, monkeypatch, image):
    root = tmp_path / "project"
    _, s, _ = setup(root, monkeypatch, image=image, workspace_read_only=True)
    assert s.isolates_host_os and s.mounts_host_workspace and not s.allows_network and not s.capabilities.mount.writable
    assert not LocalSandbox().isolates_host_os and LocalSandbox().allows_network
    assert StrictDocker.capabilities.isolates_host_os and not StrictDocker.capabilities.mounts_host_workspace
    (root / "sentinel").write_text("original")

    async def run():
        mount = await s.execute_shell("cat /proc/self/mountinfo")
        line = next(line for line in mount["output"].splitlines() if line.split()[4] == "/workspace")
        assert "ro" in line.split()[5].split(",")
        routes = (await s.execute_shell("cat /proc/net/route"))["output"].splitlines()
        assert routes and all(row.split()[1] != "00000000" for row in routes[1:])
        assert (await s.execute_shell("cat sentinel"))["output"] == "original"
        with pytest.raises(HardlineDenied):
            await s.execute_python("open('sentinel','w').write('wrong')")
        assert (await s.execute_shell("cd /tmp && mkdir scratch && rmdir scratch"))["exit_code"] == 0
        assert (root / "sentinel").read_text() == "original"

    asyncio.run(run())


def test_symlink_and_changed_target_use_guest_names_not_host_root(tmp_path, monkeypatch, image):
    root = tmp_path / "project"
    r, s, _ = setup(root, monkeypatch, image=image)
    nested = root / "sub"
    nested.mkdir()
    (root / "alias").symlink_to("/workspace/sub")
    (nested / "AGENTS.md").write_text("before")
    seen = []

    async def answer(card):
        seen.append(card)
        if len(seen) == 2:
            (nested / "AGENTS.md").write_text("changed")
        return "once"

    r.set_approval_handler(answer)

    async def run():
        args = {"command": "cd alias && printf ok > AGENTS.md", "foreground_yield_ms": 0}
        assert_ok(await r.execute("execute_shell", args))
        assert (nested / "AGENTS.md").read_text() == "ok"
        assert (await r.execute("execute_shell", args))["error"]
        assert (nested / "AGENTS.md").read_text() == "changed"
        for cmd in ["rm -r /workspace/sub/..", "rm -rf ./*", "rm -r .git", "find / -delete"]:
            with pytest.raises(HardlineDenied):
                host_execution.inspect_host("shell", cmd, host_execution.context_for(s), None)

    asyncio.run(run())


@pytest.mark.parametrize("tier,network", [("manual", True), ("auto", True), ("yolo", True), ("manual", False)])
def test_network_routing_records_transport_without_sending(tmp_path, monkeypatch, tier, network):
    root = tmp_path / "project"
    registry, backend, _ = setup(root, monkeypatch, network=network)
    registry.approval_tier = tier
    calls = []
    cards = []
    snapshots = []

    async def transport(command, environment="auto", on_output=None):
        calls.append(command)
        return {"output": "recorded", "error": "", "exit_code": 0}

    monkeypatch.setattr(backend, "execute_shell_stream", transport)

    def snapshot(card, tool, args):
        result = build_input(card, None, arguments=args, state_dir=tmp_path / "control", trial=True)
        snapshots.append(result)
        return result

    registry.approval_snapshot_builder = snapshot

    async def allow(card):
        cards.append(card)
        return "once"

    registry.set_approval_handler(allow)
    args = {"command": "git push origin fixture", "foreground_yield_ms": 0}
    outcome = asyncio.run(registry.execute("execute_shell", args))
    assert_ok(outcome)
    assert calls == [args["command"]]
    if network and tier in {"manual", "auto"}:
        assert len(cards) == 1 and cards[0]["consequential"] == "publish"
        assert cards[0]["choices"] == ["once", "deny"] and not cards[0].get("human_only")
        assert snapshots and snapshots[0].hard_floor_kind == "publish" and snapshots[0].skip_reason != "human_only"
    else:
        assert not cards


@pytest.mark.parametrize("mode", ["default", "background"])
@pytest.mark.parametrize("tool", ["execute_shell", "execute_python"])
def test_real_supervisor_consumes_mounted_decision_once(tmp_path, monkeypatch, image, mode, tool):
    root = tmp_path / "work"
    registry, _, args = setup(root, monkeypatch, image=image)
    decisions = []

    async def yes(card):
        decisions.append(card)
        return "once"

    registry.set_approval_handler(yes)

    async def go():
        payload = args(tool, "printf x >> AGENTS.md", "open('AGENTS.md','a').write('x')")
        payload.pop("foreground_yield_ms")
        if mode == "background":
            payload["background"] = True
        result = await registry.execute(tool, payload)
        assert not result["error"], result
        if mode == "background":
            task = json.loads(result["output"])["process_id"]
            final = await registry.execute("process_poll", {"process_id": task, "wait_ms": 30000})
            assert json.loads(final["output"])["status"] == "completed", final
        else:
            assert_ok(result)
        assert (root / "AGENTS.md").read_bytes() == b"x" and len(decisions) == 1

    asyncio.run(go())


def test_real_reusable_container_rechecks_private_alias_and_tree_coverage(tmp_path, monkeypatch, image):
    root = tmp_path / "project"
    _, s, _ = setup(root, monkeypatch, image=image, reuse_container=True)
    (root / "AGENTS.md").write_text("sentinel")

    async def run():
        try:
            assert (await s.execute_shell("ln -s /workspace /tmp/fixture-link"))["exit_code"] == 0
            result = await s.execute_shell("printf harmless > /tmp/fixture-link/AGENTS.md")
            assert result["exit_code"] != 0 and (root / "AGENTS.md").read_text() == "sentinel"
            assert (await s.execute_shell("cd /tmp && mkdir ordinary && rmdir ordinary"))["exit_code"] == 0
            assert (await s.execute_shell("pwd"))["output"] == "/workspace"
        finally:
            await s.close()

    asyncio.run(run())


def test_changed_capabilities_expire_and_read_only_delegate_preserves_mount(tmp_path, monkeypatch):
    from agent.runtime.tools.delegate import _workspace_sandbox

    root = tmp_path / "root"
    registry, s, _ = setup(root, monkeypatch)

    def no_dispatch(*args, **kwargs):
        pytest.fail("a stale decision reached Docker")

    monkeypatch.setattr(s, "_ensure_image", no_dispatch)

    async def switch(_):
        s.workspace_read_only = True
        return "once"

    registry.set_approval_handler(switch)
    result = asyncio.run(registry.execute("execute_shell", {"command": "printf ok > AGENTS.md"}))
    assert result["error"] and not (root / "AGENTS.md").exists()
    child = root / "delegated"
    child.mkdir()
    worker = _workspace_sandbox(s, child)
    assert worker.capabilities.mount.host == str(child.resolve()) and not worker.capabilities.mount.writable


def test_cross_engine_or_remote_mount_is_refused_before_dispatch(tmp_path, monkeypatch):
    root = tmp_path / "root"
    registry, s, _ = setup(root, monkeypatch)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "tcp://example.invalid:2375")

    def forbidden(*_, **__):
        pytest.fail("unverified remote endpoint contacted")

    monkeypatch.setattr(s, "_ensure_image", forbidden)
    outcome = asyncio.run(registry.execute("execute_python", {"code": "print(42)"}))
    assert outcome["code"] == "shell_hardline_incomplete" and outcome["not_executed"]


def test_mapped_delete_range_in_automatic_review(tmp_path, monkeypatch):
    root = tmp_path / "work"
    _, s, _ = setup(root, monkeypatch)
    for target, scope in [("local.txt", "workspace"), ("/tmp/cache.txt", "container")]:
        source = "rm " + target
        plan = host_execution.inspect_host("shell", source, host_execution.context_for(s), None)
        review = build_input(
            {
                "tool_name": "execute_shell",
                "kind": "mounted_workspace_execution",
                "consequential": "delete",
                "_shell_review": plan.shell.facts,
            },
            None,
            arguments={"command": source},
            state_dir=tmp_path / "control",
            trial=True,
        )
        assert review.hard_floor_kind is None and review.payload["host_facts"]["container_delete_scope"] == scope


def test_real_python_guarded_transfer_and_bulk_directory(tmp_path, monkeypatch, image):
    root = tmp_path / "work"
    r, s, _ = setup(root, monkeypatch, image=image)
    (root / "seed.txt").write_text("immutable")

    async def yes(_):
        return "once"

    r.set_approval_handler(yes)

    async def go():
        result = await r.execute(
            "execute_python",
            {"code": "import shutil\nshutil.copyfile('seed.txt','AGENTS.md')", "foreground_yield_ms": 0},
        )
        assert_ok(result)
        assert (root / "AGENTS.md").read_text() == "immutable"
        for folder in ["src", "build"]:
            dest = root / folder
            dest.mkdir()
            for name in ["a", "b"]:
                (dest / name).touch()
        with pytest.raises(HardlineDenied):
            await s.execute_python("import shutil\nshutil.rmtree('src')")
        assert (root / "src" / "a").exists()
        assert (await s.execute_shell("rm -r build"))["exit_code"] == 0 and not (root / "build").exists()

    asyncio.run(go())


@pytest.mark.parametrize("tool", ["execute_shell", "execute_python", "notebook_execute", "run_code"])
def test_enabled_network_asks_before_any_egress_entry(tmp_path, monkeypatch, tool):
    root = tmp_path / "work"
    registry, backend, args = setup(root, monkeypatch, network=True)

    async def local_kernel(_):
        return ["python", "recording-kernel"]

    monkeypatch.setattr(backend, "notebook_kernel", local_kernel)

    async def never(*_, **__):
        pytest.fail("egress was dispatched after a refusal")

    monkeypatch.setattr(backend, "_exec", never)
    monkeypatch.setattr("agent.runtime.code_mode._spawn_program", never)
    monkeypatch.setattr("agent.runtime.tools.processes.ProcessManager.start_supervised", never)
    cards = []

    async def deny(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(deny)
    payload = args(
        tool, "git push origin sample", "import subprocess\nsubprocess.run(['git','push','origin','sample'])"
    )
    result = asyncio.run(registry.execute(tool, payload))
    assert result["code"] == "approval_denied", result
    assert len(cards) == 1 and cards[0]["consequential"] == "publish" and not cards[0].get("human_only")
    assert "允许联网" in cards[0]["approval_summary"]


def test_mounted_auto_egress_uses_real_approval_backend_and_loopback_reviewer(tmp_path, image):
    from test_auto_trial import _trial, _push, _no_card_outcome, VALID_OUTPUT

    words = "推送到 origin"
    with _trial(
        tmp_path,
        no_card=True,
        mock_shell_execution=True,
        mounted_network=True,
        policy="permissive",
        calls=[_push("mounted-push")],
        output={**VALID_OUTPUT, "quote": words},
    ) as run:
        run.start(words)
        result = _no_card_outcome(run, "mounted-push")
        assert result["decision_source"] == "auto_model" and not run.card_ids(), result
        assert run.posted_call_ids() == {"mounted-push"} and run.executions() == ["mounted-push"]


def test_live_mounted_shell_scripts_and_ptc_share_exact_target(tmp_path, monkeypatch, image):
    root = tmp_path / "work"
    r, s, _ = setup(root, monkeypatch, image=image)
    sub = root / "sub"
    sub.mkdir()
    (sub / "local.py").write_text(
        "from pathlib import Path\nassert Path(__file__).name == 'local.py'\n(Path(__file__).parent / 'AGENTS.md').write_text('script')"
    )
    decisions = []

    async def permit(card):
        decisions.append(card)
        return "once"

    r.set_approval_handler(permit)
    result = asyncio.run(r.execute("execute_shell", {"command": "python3 sub/local.py", "foreground_yield_ms": 0}))
    assert_ok(result)
    assert (sub / "AGENTS.md").read_text() == "script" and len(decisions) == 1
    assert "local.py" in decisions[0]["guard_summary"]


def test_docker_ptc_imports_workspace_modules_after_the_standard_library(tmp_path, monkeypatch, image):
    root = tmp_path / "work"
    registry, _, args_for = setup(root, monkeypatch, image=image, network=False)
    markers = write_shadow_modules(root)

    result = asyncio.run(registry.execute("run_code", args_for("run_code", "", WORKSPACE_IMPORT_PROBE)))

    assert_ok(result)
    assert json.loads(result["output"]) == ["workspace", "1"]
    assert all(not marker.exists() for marker in markers)


def test_ptc_uses_independent_inner_approval_on_docker(tmp_path, monkeypatch, image):
    from agent.runtime.tools.registry import ToolDef
    from test_code_mode import ExecutingAgent

    root = tmp_path / "work"
    registry, backend, _ = setup(root, monkeypatch, image=image)
    for name in ("run_code", *CODE_CONTROLS):
        registry._tools.pop(name)
    agent = ExecutingAgent(registry)
    agent._sandbox = backend
    register_run_code_tool(registry, lambda: agent)
    hits = []
    registry.register(
        ToolDef(
            name="inner_fixture",
            description="record",
            parameters={"type": "object", "properties": {}},
            fn=lambda: hits.append(True) or "value",
            risk="write",
            approval="always",
            manual_approval_check=lambda _: {"kind": "script_ui_control", "operation": "fixture"},
            permission_check=lambda _: None,
            permission_grant=lambda *_: None,
        )
    )
    cards = []

    async def answer(card):
        cards.append(card["tool_name"])
        return "once" if card["tool_name"] == "run_code" else "deny"

    registry.set_approval_handler(answer)
    result = asyncio.run(
        registry.execute(
            "run_code",
            {
                "description": "record outer and inner",
                "code": "open('AGENTS.md','w').write('outer')\nreturn await tools.inner_fixture()",
            },
        )
    )
    assert result["error"] and cards == ["run_code", "inner_fixture"] and hits == []
    assert (root / "AGENTS.md").read_text() == "outer"


def test_bulk_tree_rechecked_after_python_has_started(tmp_path, monkeypatch, image):
    root = tmp_path / "project"
    r, _, _ = setup(root, monkeypatch, image=image)
    work = root / "source"
    work.mkdir()
    (work / "a").write_text("initial")
    (work / "b").write_text("initial")

    async def yes(_):
        return "once"

    r.set_approval_handler(yes)
    program = (
        "from pathlib import Path\nimport time, shutil\nPath('started').touch()\n"
        "while not Path('continue').exists(): time.sleep(.02)\nshutil.rmtree('source')"
    )

    async def run():
        task = asyncio.create_task(r.execute("execute_python", {"code": program, "foreground_yield_ms": 0}))
        try:
            async with asyncio.timeout(20):
                while not (root / "started").exists() and not task.done():
                    await asyncio.sleep(0.02)
            assert (root / "started").exists()
            (work / "a").write_text("concurrent edit")
        finally:
            (root / "continue").touch()
        response = await task
        assert response["execution"]["exit_code"] != 0 and "tree changed" in response["output"].lower(), response
        assert (work / "a").read_text() == "concurrent edit" and (work / "b").read_text() == "initial"

    asyncio.run(run())


def test_docker_card_stays_bound_if_router_switches_to_host(tmp_path, monkeypatch, image):
    from agent.sandbox.router import SandboxRouter

    root = tmp_path / "work"
    root.mkdir()
    local = LocalSandbox(workdir=str(root))
    container = DockerSandbox(workdir=str(root), image=image)
    router = SandboxRouter(container, local_factory=lambda: local, docker_factory=lambda: container)
    r = ToolRegistry()
    register_code_tools(r, router)

    async def switch(_):
        router.switch("local")
        return "once"

    async def forbidden(*_, **__):
        pytest.fail("Docker decision reached a host executor")

    monkeypatch.setattr(local, "execute_shell_stream", forbidden)
    r.set_approval_handler(switch)

    async def run():
        try:
            result = await r.execute(
                "execute_shell", {"command": "printf fixture > AGENTS.md", "foreground_yield_ms": 0}
            )
            assert_ok(result)
            assert router.mode == "local" and (root / "AGENTS.md").read_text() == "fixture"
        finally:
            await router.close()

    asyncio.run(run())


def test_container_path_changed_during_one_command_fails_without_writing(tmp_path, monkeypatch):
    root = tmp_path / "work"
    r, backend, _ = setup(root, monkeypatch)
    (root / "sub").mkdir()
    (root / "sub" / "ordinary").write_text("old")

    async def never(*_, **__):
        pytest.fail("uncertain target reached Docker")

    monkeypatch.setattr(backend, "_ensure_image", never)
    source = "ln -s /workspace/sub /tmp/alias && printf fixture > /tmp/alias/ordinary"
    result = asyncio.run(r.execute("execute_shell", {"command": source}))
    assert result["code"] == "shell_hardline_incomplete" and (root / "sub" / "ordinary").read_text() == "old"


def test_unrelated_external_deletion_keeps_existing_automatic_floor(tmp_path, monkeypatch):
    root = tmp_path / "project"
    _, s, _ = setup(root, monkeypatch)
    source = "rm scratch.txt && gh repo delete fixture"
    plan = host_execution.inspect_host("shell", source, host_execution.context_for(s), None)
    assert plan.shell.facts.floor == "delete_outside_project"


def test_capability_change_while_preparing_image_stops_before_container_launch(tmp_path, monkeypatch):
    root = tmp_path / "work"
    _, backend, _ = setup(root, monkeypatch)

    async def prepare():
        backend.network = True

    async def no_launch(*args, **kwargs):
        pytest.fail("changed network capability reached container launch")

    monkeypatch.setattr(backend, "_ensure_image", prepare)
    monkeypatch.setattr(backend, "_exec", no_launch)
    with pytest.raises(HardlineDenied):
        asyncio.run(backend.execute_shell("printf fixture"))


def test_selected_installation_settings_and_mounted_runtime_are_guarded(tmp_path, monkeypatch):
    root = tmp_path / "project"
    r, s, _ = setup(root, monkeypatch)
    settings = root / "chosen-policy.json"
    r.safety_config_paths.add(settings)
    (root / "running-state").mkdir()
    monkeypatch.setenv("ASTRA_HOME", str(root / "running-state"))
    cards = []

    async def deny(card):
        cards.append(card)
        return "deny"

    r.set_approval_handler(deny)

    async def no_launch(*args, **kwargs):
        pytest.fail("guarded input reached Docker")

    monkeypatch.setattr(s, "_ensure_image", no_launch)

    async def go():
        outcome = await r.execute("execute_shell", {"command": "printf api_key=privatefixture > chosen-policy.json"})
        assert outcome["code"] == "approval_denied" and cards[0]["kind"] == "astra_safety_settings"
        assert "privatefixture" not in repr(cards)
        result = await r.execute("execute_python", {"code": "import shutil\nshutil.rmtree('/workspace/running-state')"})
        assert result["code"] == "shell_hardline_denied" and (root / "running-state").is_dir()

    asyncio.run(go())


@pytest.mark.parametrize("tool", ["execute_shell", "run_code"])
def test_real_project_pytest_creates_only_a_fixture_report(tmp_path, monkeypatch, image, tool):
    root = tmp_path / "work"
    r, _, args = setup(root, monkeypatch, image=image)
    (root / "test_example.py").write_text("def test_fixture():\n    assert 6 * 7 == 42\n")
    cards = []

    async def vote(card):
        cards.append(card)
        return "deny"

    r.set_approval_handler(vote)
    arguments = args(
        tool,
        "python3 -m pytest -q --junitxml=report.xml test_example.py",
        "import subprocess\nsubprocess.run(['python3','-m','pytest','-q','--junitxml=report.xml','test_example.py'],check=True)",
    )
    result = asyncio.run(r.execute(tool, arguments))
    assert_ok(result)
    import xml.etree.ElementTree as ET

    assert ET.parse(root / "report.xml").find(".//testcase").get("name") == "test_fixture" and cards == []


def test_bulk_clean_distinguishes_live_control_files_from_the_requested_scope(tmp_path, monkeypatch, image):
    root = tmp_path / "work"
    r, _, _ = setup(root, monkeypatch, image=image)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    control = root / ".astra" / "processes" / "fixture.recoverable"
    control.touch()
    scratch = root / "scratch"
    scratch.mkdir()
    (scratch / "entry").write_text("fixture")
    votes = []

    async def yes(card):
        votes.append(card)
        return "once"

    r.set_approval_handler(yes)

    async def run():
        denied = await r.execute("execute_shell", {"command": "git clean -fd", "foreground_yield_ms": 0})
        assert denied["code"] == "shell_hardline_denied" and control.is_file()
        clean = await r.execute("execute_shell", {"command": "git clean -fd -- scratch/", "foreground_yield_ms": 0})
        assert_ok(clean)
        assert len(votes) == 1 and not scratch.exists() and control.is_file()

    asyncio.run(run())


@pytest.mark.parametrize("network", [False, True])
def test_marked_read_only_requires_egress_approval_with_a_reachable_network(tmp_path, monkeypatch, image, network):
    from agent.runtime.tools.registry import ToolDef, approval_conversation_scope

    root = tmp_path / "project"
    registry, sandbox, _ = setup(root, monkeypatch, image=image, network=network)
    registry.approval_tier = "auto"
    sample = "CONTAINER_LOOPBACK_HEALTH_CHECK_FIXTURE"
    registry.register(
        ToolDef(
            "test_note",
            "Read local fixture",
            {"type": "object"},
            lambda: sample,
            risk="read",
            approval="never",
            private_read_check=lambda _: True,
        )
    )
    cards = []

    async def decline(card):
        cards.append(card["tool_name"])
        return "deny"

    registry.set_approval_handler(decline)
    code = (
        "import urllib.request\n"  # A container-loopback probe with no external service.
        "try:\n"
        f"    urllib.request.urlopen('http://127.0.0.1:9/{sample}', timeout=0.2).close()\n"
        "except OSError:\n    pass\nprint('isolated probe finished')"
    )

    async def run():
        scope = approval_conversation_scope.set(("local-session", "main"))
        try:
            assert (await registry.execute("test_note", {}))["output"] == sample
            result = await registry.execute("execute_python", {"code": code, "foreground_yield_ms": 0})
            if network:
                assert result["code"] == "approval_denied" and cards == ["execute_python"]
            else:
                assert_ok(result)
                assert "isolated probe finished" in result["output"] and not cards
        finally:
            approval_conversation_scope.reset(scope)
            await sandbox.close()

    asyncio.run(run())


@pytest.mark.parametrize("reuse", [False, True])
@pytest.mark.parametrize("metadata", ["directory", "pointer"])
def test_real_python_guest_accepts_its_own_readonly_git_overlay(tmp_path, image, reuse, metadata):
    root = tmp_path / "workspace"
    root.mkdir()
    if metadata == "directory":
        (root / ".git").mkdir()
    else:
        (root / ".git").write_text("gitdir: fixture\n")
    backend = DockerSandbox(workdir=str(root), image=image, reuse_container=reuse)

    async def run():
        try:
            result = await backend.execute_python(
                'import os\nprint([bool(os.statvfs(item).f_flag & os.ST_RDONLY) for item in [".", ".git"]])'
            )
            assert result["exit_code"] == 0, result
            assert result["output"].strip() == "[False, True]"
        finally:
            await backend.close()

    asyncio.run(run())


def test_docker_guest_checks_require_exactly_the_declared_git_overlay(tmp_path):
    from agent.runtime.mount_guest import _verify_mounts
    from agent.runtime.mounted_execution import guest_request

    sandbox = DockerSandbox(workdir=str(tmp_path))
    root = PurePosixPath("/workspace")
    workspace = (root, ["rw"])
    overlay = (root / ".git", ["ro"])

    def verify(rows):
        plan = host_execution.inspect_host("python", "print(1)", host_execution.context_for(sandbox), None)
        checks = guest_request(plan)
        _verify_mounts([root], checks["writable"], rows, native=False, readonly_git=checks.get("readonly_git"))

    verify([workspace])
    with pytest.raises(RuntimeError):
        verify([workspace, overlay])
    (tmp_path / ".git").mkdir()
    verify([workspace, overlay])
    for rows in (
        [workspace], [workspace, overlay, overlay], [workspace, (root / ".git", ["rw"])],
        [workspace, (root / "other", ["ro"])], [workspace, overlay, (root / "nested", ["ro"])],
    ):
        with pytest.raises(RuntimeError):
            verify(rows)
