"""Transactions use synthetic workspaces, an isolated host control area and no live provider."""

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent.sandbox.transaction import Transaction
from agent.sandbox.strict_files import capture_selected, manifest

IMAGE = "python:3.12-slim"


def tree(root):
    return {
        p.relative_to(root).as_posix(): (p.stat().st_mode, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in root.rglob("*")
        if p.is_file()
    }


def test_snapshot_reads_selected_working_bytes_and_rejects_links_and_reserved(tmp_path):
    if os.name == "nt":
        pytest.skip("directory-handle admission is currently POSIX only")
    (tmp_path / "answer.py").write_text("working copy")
    (tmp_path / "untracked").write_text("selected")
    (tmp_path / ".env").write_text("synthetic")
    (tmp_path / "alias").symlink_to(tmp_path / "answer.py")
    snap = capture_selected(tmp_path, ["answer.py", "untracked"])
    assert set(snap) == {"answer.py", "untracked"}
    assert manifest(snap)["answer.py"]["sha256"] == hashlib.sha256(b"working copy").hexdigest()
    for bad in [".env", ".git/config", "../other", "alias"]:
        with pytest.raises((ValueError, OSError)):
            capture_selected(tmp_path, [bad])
    os.link(tmp_path / "answer.py", tmp_path / "hard")
    with pytest.raises(ValueError):
        capture_selected(tmp_path, ["hard"])


@pytest.fixture
def engine():
    if os.name == "nt":
        pytest.skip("directory-handle admission is currently POSIX only")
    cli = shutil.which("docker")
    if not cli or subprocess.run([cli, "image", "inspect", IMAGE], capture_output=True).returncode:
        pytest.skip("live Linux Docker engine and preinstalled python:3.12-slim required")


def test_real_registry_workspace_review_discard(engine, tmp_path, monkeypatch):
    source = tmp_path / "project"
    source.mkdir()
    (source / "answer.py").write_text("value = 1\n")
    (source / "unselected.txt").write_text("synthetic private file")
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "control"))
    before = tree(source)

    async def check():
        txn = await Transaction.start(source, ["answer.py"], owner="conversation-a", image=IMAGE)
        try:
            registry = txn.registry()
            result = await registry.execute("edit_file", {"path": "answer.py", "old": "1", "new": "42"})
            assert not result.get("error"), result
            result = await registry.execute("execute_python", {"code": "from answer import value; print(value)"})
            assert "42" in result["output"] and result["execution"]["exit_code"] == 0
            assert tree(source) == before
            denied = await registry.execute("bash", {"command": "pwd"})
            assert denied.get("error")
            report = await txn.review()
            assert report["state"] == "reviewed" and report["changes"][0]["path"] == "answer.py"
            assert len(report["candidate_digest"]) == 64
            assert report["cleanup"] == "verified"
            assert (await txn.review())["candidate_digest"] == report["candidate_digest"]
            assert (await registry.execute("execute_python", {"code": "print(1)"})).get("error")
            with pytest.raises((ValueError, PermissionError)):
                Transaction.open(source, txn.id, owner="conversation-b")
        finally:
            assert (await txn.discard())["state"] == "discarded"
        assert (await txn.discard())["cleanup"] == "verified"
        assert tree(source) == before

    asyncio.run(check())


def test_strict_task_call_budget_matches_documented_default():
    from agent.sandbox.transaction import MAX_TASK_CALLS

    assert MAX_TASK_CALLS == 128


def test_real_transaction_stops_at_call_budget_before_creating_a_worker(engine, tmp_path, monkeypatch):
    from agent.sandbox import transaction
    from agent.sandbox.strict_docker import StrictDocker

    source = tmp_path / "project"
    source.mkdir()
    (source / "answer.txt").write_text("answer\n")
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "control"))
    monkeypatch.setattr(transaction, "MAX_TASK_CALLS", 2, raising=False)
    create_names = []
    checked = StrictDocker.checked

    async def record_create(self, *args, **kwargs):
        if args[0] == "create":
            create_names.append(args[args.index("--name") + 1])
        return await checked(self, *args, **kwargs)

    monkeypatch.setattr(StrictDocker, "checked", record_create)

    async def check():
        txn = await Transaction.start(source, ["answer.txt"], owner="local-cli")
        try:
            registry = txn.registry()
            for _ in range(2):
                result = await registry.execute("read_file", {"path": "answer.txt"})
                assert not result["error"] and result["output"].strip() == "answer"
            worker = txn.backend(txn.status()).prefix + "-run"
            assert create_names.count(worker) == 2
            denied = await registry.execute("read_file", {"path": "answer.txt"})
            assert "strict task call budget exhausted" in denied["error"]
            assert len(txn.status()["receipts"]) == 2
            assert create_names.count(worker) == 2
        finally:
            await txn.discard()

    asyncio.run(check())


