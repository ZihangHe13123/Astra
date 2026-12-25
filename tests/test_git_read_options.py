"""What the read-only Git tools can be asked for: ranges, paths, whole messages, one commit's changes and checks."""

import asyncio
import shlex

import pytest

from agent.runtime import auto_authorization
from agent.runtime.tools import git as git_tools
from agent.runtime.tools.git import register_git_tools
from agent.runtime.tools.registry import ToolRegistry
from test_auto_review import VALID_OUTPUT, _call
from test_auto_trial import _assert_no_card_denied, _no_card_outcome, _trial
from test_git_readonly import git, init, project as project_fixture

project = project_fixture


@pytest.fixture
def repo(project):
    """Three commits on two files, then one staged and one unstaged change, each with trailing blanks.

    Written as bytes: Windows text files end lines with CRLF, which Git counts as a trailing blank.
    """
    root, _, _ = project
    init(root)
    (root / "other.txt").write_bytes(b"other\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "second version", "-m", "The reason is in the body.")
    (root / "sample.txt").write_bytes(b"bbbb\n")
    git(root, "commit", "-qam", "third version")
    (root / "sample.txt").write_bytes(b"staged blank \n")
    git(root, "add", ".")
    (root / "other.txt").write_bytes(b"unstaged blank \n")
    return root


def ask(root, tool, **args):
    registry = ToolRegistry()
    register_git_tools(registry, workdir=str(root))
    return asyncio.run(registry.execute(tool, args))


def read(root, tool, **args):
    result = ask(root, tool, **args)
    assert not result.get("error"), result
    return result["output"]


def test_log_takes_a_range_paths_and_whole_messages(repo):
    everything = read(repo, "git_log", path=".")
    assert all(name in everything for name in ("first version", "second version", "third version")) and "body" not in everything
    ranged = read(repo, "git_log", target="HEAD~2..HEAD")
    assert "third version" in ranged and "second version" in ranged and "first version" not in ranged
    one_file = read(repo, "git_log", files=["other.txt"])
    assert "second version" in one_file and "third version" not in one_file
    both = read(repo, "git_log", target="HEAD~1..HEAD", files=["other.txt"])
    assert both == "(no commits)"
    full = read(repo, "git_log", target="HEAD~1", max_count=1, full_message=True)
    assert "The reason is in the body." in full and "Author:" in full and "first version" not in full


def test_a_file_name_is_never_taken_for_a_revision(repo):
    for tool in ("git_log", "git_diff"):
        result = ask(repo, tool, target="sample.txt")
        assert result["code"] == "git_failed" and "sample.txt" in result["error"]


def test_show_adds_the_change_only_when_asked(repo):
    plain = read(repo, "git_show", commit="HEAD~2")
    assert "sample.txt" in plain and "+aaaa" not in plain
    patch = read(repo, "git_show", commit="HEAD~2", patch=True)
    assert "1 file changed" in patch and "+aaaa" in patch
    scoped = read(repo, "git_show", commit="HEAD", patch=True, files=["other.txt"])
    assert "bbbb" not in scoped


def test_diff_names_each_base(repo):
    staged, unstaged = read(repo, "git_diff", target="--staged"), read(repo, "git_diff", target="--unstaged")
    assert "sample.txt" in staged and "other.txt" not in staged
    assert "other.txt" in unstaged and "sample.txt" not in unstaged
    both = read(repo, "git_diff", path=".")
    assert "sample.txt" in both and "other.txt" in both
    committed = read(repo, "git_diff", target="HEAD~1..HEAD")
    assert "+bbbb" in committed and "blank" not in committed
    assert read(repo, "git_diff", target="HEAD~1..HEAD", files=["other.txt"]) == "(no diff)"


@pytest.mark.parametrize("target,compared,found,missing", [
    ("--staged", "the staged changes against HEAD", "sample.txt:1", "other.txt"),
    ("--unstaged", "the unstaged changes against the index", "other.txt:1", "sample.txt"),
    ("HEAD", "the working tree against HEAD", "sample.txt:1", None),
])
def test_check_says_what_it_compared_and_what_it_found(repo, target, compared, found, missing):
    text = read(repo, "git_diff", target=target, check=True)
    assert f"found problems in {compared}" in text and found in text and "trailing whitespace" in text
    assert missing is None or missing not in text


def test_a_clean_check_and_a_failed_one_are_different_results(repo):
    clean = read(repo, "git_diff", target="HEAD~1..HEAD", check=True)
    assert clean == "git diff --check found no problems in HEAD~1..HEAD."
    failed = ask(repo, "git_diff", target="no-such-ref", check=True)
    assert failed["code"] == "git_failed" and "no-such-ref" in failed["error"] and "found" not in failed["output"]


@pytest.mark.parametrize("tool,args", [
    ("git_log", {"target": "--output=leak.txt"}), ("git_log", {"target": "-p"}),
    ("git_show", {"commit": "--output=leak.txt", "patch": True}),
    ("git_diff", {"target": "--output=leak.txt", "check": True}), ("git_diff", {"target": "--no-index"}),
])
def test_git_options_are_not_accepted(repo, tool, args):
    assert ask(repo, tool, **args)["code"] == "invalid_arguments"
    assert not (repo / "leak.txt").exists()


def test_a_path_that_looks_like_an_option_stays_a_path(repo):
    for tool, args in (("git_log", {}), ("git_show", {"patch": True}), ("git_diff", {"target": "--unstaged"})):
        ask(repo, tool, files=["--output=leak.txt"], **args)
        assert not (repo / "leak.txt").exists()


def test_unstaged_changes_stay_inside_the_repository(repo):
    outside = repo.parent / "outside.txt"
    outside.write_text("OUTSIDE_TEXT")
    for files in (["/dev/null", str(outside)], ["../outside.txt", "sample.txt"], [str(outside), str(outside)]):
        for check in (False, True):
            result = ask(repo, "git_diff", target="--unstaged", files=files, check=check)
            assert result["code"] == "git_failed" and "OUTSIDE_TEXT" not in str(result)
    assert "other.txt" in read(repo, "git_diff", target="--unstaged", files=[str(repo / "other.txt"), "sample.txt"])
    (repo / "folder").mkdir()
    assert "other.txt" in read(repo, "git_diff", path="folder", target="--unstaged", files=["../other.txt", "../sample.txt"])


@pytest.mark.parametrize("tool,args", [
    ("git_show", {"patch": True}), ("git_log", {"full_message": True, "files": ["sample.txt"]}),
    ("git_diff", {"check": True}), ("git_diff", {"target": "--unstaged"}),
])
@pytest.mark.parametrize("helper", ["diff.external", "diff.x.textconv", "filter.x.clean", "core.fsmonitor", "core.hooksPath"])
def test_the_new_forms_run_no_repository_program(project, tool, args, helper):
    root, marker, program = project
    init(root, "sample.txt filter=x diff=x")
    if helper == "core.hooksPath":
        hooks = root.parent / "hooks"
        hooks.mkdir()
        for name in ("post-index-change", "reference-transaction", "pre-commit"):
            (hooks / name).write_text("#!/bin/sh\nexec " + shlex.quote(program) + "\n")
            (hooks / name).chmod(0o755)
        git(root, "config", helper, str(hooks))
    else:
        git(root, "config", helper, shlex.quote(program))
    (root / "sample.txt").write_text("changed \n")
    assert "sample.txt" in read(root, tool, **args) or tool == "git_log"
    assert not marker.exists()


def test_a_read_stops_at_the_output_limit_and_says_so(repo, monkeypatch):
    monkeypatch.setattr(git_tools, "_READ_OUTPUT_LIMIT", 2000)
    (repo / "large.txt").write_text("".join(f"line {n} \n" for n in range(100_000)))
    git(repo, "add", "large.txt")
    for args in ({}, {"check": True}):
        text = read(repo, "git_diff", target="--staged", files=["large.txt"], **args)
        assert text.startswith("[Git output cut at 2000 bytes.") and "line 1 " in text and "line 9000 " not in text
        assert ("found problems in the staged changes" in text) == bool(args)
    small = read(repo, "git_diff", target="--staged", files=["sample.txt"])
    assert "cut at" not in small


@pytest.mark.parametrize("command,tools", [
    ("git log --oneline main..HEAD", ("git_log",)),
    ("cd sub && git status --short && git -C .. diff --check | head", ("git_status", "git_diff")),
    ("git show HEAD; git branch -a", ("git_show", "git_branch")),
    ("git branch -D old", ()), ("git branch new", ()), ("git push origin main", ()), ("git add . && git commit -m log", ()),
    ("echo git log", ()), ("npm test", ()), ("git log 'unclosed", ()), ("", ()),
])
def test_the_git_tools_named_for_a_refused_command(command, tools):
    assert auto_authorization.git_tools_for(command) == tools


def test_a_refused_shell_read_names_the_tool_to_use(tmp_path):
    calls = [_call("execute_shell", id="read", command="git log --oneline -3 | sort"),
             _call("execute_shell", id="write", command="git gc | sort")]
    with _trial(tmp_path, no_card=True, policy="permissive", calls=calls, output={**VALID_OUTPUT, "decision": "deny"}) as run:
        git(run.project, "init", "-q")
        run.start()
        refused = _no_card_outcome(run, "read")
        _assert_no_card_denied(run, refused, "reviewer_deny")
        assert "其中只读的 Git 命令可以改用 git_log 工具。" in refused["error"]
        assert "改用 git_" not in _no_card_outcome(run, "write")["error"]


def test_the_users_own_rules_are_not_sidestepped():
    for reason in ("policy_denied", "user_policy", "private_egress", "hard_floor", "circuit_open"):
        assert "git_log" not in auto_authorization.denial_text(reason, {}, 1, git_tools=("git_log",))
    assert "git_log" in auto_authorization.denial_text("unseen_code", {}, 1, git_tools=("git_log",))
