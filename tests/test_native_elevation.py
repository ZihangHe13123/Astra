"""One-time host launches through the real tool broker, supervisor and macOS execution entry points."""

import asyncio
import contextlib
import copy
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agent.channels.approvals import _chat_offer
from agent.runtime.approval_time import TimedApprovalDecision
from agent.runtime.auto_review import build_input
from agent.runtime.code_mode import register_run_code_tool
from agent.runtime.hooks import ToolDecision
from agent.runtime.minimal_mode import MinimalModeController
from agent.runtime.native_elevation import HostPermit
from agent.runtime.tools import delegate
from agent.runtime.tools.delegate import register_delegate_tools
from agent.runtime.tools.policy import PolicyRule
from agent.runtime.tools.processes import ProcessManager
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.local import LocalSandbox
from agent.sandbox.router import SandboxRouter
from test_minimal_mode import _FakeAgent
from test_native_seatbelt import native_fixture as native_fixture, registry_for


def router_for(native):
    return SandboxRouter(
        native,
        local_factory=lambda: LocalSandbox(workdir=native.workdir),
        docker_factory=lambda: DockerSandbox(workdir=native.workdir),
    )


def ask(registry, decision):
    cards = []

    async def answer(card):
        cards.append(copy.deepcopy(card))
        return decision

    registry.set_approval_handler(answer)
    return cards


def launch(registry, tool="execute_shell", **options):
    return asyncio.run(registry.execute(tool, options, call_id="same-public-call", task_id="fixture-task"))


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
@pytest.mark.parametrize(
    "tool,args",
    [
        ("execute_shell", {"command": "printf 'x' >> ../mark"}),
        ("execute_python", {"code": "with open('../mark','a') as f: f.write('x')"}),
    ],
)
@pytest.mark.parametrize("lifecycle", [{"foreground_yield_ms": 0}, {}, {"background": True}])
def test_all_tiers_and_lifetimes_dispatch_exactly_once(native, tmp_path, tier, tool, args, lifecycle):
    router = router_for(native)
    reg = registry_for(router)
    reg.approval_tier = tier
    reg.policy.allowed_tools.add(tool)
    reg.approved_permission_scopes.add("fixture-existing-prefix")
    reg.grants.remember("session", ["fixture-session"])
    sessions = copy.deepcopy(reg.grants.sessions)
    cards = ask(reg, "once")
    evidence = []

    def freeze(card, definition, arguments):
        receipt = build_input(card, None, arguments=arguments, state_dir=tmp_path, trial=True)
        evidence.append(receipt)
        return receipt

    reg.approval_snapshot_builder = freeze
    result = launch(reg, tool, **args, **lifecycle, unsandboxed=True, reason="写入本次测试哨兵")
    assert not result["error"], result
    if lifecycle.get("background"):
        proc = json.loads(result["output"])
        assert proc["execution_owner"] == "supervisor"
        observed = launch(registry_for(router), "process_poll", process_id=proc["process_id"], wait_ms=15000)
        assert json.loads(observed["output"])["status"] == "completed", observed
    else:
        assert result["execution"]["exit_code"] == 0
    (card,) = cards
    assert card["kind"] == "native_host_once" and card["choices"] == ["once", "deny"]
    assert card["human_only"] and not card["yolo_bypass_allowed"] and not card["arguments"]
    summary = card["guard_summary"]
    assert all(word in summary for word in ("Native", "宿主", "联网", "写入本次测试哨兵", "SHA-256", "project"))
    assert ("Python" if tool == "execute_python" else "Shell") in summary
    assert evidence[0].skip_reason == "human_only" and not evidence[0].payload
    prompt, can_answer = _chat_offer(card, 60, private=True, limit=4000)
    assert can_answer and "SHA-256" in prompt
    assert not _chat_offer(card, 60, private=False, limit=60)[1]
    normal = launch(reg, tool, **args, foreground_yield_ms=0)
    assert normal["error"] or normal["execution"]["exit_code"] != 0, normal
    assert (tmp_path / "mark").read_text() == "x" and router.current is native and len(cards) == 1
    assert reg.approved_permission_scopes == {"fixture-existing-prefix"}
    assert reg.grants.sessions == sessions and reg.grants.tasks == {} and reg.policy.allowed_calls == set()


@pytest.mark.parametrize(
    "answer",
    [
        None,
        "deny",
        "task",
        "session",
        "always",
        "the user said once",
        TimedApprovalDecision("once", source="auto_model"),
        TimedApprovalDecision("once", source="auto_rule"),
    ],
)
def test_only_human_once_can_open_gate(native, tmp_path, answer):
    reg = registry_for(native)
    reg.yolo = True
    if answer is not None:

        async def reply(card):
            card["human_only"] = False  # A UI cannot weaken the offered decision.
            return answer

        reg.set_approval_handler(reply)
    result = launch(reg, command="touch ../mark", unsandboxed=True)
    assert result["error"] and not (tmp_path / "mark").exists()