@pytest.fixture
def project(tmp_path, monkeypatch):
    source = tmp_path / "project"
    source.mkdir()
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "authority"))
    (source / "tracked.txt").write_text("committed\n")

    def git(*args):
        subprocess.run(["git", *args], cwd=source, check=True, capture_output=True)

    git("init", "-q")
    git("add", "tracked.txt")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgSign=false",
        "commit",
        "-qm",
        "baseline",
    )
    (source / "tracked.txt").write_text("uncommitted\n")
    (source / "untracked.txt").write_text("new input\n")
    (source / ".env").write_text("SYNTHETIC_PRIVATE_MARKER=fixture\n")
    return source


def test_missing_engine_and_unselected_inputs_fail_closed(project, tmp_path, monkeypatch):
    before = tree(project)
    monkeypatch.setenv("PATH", str(tmp_path / "absent"))
    with pytest.raises((FileNotFoundError, ValueError)):
        asyncio.run(Transaction.start(project, ["tracked.txt"], owner="test"))
    with pytest.raises(ValueError):
        asyncio.run(Transaction.start(project, [".env"], owner="test"))
    assert tree(project) == before
    assert not (tmp_path / "authority/sandbox-transactions").exists()


def test_live_controls_dirty_source_receipts_and_bounds(engine, project, tmp_path, monkeypatch):
    from agent.sandbox.strict_docker import OUTPUT_LIMIT

    monkeypatch.setenv("ASTRA_SYNTHETIC_HOST_ONLY", "private-fixture")
    before = tree(project)

    async def check():
        txn = await Transaction.start(project, ["tracked.txt", "untracked.txt"], owner="test", image=IMAGE, timeout=2)
        try:
            tools = txn.registry()
            result = await tools.execute(
                "execute_python",
                {
                    "code": (
                        "import json, os\nfrom pathlib import Path\n"
                        "s=os.statvfs('/workspace')\n"
                        "print(json.dumps([os.getuid(),s.f_blocks*s.f_frsize,s.f_files,"
                        "Path('tracked.txt').read_text(),Path('untracked.txt').read_text(),"
                        "Path('.env').exists(),Path('.git').exists(),os.getenv('ASTRA_SYNTHETIC_HOST_ONLY'),"
                        f"Path({str(txn.root)!r}).exists(),Path({str(project)!r}).exists()]))"
                    )
                },
            )
            assert not result["error"], result
            uid, size, inodes, *values = json.loads(result["output"])
            assert uid == 65534 and 0 < size <= 32 * 1024**2 and 0 < inodes <= 1024
            assert values == ["uncommitted\n", "new input\n", False, False, None, False, False]
            state = txn.status()
            info = await txn.backend(state).inspect(state["holder"]["id"])
            config = info["HostConfig"]
            assert config["ReadonlyRootfs"] and config["NetworkMode"] == "none"
            assert config["CapDrop"] == ["ALL"] and config["Memory"] == 256 * 1024**2
            assert config["PidsLimit"] == 64 and config["NanoCpus"] == 1_000_000_000
            assert not any(m["Type"] == "bind" for m in info["Mounts"])
            assert (await tools.execute("execute_shell", {"command": "printf fail-output; echo reason >&2; exit 7"}))[
                "execution"
            ]["exit_code"] == 7
            failed = txn.status()["receipts"][-1]
            artifact = json.loads((txn.root / failed["output_ref"]).read_text())
            assert artifact["stdout"] == "fail-output" and artifact["stderr"].strip() == "reason"
            await tools.execute("execute_python", {"code": "print('x'*190000)"})
            receipt = txn.status()["receipts"][-1]
            assert receipt["output_truncated"]
            assert len(json.loads((txn.root / receipt["output_ref"]).read_text())["stdout"]) == OUTPUT_LIMIT
            timed = await tools.execute("execute_shell", {"command": "echo started; sleep 15"})
            assert timed["execution"]["status"] == "timed_out" and "started" in timed["error"]
            assert txn.status()["receipts"][-1]["cleanup"] == "verified"
            for name, args in [
                ("execute_shell", {"command": "pwd", "background": True}),
                ("run_code", {"code": "print(1)"}),
                ("delegate_task", {}),
                ("git_push", {}),
                ("process_start", {}),
                ("apply", {}),
            ]:
                assert (await tools.execute(name, args))["error"]
            assert tree(project) == before
        finally:
            await txn.discard()
        assert tree(project) == before

    asyncio.run(check())


