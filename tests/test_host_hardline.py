"""Host execution contracts. Destructive inputs go to preflight or a recording transport only."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.runtime import host_execution as execution
from agent.runtime.shell_hardline import HardlineDenied, HardlineIncomplete
from agent.runtime.tools.code import register_code_tools
from agent.runtime.tools.registry import ToolRegistry
from agent.sandbox.local import LocalSandbox, SandboxError


def install(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    monkeypatch.setenv("ASTRA_HOME", str(state))
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    sandbox = LocalSandbox(workdir=str(work))
    registry = ToolRegistry()
    register_code_tools(registry, sandbox)
    return registry, sandbox, work, state


@pytest.fixture
def blocked_dispatches(monkeypatch):
    dispatches = []

    def forbidden(*_, **__):
        dispatches.append(True)
        pytest.fail("Refused input reached a process boundary")

    monkeypatch.setattr("agent.runtime.tools.processes.ProcessManager.start_supervised", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden)
    return dispatches


@pytest.mark.parametrize(("command", "warning"), [
    ("git clean -fdx", True), ("git -C . clean -f -d -X", True),
    ("git clean -ndx", False), ("git clean --dry-run -fdx", False),
    ("git clean -fd -- scratch/", False),
])
def test_git_clean_card_warns_about_losing_ignored_undo_records(
    tmp_path, monkeypatch, blocked_dispatches, command, warning,
):
    registry, _, work, _ = install(tmp_path, monkeypatch)
    checkpoint = work / ".astra" / "checkpoints" / "saved"
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_bytes(b"fixture")
    cards = []

    async def deny(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(deny)
    result = asyncio.run(registry.execute("execute_shell", {"command": command}))
    assert result["code"] == "approval_denied" and result["not_executed"]
    assert len(cards) == 1 and cards[0]["consequential"] == "delete"
    assert cards[0]["choices"] == ["once", "deny"]
    summary = cards[0]["approval_summary"]
    assert ("检查点" in summary and "撤销" in summary) == warning
    assert not blocked_dispatches and checkpoint.read_bytes() == b"fixture"


@pytest.mark.skipif(os.name != "posix", reason="POSIX find syntax")
@pytest.mark.parametrize("predicate", ["-name '*.pyc'", '-type f -name "*.pyc"', "-name '*.pyc' -type f"])
@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_find_bytecode_cleanup_asks_for_specific_deletion(tmp_path, monkeypatch, blocked_dispatches, predicate, tier):
    registry, _, work, _ = install(tmp_path, monkeypatch)
    registry.approval_tier = tier
    (work / "AGENTS.md").write_text("unrelated instructions")
    cache = work / "__pycache__"
    cache.mkdir()
    sample = cache / "example.pyc"
    sample.write_bytes(b"fixture")
    cards = []

    async def deny(request):
        cards.append(request)
        return "deny"

    registry.set_approval_handler(deny)
    command = f"find . {predicate} -delete"
    result = asyncio.run(registry.execute("execute_shell", {"command": command}))
    assert result["code"] == "approval_denied" and result["not_executed"]
    assert len(cards) == 1 and cards[0]["consequential"] == "delete"
    assert "*.pyc" in str(cards[0]) and not cards[0].get("session_scope")
    assert cards[0]["human_only"] and cards[0]["choices"] == ["once", "deny"]
    assert not blocked_dispatches and sample.read_bytes() == b"fixture"


@pytest.mark.skipif(os.name != "posix", reason="POSIX find syntax")
@pytest.mark.parametrize("predicate", [
    "-type f -path './build/*.tmp'", "-path '*/build/*.tmp' -type f", "-name '*.tmp'",
])
@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_scoped_cleanup_checks_only_the_named_artifacts_then_asks_once(
    tmp_path, monkeypatch, blocked_dispatches, predicate, tier,
):
    registry, sandbox, work, _ = install(tmp_path, monkeypatch)
    registry.approval_tier = tier
    target = work / "build" / "data.tmp"
    target.parent.mkdir()
    target.write_text("cache")
    other = work / "other.tmp"
    other.write_text("different")
    (work / "AGENTS.md").write_text("Unrelated rules")
    cards = []

    async def deny(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(deny)
    command = f"find . {predicate} -delete"

    def version():
        return execution.inspect_host("shell", command, execution.context_for(sandbox), sandbox.process_guard).version

    result = asyncio.run(registry.execute("execute_shell", {"command": command}))
    assert result["code"] == "approval_denied" and result["not_executed"]
    assert len(cards) == 1 and cards[0]["consequential"] == "delete" and cards[0]["human_only"]
    assert cards[0]["choices"] == ["once", "deny"] and not cards[0].get("session_scope")
    assert not blocked_dispatches and target.read_text() == "cache" and other.read_text() == "different"
    old = version()
    other.write_text("separate edit")
    after_other = version()
    assert (old == after_other) == ("-path" in predicate)
    target.write_text("updated fixture")
    assert version() != after_other


@pytest.mark.skipif(os.name != "posix", reason="POSIX find syntax")
@pytest.mark.parametrize("test,pattern", [
    ("-name", "*.pyc"), ("-name", "*.pyo"), ("-path", "./build/*.log"), ("-path", "*/build/*.tmp"),
])
def test_cleanup_approval_covers_the_same_files_as_read_only_find(tmp_path, monkeypatch, test, pattern):
    _, sandbox, work, _ = install(tmp_path, monkeypatch)
    suffix = pattern.rsplit(".", 1)[1]
    for parent in ("build", "build/nested", "src/build", "src", "src/build/子目录", "build copy"):
        directory = work / parent
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"test file.{suffix}").write_bytes(b"content")
        (directory / f".hidden.{suffix}").write_bytes(b"content")
        (directory / f"keep.{suffix}.old").write_bytes(b"content")
    (work / "build" / f"link.{suffix}").symlink_to(work / "src")
    listed = subprocess.check_output(["find", ".", "-type", "f", test, pattern, "-print0"], cwd=work)
    expected = {work / os.fsdecode(item) for item in listed.split(b"\0") if item}
    command = f"find . -type f {test} '{pattern}' -delete"
    check = execution.inspect_host("shell", command, execution.context_for(sandbox), sandbox.process_guard)
    bound = {Path(v[1]) for v in check.findings.versions if v[0] == "删除"}
    assert bound and bound == expected


@pytest.mark.skipif(os.name != "posix", reason="POSIX find syntax")
@pytest.mark.parametrize("change", ["replacement", "new", "protected", "link"])
def test_scoped_cleanup_cannot_run_against_a_different_set_of_files(
    tmp_path, monkeypatch, blocked_dispatches, change,
):
    registry, _, work, _ = install(tmp_path, monkeypatch)
    candidate = work / "build" / "cache.pyc"
    candidate.parent.mkdir()
    candidate.write_text("initial")
    calls = []

    async def update(card):
        calls.append(card)
        if change == "replacement":
            candidate.write_text("new cache")
        elif change == "new":
            candidate.with_name("new.pyc").write_text("new file")
        elif change == "protected":
            extra = candidate.parent / ".git" / "data.pyc"
            extra.parent.mkdir()
            extra.write_text("reserved")
        else:
            candidate.with_name("other.pyc").symlink_to(candidate)
        return "once"

    registry.set_approval_handler(update)
    result = asyncio.run(registry.execute("execute_shell", {"command": "find . -path './build/*.pyc' -delete"}))
    # This check runs inside the handler, before the process boundary.
    assert len(calls) == 1 and "Hardline" in result["error"] and not result.get("execution"), result
    assert not blocked_dispatches and candidate.read_text() == ("new cache" if change == "replacement" else "initial")


@pytest.mark.skipif(os.name != "posix", reason="POSIX find syntax")
def test_find_bytecode_cleanup_binds_the_matched_files(tmp_path, monkeypatch, blocked_dispatches):
    _, sandbox, work, _ = install(tmp_path, monkeypatch)
    cache = work / "cache"
    cache.mkdir()
    command = "find . -name '*.pyc' -delete"

    def version():
        return execution.inspect_host("shell", command, execution.context_for(sandbox), sandbox.process_guard).version

    before = version()
    (cache / "one.pyc").write_bytes(b"fixture")
    after = version()
    assert before != after
    (cache / "one.pyc").write_bytes(b"updated fixture")
    assert after != version()
    assert not blocked_dispatches


@pytest.mark.skipif(os.name != "posix", reason="POSIX find syntax")
@pytest.mark.parametrize("target", ["cache.pyc", ".git/cache.pyc", ".cursor/rules/cache.pyc"])
def test_find_bytecode_cleanup_rejects_nonfiles_and_protected_matches(
    tmp_path, monkeypatch, blocked_dispatches, target,
):
    registry, _, work, _ = install(tmp_path, monkeypatch)
    candidate = work / target
    if candidate.parent == work:
        candidate.mkdir()
    else:
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(b"fixture")
    result = asyncio.run(registry.execute("execute_shell", {"command": "find . -name '*.pyc' -delete"}))
    assert result["code"] in {HardlineDenied.code, HardlineIncomplete.code} and result["not_executed"]
    assert not blocked_dispatches and candidate.exists()


def _check_manual_once(registry, sandbox, monkeypatch, command, *, delete):
    cards, calls = [], []

    async def approve(card):
        cards.append(card)
        return "once" if len(cards) == 1 else "deny"

    async def record(source, **options):
        # Consume the host receipt through the same check the Local sandbox
        # performs just before launching a process, then record only.
        sandbox._check_dangerous(source, options.get("environment", "auto"))
        calls.append(source)
        return {"exit_code": 0, "output": "simulated", "error": ""}

    registry.set_approval_handler(approve)
    monkeypatch.setattr(sandbox, "execute_shell_stream", record)

    async def run():
        args = {"command": command, "foreground_yield_ms": 0}
        first = await registry.execute("execute_shell", args)
        assert not first["error"], first
        assert (await registry.execute("execute_shell", args))["code"] == "approval_denied"

    asyncio.run(run())
    assert calls == [command] and len(cards) == 2
    assert all(c["human_only"] and c["choices"] == ["once", "deny"] and not c.get("session_scope") for c in cards)
    if delete:
        assert all(c["consequential"] == "delete" for c in cards)


@pytest.mark.skipif(os.name != "posix", reason="POSIX project globs")
@pytest.mark.parametrize("command", ["chmod +x *", "rm *", "mv * build/", "chmod 755 ./*", "rm -f ./*"])
@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_nonrecursive_project_glob_is_always_a_one_time_human_decision(tmp_path, monkeypatch, command, tier):
    registry, sandbox, work, _ = install(tmp_path, monkeypatch)
    registry.approval_tier = tier
    (work / "build").mkdir()
    (work / ".git").mkdir()
    (work / "space in name").write_bytes(b"source")
    (work / "script").write_bytes(b"source")
    (work / ".hidden").write_bytes(b"excluded")
    plan = execution.inspect_host("shell", command, execution.context_for(sandbox), sandbox.process_guard)
    bound = {Path(row[1]) for row in plan.findings.versions}
    assert {work / "script", work / "space in name", work / "build"} <= bound
    assert work / ".hidden" not in bound and work / ".git" not in bound
    if command.startswith("mv"):
        assert work / "build" / "script" in bound
    _check_manual_once(registry, sandbox, monkeypatch, command, delete=command.startswith("rm"))
    assert (work / "script").read_bytes() == b"source"


@pytest.mark.skipif(os.name != "posix", reason="POSIX project globs")
def test_project_move_with_a_literal_new_destination_rechecks_its_existence(tmp_path, monkeypatch):
    registry, sandbox, work, _ = install(tmp_path, monkeypatch)
    (work / "source").write_bytes(b"only input")
    command = "mv * build/"
    plan = execution.inspect_host("shell", command, execution.context_for(sandbox), sandbox.process_guard)
    assert str(work / "build") in {row[1] for row in plan.findings.versions}
    _check_manual_once(registry, sandbox, monkeypatch, command, delete=False)
    (work / "build").mkdir()
    changed = execution.inspect_host("shell", command, execution.context_for(sandbox), sandbox.process_guard)
    assert plan.version != changed.version


@pytest.mark.skipif(os.name != "posix", reason="POSIX project globs")
@pytest.mark.parametrize(("command", "change"), [
    ("chmod +x *", "replace"), ("rm *", "new"), ("rm *", "rename"),
    ("chmod +x *", "link"), ("mv * build/", "destination"), ("mv * build/", "overwrite"),
])
def test_project_glob_rechecks_inputs_before_dispatch(tmp_path, monkeypatch, blocked_dispatches, command, change):
    registry, _, work, _ = install(tmp_path, monkeypatch)
    target = work / "source"
    target.write_bytes(b"before")
    dest = work / "build"
    dest.mkdir()
    calls = []

    async def change_while_waiting(card):
        calls.append(card)
        if change == "replace":
            target.write_bytes(b"changed")
        elif change == "new":
            (work / "another").write_bytes(b"new")
        elif change == "rename":
            target.rename(work / "other")
        elif change == "link":
            (work / "link").symlink_to(target)
        elif change == "destination":
            dest.rename(work / ".old")
            dest.mkdir()
        else:
            (dest / target.name).write_bytes(b"different destination")
        return "once"

    registry.set_approval_handler(change_while_waiting)
    result = asyncio.run(registry.execute("execute_shell", {"command": command}))
    assert len(calls) == 1 and result["error"] and not result.get("execution")
    assert not blocked_dispatches


@pytest.mark.skipif(os.name != "posix", reason="POSIX project globs")
@pytest.mark.parametrize("command", [
    "rm -rf *", "rm -R ./*", "rm --recursive *", "rm -rf ./**", "rm -rf [!.]*",
    "chmod -R +x *", "chmod --recursive +x *", "mv * ../", "mv * .git/", "rm -r .git",
])
def test_project_globs_keep_hard_refusals_for_high_impact_targets(
    tmp_path, monkeypatch, blocked_dispatches, command,
):
    registry, _, work, _ = install(tmp_path, monkeypatch)
    (work / ".git").mkdir()
    (work / "retained").write_bytes(b"original")
    result = asyncio.run(registry.execute("execute_shell", {"command": command}))
    assert result["code"] in {HardlineDenied.code, HardlineIncomplete.code} and result["not_executed"]
    assert not blocked_dispatches and (work / "retained").read_bytes() == b"original"


@pytest.mark.skipif(os.name != "posix", reason="POSIX project globs")
@pytest.mark.parametrize("command", ["rm *", "mv * build/", "chmod +x *"])
def test_protected_file_matched_by_project_glob_remains_refused(
    tmp_path, monkeypatch, blocked_dispatches, command,
):
    registry, _, work, _ = install(tmp_path, monkeypatch)
    (work / "build").mkdir()
    (work / "AGENTS.md").write_bytes(b"guidance")
    result = asyncio.run(registry.execute("execute_shell", {"command": command}))
    assert result["code"] in {HardlineDenied.code, HardlineIncomplete.code} and result["not_executed"]
    assert not blocked_dispatches


@pytest.mark.skipif(os.name != "posix", reason="POSIX find syntax")
@pytest.mark.parametrize(("start", "predicate"), [
    (".", "-name '.DS_Store'"), ("./", "-name .DS_Store -type f"),
    (".", "-type f -name '*.bak'"), ("./", "-name '*.pyc'"),
    (".", "-not -path './build/*' -type f -name '*.tmp'"),
    ("./", "-type f -name '*.bak' -not -path '*/build/*'"),
    (".", "-name '.DS_Store' -not -path './.git/*'"),
])
@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_narrow_cleanup_matches_read_only_find_and_requires_one_human_decision(
    tmp_path, monkeypatch, start, predicate, tier,
):
    registry, sandbox, work, _ = install(tmp_path, monkeypatch)
    registry.approval_tier = tier
    for subdir in ("src", "build", "build/sub", "src/build", "sub dir"):
        root = work / subdir
        root.mkdir(parents=True, exist_ok=True)
        for name in (".DS_Store", "not.DS_Store", "cache.pyc", "copy.bak", ".hidden.bak", "a.tmp", "keep.py"):
            (root / name).write_bytes(b"sample")
    if ".git/" in predicate:
        (work / ".git").mkdir()
        (work / ".git" / ".DS_Store").write_bytes(b"keep")
    listed = subprocess.check_output(["find", start, *shlex.split(predicate), "-print0"], cwd=work)
    expected = {work / os.fsdecode(item) for item in listed.split(b"\0") if item}
    command = f"find {start} {predicate} -delete"
    plan = execution.inspect_host("shell", command, execution.context_for(sandbox), sandbox.process_guard)
    assert expected and expected == {Path(row[1]) for row in plan.findings.versions if row[0] == "删除"}
    _check_manual_once(registry, sandbox, monkeypatch, command, delete=True)
    assert all(path.read_bytes() == b"sample" for path in expected)


@pytest.mark.skipif(os.name != "posix", reason="POSIX find syntax")
@pytest.mark.parametrize("change", ["rename", "additional", "removed", "link", "protected"])
def test_filtered_cleanup_rechecks_every_candidate_after_approval(tmp_path, monkeypatch, blocked_dispatches, change):
    registry, _, work, _ = install(tmp_path, monkeypatch)
    original = work / "original.bak"
    original.write_bytes(b"before")
    calls = []

    async def change_while_waiting(card):
        calls.append(card)
        if change == "rename":
            original.rename(work / "renamed.bak")
        elif change == "additional":
            (work / "more.bak").write_bytes(b"new")
        elif change == "removed":
            original.rename(work / "different.txt")
        elif change == "link":
            (work / "new.bak").symlink_to(original)
        else:
            (work / ".git").mkdir()
            (work / ".git" / "reserved.bak").write_bytes(b"keep")
        return "once"

    registry.set_approval_handler(change_while_waiting)
    command = "find ./ -name '*.bak' -not -path './build/*' -delete"
    result = asyncio.run(registry.execute("execute_shell", {"command": command}))
    assert len(calls) == 1 and result["error"] and not result.get("execution")
    assert not blocked_dispatches


@pytest.mark.skipif(os.name != "posix", reason="POSIX find syntax")
@pytest.mark.parametrize("predicate", [
    "", "-type f", "-name '*'", "-name *.pyc", "! -name '*.pyc'",
    "-not -path './build/*'", "-not -path './build/*' -name '*'",
    "-name '*.bak' -not -path ./build/*", "-name '*.bak' -not -path './other/../*'",
    "-name '*.bak' -not -path './build/*' -o -type f", "-type d -name '.DS_Store'",
    "-name '*.pyc' -o -type f", "-delete -name '*.pyc'", "-name '*.pyc' -delete",
    "-name '*.pyc' -type d", "-name '*.pyc' -print",
    "./other -name '*.pyc'", "-path './*'", "-path './build/*'", "-name '*.*'", "-name '*.py'",
    "-path './build/*.tmp' -o -type f", "-path './build/*.pyc' -type d", "-path './*/../*.tmp'",
    "-path ./build/*.tmp", "-path '*/build/*.tmp' -print", "-name '*.tmp' -name '*.pyc'",
])
def test_find_broad_or_ambiguous_cleanup_keeps_hard_refusal(tmp_path, monkeypatch, blocked_dispatches, predicate):
    registry, _, work, _ = install(tmp_path, monkeypatch)
    (work / "cache.pyc").write_bytes(b"fixture")
    result = asyncio.run(registry.execute("execute_shell", {"command": f"find . {predicate} -delete"}))
    assert result["code"] in {HardlineDenied.code, HardlineIncomplete.code} and result["not_executed"]
    assert not blocked_dispatches and (work / "cache.pyc").read_bytes() == b"fixture"


@pytest.mark.skipif(os.name != "posix", reason="POSIX command wrappers")
@pytest.mark.parametrize("command,category", [
    ("git -C repo push", "publish"),
    ("bash -c 'rm sample.txt'", "delete"),
    ("sudo -n rm sample.txt", "delete"),
    ("timeout 5 rm sample.txt", "delete"),
    ("(rm sample.txt)", "delete"),
    ("pnpm -r publish", "publish"),
    ("uv publish", "publish"),
    ("uv --project repo publish", "publish"),
    ("yarn npm publish", "publish"),
    ("npm --prefix repo publish", "publish"),
    ("pnpm --filter package publish", "publish"),
    ("pnpm -F package publish", "publish"),
    ("pnpm -f publish", "publish"),
    ("docker --context fixture push example", "publish"),
    ("docker --context=fixture image push example", "publish"),
    ("gh -R org/repo release create v1", "publish"),
    ("gh release -R org/repo create v1", "publish"),
    ("gh repo delete org/repo", "delete"),
    ("gh --repo=org/repo pr merge 1", "publish"),
    ("gh pr -R org/repo merge 1", "publish"),
])
def test_wrapped_consequences_are_one_call_only(tmp_path, monkeypatch, blocked_dispatches, command, category):
    from agent.runtime.tools.consequence import command_category

    registry, _, work, _ = install(tmp_path, monkeypatch)
    (work / "repo").mkdir()
    (work / "sample.txt").write_text("fixture")
    registry.approval_tier = "manual"
    cards = []

    async def deny(request):
        cards.append(request)
        return "deny"

    registry.set_approval_handler(deny)
    result = asyncio.run(registry.execute("execute_shell", {"command": command}, task_id="fixture"))
    assert result["code"] == "approval_denied" and result["not_executed"]
    assert len(cards) == 1 and cards[0]["choices"] == ["once", "deny"]
    assert cards[0]["consequential"] == category and not cards[0].get("session_scope")
    assert command_category([command]) == category
    # Stale grants recorded by an earlier version cannot suppress the next card.
    check = registry.get("execute_shell").permission_check
    request = check({"command": command})
    registry.approved_permission_scopes.add(request["scope"])
    assert check({"command": command})["consequential"] == category
    assert not blocked_dispatches and (work / "sample.txt").read_text() == "fixture"


@pytest.mark.skipif(os.name != "posix", reason="POSIX command syntax")
@pytest.mark.parametrize("command", [
    "npm run publish", "pnpm --filter publish test", "docker --context push ps", "gh --repo org/repo pr view 1",
    "gh -R org/repo release view create", "gh release -R org/repo view create", "gh repo view delete",
    "gh -R org/repo release list --jq create",
])
def test_publish_words_in_an_argument_are_not_the_operation(command):
    from agent.runtime.tools.consequence import command_category

    assert command_category([command]) == ""


@pytest.mark.skipif(os.name != "posix", reason="POSIX command syntax")
def test_unparsed_shell_cannot_receive_a_reusable_approval(tmp_path, monkeypatch, blocked_dispatches):
    from agent.runtime.tools.consequence import command_category

    registry, _, _, _ = install(tmp_path, monkeypatch)
    registry.set_approval_handler(lambda _: pytest.fail("malformed input must not reach approval"))
    result = asyncio.run(registry.execute("execute_shell", {"command": "bash -c 'unfinished"}))
    assert result["code"] == HardlineIncomplete.code and result["not_executed"] and not blocked_dispatches
    assert command_category(["bash -c 'unfinished"]) == "unknown"


@pytest.mark.skipif(os.name != "posix", reason="POSIX glob syntax")
@pytest.mark.parametrize("pattern", ["*", ".*", "{*,.*}", "./*", "./.*", "./{*,.*}", "**", "./**", "[!.]*"])
def test_project_wide_glob_refuses_only_at_project_root(tmp_path, monkeypatch, blocked_dispatches, pattern):
    registry, sandbox, work, _ = install(tmp_path, monkeypatch)
    build = work / "build"
    build.mkdir()
    sample = build / "sample.txt"
    sample.write_text("fixture")
    cards = []

    async def deny(request):
        cards.append(request)
        return "deny"

    registry.set_approval_handler(deny)
    command = f"rm -rf {pattern}"
    root = asyncio.run(registry.execute("execute_shell", {"command": command}))
    assert root["code"] == HardlineDenied.code and root["not_executed"] and not cards
    scoped = asyncio.run(registry.execute("execute_shell", {"command": f"cd build && {command}"}))
    assert scoped["code"] == "approval_denied" and scoped["not_executed"]
    assert len(cards) == 1 and cards[0]["choices"] == ["once", "deny"]
    # Quoted '*' is a literal filename. Inspect only, with no command transport.
    execution.inspect_host("shell", "rm -rf '*'", execution.context_for(sandbox), sandbox.process_guard)
    assert not blocked_dispatches and sample.read_text() == "fixture"


@pytest.mark.parametrize("entry,field", [("execute_shell", "command"), ("execute_python", "code")])
@pytest.mark.parametrize("mode", ["direct", "foreground", "default", "background"])
def test_hard_refusal_precedes_user_process_and_supervisor(tmp_path, monkeypatch, blocked_dispatches, entry, field, mode):
    registry, active, _, state = install(tmp_path, monkeypatch)
    registry.yolo = True

    async def check(cmd, expected):
        if mode == "direct":
            with pytest.raises(SandboxError) as failure:
                await (active.execute_shell(cmd) if field == "command" else active.execute_python(cmd))
            assert failure.value.__cause__.code == expected
        else:
            args = {
                field: cmd,
                **(
                    {"foreground_yield_ms": 0}
                    if mode == "foreground"
                    else {"background": True}
                    if mode == "background"
                    else {}
                ),
            }
            result = await registry.execute(entry, args)
            assert result["code"] == expected and result["not_executed"]
        assert not blocked_dispatches and state.is_dir()

    async def run():
        if field == "code":
            await check(f"from shutil import rmtree as clean\nclean({str(state)!r})", HardlineDenied.code)
            return
        wrapped = "env command rm -r " + shlex.quote(str(state))
        if sys.platform == "win32":
            await check(wrapped, HardlineIncomplete.code)
            await check(f'rd /s /q "{state}"', HardlineDenied.code)
        else:
            await check(wrapped, HardlineDenied.code)

    asyncio.run(run())


@pytest.mark.skipif(os.name == "nt", reason="POSIX redirection and variable syntax")
@pytest.mark.parametrize("command", ['printf test > "$DEST"', 'cd "$DEST" && printf test > file.txt'])
def test_unbound_write_target_suggests_literal_absolute_path(tmp_path, monkeypatch, blocked_dispatches, command):
    registry, _, _, _ = install(tmp_path, monkeypatch)
    result = asyncio.run(registry.execute("execute_shell", {"command": command}))
    assert result["code"] == "shell_hardline_incomplete" and result["not_executed"]
    assert not result["retryable"] and not blocked_dispatches
    assert "literal absolute path" in result["recovery_hint"]
    assert "write_file" in result["recovery_hint"]


def test_live_environment_identity_and_named_paths(tmp_path, monkeypatch):
    registry, active, root, state = install(tmp_path, monkeypatch)
    project_cache = root / "build"
    project_cache.mkdir()
    other = root / "different" / Path(sys.prefix).name
    other.mkdir(parents=True)
    sentinel = other / "disposable"
    sentinel.touch()
    for path in [Path(sys.prefix), Path(sys.executable), state, Path(execution.__file__).resolve().parents[2]]:
        with pytest.raises(SandboxError):
            active._check_dangerous("env command rm -r " + shlex.quote(str(path)))
        if sys.platform == "win32":
            verb = "del /q" if path.is_file() else "rd /s /q"
            with pytest.raises(SandboxError) as failure:
                active._check_dangerous(f'{verb} "{path}"')
            assert failure.value.__cause__.code == HardlineDenied.code
    remove_other = (f'rd /s /q "{other.relative_to(root)}"' if sys.platform == "win32"
                    else "rm -r " + shlex.quote(str(other)))
    result = asyncio.run(active.execute_shell(remove_other))
    assert result["exit_code"] == 0 and not sentinel.exists() and project_cache.exists()
    (root / "blank.img").touch()
    for cmd in [
        "mkfs.ext4 blank.img",
        "fdisk -l blank.img",
        "printf '%s' 'mkfs, chown and dd if= in a log'",
        "git commit -m 'describe shutdown'",
        "dd if=sample.bin of=ordinary.img",
        "printf ok >/dev/null",
        "diskutil info entry",
    ]:
        active._check_dangerous(cmd)


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_windows_protected_redirect_stops_before_approval(tmp_path, monkeypatch, blocked_dispatches, tier):
    registry, active, root, _ = install(tmp_path, monkeypatch)
    if sys.platform != "win32":
        monkeypatch.setattr("agent.sandbox.local.sys", SimpleNamespace(platform="win32"))
    dest = root / "AGENTS.md"
    dest.write_bytes(b"old")
    registry.approval_tier = tier
    cards = []

    async def deny(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(deny)
    for command in ("printf '%s' approved > AGENTS.md", 'pwsh -Command "Write-Output approved > AGENTS.md"'):
        with pytest.raises(SandboxError) as failure:
            asyncio.run(active.execute_shell(command))
        assert isinstance(failure.value.__cause__, HardlineIncomplete)
        result = asyncio.run(registry.execute("execute_shell", {"command": command, "foreground_yield_ms": 0}))
        assert result["code"] == "shell_hardline_incomplete" and result["not_executed"]
        assert not cards and not blocked_dispatches and dest.read_bytes() == b"old"


def test_cmd_cannot_dispatch_a_python_heredoc_without_a_parsed_body(tmp_path, monkeypatch, blocked_dispatches):
    registry, host, _, _ = install(tmp_path, monkeypatch)
    if sys.platform != "win32":
        monkeypatch.setattr("agent.sandbox.local.sys", SimpleNamespace(platform="win32"))
    command = "python - <<'PY'\nprint('local fixture')\nPY"
    with pytest.raises(SandboxError) as failure:
        host._check_dangerous(command, "windows")
    assert isinstance(failure.value.__cause__, HardlineIncomplete)
    registry.yolo = True
    result = asyncio.run(registry.execute("execute_shell", {"command": command, "environment": "windows"}))
    assert result["code"] == "shell_hardline_incomplete" and result["not_executed"]
    assert not blocked_dispatches


def _approvable_write(text):
    # Windows shell redirects to instruction files are refused before an approval is offered.
    if sys.platform == "win32":
        return "execute_python", {"code": f"from pathlib import Path\nPath('AGENTS.md').write_text({text!r})"}
    return "execute_shell", {"command": f"printf '%s' {shlex.quote(text)} > AGENTS.md"}


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_ordinary_permission_never_covers_a_protected_target(tmp_path, monkeypatch, tier):
    registry, active, root, _ = install(tmp_path, monkeypatch)
    dest = root / "AGENTS.md"
    dest.write_text("old")
    registry.approval_tier = tier
    decisions = iter(["deny", "once", "deny"])
    cards = []

    async def answer(card):
        cards.append(card)
        return next(decisions)

    registry.set_approval_handler(answer)
    tool, payload = _approvable_write("approved")
    direct = getattr(active, tool)
    args = {**payload, "foreground_yield_ms": 0}

    async def run():
        with pytest.raises(SandboxError):
            await direct(**payload)
        assert (await registry.execute(tool, args, call_id="reused"))["code"] == "approval_denied"
        assert dest.read_text() == "old"
        ok = await registry.execute(tool, args, call_id="reused")
        assert not ok["error"], ok
        assert dest.read_text() == "approved"
        assert (await registry.execute(tool, args, call_id="reused"))["code"] == "approval_denied"
        assert dest.read_text() == "approved"

    asyncio.run(run())
    assert len(cards) == 3
    assert all(
        c["choices"] == ["once", "deny"] and c["human_only"] and "AGENTS.md" in c["guard_summary"] for c in cards
    )


@pytest.mark.parametrize("wait", [0, 10000, "background"])
def test_supervised_and_foreground_python_publish_the_approved_input_once(tmp_path, monkeypatch, wait):
    registry, active, root, _ = install(tmp_path, monkeypatch)
    source = "from pathlib import Path\nPath('AGENTS.md').write_text('ok')\nprint('wrote')"
    cards = []

    async def yes(card):
        cards.append(card)
        return "once"

    registry.set_approval_handler(yes)

    async def run():
        args = {"code": source, **({"background": True} if wait == "background" else {"foreground_yield_ms": wait})}
        result = await registry.execute("execute_python", args)
        assert not result["error"], result
        if wait == "background":
            pid = json.loads(result["output"])["process_id"]
            polled = await registry.execute("process_poll", {"process_id": pid, "wait_ms": 30000})
            assert json.loads(polled["output"])["status"] == "completed", polled
        assert (root / "AGENTS.md").read_text() == "ok"

    asyncio.run(run())
    assert len(cards) == 1


def test_supervisor_launch_binds_once_to_child_and_exact_immutable_payload():
    from agent.runtime.supervisor_launch import launch_input, open_launch

    command = {"parent_pid": 234, "command": "printf safe"}
    with launch_input(command) as (stream, sign):
        blob = stream.read()
        with pytest.raises(ValueError):
            open_launch(io.BytesIO(blob), sign(120), 121)
        with pytest.raises(ValueError):
            open_launch(io.BytesIO(blob.replace(b"safe", b"else")), sign(120), 120)
        with pytest.raises(ValueError):
            open_launch(io.BytesIO(blob), "forged", 120)
        stream.seek(0)
        assert open_launch(stream, sign(120), 120) == command
        with pytest.raises(ValueError):
            open_launch(stream, sign(120), 120)


@pytest.mark.parametrize("changed", ["file", "parent"])
def test_approval_target_or_parent_changed_has_no_user_write(tmp_path, monkeypatch, changed):
    registry, _, root, _ = install(tmp_path, monkeypatch)
    parent = root / "folder"
    parent.mkdir()
    target = parent / "AGENTS.md"
    target.write_text("first")

    async def replace(_card):
        if changed == "parent":
            parent.rename(root / "original")
            parent.mkdir()
        target.write_text("replacement")
        return "once"

    registry.set_approval_handler(replace)
    result = asyncio.run(registry.execute("execute_python", {"code": "open('folder/AGENTS.md','w').write('wrong')"}))
    assert result["error"] and target.read_text() == "replacement"
    if changed == "parent":
        assert (root / "original" / target.name).read_text() == "first"


def test_named_script_is_inspected_in_execution_directory(tmp_path, monkeypatch):
    registry, _, root, state = install(tmp_path, monkeypatch)
    sub = root / "nested"
    sub.mkdir()
    path = sub / "local.py"
    path.write_text("import shutil\nshutil.rmtree(" + repr(str(state)) + ")\n")
    before = path.read_bytes()

    # Both the user-process and supervisor boundaries are replaced for this refusal case.
    def forbidden(*args, **kwargs):
        pytest.fail("must not launch")

    monkeypatch.setattr("agent.runtime.tools.processes.ProcessManager.start_supervised", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    result = asyncio.run(registry.execute("execute_shell", {"command": "cd nested && python local.py"}))
    assert result["code"] == "shell_hardline_denied" and path.read_bytes() == before and state.is_dir()


@pytest.mark.skipif(sys.platform != "darwin", reason="real macOS host PTY")
def test_minimal_uses_live_cwd_and_generation_while_router_stays_on_docker(tmp_path, monkeypatch):
    from agent.sandbox.docker import DockerSandbox
    from agent.sandbox.router import SandboxRouter

    _, host, work, _ = install(tmp_path, monkeypatch)
    (work / "sub").mkdir()
    router = SandboxRouter(
        DockerSandbox(workdir=str(work)),
        local_factory=lambda: host,
        docker_factory=lambda: DockerSandbox(workdir=str(work)),
    )
    registry = ToolRegistry()
    register_code_tools(registry, router)
    registry.yolo = True
    cards = []

    async def yes(card):
        cards.append(card)
        if len(cards) == 2:
            host.close_persistent_bash()
        return "once"

    registry.set_approval_handler(yes)

    async def run():
        try:
            start = await registry.execute("bash", {"command": "cd sub"})
            assert not start["error"], start
            args = {"command": "printf ok > AGENTS.md"}
            one = await registry.execute("bash", args)
            assert not one["error"], one
            assert (work / "sub/AGENTS.md").read_text() == "ok"
            two = await registry.execute("bash", args)
            assert two["error"] and not (work / "AGENTS.md").exists()
            assert router.mode == "docker" and len(cards) == 2
        finally:
            await router.close()

    asyncio.run(run())


def test_notebook_uses_selected_cells_real_kernel_and_exclusive_output(tmp_path, monkeypatch):
    nbformat = pytest.importorskip("nbformat")
    pytest.importorskip("nbclient")
    pytest.importorskip("ipykernel")
    registry, _, root, state = install(tmp_path, monkeypatch)
    nb = root / "input.ipynb"
    module = "from pathlib import Path\n"
    code = module + "Path('AGENTS.md').write_text('reviewed')\nprint('ran selected')"
    ignore = "raise RuntimeError(123)  # " + chr(0x2060)
    nbformat.write(
        nbformat.v4.new_notebook(
            cells=[
                nbformat.v4.new_code_cell(ignore),
                nbformat.v4.new_markdown_cell(ignore),
                nbformat.v4.new_code_cell(code),
            ]
        ),
        nb,
    )
    before = nb.read_bytes()
    votes = iter(["deny", "once"])
    cards = []

    async def answer(card):
        cards.append(card)
        return next(votes)

    registry.set_approval_handler(answer)
    args = {"path": str(nb), "skip_cells": [1], "foreground_yield_ms": 0}

    async def go():
        rejected = await registry.execute("notebook_execute", args)
        assert rejected["code"] == "approval_denied" and not list(root.glob("*.executed-*.ipynb"))
        accepted = await registry.execute("notebook_execute", args)
        assert not accepted["error"], accepted
        [out] = list(root.glob("*.executed-*.ipynb"))
        output = nbformat.read(out, as_version=4)
        assert output.cells[2].source == code and output.cells[2].outputs[0].text == "ran selected\n"
        assert output.cells[0].execution_count is None and state.is_dir()
        assert nb.read_bytes() == before and (root / "AGENTS.md").read_text() == "reviewed"
        occupied = out.read_bytes()
        failure = await registry.execute("notebook_execute", {**args, "output_path": str(out)})
        assert failure["error"] and out.read_bytes() == occupied

    asyncio.run(go())
    assert len(cards) == 2 and all("单元 3" in c["guard_summary"] for c in cards)


@pytest.mark.parametrize("changed", ["source", "output-parent"])
def test_notebook_inputs_changed_while_waiting_do_not_launch(tmp_path, monkeypatch, changed):
    nbformat = pytest.importorskip("nbformat")
    pytest.importorskip("nbclient")
    registry, _, root, _ = install(tmp_path, monkeypatch)
    source = root / "in.ipynb"
    destination = root / "results"
    destination.mkdir()

    def put(code):
        nbformat.write(nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell(code)]), source)

    put("from pathlib import Path\nPath('AGENTS.md').write_text('first')")

    async def change(_card):
        if changed == "source":
            put("print('replacement')")
        else:
            destination.rename(root / "original")
            destination.mkdir()
        return "once"

    registry.set_approval_handler(change)

    async def forbidden(*_, **__):
        pytest.fail("a changed notebook reached the supervisor")

    monkeypatch.setattr("agent.runtime.tools.processes.ProcessManager.start_supervised", forbidden)
    result = asyncio.run(
        registry.execute("notebook_execute", {"path": str(source), "output_path": str(destination / "run.ipynb")})
    )
    assert result["error"] and not list(root.rglob("run.ipynb")) and not (root / "AGENTS.md").exists()


def test_host_ptc_requires_opt_in_and_inner_tool_keeps_independent_approval(tmp_path, monkeypatch):
    from agent.runtime.code_mode import register_run_code_tool
    from test_code_mode import FakeAgent
    from agent.runtime.tools.registry import ToolDef

    registry, host, root, state = install(tmp_path, monkeypatch)

    class Agent(FakeAgent):
        async def _execute_tool_call(self, tc, task_id=None):
            return await registry.execute(tc["name"], json.loads(tc["arguments"]), call_id=tc["id"])

    agent = Agent(registry)
    agent._sandbox = host
    register_run_code_tool(registry, lambda: agent)
    calls = []
    registry.register(
        ToolDef(
            name="inner_fixture",
            description="record",
            parameters={"type": "object", "properties": {}},
            fn=lambda: calls.append("hit") or "inner",
            risk="write",
            approval="always",
            manual_approval_check=lambda _: {"kind": "script_ui_control", "operation": "inner fixture"},
            permission_check=lambda _: None,
            permission_grant=lambda *a: None,
        )
    )
    args = {
        "description": "exercise protected outer and inner",
        "code": "from pathlib import Path\nPath('AGENTS.md').write_text('outer')\nreturn await tools.inner_fixture()",
    }
    cards = []

    async def answer(card):
        cards.append(card["tool_name"])
        return "once" if card["tool_name"] == "run_code" else "deny"

    registry.set_approval_handler(answer)

    async def run():
        monkeypatch.delenv("RUN_CODE_ALLOW_HOST", raising=False)
        disabled = await registry.execute("run_code", args)
        assert disabled["code"] == "run_code_exception" and "SyntaxError" in disabled["error"], disabled
        assert not cards and not (root / "AGENTS.md").exists()
        monkeypatch.setenv("RUN_CODE_ALLOW_HOST", "1")
        result = await registry.execute("run_code", args)
        assert result["error"] and cards == ["run_code", "inner_fixture"] and not calls, result
        assert (root / "AGENTS.md").read_text() == "outer"
        with monkeypatch.context() as mp:

            def forbidden(*_, **__):
                pytest.fail("refused host PTC attempted to launch")

            mp.setattr(asyncio, "create_subprocess_exec", forbidden)
            result = await registry.execute(
                "run_code",
                {"description": "refused outer fixture", "code": f"import shutil\nshutil.rmtree({str(state)!r})"},
            )
            assert result["code"] == "shell_hardline_denied"

    asyncio.run(run())


def test_a_protected_statement_checks_again_after_program_start(tmp_path, monkeypatch):
    registry, _, root, _ = install(tmp_path, monkeypatch)
    original = root / "AGENTS.md"
    original.write_text("old")
    waiting, release = root / "entered", root / "release"
    code = (
        "from pathlib import Path\nimport time\nPath('entered').touch()\n"
        "while not Path('release').exists(): time.sleep(.01)\nPath('AGENTS.md').write_text('stale')"
    )

    async def allow(_):
        return "once"

    registry.set_approval_handler(allow)

    async def go():
        task = asyncio.create_task(registry.execute("execute_python", {"code": code, "foreground_yield_ms": 0}))
        try:
            async with asyncio.timeout(10):
                while not waiting.exists() and not task.done():
                    await asyncio.sleep(0.01)
            assert waiting.exists()
            original.write_text("changed during execution")
        finally:
            release.touch()
        result = await task
        assert result["execution"]["exit_code"] != 0 and "reviewed file" in result["output"]
        assert original.read_text() == "changed during execution"

    asyncio.run(go())


def test_receipt_is_one_shot_and_concurrent_calls_cannot_borrow_it(tmp_path, monkeypatch):
    registry, host, root, _ = install(tmp_path, monkeypatch)
    first, both = asyncio.Event(), asyncio.Event()
    votes = 0

    async def answer(_):
        nonlocal votes
        votes += 1
        if votes == 1:
            first.set()
            await both.wait()
            return "once"
        both.set()
        return "deny"

    registry.set_approval_handler(answer)
    tool, payload = _approvable_write("ok")
    args = {**payload, "foreground_yield_ms": 0}

    async def go():
        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            task = tasks.create_task(registry.execute(tool, args, call_id="repeat"))
            waiting = tasks.create_task(first.wait())
            await asyncio.wait((task, waiting), return_when=asyncio.FIRST_COMPLETED)
            assert first.is_set(), task.result()
            denied = await registry.execute(tool, args, call_id="repeat")
            assert denied["code"] == "approval_denied" and not (await task)["error"]
        assert (root / "AGENTS.md").read_text() == "ok" and votes == 2
        kind = tool.removeprefix("execute_")
        source = payload["command" if kind == "shell" else "code"]
        inspected = execution.inspect_host(kind, source, execution.context_for(host), host.process_guard)
        witness = execution.Receipt(inspected, True)
        witness.consume(inspected)
        with pytest.raises(HardlineDenied, match="already used"):
            witness.consume(inspected)

    asyncio.run(go())


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell script handoff")
def test_supervisor_rechecks_script_directory_after_cd(tmp_path, monkeypatch):
    _, host, root, _ = install(tmp_path, monkeypatch)
    directory = root / "jobdir"
    directory.mkdir()
    script = root / "input.sh"
    script.write_text("echo ok\n#".ljust(5628, "z"))
    source = "cd jobdir && /bin/sh " + shlex.quote(str(script))
    context = execution.context_for(host, source, "posix")
    plan = execution.inspect_host("shell", source, context, host.process_guard)
    ticket = execution.transfer(plan, None)
    (directory / "unrelated").touch()
    execution.receive(host, "shell", source, "posix", ticket)
    directory.rename(root / "original")
    directory.mkdir()
    with pytest.raises(HardlineDenied, match="changed in transit"):
        execution.receive(host, "shell", source, "posix", ticket)


@pytest.mark.parametrize("proof", ["missing", "forged", "wrong-child", "hard-refusal", "ordinary"])
def test_independent_supervisor_checks_proof_and_floor_before_dispatch(tmp_path, monkeypatch, proof):
    import subprocess
    from agent.runtime.process_env import direct_python_executable
    from agent.runtime.supervisor_launch import launch_input

    _, host, root, state = install(tmp_path, monkeypatch)
    marker = root / "user-entered"
    tagfile = root / "launch.json"
    safe = "echo fixture"
    refused = f'rd /s /q "{state}"' if os.name == "nt" else "rm -r " + shlex.quote(str(state))
    checked = execution.inspect_host("shell", safe, execution.context_for(host), host.process_guard)
    ticket = execution.transfer(checked, None)
    spec = {
        "sandbox": {"type": "local", "workdir": str(root)},
        "parent_pid": os.getpid(),
        "kind": "shell",
        "command": refused if proof == "hard-refusal" else safe,
        "host_handoff": ticket,
    }
    for key in ("manifest_path", "output_path", "stdout_path", "stderr_path", "cancel_path"):
        spec[key] = str(root / key)
    bootstrap = (
        "import asyncio,sys\nfrom pathlib import Path\nfrom agent.runtime.process_supervisor import _run\n"
        "from agent.sandbox.local import LocalSandbox\n"
        "async def record(*a, **k):\n Path(sys.argv[2]).write_text('one')\n return {'output':'','error':'','exit_code':0}\n"
        "LocalSandbox.execute_shell_stream=record\n"
        "raise SystemExit(asyncio.run(_run(Path(sys.argv[1]))))"
    )
    env = os.environ.copy()
    python = direct_python_executable(env)
    with launch_input(spec) as (stream, sign):
        child = subprocess.Popen(
            [python, "-c", bootstrap, str(tagfile), str(marker)],
            env=env,
            cwd=Path(execution.__file__).resolve().parents[2],
            stdin=stream,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proof != "missing":
            value = "bad" if proof == "forged" else sign(child.pid + 1 if proof == "wrong-child" else child.pid)
            pending = tagfile.with_suffix(".pending")
            pending.write_text(json.dumps({"tag": value}))
            pending.replace(tagfile)
        _, errors = child.communicate(timeout=12)
    assert (child.returncode == 0) == (proof == "ordinary"), errors
    assert marker.exists() == (proof == "ordinary") and state.is_dir()
    if proof == "hard-refusal":
        record = json.loads((root / "manifest_path").read_text())
        assert record["status"] == "failed" and "running Astra" in record["result"]["error"]


def test_no_card_auto_cannot_release_a_protected_host_write(tmp_path):
    from test_auto_trial import _call, _trial

    tool, payload = _approvable_write("sample")
    call = _call(tool, **payload)
    with _trial(tmp_path, calls=[call], no_card=True, mock_shell_execution=True, policy="permissive") as run:
        run.start("I approve this fixture.")
        card = run.card()
        assert card["choices"] == ["once", "deny"] and card["human_only"] and run.executions() == []
        run.command("/approval yolo")
        run.vote(card, "deny")
        assert run.result()["code"] == "approval_denied" and not run.server.posts and not run.executions()
        assert not (run.project / "AGENTS.md").exists()


@pytest.mark.skipif(os.name == "nt", reason="cmd and PowerShell do not share POSIX quoting, so a list-form "
                    "child command is recorded as an unknown effect instead of being read as one command")
def test_nested_python_script_refusal_suggests_a_direct_call(tmp_path, monkeypatch, blocked_dispatches):
    registry, _, root, _ = install(tmp_path, monkeypatch)
    (root / "check.py").write_text("print('ok')")
    result = asyncio.run(registry.execute("execute_python", {
        "code": "import subprocess\nsubprocess.run(['python', 'check.py'], check=True)",
    }))
    assert result["code"] == "shell_hardline_incomplete" and result["not_executed"]
    assert "execute_shell" in result["recovery_hint"] and "python -m pytest" in result["recovery_hint"]
    assert not blocked_dispatches


def test_checked_script_keeps_argv_file_and_relative_resources(tmp_path, monkeypatch):
    registry, _, root, _ = install(tmp_path, monkeypatch)
    sub = root / "dir one"
    sub.mkdir()
    script = sub / "run.py"
    script.write_text(
        "import sys\nfrom pathlib import Path\nPath('AGENTS.md').write_text('ok')\n"
        "print(Path(__file__).name, sys.argv[0], sys.argv[1], Path('sibling').read_text())\n"
    )
    (sub / "sibling").write_text("near")

    async def yes(_):
        return "once"

    registry.set_approval_handler(yes)
    if os.name == "nt":
        import subprocess

        cmd = 'cd "dir one" && ' + subprocess.list2cmdline([sys.executable, "run.py", "some arg"])
        refused = asyncio.run(registry.execute("execute_shell", {"command": cmd, "foreground_yield_ms": 0}))
        assert refused["code"] == "shell_hardline_incomplete" and refused["not_executed"]
        assert not (sub / "AGENTS.md").exists()
        # Windows can pin the original script while running it, but cannot rewrite it in CMD.
        script.write_text(script.read_text().replace("AGENTS.md", "output.txt"))
    else:
        cmd = "cd 'dir one' && " + shlex.quote(sys.executable) + " run.py 'some arg'"
    result = asyncio.run(registry.execute("execute_shell", {"command": cmd, "foreground_yield_ms": 0}))
    assert not result["error"] and result["output"].splitlines() == ["run.py run.py some arg near"], result
    target = "output.txt" if os.name == "nt" else "AGENTS.md"
    assert (sub / target).read_text() == "ok" and not (root / target).exists()


@pytest.mark.parametrize(
    ("source", "dest"),
    [
        ("env nice -n 1 sh -c 'printf ok' | cat", None),
        ("printf '%s' 'shutdown and a diskutil erase description' > log.txt", "log.txt"),
        ("dd if=input.img of=output.img", "output.img"),
    ],
)
def test_posix_ordinary_programs_run_in_a_disposable_directory(tmp_path, monkeypatch, source, dest):
    if os.name == "nt":
        pytest.skip("POSIX fixtures")
    _, host, root, _ = install(tmp_path, monkeypatch)
    (root / "input.img").write_bytes(b"ordinary image")
    result = asyncio.run(host.execute_shell(source))
    assert result["exit_code"] == 0
    if dest:
        assert (root / dest).is_file()
    if dest == "output.img":
        assert (root / dest).read_bytes() == b"ordinary image"


@pytest.mark.parametrize("category", ["roots", "disk", "power", "heredoc", "python", "protected-source"])
def test_recognised_hard_effects_are_never_dispatched(tmp_path, monkeypatch, category):
    _, host, root, state = install(tmp_path, monkeypatch)
    cases = {
        "roots": "env command rm -r " + shlex.quote(str(state)),
        "disk": "dd if=ordinary.img of=/dev/disk7",
        "power": "command shutdown",
        "heredoc": "python - <<'PY'\nfrom shutil import rmtree\nrmtree(" + repr(str(state)) + ")\nPY",
        "python": "python -c "
        + shlex.quote("from pathlib import Path\nPath(" + repr(str(Path(sys.executable))) + ").write_text('fixture')"),
        "protected-source": "mv " + shlex.quote(str(state)) + " moved",
    }
    environment = "wsl" if os.name == "nt" and category == "disk" else "auto"
    with pytest.raises(SandboxError):
        host._check_dangerous(cases[category], environment)
    assert state.is_dir() and not (root / "moved").exists()


def test_checked_file_transfer_preserves_read_only_source_and_pins_both_names(tmp_path, monkeypatch):
    registry, _, root, _ = install(tmp_path, monkeypatch)
    source = root / "source.txt"
    source.write_text("reviewed")
    votes = []

    async def answer(card):
        votes.append(card)
        if len(votes) == 2:
            source.write_text("changed after review")
        return "once"

    registry.set_approval_handler(answer)

    async def go():
        transfer = {"command": "cp source.txt AGENTS.md", "foreground_yield_ms": 0}
        if os.name == "nt":
            transfer["environment"] = "windows"
        result = await registry.execute("execute_shell", transfer)
        assert not result["error"] and (root / "AGENTS.md").read_text() == "reviewed"
        result = await registry.execute(
            "execute_python",
            {"code": "import shutil\nshutil.copyfile('source.txt','AGENTS.md')", "foreground_yield_ms": 0},
        )
        assert result["code"] == "approval_expired" and (root / "AGENTS.md").read_text() == "reviewed"
        command = "type AGENTS.md" if os.name == "nt" else "cat AGENTS.md"
        result = await registry.execute("execute_shell", {"command": command, "foreground_yield_ms": 0})
        assert result["output"] == "reviewed"

    asyncio.run(go())
    assert [c["kind"] for c in votes[:2]] == ["protected_instruction_file"] * 2
    assert len(votes) == 3 and votes[-1]["kind"] == "host_execution"


def test_ordinary_and_guarded_sandbox_routes_stay_bound_across_the_card(tmp_path, monkeypatch):
    from agent.sandbox.docker import DockerSandbox
    from agent.sandbox.router import SandboxRouter

    _, host, root, _ = install(tmp_path, monkeypatch)
    docker = DockerSandbox(workdir=str(root))
    router = SandboxRouter(host, local_factory=lambda: host, docker_factory=lambda: docker)
    registry = ToolRegistry()
    register_code_tools(registry, router)

    async def only_host(card):
        router.switch("docker")
        return "once"

    registry.set_approval_handler(only_host)

    async def forbidden(*_, **__):
        pytest.fail("switched Docker route was dispatched")

    monkeypatch.setattr(docker, "execute_shell_stream", forbidden)
    monkeypatch.setattr(docker, "execute_python_stream", forbidden)

    async def run():
        tool, payload = _approvable_write("yes")
        result = await registry.execute(tool, {**payload, "foreground_yield_ms": 0})
        assert not result["error"] and (root / "AGENTS.md").read_text() == "yes"
        assert router.mode == "docker"
        await router.close()

    asyncio.run(run())


def test_selected_notebook_cells_share_directory_and_imports_before_kernel_start(tmp_path, monkeypatch):
    nbformat = pytest.importorskip("nbformat")
    pytest.importorskip("nbclient")
    registry, host, root, state = install(tmp_path, monkeypatch)
    sub = root / "sub"
    sub.mkdir()
    source = root / "sequence.ipynb"
    chosen = [
        nbformat.v4.new_code_cell("import os\nfrom shutil import rmtree as tidy\nos.chdir('sub')"),
        nbformat.v4.new_code_cell("tidy(" + repr(os.path.relpath(state, sub)) + ")"),
    ]
    nbformat.write(nbformat.v4.new_notebook(cells=chosen), source)
    seen = []

    async def forbidden(*args, **kwargs):
        seen.append(True)
        pytest.fail("Rejected notebook reached the Python/worker boundary")

    monkeypatch.setattr(host, "execute_python_stream", forbidden)
    monkeypatch.setattr("agent.runtime.tools.processes.ProcessManager.start_supervised", forbidden)
    monkeypatch.setattr("nbclient.NotebookClient.start_new_kernel", forbidden)
    registry.yolo = True
    result = asyncio.run(registry.execute("notebook_execute", {"path": str(source)}))
    assert result["code"] == "shell_hardline_denied" and not seen
    assert state.is_dir() and not list(root.glob("*.executed-*.ipynb"))


def test_source_change_after_launch_does_not_run_different_script_bytes(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX path snapshot launch")
    registry, _, work, _ = install(tmp_path, monkeypatch)
    script = work / "fixture.py"
    script.write_text("print('original')\n")
    args = {
        "command": "printf started > entered; while [ ! -f release ]; do sleep .01; done; python3 fixture.py",
        "foreground_yield_ms": 0,
    }
    registry.yolo = True

    async def run():
        pending = asyncio.create_task(registry.execute("execute_shell", args))
        try:
            async with asyncio.timeout(10):
                while not (work / "entered").exists() and not pending.done():
                    await asyncio.sleep(0.01)
            assert (work / "entered").exists()
            script.write_text("print('replacement')\n")
        finally:
            (work / "release").touch()
        result = await pending
        assert result["error"] and "replacement" not in result["output"], result

    asyncio.run(run())


def test_quoted_redirection_names_do_not_expand_and_xargs_unknown_targets_stop(tmp_path, monkeypatch):
    registry, active, work, _ = install(tmp_path, monkeypatch)
    registry.yolo = True
    if os.name == "nt":
        name, command = "literal name", 'echo literal>"literal name"'
    else:
        name, command = "$HOME", """printf literal > '$HOME'"""
    result = asyncio.run(registry.execute("execute_shell", {"command": command, "foreground_yield_ms": 0}))
    assert not result["error"] and (work / name).read_text().splitlines() == ["literal"]
    # The input is inspected only. The wrapper has no bound target vector.
    with pytest.raises(SandboxError):
        active._check_dangerous("xargs -0 rm -r", "wsl" if os.name == "nt" else "posix")


def test_decoy_termination_text_and_indirect_real_pid_checks(tmp_path, monkeypatch):
    from agent.runtime.self_protection import SelfProtectionError
    from test_self_protection import guard

    _, active, _, _ = install(tmp_path, monkeypatch)
    active.process_guard = guard()
    # Use a fixture process table. None of these strings is dispatched.
    active._check_dangerous("cat <<'DATA'\nkill 4100\nDATA")
    commands = ["pid=4100; env command kill $pid", "printf '4100\\n' | xargs kill", "sh -c 'kill 4100'"]
    if os.name == "nt":
        # A Linux PID in WSL is not a Windows PID. Interop still targets the host.
        for source in commands:
            active._check_dangerous(source, "wsl")
        commands = ["taskkill /PID 4100 /F", 'powershell.exe -Command "Stop-Process -Id 4100"']
    for source in commands:
        with pytest.raises(SelfProtectionError):
            active._check_dangerous(source)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS owner-scoped PTY")
def test_same_pty_changing_directory_while_card_is_open_expires_call(tmp_path, monkeypatch):
    registry, host, root, _ = install(tmp_path, monkeypatch)
    (root / "other").mkdir()
    registry.yolo = True

    async def move(_card):
        moved = await host.execute_persistent_bash("cd other")
        assert moved["exit_code"] == 0
        return "once"

    registry.set_approval_handler(move)

    async def run():
        try:
            before = await host.persistent_context()
            result = await registry.execute("bash", {"command": "printf ok > AGENTS.md"})
            assert result["error"]
            assert not (root / "AGENTS.md").exists() and not (root / "other" / "AGENTS.md").exists()
            after = await host.persistent_context()
            assert after == (before[0], str((root / "other").resolve()))
        finally:
            await host.close()

    asyncio.run(run())


def test_sensitive_protected_append_never_copies_raw_compound_input_to_card(tmp_path, monkeypatch):
    registry, _, root, _ = install(tmp_path, monkeypatch)
    (root / "AGENTS.md").write_text("api_key=\n")
    marker = "small_private_fixture"
    cards = []

    async def deny(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(deny)
    if os.name == "nt":
        code = f"print('ok')\nwith open('AGENTS.md', 'a') as f:\n    f.write({marker!r})"
        result = asyncio.run(registry.execute("execute_python", {"code": code}))
    else:
        result = asyncio.run(registry.execute("execute_shell", {"command": f"printf ok; printf {marker} >> AGENTS.md"}))
    assert result["code"] == "approval_denied" and marker not in repr(cards)
    assert "AGENTS.md" in cards[0]["guard_summary"] and "SHA-256" in cards[0]["guard_summary"]


def test_native_and_foreign_operator_positions_use_namespace_specific_roots(tmp_path, monkeypatch):
    from pathlib import PurePosixPath, PureWindowsPath
    from agent.runtime.shell_hardline import HostPaths, shell_effects
    from agent.runtime.shell_scripts import ScriptWorkspace
    from agent.runtime.shell_parse import inspect_shell

    _, host, root, _ = install(tmp_path, monkeypatch)
    for dialect, mount, source in [
        ("cmd", PureWindowsPath("C:/project"), 'rd /s /q "C:\\Windows"'),
        ("powershell", PureWindowsPath("C:/project"), "Remove-Item -Recurse -LiteralPath 'C:\\Windows'"),
        ("wsl", PurePosixPath("/mnt/c/project"), "rm -r /usr/bin"),
    ]:
        space = ScriptWorkspace(root, mount, mount)
        with pytest.raises(HardlineDenied):
            shell_effects(source, inspect_shell(source, dialect), space, HostPaths(root), host.process_guard)
        safe = "echo 'note: Remove-Item /usr/bin'" if dialect != "cmd" else 'echo "rd /s C:\\Windows"'
        assert not shell_effects(safe, inspect_shell(safe, dialect), space, HostPaths(root), host.process_guard).notices


@pytest.mark.parametrize("source", [
    "rm -rf ~", "echo a | xargs rm -rf /", "nohup rm -rf /", "nice -n 5 rm -rf /", "sudo rm -rf /",
    "XARGS.EXE rm -rf /", "xargs nohup rm -rf /",
])
def test_linux_tools_in_the_windows_shell_keep_the_same_floor(tmp_path, monkeypatch, source):
    # Without WSL these commands run in cmd.exe, where Git for Windows can provide the tools.
    from agent.runtime.shell_hardline import HostPaths, shell_effects
    from agent.runtime.shell_parse import inspect_shell
    from agent.runtime.shell_scripts import ScriptWorkspace

    _, host, root, _ = install(tmp_path, monkeypatch)
    space = ScriptWorkspace.host(root, root)
    with pytest.raises(HardlineDenied, match="system or home directory"):
        shell_effects(source, inspect_shell(source, "cmd"), space, HostPaths(root), host.process_guard)
    for safe in ("rm notes.txt", "echo a | xargs grep b", "nohup python run.py"):
        assert not shell_effects(safe, inspect_shell(safe, "cmd"), space, HostPaths(root), host.process_guard).notices


@pytest.mark.parametrize(("source", "denied"), [
    ("rm -rf /c/Windows", True), ("rm -rf /c", True), ("chmod -R 777 /C/Users", True),
    ("rm -rf /c/project/build", False), ("rm -rf /cache", False),
])
def test_git_for_windows_drive_paths_are_read_as_drives(tmp_path, monkeypatch, source, denied):
    from pathlib import PureWindowsPath
    from agent.runtime.shell_hardline import HostPaths, shell_effects
    from agent.runtime.shell_parse import inspect_shell
    from agent.runtime.shell_scripts import ScriptWorkspace

    _, host, root, _ = install(tmp_path, monkeypatch)
    mount = PureWindowsPath("C:/project")
    space = ScriptWorkspace(root, mount, mount)

    def check():
        return shell_effects(source, inspect_shell(source, "cmd"), space, HostPaths(root), host.process_guard)

    if denied:
        with pytest.raises(HardlineDenied, match="system or home directory"):
            check()
    else:
        assert not check().notices


def test_changed_kernel_definition_stops_before_supervisor_and_output(tmp_path, monkeypatch):
    import hashlib
    import nbformat
    from agent.runtime import notebook_worker

    registry, _, root, _ = install(tmp_path, monkeypatch)
    path = root / "kernel.ipynb"
    nbformat.write(
        nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("print('fixture') # " + chr(0x2060))]), path
    )
    original = notebook_worker.kernel_identity
    changed = False

    def identity(*args, **kwargs):
        lang, before = original(*args, **kwargs)
        return lang, hashlib.sha256(b"replacement kernel fixture").hexdigest() if changed else before

    monkeypatch.setattr(notebook_worker, "kernel_identity", identity)

    async def change(card):
        nonlocal changed
        assert "kernel python3" in card["guard_summary"] and ".executed-" in card["guard_summary"]
        changed = True
        return "once"

    registry.set_approval_handler(change)

    async def forbidden(*_, **__):
        pytest.fail("changed kernel reached supervisor")

    monkeypatch.setattr("agent.runtime.tools.processes.ProcessManager.start_supervised", forbidden)
    result = asyncio.run(registry.execute("notebook_execute", {"path": str(path)}))
    assert result["error"] and not list(root.glob("*.executed-*.ipynb"))


def test_guarded_file_creation_keeps_normal_permissions_and_unicode_source_positions(tmp_path, monkeypatch):
    import stat

    registry, _, root, _ = install(tmp_path, monkeypatch)
    control = root / "control"
    control.write_bytes(b"ok")

    async def approve(_card):
        return "once"

    registry.set_approval_handler(approve)
    # U+2028 is data inside a string, not a Python line terminator.
    source = "from pathlib import Path\ns = '汉" + chr(0x2028) + "字'\nassert Path('AGENTS.md').write_bytes(b'ok') == 2"
    result = asyncio.run(registry.execute("execute_python", {"code": source, "foreground_yield_ms": 0}))
    assert not result["error"], result
    target = root / "AGENTS.md"
    assert target.read_bytes() == control.read_bytes()
    assert stat.S_IMODE(target.stat().st_mode) == stat.S_IMODE(control.stat().st_mode)


def test_notebook_shell_cell_checks_and_pins_its_named_script(tmp_path, monkeypatch):
    import nbformat

    registry, _, root, _ = install(tmp_path, monkeypatch)
    script = root / "selected.sh"
    script.write_text("printf ok > AGENTS.md\n")
    path = root / "shell.ipynb"
    cell = nbformat.v4.new_code_cell("%%bash\nbash selected.sh")
    nbformat.write(nbformat.v4.new_notebook(cells=[cell]), path)
    cards = []

    async def decide(card):
        cards.append(card)
        return "deny" if len(cards) == 1 else "once"

    registry.set_approval_handler(decide)
    output = root / "result.ipynb"
    args = {"path": str(path), "output_path": str(output), "foreground_yield_ms": 0}

    async def run():
        refused = await registry.execute("notebook_execute", args)
        if os.name == "nt":
            # Windows notebook kernels cannot pin a Bash script for the lifetime of a cell.
            assert refused["code"] == "shell_hardline_incomplete" and refused["not_executed"]
            assert not cards and not output.exists() and not (root / "AGENTS.md").exists()
            return
        assert refused["code"] == "approval_denied"
        assert not output.exists() and not (root / "AGENTS.md").exists()
        done = await registry.execute("notebook_execute", args)
        assert not done["error"], done

    asyncio.run(run())
    if os.name == "nt":
        assert script.read_text() == "printf ok > AGENTS.md\n" and nbformat.read(path, 4).cells[0].source == cell.source
        return
    assert len(cards) == 2 and all("selected.sh" in c["guard_summary"] for c in cards)
    assert (root / "AGENTS.md").read_text() == "ok"
    assert nbformat.read(output, 4).cells[0].source == cell.source


def test_unbound_followup_writes_end_before_any_partial_effect(tmp_path, monkeypatch):
    registry, _, root, _ = install(tmp_path, monkeypatch)
    registry.yolo = True

    async def unexpected(*_, **__):
        pytest.fail("Unbound target reached approval or process launch")

    registry.set_approval_handler(unexpected)
    monkeypatch.setattr("agent.runtime.tools.processes.ProcessManager.start_supervised", unexpected)

    async def run():
        for command in (
            "printf one > AGENTS.md && printf two >> AGENTS.md",
            "printf '%s' * > AGENTS.md",
            "printf ok > missing/AGENTS.md",
        ):
            response = await registry.execute("execute_shell", {"command": command})
            assert response["code"] == "shell_hardline_incomplete", response

    asyncio.run(run())
    assert not (root / "AGENTS.md").exists() and not (root / "missing").exists()


def test_prepared_write_dispatches_in_the_original_shell_dialect(tmp_path, monkeypatch):
    registry, _, root, _ = install(tmp_path, monkeypatch)
    original = LocalSandbox.resolve_shell_environment
    routed = []

    def choose(command, environment="auto"):
        routed.append(command)
        assert "apply_execution_write" not in command, "generated helper text was used to choose a new shell"
        return original(command, environment)

    monkeypatch.setattr(LocalSandbox, "resolve_shell_environment", staticmethod(choose))

    async def approve(_):
        return "once"

    registry.set_approval_handler(approve)
    if os.name == "nt":
        (root / "source.txt").write_bytes(b"ok")
        command, environment = "cp source.txt AGENTS.md", "windows"
    else:
        command, environment = "printf ok > AGENTS.md", "auto"
    result = asyncio.run(registry.execute(
        "execute_shell", {"command": command, "environment": environment, "foreground_yield_ms": 0},
    ))
    assert not result["error"] and (root / "AGENTS.md").read_bytes() == b"ok"
    assert command in routed


@pytest.mark.parametrize(
    "branch", ["for item in []:\n    os.chdir('sub')", "try:\n    pass\nexcept ValueError:\n    os.chdir('sub')"]
)
def test_uncertain_python_chdir_does_not_bind_relative_write_to_the_wrong_directory(tmp_path, monkeypatch, branch):
    registry, _, root, _ = install(tmp_path, monkeypatch)
    (root / "sub").mkdir()
    registry.yolo = True

    async def forbidden(*_, **__):
        pytest.fail("uncertain cwd reached a user process")

    monkeypatch.setattr("agent.runtime.tools.processes.ProcessManager.start_supervised", forbidden)
    response = asyncio.run(
        registry.execute(
            "execute_python", {"code": "import os\n" + branch + "\nopen('note.txt', 'w').write('fixture')"}
        )
    )
    assert response["code"] == "shell_hardline_incomplete"
    assert not list(root.rglob("note.txt"))