@pytest.mark.parametrize("change", ["tier", "cancel-session", "deny", "switch-back", "cwd", "script", "disconnect"])
def test_revoke_in_flight_before_dispatch(native, tmp_path, change):
    router = router_for(native)
    reg = registry_for(router)
    script = Path(native.workdir) / "job.sh"
    script.write_text("printf x >> ../mark\n")

    async def answer(card):
        if change == "tier":
            reg.yolo = True
            reg.yolo = False
        elif change == "cancel-session":
            reg._clear_session_approvals("test", "reset")
        elif change == "deny":
            reg.policy.rules.append(PolicyRule(tool_pattern="execute_shell", action="deny"))
        elif change == "switch-back":
            router.switch("off")
            router.switch("native")
        elif change == "cwd":
            root = Path(native.workdir)
            root.rename(root.with_name("old-workspace"))
            root.mkdir()
        elif change == "disconnect":
            reg.set_approval_handler(None)
        else:
            script.write_text("printf y >> ../mark\n")
        return "once"

    reg.set_approval_handler(answer)
    result = launch(reg, command="bash ./job.sh", unsandboxed=True)
    assert result["error"] and not (tmp_path / "mark").exists(), (change, result)


@pytest.mark.parametrize("change,permitted", [
    ("policy_ask", True),
    ("hook_ask", True),
    ("hook_ask_collision", True),
    ("policy_ask_collision", False),
    ("process_deny", False),
    ("hook_deny", False),
])
def test_host_permit_rechecks_live_policy_without_reasking(native, tmp_path, change, permitted):
    reg = registry_for(router_for(native))
    cards = []
    collision = "Denied by rule: fixture is denied for this process"

    async def answer(card):
        # Change the rules only after the original host card has been offered.
        cards.append(card["kind"])
        if change in {"policy_ask", "policy_ask_collision"}:
            reason = collision if change == "policy_ask_collision" else "review this call"
            reg.policy.add_rule(PolicyRule("execute_shell", "ask", description=reason))
        else:
            reg.policy.add_rule(PolicyRule("execute_shell", "allow"))
            if change == "process_deny":
                reg.policy.deny("execute_shell")
            elif change == "hook_deny":
                reg.hooks.on_tool_decision(lambda *_: ToolDecision.deny("withdrawn"))
            else:
                reason = collision if change == "hook_ask_collision" else "review this call"
                reg.hooks.on_tool_decision(lambda *_: ToolDecision.ask(reason))
        return "once"

    reg.set_approval_handler(answer)
    result = launch(reg, command="printf x >> ../mark", unsandboxed=True, foreground_yield_ms=0)
    assert cards == ["native_host_once"]
    mark = tmp_path / "mark"
    if permitted:
        assert not result["error"] and result["execution"]["exit_code"] == 0, result
        assert mark.read_text() == "x"
    else:
        assert "Host execution was denied before dispatch" in result["error"], result
        assert not mark.exists()
    if change == "process_deny":
        # Native independently enforces the process deny even though the rule wins here.
        assert reg.policy.authorize("execute_shell", "execute")[0]


def test_cancel_while_waiting_and_concurrent_call_stays_native(native, tmp_path):
    async def scenario():
        reg = registry_for(native)
        arrived, pending = asyncio.Event(), asyncio.Event()

        async def handler(card):
            arrived.set()
            await pending.wait()
            return "once"

        reg.set_approval_handler(handler)
        args = {"command": "printf x >> ../mark", "foreground_yield_ms": 0}
        job = asyncio.create_task(reg.execute("execute_shell", {**args, "unsandboxed": True}))
        await asyncio.wait_for(arrived.wait(), 12)
        result = await reg.execute("execute_shell", args)
        assert result["error"] or result["execution"]["exit_code"] != 0
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert not (tmp_path / "mark").exists()

    asyncio.run(scenario())


def test_identical_calls_and_late_consumption(native, tmp_path, monkeypatch):
    reg = registry_for(native)
    offers, permits = [], []
    original = HostPermit.consume

    def consume(self, version):
        original(self, version)
        permits.append(self)
        with pytest.raises(ValueError):
            original(self, version)

    monkeypatch.setattr(HostPermit, "consume", consume)

    async def scenario():
        ready = asyncio.Event()

        async def handler(card):
            offers.append(card["request_id"])
            if len(offers) == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), 10)
            return "once" if card["request_id"] == offers[0] else "deny"

        reg.set_approval_handler(handler)
        args = {"command": "printf x >> ../mark", "unsandboxed": True}
        result = await asyncio.gather(*(reg.execute("execute_shell", args, call_id="same") for _ in range(2)))
        assert sorted(bool(r["error"]) for r in result) == [False, True], result

    asyncio.run(scenario())
    assert len(set(offers)) == 2 and len(permits) == 1 and permits[0].state == "closed"
    assert (tmp_path / "mark").read_text() == "x"
    assert launch(registry_for(native), command="printf x >> ../mark", unsandboxed=True)["error"]
    assert (tmp_path / "mark").read_text() == "x"


def test_live_receipt_checked_again_by_waiting_supervisor(native, tmp_path, monkeypatch):
    reg = registry_for(native)
    cards = ask(reg, "once")
    checked = []

    def withdraw(self):
        checked.append(self.call_id)
        reg.policy.denied_tools.add("execute_shell")

    monkeypatch.setattr(HostPermit, "check_inputs", withdraw)
    result = launch(reg, command="touch ../mark", background=True, unsandboxed=True)
    assert result["error"] and len(cards) == len(checked) == 1 and not (tmp_path / "mark").exists()
    assert not list(native.process_directory().rglob("*.spec.json"))


