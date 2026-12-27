"""Stage actual project changes without publishing local recovery data."""

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
from test_core_fixes import _committed_git_repo

from agent.runtime.file_checkpoints import FileCheckpointStore
from agent.runtime.session_handoff import save_handoff
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.git import register_git_tools
from agent.runtime.tools.processes import ProcessManager
from agent.runtime.tools.registry import ToolDef, ToolRegistry
from agent.runtime.turn_change_store import TurnChangeStore
from agent.sandbox.local import LocalSandbox


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, text=True).splitlines()


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = _committed_git_repo(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENT_ALLOW_GIT_WRITE", "1")
    monkeypatch.chdir(root)
    (root / ".gitignore").write_text(".env\n", encoding="utf-8")
    for name in ("skills/hello/SKILL.md", "hooks/config.json"):
        path = root / ".astra" / name
        path.parent.mkdir(parents=True)
        path.write_text("project file", encoding="utf-8")
    return root


def stage(root, **args):
    registry = ToolRegistry()
    register_git_tools(registry, str(root))
    return asyncio.run(registry.execute("git_add", args))


def staged(root):
    return set(git(root, "diff", "--cached", "--name-only"))


PUBLIC = {".gitignore", ".astra/skills/hello/SKILL.md", ".astra/hooks/config.json"}


def link_directory(path, target):
    try:
        path.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("directory links unavailable")


def test_empty_process_recovery_keeps_the_installed_file_inventory_unchanged(project):
    # The installed updater imports the backend to check the new runtime.
    before = {p for p in project.rglob("*") if p.is_file()}
    ProcessManager()
    assert {p for p in project.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("via_tool,linked", [(True, False), (False, False), (True, True)])
def test_runtime_stores_keep_ignored_file_contents_out_of_git(project, via_tool, linked):
    if linked:
        # Even a target named .astra must not acquire our ignore policy.
        target = project.parent / ".astra"
        (project / ".astra").rename(target)
        link_directory(project / ".astra", target)
    original = b"private test value\n"
    env = project / ".env"
    env.write_bytes(original)
    checkpoints = FileCheckpointStore(project)
    pending = checkpoints.capture([env], operation="edit")
    env.write_bytes(b"new value\n")
    checkpoint = checkpoints.finalize(pending)
    assert (checkpoints.root / checkpoint / "0.before.bin").read_bytes() == original

    changes = TurnChangeStore(project, "local")
    try:
        changes.begin_turn("edit")
        changes.note_capture(".env", original)
        assert changes.seal() is not None
        assert any(path.read_bytes() == original for path in changes.root.rglob("before.*.bin"))
    finally:
        changes.close()
    save_handoff("private handoff", session_id="local")
    processes = ProcessManager()

    async def capture():
        async def task(output):
            output("stdout", "private output")
            return {"output": "private output", "error": "", "exit_code": 0}

        process = processes.start(task, kind="shell", label="test command")
        processes.expose(process)
        await process.task
        assert process.output_path.read_text(encoding="utf-8") == "private output"

    asyncio.run(capture())
    registry = ToolRegistry(artifact_dir=project / ".astra" / "tool-results", max_inline_chars=100)
    registry.register(ToolDef("large", "read", {"type": "object"}, lambda: "z" * 500))
    assert Path(asyncio.run(registry.execute("large", {}))["artifact_path"]).is_file()
    (project / "app.py").write_text("pass\n", encoding="utf-8")

    if via_tool:
        assert not stage(project)["error"]
    else:
        git(project, "add", ".")
    if linked:
        assert not list(target.rglob(".gitignore"))
        assert staged(project) == {".astra", ".gitignore", "app.py"}
    else:
        assert staged(project) == PUBLIC | {"app.py"}
    assert (project / ".gitignore").read_text(encoding="utf-8") == ".env\n"


@pytest.mark.parametrize("args", [{}, {"files": "-A"}, {"path": "nested", "files": "--all"}])
def test_git_add_protects_legacy_artifacts_without_ignore_files(project, args):
    for base in (project, project / "nested"):
        for name in ("checkpoints", "turn-changes", "processes", "process-output", "handoffs", "tool-results",
                     "file-transactions", "delegate-worktrees"):
            directory = base / ".astra" / name
            directory.mkdir(parents=True)
            (directory / "private").write_bytes(b"test only")
    (project / "nested" / "code.py").write_text("pass\n", encoding="utf-8")
    assert not stage(project, **args)["error"]
    assert staged(project) == PUBLIC | {"nested/code.py"}


@pytest.mark.parametrize("via_tool", [True, False])
def test_unfinished_private_write_and_nested_worker_checkout_are_never_staged(project, via_tool):
    import json

    from agent.runtime.tools.delegate import _create_detached_worktree
    from agent.runtime.tools.files import register_file_tools

    registry = ToolRegistry()
    register_file_tools(registry, str(project))

    async def write_part():
        start = await registry.execute("begin_file_write", {"path": ".env", "overwrite": False})
        write_id = json.loads(start["output"])["write_id"]
        result = await registry.execute("write_file_chunk", {
            "write_id": write_id, "sequence": 0, "content": "private test value",
        })
        assert not result["error"]
        assert (project / ".astra/file-transactions" / f"{write_id}.part").read_bytes() == b"private test value"

    asyncio.run(write_part())
    worker = _create_detached_worktree(LocalSandbox(workdir=str(project)), "test")
    try:
        assert (worker / ".git").is_file()
        if via_tool:
            # Simulate recovery from a release that did not create these files.
            for name in ("file-transactions", "delegate-worktrees"):
                (project / ".astra" / name / ".gitignore").unlink(missing_ok=True)
            assert not stage(project)["error"]
        else:
            git(project, "add", ".")
        assert staged(project) == PUBLIC
    finally:
        registry.hooks.dispatch_session_end("test", "session_switch")
        git(project, "worktree", "remove", str(worker))


@pytest.mark.parametrize("files", ["--all", "-u", "*.py"])
def test_linked_staging_uses_the_checkout_root_and_a_literal_target(project, files):
    work = project / "nested"
    (work / ".astra").mkdir(parents=True)
    target = work / "saved [1]"
    target.mkdir()
    link_directory(work / ".astra" / "checkpoints", target)
    other = work / "saved 1"
    other.mkdir()
    private, public = target / "legacy.py", other / "example.py"
    for file in private, public:
        file.write_text("already staged")
    git(project, "add", "--", "nested/saved [1]/legacy.py", "nested/saved 1/example.py")
    private.write_text("private update")
    public.write_text("project update")
    assert not stage(project, path="nested", files=files)["error"]
    assert git(project, "show", ":nested/saved [1]/legacy.py") == ["already staged"]
    assert git(project, "show", ":nested/saved 1/example.py") == ["project update"]


def test_local_process_overflow_output_stays_out_of_plain_git_add(project):
    sandbox = LocalSandbox(workdir=str(project), max_output_bytes=100)
    result = asyncio.run(sandbox.execute_python("print('long output' * 100)"))
    assert Path(result["artifact_path"]).is_file()
    git(project, "add", ".")
    assert staged(project) == PUBLIC


@pytest.mark.parametrize("link", ["root", "leaf"])
def test_long_command_keeps_success_and_full_output_in_linked_storage(project, link):
    storage = project / "saved [1]"
    if link == "root":
        (project / ".astra").rename(storage)
        link_directory(project / ".astra", storage)
        outputs = storage / "process-output"
    else:
        outputs = storage / "output"
        outputs.mkdir(parents=True)
        link_directory(project / ".astra/process-output", outputs)
    keep = storage / "notes.txt"
    keep.write_text("project data")
    registry = ToolRegistry()
    register_code_tools(registry, LocalSandbox(workdir=str(project), max_output_bytes=100))

    async def once(card):
        return "once"

    registry.set_approval_handler(once)
    (project / "run.py").write_text(
        "from pathlib import Path\n"
        "with Path('marker').open('a') as f: f.write('once')\n"
        "print('x' * 500 + 'done-123')\n",
        encoding="utf-8",
    )
    result = asyncio.run(registry.execute("execute_shell", {
        "command": f'"{sys.executable}" run.py', "foreground_yield_ms": 0,
    }))
    assert (project / "marker").read_text() == "once"
    assert not result["error"] and result["execution"]["exit_code"] == 0, result
    saved, = outputs.glob("*.log")
    assert saved.read_text().rstrip().endswith("done-123")
    assert not (outputs / ".gitignore").exists()
    assert not stage(project)["error"]
    assert saved.relative_to(project).as_posix() not in staged(project)
    assert keep.relative_to(project).as_posix() in staged(project)
    assert "marker" in staged(project)


def test_git_add_preserves_the_existing_index_and_does_not_widen_selection(project):
    private = project / ".astra/checkpoints/legacy"
    private.parent.mkdir()
    private.write_bytes(b"already staged")
    git(project, "add", ".astra/checkpoints/legacy")
    private.write_bytes(b"private update")
    (project / "first.txt").write_bytes(b"modified")
    assert not stage(project, files="-u")["error"]
    assert git(project, "show", ":.astra/checkpoints/legacy") == ["already staged"]
    assert staged(project) == {".astra/checkpoints/legacy", "first.txt"}
    stage(project, files="  ")
    assert staged(project) == {".astra/checkpoints/legacy", "first.txt"}


def test_handoff_preserves_existing_ignore_rules_and_custom_locations(project):
    directory = project / ".astra" / "handoffs"
    directory.mkdir()
    existing = directory / ".gitignore"
    existing.write_bytes(b"# local policy\n*\n")
    save_handoff("handoff", session_id="local")
    assert existing.read_bytes() == b"# local policy\n*\n"
    other = project / "docs"
    save_handoff("example", session_id="docs", base_dir=other)
    assert not (other / ".gitignore").exists()


def test_ignore_installation_skips_links_without_breaking_handoffs(project):
    elsewhere = project / "other"
    elsewhere.mkdir()
    directory = project / ".astra" / "handoffs"
    link_directory(directory, elsewhere)
    handoff = save_handoff("private", session_id="local")
    assert handoff.read_text() == "private"
    assert (elsewhere / "latest.md").read_text() == "private"
    assert not (elsewhere / ".gitignore").exists()
    directory.unlink()
    directory.mkdir()
    sentinel = elsewhere / "rules"
    sentinel.write_bytes(b"keep this")
    (directory / ".gitignore").symlink_to(sentinel)
    save_handoff("private", session_id="local")
    assert sentinel.read_bytes() == b"keep this"


def test_explicit_git_add_cannot_update_runtime_files_below_the_working_directory(project):
    directory = project / ".astra" / "handoffs"
    directory.mkdir()
    (directory / "legacy.md").write_bytes(b"private")
    stage(project, files=".astra/handoffs/legacy.md")
    stage(project, path=".astra/handoffs")
    assert staged(project) == set()