def test_two_live_tasks_freeze_different_candidates_and_cleanup_only_their_resources(engine, project):
    before = tree(project)

    async def check():
        a = await Transaction.start(project, ["tracked.txt"], owner="a")
        b = None
        try:
            b = await Transaction.start(project, ["tracked.txt"], owner="b")
            ar, br = a.registry(), b.registry()
            result = await ar.execute("execute_shell", {"command": "rm tracked.txt; printf added > new.txt"})
            assert not result["error"]
            assert (await br.execute("read_file", {"path": "tracked.txt"}))["output"].strip() == "uncommitted"
            review = await a.review()
            assert {(c["path"], c["operation"]) for c in review["changes"]} == {
                ("tracked.txt", "delete"),
                ("new.txt", "add"),
            }
            assert (await a.discard())["cleanup"] == "verified"
            assert not (a.root / "candidate.json").exists()
            assert not (await br.execute("execute_shell", {"command": "chmod 600 tracked.txt"}))["error"]
            second = await b.review()
            assert second["changes"][0]["operation"] == "mode"
            assert review["candidate_digest"] != second["candidate_digest"]
        finally:
            await a.discard()
            if b is not None:
                await b.discard()
        assert tree(project) == before

    asyncio.run(check())


async def wait_for_worker(txn, proc=None):
    from agent.sandbox.strict_docker import checked

    async with asyncio.timeout(15):
        while True:
            if proc is not None and proc.returncode is not None:
                raise AssertionError(f"controller exited before the worker started: {await proc.communicate()}")
            ids = await checked("ps", "-q", "--filter", "name=" + txn.backend(_raw_state(txn)).prefix + "-run")
            if ids:
                return
            await asyncio.sleep(0.05)


def _raw_state(txn):
    return json.loads((txn.root / "state.json").read_text())


def test_live_cancellation_leaves_source_intact(engine, project, monkeypatch):
    from agent.runtime.instance_lock import InstanceAlreadyRunning
    from agent.sandbox.strict_docker import StrictDocker

    before = tree(project)

    async def check():
        txn = await Transaction.start(project, ["tracked.txt"], owner="test")
        cleaning = asyncio.Event()
        release = asyncio.Event()
        real_clean = StrictDocker.clean

        async def clean(self, *, worker_only=False):
            if not worker_only:
                cleaning.set()
                await release.wait()
            await real_clean(self, worker_only=worker_only)

        monkeypatch.setattr(StrictDocker, "clean", clean)
        try:
            call = asyncio.create_task(
                txn.registry().execute("execute_shell", {"command": "echo staged > tracked.txt; sleep 30"})
            )
            await wait_for_worker(txn)
            with pytest.raises(InstanceAlreadyRunning):
                await txn.review()
            call.cancel()
            await asyncio.wait_for(cleaning.wait(), timeout=10)
            call.cancel()
            await asyncio.sleep(0)
            assert not call.done()
            with pytest.raises(InstanceAlreadyRunning):
                txn.status()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await call
            record = txn.status()
            assert record["state"] == "unknown" and record["cleanup"] == "verified"
            assert record["receipts"][-1]["status"] == "cancelled"
            assert (await txn.registry().execute("execute_shell", {"command": "pwd"}))["error"]
        finally:
            release.set()
            await txn.discard()
        assert tree(project) == before

    asyncio.run(check())