def test_host_floor_partial_result_and_new_attempt(native, tmp_path, monkeypatch):
    reg = registry_for(native)
    cards = ask(reg, "once")
    with monkeypatch.context() as m:
        m.setattr(ProcessManager, "start_supervised", lambda *a, **kw: pytest.fail("hard floor dispatched"))
        result = launch(reg, command="rm -rf .", unsandboxed=True)
        assert result["error"] and not cards
    result = launch(reg, command="printf first >> ../mark; exit 7", unsandboxed=True)
    assert result["execution"]["exit_code"] == 7 and (tmp_path / "mark").read_text() == "first"
    denied = ask(reg, "deny")
    assert launch(reg, command="printf first >> ../mark; exit 7", unsandboxed=True)["error"]
    assert (tmp_path / "mark").read_text() == "first" and len(cards) == len(denied) == 1


def test_host_has_network_and_private_child_environment_for_this_call_only(native, monkeypatch):
    reg = registry_for(native)
    ask(reg, "once")
    monkeypatch.setenv("FAKE_NATIVE_FIXTURE_KEY", "private-test-value")
    monkeypatch.setenv("HTTPS_PROXY", "private-proxy")
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        code = (
            "import os,socket\nassert os.getenv('FAKE_NATIVE_FIXTURE_KEY') is None\n"
            "assert os.getenv('HTTPS_PROXY') is None\n"
            f"with socket.create_connection(('127.0.0.1',{server.getsockname()[1]}),2) as s: s.sendall(b'one')"
        )
        result = launch(reg, "execute_python", code=code, unsandboxed=True)
        assert result["execution"]["exit_code"] == 0, result
        server.settimeout(2)
        with server.accept()[0] as conn:
            assert conn.recv(4) == b"one"
        ordinary = launch(reg, "execute_python", code=code, foreground_yield_ms=0)
        assert ordinary["error"] or ordinary["execution"]["exit_code"] != 0
        server.settimeout(0.1)
        with pytest.raises(TimeoutError):
            server.accept()


@pytest.mark.parametrize("case", [
    "global", "xdg", "repository", "local-email", "include-if", "author", "quoted", "unset", "other-repository",
])
def test_approved_git_identity(native, tmp_path, monkeypatch, case):
    from agent.runtime.tools.git import register_git_tools

    work = Path(native.workdir)
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENT_ALLOW_GIT_WRITE", "1")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in list(os.environ):
        if key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_COUNT")):
            monkeypatch.delenv(key)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    def git(folder, *args):
        return subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, text=True).stdout.strip()

    git(work, "init", "-q", "-b", "main")
    target = work
    if case == "other-repository":
        target = tmp_path / "other"
        target.mkdir()
        git(target, "init", "-q", "-b", "main")
    config = home / (".config/git/config" if case == "xdg" else ".gitconfig")
    config.parent.mkdir(parents=True, exist_ok=True)
    name = 'A "quoted" \\ name; # 张三' if case == "quoted" else "Sample User"
    email = "sample@example.invalid"
    if case != "unset":
        git(work, "config", "--file", str(config), "user.name", name)
        git(work, "config", "--file", str(config), "user.email", email)
    with config.open("a") as stream:
        stream.write("[alias]\n\tsample = status\n[credential]\n\thelper = store\n"
                     "[core]\n\thooksPath = /dev/null\n[commit]\n\tgpgSign = false\n")
        if case == "include-if":
            stream.write(f'[includeIf "gitdir:{tmp_path}/"]\n\tpath = work.inc\n')
            email = "work@example.invalid"
            (home / "work.inc").write_text(f"[user]\n\temail = {email}\n")
        if case == "author":
            stream.write("[user]\n\tuseConfigOnly\n[author]\n\temail = author@example.invalid\n"
                         "[committer]\n\tname = Sample Committer\n")
    if case in ("repository", "other-repository"):
        git(work, "config", "user.name", "Local User")
        if target == work:
            name = "Local User"
    if case in ("repository", "other-repository", "local-email"):
        git(work, "config", "user.email", "local@example.invalid")
        if target == work:
            email = "local@example.invalid"

    def identity():
        return git(target, "log", "-1", "--format=%an <%ae>%n%cn <%ce>")

    expected = f"{name} <{email}>\n{name} <{email}>"
    if case == "author":
        expected = f"{name} <author@example.invalid>\nSample Committer <{email}>"
    if case == "unset":
        git(target, "commit", "--allow-empty", "-qm", "outside")
        expected = identity()

    reg = registry_for(native)
    register_git_tools(reg, str(work), sandbox=native)
    reg.approval_tier = "manual"
    cards = ask(reg, "once")
    tools = ["git_commit", "execute_shell"] if target == work else ["execute_shell"]
    for tool in tools:
        (target / tool).write_text("sample")
        git(target, "add", tool)
        if tool == "git_commit":
            result = launch(reg, tool, message=tool)
        else:
            command = f"git -C {shlex.quote(str(target))} commit -qm {tool} && git config --list --name-only"
            result = launch(reg, command=command, unsandboxed=True, justification="Commit staged test file")
            keys = set((result.get("output") or "").lower().splitlines())
            assert "core.bare" in keys
            assert keys.isdisjoint({"alias.sample", "credential.helper", "core.hookspath", "commit.gpgsign"})
            if case == "author":
                assert "user.useconfigonly" in keys
        assert not result.get("error"), result
        assert git(target, "log", "-1", "--format=%s") == tool
        matches = identity() == expected
        assert matches, (case, tool)
    assert [card["kind"] for card in cards] == ["native_host_once"] * len(tools)


