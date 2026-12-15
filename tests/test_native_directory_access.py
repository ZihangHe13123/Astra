"""Native grants are checked on the actual invocation and never installed on the router."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
from pathlib import Path

import pytest

from agent.cli.backend_commands import argument_command
from agent.cli.sandbox_preferences import execute_sandbox_command
from agent.runtime.tools.grants import grant_space
from agent.runtime.tools.registry import ToolRegistry, approval_conversation_scope
from agent.runtime.tools.workspace import register_workspace_tools
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox
from agent.sandbox.native_policy import DirectoryAccess
from agent.sandbox.router import SandboxRouter
from test_native_workspace_inventory import git, project as project_fixture

project = project_fixture
kernel = pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt integration")


@pytest.fixture
def tree(project, monkeypatch):
    root, settings, control = project
    monkeypatch.setenv("ASTRA_APPROVAL_DB", str(settings.parent / "approval.db"))
    monkeypatch.setenv("AGENT_FILESYSTEM_CONFIG", str(settings.parent / "filesystem.json"))
    directory = root.parent / "external data"
    directory.mkdir()
    (directory / "input").write_text("directory-contents")
    (directory / ".env").write_text("private-contents")
    return root, settings, control, directory


def registered(root, control, handler):
    native = NativeSandbox(workdir=root, control=control)
    router = SandboxRouter(native, local_factory=LocalSandbox, docker_factory=LocalSandbox)
    registry = ToolRegistry()
    register_workspace_tools(registry, router, workdir=str(root))
    registry.approval_tier = "yolo"
    registry.set_approval_handler(handler)
    return registry, router


def command(router, registry, text):
    return argument_command(text, lambda args: execute_sandbox_command(router, args, registry=registry))


def request(directory, mode="read", *, shell=None):
    args = {"command": shell or "cat " + shlex.quote(str(directory / "input")), "foreground_yield_ms": 0}
    if mode:
        args["directory_access"] = {"path": str(directory), "mode": mode}
    return args


def test_physical_directory_is_bound_to_both_identities(tmp_path):
    parent = tmp_path.resolve()
    root, external = parent / "root", parent / "external"
    root.mkdir()
    external.mkdir()
    access = DirectoryAccess.resolve(root, str(external), "read")
    for path in (root, parent, Path.home(), Path(parent.anchor), "relative", parent / "root" / ".." / "external"):
        with pytest.raises(ValueError):
            DirectoryAccess.resolve(root, str(path), "read")
    for name in (".git", ".astra", ".ssh"):
        (external / name).mkdir()
        with pytest.raises(ValueError):
            DirectoryAccess.resolve(root, str(external / name), "write")
    external.rename(parent / "old")
    external.mkdir()
    with pytest.raises(ValueError):
        access.verify()
    fresh = DirectoryAccess.resolve(root, str(external), "write")
    root.rename(parent / "previous")
    root.mkdir()
    with pytest.raises(ValueError):
        fresh.verify()


@kernel
def test_once_is_local_to_one_concurrent_call_and_read_is_not_write(tree):
    root, _, control, directory = tree
    cards = []

    async def scenario():
        waiting, resume = asyncio.Event(), asyncio.Event()

        async def ask(card):
            cards.append(card)
            waiting.set()
            await resume.wait()
            return "once"

        registry, router = registered(root, control, ask)
        try:
            pending = asyncio.create_task(registry.execute("execute_shell", request(directory)))
            await asyncio.wait_for(waiting.wait(), 10)
            ordinary = await registry.execute("execute_shell", request(directory, None))
            assert ordinary["error"] and "directory-contents" not in ordinary["output"]
            assert str(directory) not in router.current.ensure_available().readable
            resume.set()
            assert "directory-contents" in (await pending)["output"]
            assert cards[0]["kind"] == "native_directory"
            assert cards[0]["choices"] == ["once", "session", "deny"]
            assert not cards[0]["yolo_bypass_allowed"]
            for shell in ("echo changed > " + shlex.quote(str(directory / "input")),
                          "cat " + shlex.quote(str(directory / ".env"))):
                denied = await registry.execute("execute_shell", request(directory, shell=shell))
                assert denied["error"] and "private-contents" not in denied["output"]
            assert (directory / "input").read_text() == "directory-contents"
            assert len(cards) == 3
            assert (await registry.execute("execute_shell", request(directory, None)))["error"]
            assert not registry.grants.sessions
        finally:
            resume.set()
            await router.close()

    asyncio.run(scenario())


@kernel
def test_task_session_and_branch_isolation(tree):
    root, _, control, directory = tree
    cards = []
    replies = iter(["task", "deny", "session", "deny", "deny", "deny", "deny"])

    async def ask(card):
        cards.append(card)
        return next(replies)

    async def scenario():
        registry, router = registered(root, control, ask)
        token = approval_conversation_scope.set(("first", "branch-A"))
        try:
            async def read(task="first"):
                return await registry.execute("execute_shell", request(directory), task_id=task)
            assert not (await read())["error"]
            assert "task" in cards[0]["choices"]
            assert not (await read())["error"] and len(cards) == 1
            assert (await read("other"))["error"]
            registry.grants.end_task("first")
            assert not (await read())["error"] and len(cards) == 3
            assert not (await read("other"))["error"] and len(cards) == 3
            with grant_space("channel"):
                assert (await read())["error"]
            branch = approval_conversation_scope.set(("first", "branch-B"))
            try:
                assert (await read())["error"]
            finally:
                approval_conversation_scope.reset(branch)
            assert not (await read())["error"]
            assert (await registry.execute("execute_shell", request(directory, "write")))["error"]
            registry.grants.end_session()
            assert (await read())["error"] and len(cards) == 7
        finally:
            approval_conversation_scope.reset(token)
            await router.close()

    asyncio.run(scenario())


@kernel
def test_project_grant_explicit_each_time_persists_narrows_and_revokes(tree):
    root, settings, control, directory = tree
    cards = []

    async def ask(card):
        cards.append(card)
        return "deny"

    async def scenario():
        registry, router = registered(root, control, ask)
        destination = directory / "output"
        spec = {"path": str(directory), "mode": "write"}
        args = {"code": f"print(open({str(destination)!r}, 'w').write('written'))", "directory_access": spec}
        try:
            listing, error = command(router, registry, f'/sandbox allow write "{directory}"')
            assert not error and str(directory) in listing
            assert not (await registry.execute("execute_python", args))["error"]
            assert destination.read_text() == "written"
            assert (await registry.execute("execute_shell", request(directory, None)))["error"]
            assert (await registry.execute("execute_shell", request(
                directory, "read", shell="echo more >> " + shlex.quote(str(destination))
            )))["error"]
            assert destination.read_text() == "written"
        finally:
            await router.close()
        another = root.parent / "another"
        another.mkdir()
        for workspace in (another, root):
            registry, router = registered(workspace, control, ask)
            try:
                listed, error = command(router, registry, "/sandbox grants")
                assert not error and (str(directory) in listed) == (workspace == root)
                result = await registry.execute("execute_shell", request(directory))
                assert bool(result["error"]) == (workspace == another)
                if workspace == root:
                    assert "directory-contents" in result["output"]
                    assert len(cards) == 1
                    directory.rename(root.parent / "old")
                    directory.mkdir()
                    assert "expired" in command(router, registry, "/sandbox grants")[0]
                    assert (await registry.execute("execute_python", args))["error"]
                    assert len(cards) == 2
                    assert not command(router, registry, f'/sandbox revoke "{directory}"')[1]
                    assert str(root) not in json.loads(settings.read_text())["native_sandbox"]["project_directories"]
                    assert not destination.exists()
            finally:
                await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("change", ["revoke", "revoke_link", "replace", "tier", "backend"])
def test_pending_grant_never_survives_a_boundary_change(tree, change):
    root, _, control, directory = tree
    applied = []

    async def ask(card):
        applied.append(card["kind"])
        if change == "revoke":
            assert not command(router, registry, f'/sandbox revoke "{directory}"')[1]
        elif change == "revoke_link":
            link = directory.with_name("alias")
            link.symlink_to(directory, target_is_directory=True)
            assert not command(router, registry, f'/sandbox revoke "{link}"')[1]
        elif change == "replace":
            directory.rename(root.parent / "old")
            directory.mkdir()
        elif change == "tier":
            registry.approval_tier = "manual"
        else:
            router.switch("off")
            router.switch("native")
        return "session"

    registry, router = registered(root, control, ask)

    async def scenario():
        try:
            result = await registry.execute("execute_shell", request(
                directory, "write", shell="echo changed > " + shlex.quote(str(directory / "output"))
            ))
            assert applied == ["native_directory"]
            assert result["code"] == "approval_expired", result
            assert not (directory / "output").exists()
            assert not registry.grants.sessions
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_directory_access_is_not_a_host_or_private_root_grant(tree):
    root, settings, control, directory = tree
    cards = []

    async def ask(card):
        cards.append(card)
        return "deny"

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            linked = root.parent / "alias"
            linked.symlink_to(directory, target_is_directory=True)
            for path in (linked, control, settings.parent, root, root.parent, root / ".git"):
                assert (await registry.execute("execute_shell", request(path)))["error"]
            for kind in ("execute_shell", "execute_python"):
                args = (request(directory) if kind == "execute_shell" else
                        {"code": "print(1)", "directory_access": request(directory)["directory_access"]})
                assert (await registry.execute(kind, {**args, "unsandboxed": True}))["error"]
            router.switch("off")
            assert (await registry.execute("execute_shell", request(directory)))["error"]
            assert cards == []
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_directory_cannot_expand_to_parent_git_or_override_read_only_policy(tree):
    root, settings, control, directory = tree
    parent = directory.parent / "separate project"
    parent.mkdir()
    git(parent, "init", "-q")
    directory = directory.rename(parent / "input files")
    (settings.parent / "filesystem.json").write_text(json.dumps({
        "roots": [{"path": str(parent), "mode": "ro"}],
    }))
    cards = []

    async def ask(card):
        cards.append(card)
        return "once"

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            assert command(router, registry, f'/sandbox allow write "{directory}"')[1]
            assert (await registry.execute("execute_shell", request(directory, "write")))["error"]
            assert not cards
            assert not (await registry.execute("execute_shell", request(directory)))["error"]
            outside = "cat " + shlex.quote(str(parent / ".git" / "config"))
            assert (await registry.execute("execute_shell", request(directory, shell=outside)))["error"]
            assert len(cards) == 2
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_revoke_prefers_the_saved_path_and_reports_unmatched_links(tree):
    root, settings, control, directory = tree
    other = directory.with_name("other")
    other.mkdir()
    alias = directory.with_name("alias")
    alias.symlink_to(directory, target_is_directory=True)

    async def scenario():
        registry, router = registered(root, control, None)
        try:
            assert command(router, registry, f'/sandbox allow read "{alias}"')[1]
            assert not command(router, registry, f'/sandbox allow read "{other}"')[1]
            before = settings.read_bytes()
            message, error = command(router, registry, f'/sandbox revoke "{alias}"')
            assert "No matching" in (message or error) and "revoked" not in message
            assert settings.read_bytes() == before
            assert not command(router, registry, f'/sandbox allow read "{directory}"')[1]
            directory.rename(directory.with_name("moved"))
            assert command(router, registry, f'/sandbox revoke "{alias}"')[1]
            directory.symlink_to(other, target_is_directory=True)
            assert not command(router, registry, f'/sandbox revoke "{directory}"')[1]
            listing, error = command(router, registry, "/sandbox grants")
            assert not error and str(directory) not in listing and str(other) in listing
            other.rmdir()
            assert not command(router, registry, f'/sandbox revoke "{other}"')[1]
            assert str(other) not in command(router, registry, "/sandbox grants")[0]
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("scope,via_link", [("session", False), ("session", True), ("task", True)])
def test_session_revocation_and_installation_denial_apply_before_execution(tree, scope, via_link):
    root, settings, control, directory = tree
    target = directory
    if via_link:
        target = directory.with_name("alias")
        target.symlink_to(directory, target_is_directory=True)
    cards = []

    async def ask(card):
        cards.append(card)
        return scope if len(cards) == 1 else "deny"

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            async def read():
                return await registry.execute("execute_shell", request(directory), task_id="read-input")
            assert not (await read())["error"]
            assert not (await read())["error"]
            assert len(cards) == 1
            message, error = command(router, registry, f'/sandbox revoke "{target}"')
            assert not error and "revoked" in message
            assert (await read())["error"]
            assert len(cards) == 2
            settings.write_text(json.dumps({"approval_deny_rules": [
                {"id": "keep-private", "kind": "path_prefix", "pattern": str(directory / "input")},
            ]}))
            assert command(router, registry, f'/sandbox allow read "{directory}"')[1]
            result = await registry.execute("execute_shell", request(directory))
            assert result["code"] == "policy_denied" and len(cards) == 2, result
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_classic_terminal_can_grant_one_directory_for_the_session(tree, monkeypatch):
    import pty
    import select
    from agent.cli.main import _classic_guard_handler

    root, _, control, directory = tree

    async def scenario():
        registry, router = registered(root, control, None)
        master, slave = pty.openpty()
        try:
            with (os.fdopen(master, "r+b", buffering=0) as tty, os.fdopen(slave, "r") as stdin,
                  os.fdopen(os.dup(slave), "w", buffering=1) as stdout, monkeypatch.context() as terminal):
                terminal.setattr(sys, "stdin", stdin)
                terminal.setattr(sys, "stdout", stdout)
                registry.interactive_guard_handler = _classic_guard_handler()
                task = asyncio.create_task(registry.execute("execute_shell", request(directory)))

                def prompt():
                    output = b""
                    while b"session" not in output or b"deny" not in output:
                        assert select.select([master], [], [], 10)[0]
                        output += os.read(master, 8192)
                    return output.decode()

                shown = await asyncio.to_thread(prompt)
                assert "只读" in shown and str(directory) in shown and "Native" in shown
                tty.write(b"session\n")
                assert "directory-contents" in (await asyncio.wait_for(task, 10))["output"]
                again = await asyncio.wait_for(registry.execute("execute_shell", request(directory)), 10)
                assert "directory-contents" in again["output"]
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_an_unrelated_project_directory_does_not_revoke_a_pending_call(tree):
    root, _, control, directory = tree
    other = root.parent / "unrelated"
    other.mkdir()

    async def ask(card):
        assert not command(router, registry, f'/sandbox allow read "{other}"')[1]
        return "once"

    registry, router = registered(root, control, ask)

    async def scenario():
        try:
            result = await registry.execute("execute_shell", request(directory))
            assert "directory-contents" in result["output"], result
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_directory_request_preserves_the_human_guard_on_the_same_card(tree):
    root, _, control, directory = tree
    cards = []

    async def ask(card):
        cards.append(card)
        return "once"

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            shell = "cat " + shlex.quote(str(directory / "input")) + " # " + chr(0x202E)
            result = await registry.execute("execute_shell", request(directory, shell=shell))
            assert "directory-contents" in result["output"], result
            assert len(cards) == 1 and cards[0]["choices"] == ["once", "deny"]
            assert cards[0]["human_only"] and "U+202E" in cards[0]["guard_summary"]
            assert str(directory) in cards[0]["guard_summary"]
            assert not registry.grants.sessions
        finally:
            await router.close()

    asyncio.run(scenario())