def test_live_controller_exit_reconciles_only_by_discard(engine, project):
    before = tree(project)

    async def check():
        txn = await Transaction.start(project, ["tracked.txt"], owner="local-cli", timeout=2)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "agent.cli.strict_sandbox",
            "call",
            txn.id,
            "execute_shell",
            '{"command":"echo private > tracked.txt; sleep 30"}',
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "ASTRA_WORKSPACE": str(project)},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            await wait_for_worker(txn, proc)
            proc.kill()
            await proc.wait()
            observed = Transaction.open(project, txn.id, owner="local-cli")
            record = observed.status()
            assert record["state"] == "unknown" and record["receipts"][-1]["status"] == "unknown"
            backend = txn.backend(record)
            async with asyncio.timeout(12):
                while (await backend.inspect(backend.prefix + "-run"))["State"]["Running"]:
                    await asyncio.sleep(0.2)
            with pytest.raises(ValueError):
                await observed.review()
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            assert (await txn.discard())["cleanup"] == "verified"
            assert not await txn.backend(txn.status()).containers()
        assert tree(project) == before

    asyncio.run(check())


def test_scripted_agent_only_sees_transaction_tools_and_private_files(engine, project):
    from agent.cli.strict_sandbox import ask

    before = tree(project)

    class ScriptedModel:
        def __init__(self):
            self.calls = 0
            self.schemas = []
            self.outputs = []

        async def chat_stream(self, messages, **kwargs):
            self.schemas.append({t["function"]["name"] for t in kwargs.get("tools") or []})
            self.outputs = [m["content"] for m in messages if m["role"] == "tool"]
            steps = [
                ("delegate_task", {}),
                ("read_file", {"path": "tracked.txt"}),
                ("write_file", {"path": "answer.txt", "content": "private-40"}),
                ("edit_file", {"path": "answer.txt", "old": "40", "new": "42"}),
                ("search_files", {"pattern": "private-42"}),
                ("execute_python", {"code": "print(open('answer.txt').read())"}),
                ("execute_shell", {"command": "cat answer.txt"}),
            ]
            if self.calls == len(steps):
                yield {"type": "done", "content": "finished", "usage": None}
                return
            name, args = steps[self.calls]
            self.calls += 1
            yield {
                "type": "tool_calls",
                "content": "",
                "calls": [
                    {"id": f"private-{self.calls}", "name": name, "arguments": json.dumps(args)},
                ],
                "usage": None,
            }

    async def check():
        txn = await Transaction.start(project, ["tracked.txt"], owner="test")
        try:
            model = ScriptedModel()
            result = await ask(txn, "Create answer.txt and check it with Python.", model)
            assert result["answer"] == "finished" and any("private-42" in str(v) for v in model.outputs)
            assert model.schemas[0] == set(txn.registry().tool_names)
            assert all(s == model.schemas[0] for s in model.schemas)
            assert any("ToolDisabled" in str(v) for v in model.outputs)
            assert [r["tool"] for r in txn.status()["receipts"]] == [
                "read_file",
                "write_file",
                "edit_file",
                "search_files",
                "execute_python",
                "execute_shell",
            ]
            assert [c["path"] for c in (await txn.review())["changes"]] == ["answer.txt"]
        finally:
            await txn.discard()
        assert tree(project) == before

    asyncio.run(check())


def test_failed_strict_startup_selection_never_uses_an_ordinary_preference(tmp_path, monkeypatch):
    from agent.cli.sandbox_preferences import resolve_startup_sandbox_mode, save_selected_sandbox_mode

    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    save_selected_sandbox_mode("local")
    with pytest.raises(ValueError, match="explicit input"):
        resolve_startup_sandbox_mode("strict")
    assert resolve_startup_sandbox_mode("auto") == "false"