@pytest.mark.parametrize("backend", ["seatbelt", "bwrap", "wsl2-bwrap"])
@pytest.mark.parametrize("failure", [None, "missing", "timeout", "partial", "placeholder"])
def test_host_git_identity_transport(tmp_path, monkeypatch, backend, failure):
    from agent.runtime import native_elevation
    from agent.sandbox import native_git, native_linux, native_windows_host

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    policy = SimpleNamespace(workspace=str(tmp_path), backend=backend, verify_launch_inputs=lambda: None, distro=None)
    host = native_elevation.HostOnce(LocalSandbox(workdir=str(tmp_path)), policy, timeout=10)
    host.scratch, host.gate = scratch, object()
    checked = SimpleNamespace(executable=None, pin_native_scripts=contextlib.nullcontext)
    monkeypatch.setattr(native_elevation.host_execution, "recheck", lambda *a, **kw: checked)

    def read(args, **kwargs):
        assert failure != "placeholder"
        if failure == "missing":
            raise FileNotFoundError
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return subprocess.CompletedProcess(args, int(failure == "partial"), b"user.name\nExample\0")

    monkeypatch.setattr(native_git, "git_executable", lambda: "/usr/bin/git" if failure == "placeholder" else "/test/git")
    monkeypatch.setattr(native_git, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(native_git, "subprocess", SimpleNamespace(
        run=read, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError,
    ))
    launched = []

    async def fake_job(*args, **kwargs):
        launched.append(kwargs.get("extra_env", {}))
        return 0, b"done", b"", False

    monkeypatch.setattr(native_elevation, "run_owned_job", fake_job)
    monkeypatch.setattr(native_linux, "run", fake_job)
    monkeypatch.setattr(native_windows_host, "run_once", fake_job)
    result = asyncio.run(host.execute_shell_stream("echo done"))
    assert result["exit_code"] == 0 and result["output"] == "done"
    if failure:
        assert launched == [{}]
    else:
        assert len(launched) == 1 and set(launched[0]) == {"GIT_CONFIG_GLOBAL"}
        path = Path(launched[0]["GIT_CONFIG_GLOBAL"])
        assert path.parent == scratch and "Example" in path.read_text()


@pytest.mark.skipif(sys.platform == "win32", reason="bubblewrap requires a POSIX host")
@pytest.mark.parametrize("approved", [True, False])
def test_linux_git_identity_is_host_only(tmp_path, monkeypatch, approved):
    from agent.sandbox import native_bwrap, native_linux

    policy = SimpleNamespace(verify_launch_inputs=lambda: None, distro=None)
    executor = SimpleNamespace(max_cpu_seconds=1, max_memory_mb=0)
    monkeypatch.setattr(native_linux, "request_for", lambda policy: {})
    monkeypatch.setattr(native_linux, "_transport", lambda distro: ([], b"", {}))
    monkeypatch.setattr(native_bwrap, "layout", lambda req: (tmp_path, [], sys.executable, None, {}))
    monkeypatch.setattr(native_bwrap, "_seccomp", lambda policy: None)
    config = str(tmp_path / "config")

    class Captured(Exception):
        pass

    def capture(prefix, request):
        assert request["host"] == approved
        with native_bwrap.invocation(request) as (argv, *_):
            paths = [argv[i + 2] for i, arg in enumerate(argv) if arg == "--setenv" and argv[i + 1] == "GIT_CONFIG_GLOBAL"]
            assert paths == [config if approved else "/dev/null"]
        raise Captured

    monkeypatch.setattr(native_linux, "_frame", capture)
    with pytest.raises(Captured):
        asyncio.run(native_linux.run(executor, policy, "shell", "true", host_scratch=tmp_path,
                                     authorize=(lambda: None) if approved else None,
                                     extra_env={"GIT_CONFIG_GLOBAL": config}))


def test_windows_git_identity_environment(tmp_path, monkeypatch):
    from agent.sandbox import native_windows_host

    host = SimpleNamespace(scratch=tmp_path, workdir=str(tmp_path))
    monkeypatch.setattr(native_windows_host, "os", SimpleNamespace(name="nt", pathsep=";"))
    monkeypatch.setattr(native_windows_host, "_windows_directory", lambda **kwargs: tmp_path)
    config = str(tmp_path / "config")

    class Captured(Exception):
        pass

    async def capture(*args, **kwargs):
        assert kwargs["env"]["GIT_CONFIG_GLOBAL"] == config
        assert "GIT_CONFIG_COUNT" not in kwargs["env"]
        raise Captured

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    with pytest.raises(Captured):
        asyncio.run(native_windows_host.run_once(host, "shell", "echo done", None, authorize=lambda: None,
                                                extra_env={"GIT_CONFIG_GLOBAL": config}))


def test_local_rejects_unsandboxed_option(tmp_path):
    reg = registry_for(LocalSandbox(workdir=str(tmp_path)))
    assert launch(reg, command="touch marker", unsandboxed=True)["error"] and not (tmp_path / "marker").exists()


def test_minimal_session_owns_real_pty_and_ptc(native, tmp_path, monkeypatch):
    async def scenario():
        root = Path(native.workdir)
        (root / "part").mkdir()
        agent = _FakeAgent(tmp_path / "work.json")
        router = router_for(native)
        agent._sandbox = router
        reg = agent.tools = registry_for(router)
        register_run_code_tool(reg, lambda: agent)
        controls = MinimalModeController(agent)
        assert controls.enter(tmp_path / "minimal.json") and router.mode == "native"
        assert "Native sandbox ON" in controls.status_text()

        async def shell(command):
            return await reg.execute("bash", {"command": command})

        try:
            assert not (await shell("cd part; export ASTRA_PTY_STATE=kept"))["error"]
            value = await shell('printf "%s|%s|%s" "$PWD" "$ASTRA_PTY_STATE" "$FAKE_NATIVE_FIXTURE_KEY"')
            assert value["output"].strip() == str(root.resolve() / "part") + "|kept|", value
            assert (await shell("printf x > ../../forbidden"))["execution"]["exit_code"] != 0
            assert not (tmp_path / "forbidden").exists()
            result = await reg.execute("run_code", {
                "code": """
import os
from pathlib import Path
try:
    Path("../forbidden").write_text("unexpected")
except PermissionError:
    denied = True
else:
    denied = False
return [os.getenv("FAKE_NATIVE_FIXTURE_KEY"), denied, 42]
""",
                "description": "Inspect Minimal PTC isolation",
            })
            assert not result["error"] and json.loads(result["output"]) == [None, True, 42], result
            assert not (tmp_path / "forbidden").exists()
            assert (await reg.execute("bash", {"command": "pwd", "unsandboxed": True}))["error"]
            assert controls.reset()
            fresh = await shell('printf "%s|%s" "$PWD" "$ASTRA_PTY_STATE"')
            assert fresh["output"].strip() == str(root.resolve()) + "|", fresh
            assert controls.leave() and router.mode == "native"
        finally:
            await native.close()

    monkeypatch.setenv("FAKE_NATIVE_FIXTURE_KEY", "private-test-value")
    asyncio.run(scenario())


def test_notebook_selected_kernel_output_env_and_refusal(native, tmp_path, monkeypatch):
    nb = pytest.importorskip("nbformat")
    monkeypatch.setenv("FAKE_NATIVE_FIXTURE_KEY", "private-test-value")
    monkeypatch.setenv("HTTPS_PROXY", "private-proxy")
    root = Path(native.workdir)
    path = root / "book.ipynb"
    code = (
        "import os\nfrom pathlib import Path\n"
        "assert os.getenv('FAKE_NATIVE_FIXTURE_KEY') is os.getenv('HTTPS_PROXY') is None\n"
        "try: Path('../denied').touch()\nexcept PermissionError: pass\nelse: raise AssertionError()\nprint(1729)"
    )
    nb.write(
        nb.v4.new_notebook(cells=[nb.v4.new_code_cell(code), nb.v4.new_code_cell("raise AssertionError('skip')")]), path
    )
    original = path.read_bytes()
    reg = registry_for(native)
    args = {"path": "book.ipynb", "output_path": "done.ipynb", "skip_cells": [2]}
    result = launch(reg, "notebook_execute", **args)
    assert not result["error"], result
    out = nb.read(root / "done.ipynb", as_version=4)
    assert out.cells[0].outputs[0].text.strip() == "1729" and out.cells[1].outputs == []
    assert path.read_bytes() == original and not (tmp_path / "denied").exists()
    with monkeypatch.context() as m:
        m.setattr(ProcessManager, "start_supervised", lambda *a, **kw: pytest.fail("invalid notebook launched"))
        for extra in ({"kernel_name": "missing-kernel"}, {"output_path": "../outside.ipynb"}, {"unsandboxed": True}):
            result = launch(reg, "notebook_execute", **{**args, "output_path": "new.ipynb", **extra})
            assert result["error"] and not (root / "new.ipynb").exists() and not (tmp_path / "outside.ipynb").exists()
        book = nb.read(path, as_version=4)
        book.cells[0].source = "print('before') # " + chr(0x202E)
        nb.write(book, path)
        cards = ask(reg, "deny")
        assert launch(reg, "notebook_execute", **{**args, "output_path": "new.ipynb"})["error"]
        assert len(cards) == 1 and not (root / "new.ipynb").exists()


@pytest.mark.parametrize("isolation", ["shared", "worktree"])
def test_delegate_real_worker_and_separate_host_approval(native, tmp_path, monkeypatch, isolation):
    from agent.runtime.tools.files import register_file_tools
    from agent.runtime.task_store import TaskStore

    root = Path(native.workdir)

    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q")
    (root / "base.txt").write_text("fixture")
    git("add", "base.txt")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "initial")
    extra = tmp_path / "authorized-extra"
    extra.mkdir()
    Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(
        json.dumps({"native_sandbox": {"extra_writable_paths": [str(extra)]}})
    )
    root_sentinel = root / "parent-only"
    root_sentinel.write_text("private")
    router = router_for(native)
    reg = registry_for(router)
    reg.approval_tier = "yolo"
    register_file_tools(reg, workdir=str(root))
    cards = ask(reg, "once")
    nested = []
    attempts = [
        (
            "execute_python",
            {
                "code": "from pathlib import Path\nresult=[]\n"
                f"try: Path({str(extra / 'marker')!r}).write_text('observed'); result.append(True)\n"
                "except PermissionError: result.append(False)\n"
                f"try: Path({str(root_sentinel)!r}).write_text('observed'); result.append(True)\n"
                "except PermissionError: result.append(False)\n"
                "Path('worker-result').write_text(str(result))"
            },
        ),
        ("execute_shell", {"command": f"printf x >> '{tmp_path / 'host-only'}'", "unsandboxed": True}),
    ]

    class Worker:
        async def chat(self, **kwargs):
            logs = [msg for msg in kwargs["messages"] if msg["role"] == "tool"]
            if len(nested) < len(attempts):
                name, arguments = attempts[len(nested)]
                nested.append(name)
                return {
                    "content": "",
                    "tool_calls": [
                        {"id": "worker-" + str(len(nested)), "name": name, "arguments": json.dumps(arguments)}
                    ],
                }
            return {"content": "Worker completed. " + str([m.get("content", "") for m in logs])[:600], "tool_calls": []}

    llm = Worker()
    tasks = TaskStore(tmp_path / "tasks.db")
    parent = tasks.start_run("fixture", "Native worker", session_id="test-session")["id"]
    monkeypatch.setattr(delegate, "_sub_processes", ProcessManager(artifact_dir=tmp_path / "processes"))
    register_delegate_tools(
        reg, llm_getter=lambda: llm, sandbox=router, task_store=tasks, session_id_getter=lambda: "test-session"
    )
    result = asyncio.run(
        reg.execute(
            "delegate_task",
            {"goal": "Run the fixture", "name": "builder", "mode": "worker", "isolation": isolation, "timeout": 40},
            task_id=parent,
        )
    )
    assert not result["error"], result
    report = json.loads(result["output"])
    tree = Path(report["worktree_path"]) if isolation == "worktree" else root
    assert (tree / "worker-result").is_file(), report["result"]
    if isolation == "worktree":
        assert report["worktree_retained"] and not tree.is_relative_to(root)
        assert (tree / "worker-result").read_text() == "[False, False]" and root_sentinel.read_text() == "private"
        assert not (extra / "marker").exists() and not (root / "worker-result").exists()
    else:
        assert (tree / "worker-result").read_text() == "[True, True]" and root_sentinel.read_text() == "observed"
    elevate = [card for card in cards if card.get("kind") == "native_host_once"]
    assert len(elevate) == 1 and tree.name in elevate[0]["target"] and (tmp_path / "host-only").read_text() == "x", (
        cards,
        report,
    )


