"""Network names are lexical until a person permits the call. No UNC I/O in this fixture."""
import asyncio
import json
import ntpath
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from agent.runtime import approval_policy
from agent.runtime.tools import files
from agent.runtime.tools.registry import ToolRegistry


REMOTE = r"\\fixture.invalid\share\notes.txt"


@pytest.fixture
def guarded(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    workspace.mkdir()
    policy = files.FilesystemPolicy(workspace)
    registry = ToolRegistry()
    files.register_file_tools(registry, policy=policy)
    settings = tmp_path / "prefs.json"
    settings.write_text(json.dumps({"approval_deny_rules": [
        {"id": "local-only", "kind": "path_prefix", "pattern": str(tmp_path / "unrelated")},
    ]}))
    registry.installation_rules = approval_policy.InstallationRules(settings)
    events = []
    original_path = files.Path

    def network(path):
        return "fixture.invalid" in str(path)

    def forbidden(*_args, **_kwargs):
        events.append("probe")
        pytest.fail("attempted network path I/O")

    class NetworkPath(PureWindowsPath):
        def expanduser(self):
            return self

        resolve = stat = lstat = exists = is_dir = is_file = open = forbidden

    def select_path(value, *rest):
        return NetworkPath(value, *rest) if network(value) else original_path(value, *rest)

    def guard(original):
        def wrapped(path, *args, **kwargs):
            if network(path):
                forbidden()
            return original(path, *args, **kwargs)
        return wrapped

    for method in ("resolve", "stat", "lstat", "exists", "is_dir", "is_file", "open"):
        monkeypatch.setattr(Path, method, guard(getattr(Path, method)))
    monkeypatch.setattr(files, "Path", select_path)
    monkeypatch.setattr(files, "os", SimpleNamespace(name="nt", path=ntpath))
    return registry, policy, events


@pytest.mark.parametrize("path", [REMOTE, REMOTE.replace("\\", "/"), r"\\wsl.localhost\fixture.invalid\notes.txt"])
def test_unc_request_does_not_resolve_or_probe_the_target(guarded, path):
    _, policy, events = guarded
    request = policy.permission_request(path, write=False, operation="Read file")
    assert request["target"] == str(PureWindowsPath(path)) and request["outside_workspace"]
    assert not events


def test_local_extended_drive_path_is_not_a_network_request(guarded):
    _, policy, events = guarded
    assert policy.network_request(r"\\?\C:\fixture.invalid\notes.txt", write=False, operation="read_file") is None
    assert not events


def test_unc_cached_read_needs_fresh_authorization_without_a_probe(guarded):
    registry, _, events = guarded
    failure = registry.check_cached(registry.get("read_file"), {"path": REMOTE},
                                    {"_file_origin": "fixture"}, ("session", "main"))
    assert failure.code == "approval_required" and not events


def test_unc_approval_rechecks_physical_path_rule_before_dispatch(guarded, tmp_path, monkeypatch):
    registry, _, events = guarded
    original = approval_policy._forms

    def physical(path):
        if "fixture.invalid" in str(path):
            assert events == ["asked"]
            events.append("checked")
            return original(tmp_path / "unrelated" / "notes.txt")
        return original(path)

    async def approve(_card):
        events.append("asked")
        return "once"

    monkeypatch.setattr(approval_policy, "_forms", physical)
    registry.set_approval_handler(approve)
    result = asyncio.run(registry.execute("read_file", {"path": REMOTE}))
    assert result["code"] == "policy_denied" and result["not_executed"], result
    assert events == ["asked", "checked"]


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
@pytest.mark.parametrize("tool,args", [
    ("read_file", {"path": REMOTE}),
    ("stat_file", {"path": REMOTE}),
    ("search_text", {"path": REMOTE, "pattern": "fixture"}),
    ("write_file", {"path": REMOTE, "content": "fixture"}),
    ("edit_file", {"path": REMOTE, "old": "fixture", "new": "changed"}),
    ("str_replace_editor", {"command": "view", "path": REMOTE}),
    ("begin_file_write", {"path": REMOTE}),
])
def test_unc_denial_precedes_every_path_api(guarded, tier, tool, args):
    registry, _, events = guarded
    registry.approval_tier = tier

    async def deny(card):
        events.append("asked")
        assert REMOTE in str(card["target"]) and card["choices"] == ["once", "deny"]
        return "deny"

    registry.set_approval_handler(deny)
    result = asyncio.run(registry.execute(tool, args))
    assert result["code"] == "approval_denied" and result["not_executed"], result
    assert events == ["asked"]


@pytest.mark.parametrize("tool,args", [
    ("read_image", {"path": REMOTE.replace("txt", "png")}),
    ("inspect_image_metadata", {"path": REMOTE.replace("txt", "png").replace("\\", "/")}),
    ("git_status", {"path": REMOTE}),
    ("git_add", {"path": REMOTE, "files": "."}),
    ("git_diff", {"files": [REMOTE]}),
    ("git_checkout", {"files": f'"{REMOTE}"'}),
])
def test_image_and_git_network_operands_require_confirmation_before_dispatch(guarded, tool, args):
    from agent.runtime.tools.git import register_git_tools
    from agent.runtime.tools.image import register_image_tools

    registry, policy, events = guarded
    register_image_tools(registry, str(policy.workspace))
    register_git_tools(registry, str(policy.workspace))
    registry.approval_tier = "yolo"

    async def deny(card):
        events.append("asked")
        assert "fixture.invalid" in str(card["target"]) and card["choices"] == ["once", "deny"]
        return "deny"

    registry.set_approval_handler(deny)
    result = asyncio.run(registry.execute(tool, args))
    assert result["code"] == "approval_denied" and result["not_executed"], result
    assert events == ["asked"]
    if registry.get(tool).risk == "read":
        result = registry.check_cached(registry.get(tool), args, {}, ("session", "main"))
        assert result.code == "approval_required" and events == ["asked"]


@pytest.mark.parametrize("tool", ["read_image", "inspect_image_metadata"])
@pytest.mark.parametrize("raw,wsl", [
    ("//fixture.invalid/share/plot.png", False),
    (r"/\fixture.invalid\share\plot.png", False),
    ("/home/fixture.invalid/plot.png", True),
])
def test_approved_missing_image_only_uses_wsl_for_linux_paths(guarded, tmp_path, monkeypatch, tool, raw, wsl):
    from agent.runtime.tools import image

    registry, policy, events = guarded
    registry.installation_rules = approval_policy.InstallationRules(tmp_path / "empty.json")
    monkeypatch.setattr(image, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(image, "_wsl_distro", lambda: "Ubuntu")
    image.register_image_tools(registry, str(policy.workspace))
    answers = iter(["once", "deny"])

    async def decide(card):
        events.append("asked")
        expected = r"\\wsl.localhost\Ubuntu\home\fixture.invalid\plot.png" if wsl else r"\\fixture.invalid\share\plot.png"
        assert card["target"] == expected
        return next(answers)

    def resolve(path, root):
        assert events == ["asked"] and path == raw
        events.append("checked")
        return tmp_path / "missing.png"

    def copy(path, root, limit):
        events.append("wsl")
        raise FileNotFoundError("Missing WSL image")

    registry.set_approval_handler(decide)
    monkeypatch.setattr(policy, "_candidate", policy._requested_candidate)
    monkeypatch.setattr(image, "_resolve_image_path", resolve)
    monkeypatch.setattr(image, "_materialize_wsl_image", copy)
    result = asyncio.run(registry.execute(tool, {"path": raw}))
    assert ("Missing WSL image" if wsl else "Image not found") in result["error"]
    assert events == (["asked", "checked", "wsl"] if wsl else ["asked", "checked"])
    events.clear()
    assert asyncio.run(registry.execute(tool, {"path": raw}))["code"] == "approval_denied"
    assert events == ["asked"]


def test_unc_patch_paths_are_rejected_as_nonrelative_before_io(guarded):
    registry, _, events = guarded
    patch = f"*** Begin Patch\n*** Add File: {REMOTE}\n+fixture\n*** End Patch"
    result = asyncio.run(registry.execute("apply_patch", {"patch": patch}))
    assert result["error"] and "workspace-relative" in result["error"]
    assert events == []


def test_network_resolution_begins_after_answer_and_expires_after_call(guarded, tmp_path, monkeypatch):
    registry, policy, events = guarded
    registry.installation_rules = approval_policy.InstallationRules(tmp_path / "empty.json")
    answers = iter(["once", "deny"])

    async def decide(card):
        events.append("asked")
        return next(answers)

    def resolved(path):
        assert events and events[0] == "asked"
        events.append("resolve")
        return policy._requested_candidate(path)

    async def read(path):
        events.append("read")
        assert path == REMOTE
        return "mock file"

    monkeypatch.setattr(policy, "_candidate", resolved)
    monkeypatch.setattr(registry.get("read_file"), "fn", read)
    registry.set_approval_handler(decide)
    assert asyncio.run(registry.execute("read_file", {"path": REMOTE}))["output"] == "mock file"
    assert events[0] == "asked" and "resolve" in events and events[-1] == "read"
    events.clear()
    assert asyncio.run(registry.execute("read_file", {"path": REMOTE}))["code"] == "approval_denied"
    assert events == ["asked"]