def test_remote_result_projection_does_not_open_host_artifacts(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from agent.runtime.react import ReActAgent

    agent = SimpleNamespace(_sandbox=SimpleNamespace(remote_workspace=True))
    event = {
        "name": "read_file",
        "output": "preview",
        "output_truncated": True,
        "artifact_path": str(tmp_path / "host-only.txt"),
    }

    def unexpected_read(*args, **kwargs):
        raise AssertionError("host projection opened a file")

    monkeypatch.setattr(Path, "read_text", unexpected_read)
    assert ReActAgent._auto_image_message_from_tool_event(agent, event, occurrence_id="fixture") is None


def test_real_missing_image_and_candidate_limits(engine, project, monkeypatch):
    before = tree(project)

    async def check():
        from agent.sandbox.strict_docker import EngineError

        with pytest.raises(EngineError):
            await Transaction.start(project, ["tracked.txt"], owner="test", image="astra-fixture-missing:strict-test")
        txn = await Transaction.start(project, ["tracked.txt"], owner="test")
        try:
            tools = txn.registry()
            result = await tools.execute(
                "execute_python",
                {"code": "from pathlib import Path\nfor n in range(260): Path('sample-'+str(n)).touch()"},
            )
            assert not result["error"]
            with pytest.raises(EngineError, match="file limit"):
                await txn.review()
            assert txn.status()["state"] == "unknown"
            assert txn.status()["cleanup"] == "verified"
            assert not (txn.root / "candidate.json").exists()
        finally:
            await txn.discard()
        assert tree(project) == before

    asyncio.run(check())


def test_launcher_cli_review_discard_from_user_project(engine, project, tmp_path):
    launcher = Path(__file__).resolve().parents[1] / "astra.py"
    env = {**os.environ, "ASTRA_HOME": str(tmp_path / "authority")}
    before = tree(project)

    def command(*args, ok=True):
        result = subprocess.run(
            [sys.executable, str(launcher), "sandbox", *args],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert (result.returncode == 0) == ok, (result.stderr, result.stdout)
        return json.loads(result.stdout or result.stderr) if ok else None

    identity = command("start", "tracked.txt")["id"]
    assert {"id": identity, "state": "active"} in command("list")["transactions"]
    try:
        command("call", identity, "write_file", json.dumps({"path": "fresh.txt", "content": "human-selected fixture"}))
        matches = command("call", identity, "search_files", json.dumps({"pattern": "human-selected"}))
        assert "fresh.txt:1:" in matches["output"]
        assert command("status", identity)["receipts"][-1]["tool"] == "search_files"
        report = command("review", identity)
        assert report["changes"][0]["after"]["sha256"] == hashlib.sha256(b"human-selected fixture").hexdigest()
        assert "human-selected fixture" in report["changes"][0]["preview"]
        command("apply", identity, ok=False)
    finally:
        assert command("discard", identity)["state"] == "discarded"
    assert tree(project) == before


def test_task_policy_and_worker_identity_are_checked_again(engine, project, monkeypatch):
    before = tree(project)

    async def check():
        monkeypatch.setenv("AGENT_TOOL_DENY", "execute_shell")
        txn = await Transaction.start(project, ["tracked.txt"], owner="test")
        try:
            tools = txn.registry()
            blocked = await tools.execute("execute_shell", {"command": "echo denied"})
            assert blocked["error"] and txn.status()["receipts"] == []
            first = await tools.execute("read_file", {"path": "tracked.txt"}, call_id="once")
            assert first["output"] == "uncommitted\n"
            repeated = await tools.execute("read_file", {"path": "tracked.txt"}, call_id="once")
            assert repeated["error"] and len(txn.status()["receipts"]) == 1
            monkeypatch.delenv("AGENT_TOOL_DENY")
            assert (await tools.execute("read_file", {"path": "tracked.txt"}))["error"]
            assert len(txn.status()["receipts"]) == 1
            with pytest.raises(ValueError, match="policy changed"):
                txn.registry()
            # Remove only this synthetic task's holder. A subsequent observation must see the lost volume lifetime.
            subprocess.run(["docker", "rm", "-f", txn.status()["holder"]["id"]], capture_output=True, check=True)
            assert (await txn.observe())["state"] == "unknown"
            with pytest.raises(ValueError):
                await txn.review()
        finally:
            assert (await txn.discard())["cleanup"] == "verified"
        assert tree(project) == before

    asyncio.run(check())


@pytest.mark.parametrize(("field", "kind"), [("workspace_bytes", "filesystem"), ("pids", "process")])
def test_unverified_quota_fails_preparation_and_removes_owned_resources(engine, project, monkeypatch, field, kind):
    from agent.sandbox.strict_docker import EngineError, StrictDocker

    before = tree(project)
    original = StrictDocker.helper

    async def unsupported(self, holder, action, data=None):
        raw = await original(self, holder, action, data)
        if action == "seed":
            measured = json.loads(raw)
            measured[field] = 0
            return json.dumps(measured).encode()
        return raw

    async def check():
        monkeypatch.setattr(StrictDocker, "helper", unsupported)
        with pytest.raises(EngineError, match=kind + " limits"):
            await Transaction.start(project, ["tracked.txt"], owner="fixture")
        rows = Transaction.list_owned(project, "fixture")
        assert len(rows) == 1 and rows[0]["state"] == "failed"
        txn = Transaction.open(project, rows[0]["id"], owner="fixture")
        state = txn.status()
        assert state["cleanup"] == "verified" and not await txn.backend(state).containers()
        await txn.discard()
        assert tree(project) == before

    asyncio.run(check())


def test_remote_engine_is_rejected_before_contact(monkeypatch):
    from agent.sandbox import strict_docker

    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "tcp://unused.invalid:2376")

    async def unexpected_contact(*args, **kwargs):
        raise AssertionError("unexpected Docker connection")

    monkeypatch.setattr(strict_docker, "docker", unexpected_contact)
    with pytest.raises(strict_docker.EngineError, match="local Docker"):
        asyncio.run(strict_docker.engine_id())


def test_shared_control_directory_is_refused(project, tmp_path):
    if os.name != "posix":
        pytest.skip("POSIX permission contract")
    directory = tmp_path / "authority" / "sandbox-transactions"
    directory.mkdir(parents=True)
    directory.chmod(0o755)
    try:
        with pytest.raises(PermissionError, match="private"):
            Transaction.list_owned(project, "local-cli")
    finally:
        directory.chmod(0o700)


@pytest.mark.skipif(os.name != "posix", reason="POSIX control directory contract")
def test_control_storage_rejects_link_and_replaceable_parent(project, tmp_path):
    home = tmp_path / "authority"
    home.mkdir(mode=0o700)
    elsewhere = tmp_path / "other-private-directory"
    elsewhere.mkdir(mode=0o700)
    storage = home / "sandbox-transactions"
    storage.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(PermissionError, match="private"):
        Transaction.list_owned(project, "local-cli")
    assert list(elsewhere.iterdir()) == []
    storage.unlink()
    storage.mkdir(mode=0o700)
    home.chmod(0o777)
    try:
        with pytest.raises(PermissionError, match="untrusted parent"):
            Transaction.list_owned(project, "local-cli")
    finally:
        home.chmod(0o700)


@pytest.mark.skipif(os.name != "posix", reason="strict host storage requires POSIX admission")
def test_case_aliases_keep_control_storage_and_host_programs_outside_the_project(project, tmp_path, monkeypatch):
    from agent.sandbox import transaction
    from agent.sandbox.strict_docker import host_search_dirs
    from agent.sandbox.strict_files import within_directory

    alias = project.with_name(project.name.upper())
    if not alias.exists() or not alias.samefile(project):
        pytest.skip("requires a case-insensitive filesystem")
    fallback = tmp_path / "owner-home"
    monkeypatch.setattr(transaction, "user_home", lambda: fallback)
    monkeypatch.setenv("ASTRA_HOME", str(alias / "state"))
    assert transaction._storage(project) == fallback / "sandbox-transactions"
    external = tmp_path / "installed-bin"
    external.mkdir()
    (project / "linked-bin").symlink_to(external, target_is_directory=True)
    monkeypatch.setenv("PATH", os.pathsep.join([str(alias / "linked-bin"), str(external)]))
    assert within_directory(alias / "future" / "control", project)
    assert host_search_dirs(project) == [str(external)]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS extended ACL contract")
def test_control_storage_rejects_grant_independent_of_mode_bits(project, tmp_path):
    storage = tmp_path / "authority" / "sandbox-transactions"
    storage.mkdir(mode=0o700, parents=True)
    subprocess.run(["/bin/chmod", "+a", "everyone allow search", str(storage)], check=True)
    try:
        assert storage.stat().st_mode & 0o077 == 0
        with pytest.raises(PermissionError, match="ACL grants"):
            Transaction.list_owned(project, "local-cli")
    finally:
        subprocess.run(["/bin/chmod", "-N", str(storage)], check=True)


@pytest.mark.skipif(os.name != "posix", reason="Unix Docker CLI contract")
def test_docker_executable_and_search_path_exclude_the_source(project, tmp_path, monkeypatch):
    from agent.sandbox.strict_docker import _docker_command

    source_bin = project / "bin"
    alias_bin = tmp_path / "aliased-client"
    installed_bin = tmp_path / "installed-client"
    for folder in (source_bin, alias_bin, installed_bin):
        folder.mkdir()
    local = source_bin / "docker"
    installed = tmp_path / "installed-docker"
    for file in (local, installed):
        file.touch(mode=0o700)
    (alias_bin / "docker").symlink_to(local)
    (installed_bin / "docker").symlink_to(installed)
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(source_bin), str(alias_bin), str(installed_bin)]))
    executable, env = _docker_command(project)
    assert executable == str(installed.resolve())
    assert "." not in os.get_exec_path(env) and str(source_bin) not in os.get_exec_path(env)
    with monkeypatch.context() as changed:
        changed.setenv("DOCKER_CONFIG", str(project / "configuration"))
        with pytest.raises(PermissionError, match="configuration outside"):
            _docker_command(project)
    monkeypatch.setenv("PATH", os.pathsep.join([str(source_bin), str(alias_bin)]))
    with pytest.raises(FileNotFoundError, match="outside the source workspace"):
        _docker_command(project)