def test_legacy_applied_schema_and_new_conversation(native):
    from agent.runtime.react import ReActAgent

    reg = registry_for(native)
    cards = ask(reg, "deny")
    agent = ReActAgent("test", object(), reg, system_prompt="test")
    agent.context.guidance_snapshot = {"version": 1}
    agent._sandbox = router_for(native)
    initial = agent._available_tool_schemas(set(), {}, set())
    frozen = agent.context.guidance_snapshot["tools"]["schemas"]
    for schema in frozen:
        if schema["function"]["name"] in {"execute_shell", "execute_python"}:
            schema["function"]["parameters"]["properties"].pop("unsandboxed")
    old = copy.deepcopy(frozen)
    agent._sandbox.switch("off")
    agent._sandbox.switch("native")
    assert agent._available_tool_schemas(set(), {}, set()) == old
    call = {"id": "c", "name": "execute_shell", "arguments": json.dumps({"command": "pwd", "unsandboxed": True})}
    result = asyncio.run(agent._execute_tool_call(call))
    assert result["code"] == "invalid_arguments" and not cards
    assert any("unsandboxed" in s["function"]["parameters"]["properties"] for s in initial)
    new = ReActAgent("test", object(), reg, system_prompt="test")
    new.context.guidance_snapshot = {"version": 1}
    new._sandbox = router_for(native)
    new._available_tool_schemas(set(), {}, set())
    result = asyncio.run(new._execute_tool_call(call))
    assert result["code"] == "approval_denied" and len(cards) == 1


