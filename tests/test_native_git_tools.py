"""A built-in Git tool must not create an implicit route out of Native."""

import asyncio
import json
import sys

import pytest

from agent.runtime.tools.delegate import _create_workspace_registry
from test_native_directory_access import registered
from test_native_workspace_inventory import git, project as project_fixture

project = project_fixture
pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt integration")


def test_queries_are_confined_even_for_explorers(project, monkeypatch):
    root, _, control = project
    cards = []

    async def ask(card):
        cards.append(card)
        return "deny"

    # Prevent a successful result via the old host subprocess path.
    def forbidden(*args, **kwargs):
        pytest.fail("Native Git invoked the host Git runner")

    monkeypatch.setattr("agent.runtime.tools.git._run_git_blocking", forbidden)

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            (root / "tracked.txt").write_text("new fixture content")
            for name, expected in (
                ("git_status", "tracked.txt"), ("git_log", "initial"), ("git_diff", "new fixture content"),
                ("git_show", "tracked.txt"), ("git_branch", "*"),
            ):
                result = await registry.execute(name, {})
                assert not result["error"] and expected in result["output"], result
            (root / "tracked.txt").write_text("new fixture content \n")
            for name, args, expected in (
                ("git_log", {"target": "HEAD", "files": ["tracked.txt"], "full_message": True}, "Author:"),
                ("git_show", {"patch": True, "files": ["tracked.txt"]}, "+++ b/tracked.txt"),
                ("git_diff", {"target": "--unstaged"}, "new fixture content"),
                ("git_diff", {"check": True}, "found problems in the working tree against HEAD"),
                ("git_diff", {"target": "--staged", "check": True}, "found no problems in the staged changes against HEAD"),
            ):
                result = await registry.execute(name, args)
                assert not result["error"] and expected in result["output"], result
            failed = await registry.execute("git_diff", {"target": "no-such-ref", "check": True})
            assert failed["code"] == "git_failed", failed
            sibling = root.parent / "sibling"
            sibling.mkdir()
            git(sibling, "init", "-q")
            assert (await registry.execute("git_status", {"path": str(sibling)}))["error"]
            explorer = _create_workspace_registry(registry, router, root, mode="explorer")
            status = await explorer.execute("git_status", {})
            assert not status["error"] and "tracked.txt" in status["output"], status
            assert not cards
        finally:
            await router.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_git_writes_always_use_one_human_host_decision(project, monkeypatch, tier):
    root, _, control = project
    monkeypatch.setenv("AGENT_ALLOW_GIT_WRITE", "1")
    cards = []
    (root / "two words").write_text("file")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    git(root, "config", "core.hooksPath", "/dev/null")
    responses = iter(("deny", "once", "once"))

    async def ask(card):
        cards.append(card)
        return next(responses)

    async def scenario():
        registry, router = registered(root, control, ask)
        registry.approval_tier = tier
        try:
            denied = await registry.execute("git_add", {"files": '"two words"'})
            assert denied["error"] and not git(root, "diff", "--cached", "--name-only")
            assert len(cards) == 1
            staged = await registry.execute("git_add", {"files": '"two words"'})
            assert not staged["error"], staged
            assert git(root, "diff", "--cached", "--name-only").strip() == "two words"
            message = "test 'my commit' $(echo inert)"
            committed = await registry.execute("git_commit", {"message": message})
            assert not committed["error"], committed
            assert git(root, "log", "-1", "--pretty=%s").rstrip() == message
            assert len(cards) == 3
            for card, operation in zip(cards, ("add", "add", "commit"), strict=True):
                assert card["kind"] == "native_host_once" and card["human_only"]
                assert card["choices"] == ["once", "deny"] and not card["yolo_bypass_allowed"]
                assert not card["arguments"] and operation in card["guard_summary"]
                assert str(root) in card["guard_summary"]
            assert not registry.grants.sessions
            assert router.mode == "native"
            (root / "tracked.txt").write_text("modified")
            result = await registry.execute("execute_shell", {"command": "git add tracked.txt", "foreground_yield_ms": 0})
            assert result["error"] and not git(root, "diff", "--cached", "--name-only")
        finally:
            await router.close()

    asyncio.run(scenario())


def test_all_write_operations_fail_closed_without_a_human(project, monkeypatch):
    root, _, control = project
    monkeypatch.setenv("AGENT_ALLOW_GIT_WRITE", "1")
    cards = []

    async def ask(card):
        cards.append(card)
        return "deny"

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            for name, args in (
                ("git_add", {}), ("git_commit", {"message": "fixture"}), ("git_push", {}), ("git_pull", {}),
                ("git_clone", {"url": str(root), "path": "copy"}), ("git_checkout", {"files": "."}),
                ("git_reset", {"mode": "hard"}), ("git_revert", {"commit": "HEAD"}),
            ):
                before = len(cards)
                result = await registry.execute(name, args)
                assert result["error"] and len(cards) == before + 1, (name, result)
                assert cards[-1]["kind"] == "native_host_once" and cards[-1]["tool_name"] == name
            assert not (root / "copy").exists()
            assert (await registry.execute("git_commit", {"message": ""}))["code"] == "invalid_arguments"
            registry.set_approval_handler(None)
            (root / "tracked.txt").write_text("changed")
            assert (await registry.execute("git_add", {}))["error"]
            assert not git(root, "diff", "--cached", "--name-only")
        finally:
            await router.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["file", "config", "index", "tier", "router"])
def test_git_revalidates_before_launch(project, change):
    root, _, control = project
    target = root / "tracked.txt"
    target.write_text("before")
    cards = []

    async def ask(card):
        cards.append(card)
        if change == "file":
            target.write_text("different")
        elif change == "config":
            git(root, "config", "user.name", "Changed")
        elif change == "index":
            (root / "different").write_text("second")
            git(root, "add", "different")
        elif change == "tier":
            registry.approval_tier = "manual"
        else:
            router.switch("off")
            router.switch("native")
        return "once"

    registry, router = registered(root, control, ask)

    async def scenario():
        try:
            result = await registry.execute("git_add", {"files": "tracked.txt"})
            assert len(cards) == 1
            assert result["error"], result
            assert "tracked.txt" not in git(root, "diff", "--cached", "--name-only")
        finally:
            await router.close()

    asyncio.run(scenario())


def test_native_git_honors_shell_denials(project):
    root, settings, control = project
    settings.write_text(json.dumps({"approval_deny_rules": [
        {"id": "no-shell", "kind": "tool", "pattern": "execute_shell"},
    ]}))
    cards = []

    async def ask(card):
        cards.append(card)
        return "once"

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            (root / "tracked.txt").write_text("modified")
            result = await registry.execute("git_add", {"files": "tracked.txt"})
            assert result["error"] and not cards, result
            assert not git(root, "diff", "--cached", "--name-only")
        finally:
            await router.close()

    asyncio.run(scenario())