def test_live_tools_and_cleanup_keep_the_admitted_docker_endpoint(engine, project, tmp_path, monkeypatch):
    before = tree(project)

    async def check():
        txn = await Transaction.start(project, ["tracked.txt"], owner="fixture")
        try:
            assert txn.status()["engine_endpoint"].startswith("unix:///")
            with monkeypatch.context() as changed:
                changed.setenv("DOCKER_CONTEXT", "astra-absent-fixture-context")
                changed.setenv("DOCKER_HOST", "unix://" + str(tmp_path / "absent-fixture.sock"))
                result = await txn.registry().execute("read_file", {"path": "tracked.txt"})
                assert result["output"] == "uncommitted\n"
                assert (await txn.discard())["cleanup"] == "verified"
        finally:
            await txn.discard()
        assert not await txn.backend(txn.status()).containers()
        assert tree(project) == before

    asyncio.run(check())


def test_legacy_active_task_verifies_original_daemon_before_recovery(engine, project, monkeypatch):
    from agent.sandbox import strict_docker

    async def check():
        txn = await Transaction.start(project, ["tracked.txt"], owner="fixture")
        try:
            with txn.lock():
                state = txn.read_state()
                endpoint = state.pop("engine_endpoint")
                state["holder"]["measured_limits"].pop("cpu_quota")
                txn.save(state)
            with monkeypatch.context() as changed:

                async def other_local_daemon(source=None):
                    return endpoint, "different-fixture-engine"

                changed.setattr(strict_docker, "engine_id", other_local_daemon)
                with pytest.raises(strict_docker.EngineError, match="different Docker engine"):
                    await txn.backend(state).clean()
            assert (await txn.registry().execute("read_file", {"path": "tracked.txt"}))["output"] == "uncommitted\n"
            assert txn.status()["holder"]["measured_limits"]["cpu_quota"] > 0
        finally:
            assert (await txn.discard())["cleanup"] == "verified"
        assert not await txn.backend(txn.status()).containers()

    asyncio.run(check())