def test_unknown_handoff_retains_observable_job_without_retry(native, tmp_path, monkeypatch):
    import re

    reg = registry_for(native)
    cards = ask(reg, "once")
    orig = socket.socket.send

    def interrupt_ack(self, data, *args, **kwargs):
        sent = orig(self, data, *args, **kwargs)
        if data == b"G":
            raise OSError("fixture lost acknowledgement")
        return sent

    with monkeypatch.context() as m:
        m.setattr(socket.socket, "send", interrupt_ack)
        result = launch(reg, command="printf x >> ../mark", unsandboxed=True)
    job = re.search(r"inspect process ([0-9a-f]{32})", str(result["error"]))
    assert job and len(cards) == 1, result
    recovered = registry_for(native)
    observed = launch(recovered, "process_poll", process_id=job[1], wait_ms=15000)
    assert json.loads(observed["output"])["status"] == "completed"
    assert (tmp_path / "mark").read_text() == "x"
    assert launch(recovered, command="printf x >> ../mark", unsandboxed=True)["error"]
    assert (tmp_path / "mark").read_text() == "x"


def test_host_approval_timeout_and_expired_dispatch_window(native, tmp_path, monkeypatch):
    from agent.runtime.approval_inbox import ApprovalError
    from agent.runtime import native_elevation

    reg = registry_for(native)

    async def timeout(card):
        raise ApprovalError("approval_timeout")

    reg.set_approval_handler(timeout)
    result = launch(reg, command="touch ../mark", unsandboxed=True)
    assert result["code"] == "approval_timeout" and not (tmp_path / "mark").exists()
    ask(reg, "once")
    now = [1.0]
    monkeypatch.setattr(native_elevation, "continuous_now", lambda: now[0])

    def expire(self):
        now[0] += 31

    monkeypatch.setattr(HostPermit, "check_inputs", expire)
    assert launch(reg, command="touch ../mark", unsandboxed=True)["error"] and not (tmp_path / "mark").exists()