def test_worker_with_unverified_profile_never_starts(engine, project, monkeypatch):
    from agent.sandbox import strict_docker

    async def check():
        txn = await Transaction.start(project, ["tracked.txt"], owner="fixture")
        starts = []
        original_inspect, original_docker = strict_docker.StrictDocker.inspect, strict_docker.docker

        async def incomplete_profile(self, identity):
            info = await original_inspect(self, identity)
            if info["Name"] == "/" + self.prefix + "-run":
                info["HostConfig"]["PidsLimit"] = 0
            return info

        async def record_start(*args, **kwargs):
            if "-ai" in args:
                starts.append(args)
            return await original_docker(*args, **kwargs)

        monkeypatch.setattr(strict_docker.StrictDocker, "inspect", incomplete_profile)
        monkeypatch.setattr(strict_docker, "docker", record_start)
        try:
            result = await txn.registry().execute("read_file", {"path": "tracked.txt"})
            assert "strict execution profile" in result["error"] and starts == []
            assert txn.status()["state"] == "unknown" and txn.status()["cleanup"] == "verified"
        finally:
            await txn.discard()
        assert not await txn.backend(txn.status()).containers()

    asyncio.run(check())


def test_invalid_input_preserves_earlier_work_and_accepts_bounded_utf8(engine, project):
    from agent.sandbox.strict_docker import INPUT_LIMIT

    content = "🧭" * 200_000

    async def check():
        txn = await Transaction.start(project, ["tracked.txt"], owner="fixture")
        try:
            tools = txn.registry()
            saved = await tools.execute("write_file", {"path": "notes.txt", "content": content})
            assert not saved["error"]
            rejected = await tools.execute("execute_python", {"code": " " * (INPUT_LIMIT + 1)})
            assert "input exceeds" in rejected["error"]
            state = txn.status()
            assert state["state"] == "active" and [r["tool"] for r in state["receipts"]] == ["write_file"]
            review = await txn.review()
            assert [(row["path"], row["after"]["sha256"]) for row in review["changes"]] == [
                ("notes.txt", hashlib.sha256(content.encode()).hexdigest())
            ]
        finally:
            await txn.discard()

    asyncio.run(check())