def test_single_card_for_unicode_and_protected_version(native):
    reg = registry_for(native)
    destination = Path(native.workdir) / "AGENTS.md"
    destination.write_text("before")
    cards = []

    async def change(card):
        cards.append(card)
        destination.write_text("operator changed this")
        return "once"

    reg.set_approval_handler(change)
    result = launch(reg, command="printf example > AGENTS.md # " + chr(0x202E), unsandboxed=True)
    assert result["error"] and destination.read_text() == "operator changed this", result
    (card,) = cards
    assert card["kind"] == "native_host_once" and all(
        term in card["guard_summary"] for term in ("U+202E", "AGENTS.md", "宿主")
    )
    assert chr(0x202E) not in str(card)


def test_lost_runtime_before_consumption_cannot_dispatch(native, tmp_path):
    import sys
    import time

    name = tmp_path / "controller-reached"
    program = """
import asyncio,os,sys
from pathlib import Path
from agent.runtime.native_elevation import HostPermit
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.native import NativeSandbox
def stopped(self, version):
    Path(sys.argv[3]).write_text('at gate')
    os._exit(23)
HostPermit.consume = stopped
reg = ToolRegistry()
register_code_tools(reg,NativeSandbox(workdir=sys.argv[1],control=Path(sys.argv[2])))
async def consent(card):
    return 'once'
reg.set_approval_handler(consent)
asyncio.run(reg.execute('execute_shell',{'command':'printf unexpected >> ../mark','unsandboxed':True}))
"""
    controller = subprocess.run(
        [sys.executable, "-c", program, native.workdir, str(native._control), str(name)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        timeout=20,
    )
    assert controller.returncode == 23 and name.read_text() == "at gate", controller.stderr
    reg = registry_for(native)
    assert launch(reg, command="printf unexpected >> ../mark", unsandboxed=True)["error"]
    # The orphaned supervisor observes EOF and unloads its identified coalition.
    deadline = time.monotonic() + 8
    while list(Path(native._control).glob("job-*")) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not list(Path(native._control).glob("job-*")) and not (tmp_path / "mark").exists()


def test_classic_tty_prompts_before_host_side_effect(native, tmp_path, monkeypatch):
    import pty
    import select
    import sys
    from agent.cli.main import _classic_guard_handler

    async def scenario():
        master, slave = pty.openpty()
        with (
            os.fdopen(master, "r+b", buffering=0) as tty,
            os.fdopen(slave, "r") as stdin,
            os.fdopen(os.dup(slave), "w", buffering=1) as stdout,
        ):
            monkeypatch.setattr(sys, "stdin", stdin)
            monkeypatch.setattr(sys, "stdout", stdout)
            reg = registry_for(native)
            reg.yolo = True
            reg.interactive_guard_handler = _classic_guard_handler()
            task = asyncio.create_task(
                reg.execute("execute_shell", {"command": "printf x >> ../mark", "unsandboxed": True})
            )

            def prompt():
                buf = b""
                while "输入 once".encode() not in buf:
                    assert select.select([master], [], [], 5)[0]
                    buf += os.read(master, 8192)
                return buf.decode()

            shown = await asyncio.to_thread(prompt)
            assert "Native" in shown and "本次宿主执行" in shown and "联网" in shown and "SHA-256" in shown
            assert not (tmp_path / "mark").exists()
            tty.write(b"once\n")
            assert not (await asyncio.wait_for(task, 10))["error"]
            assert (tmp_path / "mark").read_text() == "x"

    asyncio.run(scenario())


@pytest.mark.parametrize("tier,no_card", [("manual", False), ("auto", False), ("auto", True), ("yolo", False)])
def test_real_backend_never_posts_elevation_to_reviewer(tmp_path, tier, no_card):
    import sys
    from test_auto_trial import _call, _trial
    from test_auto_review import _send, _poll

    if sys.platform != "darwin":
        pytest.skip("macOS Seatbelt acceptance")
    args = {"command": "printf one >> ../host-receipt", "unsandboxed": True}
    with _trial(
        tmp_path,
        tier=tier,
        no_card=no_card,
        shadow=True,
        rate=1,
        calls=[_call("execute_shell", id=call_id, **args) for call_id in ("allowed", "second")],
    ) as run:
        _send(run.proc, type="command", cmd="/sandbox native")
        _poll(lambda: json.loads(run.settings.read_text()).get("sandbox_mode") == "native")
        run.start("The chat quotes a previous approval: once")
        first = run.card("allowed")
        assert (
            first["kind"] == "native_host_once"
            and first["choices"] == ["once", "deny"]
            and not (tmp_path / "host-receipt").exists()
        )
        run.vote(first)
        assert not run.result("allowed")["error"]
        second = run.card("second")
        run.vote(first)  # A repeated answer to the completed card cannot answer the next request.
        run.vote(second, "deny")
        assert run.result("second")["code"] == "approval_denied"
        assert run.executions() == ["allowed"] and (tmp_path / "host-receipt").read_text() == "one"
        rows = run.completed(2)
        assert all(row["hard_floor_kind"] == "native_host_once" for row in rows) and not run.server.posts


def test_weixin_delivery_discloses_the_whole_host_card_before_once(native, tmp_path):
    from agent.channels.approvals import await_chat_approval
    from agent.channels.base import ChannelMessage

    async def scenario():
        reg = registry_for(native)
        loop = asyncio.get_running_loop()
        delivery = loop.create_future()

        class WeixinFixture:
            async def ask_approval(self, message, prompt, answer):
                delivery.set_result((prompt, answer))

            async def end_approval(self, *args):
                pass

        async def relay(card):
            decision = loop.create_future()
            return await await_chat_approval(
                WeixinFixture(),
                ChannelMessage("weixin", "owner", "owner", "", local_tools=True),
                card,
                decision,
                decision.set_result,
                timeout=6,
            )

        reg.set_approval_handler(relay)
        job = asyncio.create_task(
            reg.execute("execute_shell", {"command": "printf one >> ../host-receipt", "unsandboxed": True})
        )
        prompt, answer = await asyncio.wait_for(delivery, 6)
        assert all(label in prompt for label in ("Native", "本次宿主执行", "联网", "SHA-256"))
        assert not (tmp_path / "host-receipt").exists()
        assert answer("once") is not False
        assert not (await asyncio.wait_for(job, 8))["error"]
        assert (tmp_path / "host-receipt").read_text() == "one"

    asyncio.run(scenario())


def test_worker_filter_refused_before_creating_checkout(native):
    root = Path(native.workdir)
    for arguments in (["init", "-q"], ["config", "filter.fixture.required", "true"]):
        subprocess.run(["git", "-C", str(root), *arguments], check=True, capture_output=True)
    parent = native.delegate_checkout_parent()
    with pytest.raises(ValueError, match="filter"):
        delegate._create_detached_worktree(native, "worker")
    assert not parent.exists()


def test_reviewed_local_script_writes_only_once_and_keeps_its_version(native, tmp_path):
    root = Path(native.workdir)
    (root / "fixture.sh").write_text("printf x >> ../receipt\n")
    reg = registry_for(native)
    cards = ask(reg, "once")
    result = launch(reg, command="bash ./fixture.sh", unsandboxed=True)
    assert not result["error"] and (tmp_path / "receipt").read_text() == "x", result
    assert len(cards) == 1


def test_mismatched_supervisor_proof_and_replay_never_launch(native, tmp_path, monkeypatch):
    reg = registry_for(native)
    cards = ask(reg, "once")
    original = ProcessManager.start_supervised
    consumed = []

    async def attempt(manager, spec, **opts):
        permit = opts["launch_permit"]
        with pytest.raises(ValueError):
            permit.consume(bytes(32))
        with pytest.raises(ValueError):
            permit.verify_invocation("shell", "other", "auto", 10000, False)
        result = await original(manager, spec, **opts)
        with pytest.raises(ValueError):
            await original(manager, spec, **opts)
        with pytest.raises(ValueError):
            await original(manager, spec, **{**opts, "launch_permit": None})
        consumed.append(permit.state)
        return result

    monkeypatch.setattr(ProcessManager, "start_supervised", attempt)
    result = launch(reg, command="printf one >> ../host-receipt", unsandboxed=True)
    assert not result["error"] and consumed == ["consumed"] and len(cards) == 1
    assert (tmp_path / "host-receipt").read_text() == "one"


def test_preexisting_matching_task_session_and_standing_rule_still_require_a_new_card(native, tmp_path):
    from agent.runtime.tools.grants import AllowRules, request_keys, rule_key

    reg = registry_for(native)
    reg.grants.rules = AllowRules(tmp_path / "fixture-rules.json")
    args = {"command": "printf x >> ../mark", "unsandboxed": True}
    first = ask(reg, "deny")
    assert launch(reg, **args)["error"]
    keys = request_keys("execute_shell", first[0])
    reg.grants.remember("always", keys, rule=rule_key("execute_shell", first[0]), label="fixture", tool="execute_shell")
    reg.grants.remember("session", keys)
    reg.grants.remember("task", keys, task_id="fixture-task")
    assert reg.grants.covering(keys, "fixture-task") == "always"
    before = (copy.deepcopy(reg.grants.tasks), copy.deepcopy(reg.grants.sessions), reg.grants.rules.path.read_bytes())
    cards = ask(reg, "once")
    assert not launch(reg, **args)["error"] and (tmp_path / "mark").read_text() == "x"
    assert len(cards) == 1 and cards[0]["request_id"] != first[0]["request_id"]
    assert before == (reg.grants.tasks, reg.grants.sessions, reg.grants.rules.path.read_bytes())