def test_unavailable_admission_handles_stop_before_engine_contact(project, monkeypatch):
    from agent.sandbox import transaction

    async def unexpected_contact(*args, **kwargs):
        raise AssertionError("unsupported host attempted to contact Docker")

    before = tree(project)
    monkeypatch.setattr(os, "supports_dir_fd", set())
    monkeypatch.setattr(transaction, "engine_id", unexpected_contact)
    with pytest.raises(ValueError, match="POSIX"):
        asyncio.run(Transaction.start(project, ["tracked.txt"], owner="fixture"))
    assert tree(project) == before


@pytest.mark.skipif(os.name != "posix", reason="strict local model transport requires POSIX admission")
def test_strict_model_cli_uses_an_installed_program_and_task_owned_process_paths(project, tmp_path, monkeypatch):
    from agent.cli.strict_sandbox import _task_client
    from agent.runtime import claude_code_provider as transport
    from agent.runtime.llm import LLMClient, LLMConfig

    source_bin, installed_bin, conversation = project / "bin", tmp_path / "installed", tmp_path / "conversation"
    for path in (source_bin, installed_bin, conversation):
        path.mkdir()
    for path in (source_bin, installed_bin):
        (path / "claude").touch(mode=0o700)
    monkeypatch.delenv(transport.COMMAND_ENV, raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join([str(source_bin), str(installed_bin)]))
    config_dir = tmp_path / "model-config"
    config_dir.mkdir(mode=0o700)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    client = LLMClient(LLMConfig(model="sonnet", provider="claude-code"))
    strict = _task_client(client, project, conversation)
    assert client.provider.command is None and strict.provider.command == str(installed_bin / "claude")
    assert os.get_exec_path() == [str(source_bin), str(installed_bin)]
    process_calls = []

    async def record_request(command, *args, **kwargs):
        env = kwargs["env"]
        system_file = Path(args[args.index("--system-prompt-file") + 1])
        bridge = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["astra"]
        assert command == str(installed_bin / "claude")
        assert Path(kwargs["cwd"]) == Path(env["TMPDIR"]) == conversation / "model-workdir"
        assert Path(env["CLAUDE_CONFIG_DIR"]) == config_dir
        assert system_file.is_file() and system_file.is_relative_to(conversation)
        assert bridge["command"] == sys.executable and bridge["args"][:2] == ["-I", "-S"]
        assert Path(bridge["args"][2]) == Path(transport.__file__).with_name("claude_code_tool_bridge.py").resolve()
        assert Path(bridge["args"][3]).is_relative_to(conversation)
        assert os.get_exec_path(env) == [str(installed_bin)]
        process_calls.append(command)
        raise OSError("synthetic transport stopping before launch")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_request)

    async def check():
        messages = [{"role": "user", "content": "A synthetic request."}]
        tools = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
        with pytest.raises(OSError, match="synthetic transport"):
            async for _ in strict.provider.chat_stream(messages, tools):
                pass
        with pytest.raises(OSError, match="synthetic transport"):
            await strict.provider.chat_limited(messages, tools, max_tokens=256)

    asyncio.run(check())
    assert process_calls == [str(installed_bin / "claude")] * 2
    monkeypatch.setenv(transport.COMMAND_ENV, str(source_bin / "claude"))
    with pytest.raises(PermissionError, match="outside the source"):
        _task_client(client, project, conversation)
    monkeypatch.delenv(transport.COMMAND_ENV)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(project / "configuration"))
    with pytest.raises(PermissionError, match="configuration outside"):
        _task_client(client, project, conversation)
    assert process_calls == [str(installed_bin / "claude")] * 2
