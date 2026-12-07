import subprocess
from types import SimpleNamespace

import pytest

from agent.runtime.delegate_worktree import finalize_worktree
from agent.runtime.tools.delegate import _create_detached_worktree


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), "-c", "user.name=Fixture",
                           "-c", "user.email=fixture@example.invalid", *args],
                          text=True, capture_output=True, check=True).stdout.strip()


@pytest.fixture
def checkout(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / ".gitignore").write_text("ignored.txt\n")
    (tmp_path / "tracked.txt").write_text("original\n")
    git(tmp_path, "add", ".gitignore", "tracked.txt")
    git(tmp_path, "commit", "-qm", "base")
    return tmp_path, _create_detached_worktree(SimpleNamespace(workdir=tmp_path), "worker")


@pytest.fixture
def windows_text_pipes(monkeypatch):
    run = subprocess.run

    def run_with_crlf(*args, **kwargs):
        stdin = kwargs.get("input")
        if isinstance(stdin, str):
            kwargs["input"] = stdin.replace("\n", "\r\n")
        return run(*args, **kwargs)

    monkeypatch.setattr("agent.runtime.delegate_worktree.subprocess.run", run_with_crlf)


@pytest.mark.parametrize("reference", ["branch", "tag"])
def test_clean_commit_protected_by_a_local_reference_can_be_reclaimed(checkout, reference):
    root, tree = checkout
    git(tree, "commit", "--allow-empty", "-qm", "review me")
    head = git(tree, "rev-parse", "HEAD")
    git(root, reference, "review", head)
    outcome = finalize_worktree(root, tree)
    assert outcome["worktree_retained"] is False and not tree.exists()
    assert git(root, "rev-parse", "review") == outcome["worktree_head"] == head


@pytest.mark.parametrize("condition", ["ignored", "untracked", "hidden-index", "staged", "locked"])
def test_data_or_a_refused_removal_keeps_the_original_checkout(checkout, condition):
    root, tree = checkout
    path = tree / "tracked.txt"
    if condition in {"ignored", "untracked"}:
        path = tree / (condition + ".txt")
        git(tree, "config", "status.showUntrackedFiles", "no")
    if condition == "hidden-index":
        git(tree, "update-index", "--assume-unchanged", "tracked.txt")
    if condition == "locked":
        git(root, "worktree", "lock", str(tree))
    else:
        path.write_text("important\n")
    if condition == "staged":
        git(tree, "add", "tracked.txt")
    outcome = finalize_worktree(root, tree)
    assert outcome["worktree_retained"] is True and outcome["worktree_path"] == str(tree)
    assert path.read_text() == ("original\n" if condition == "locked" else "important\n")
    assert bool(outcome.get("worktree_cleanup_error")) == (condition == "locked")


def test_reflog_only_commit_is_still_recoverable_after_removal(checkout):
    root, tree = checkout
    git(tree, "commit", "--allow-empty", "-qm", "earlier work")
    old = git(tree, "rev-parse", "HEAD")
    git(tree, "reset", "--hard", "main")
    outcome = finalize_worktree(root, tree)
    assert not tree.exists()
    assert git(root, "rev-parse", outcome["worktree_ref"]) == old


def test_windows_text_pipes_preserve_reflog_commit_after_removal(checkout, windows_text_pipes):
    root, tree = checkout
    git(tree, "commit", "--allow-empty", "-qm", "earlier work")
    commit = git(tree, "rev-parse", "HEAD")
    git(tree, "reset", "--hard", "main")
    outcome = finalize_worktree(root, tree)
    assert "worktree_cleanup_error" not in outcome, outcome.get("worktree_cleanup_error")
    assert outcome["worktree_retained"] is False and not tree.exists()
    assert git(root, "rev-parse", outcome["worktree_ref"]) == commit


def test_windows_text_pipes_pin_and_retain_detached_head(checkout, windows_text_pipes):
    root, tree = checkout
    git(tree, "commit", "--allow-empty", "-qm", "detached work")
    commit = git(tree, "rev-parse", "HEAD")
    outcome = finalize_worktree(root, tree)
    assert "worktree_ref" in outcome, outcome.get("worktree_cleanup_error")
    assert git(root, "rev-parse", outcome["worktree_ref"]) == commit
    assert "worktree_cleanup_error" not in outcome
    assert outcome["worktree_retained"] is True and tree.is_dir()


def test_a_worktree_private_ref_survives_repeated_finalization(checkout):
    root, tree = checkout
    git(tree, "update-ref", "refs/worktree/pending", "HEAD")
    for _ in range(2):
        assert finalize_worktree(root, tree)["worktree_retained"] is True
    assert git(tree, "rev-parse", "refs/worktree/pending") == git(root, "rev-parse", "HEAD")


def test_concurrently_removed_checkout_is_not_reported_as_retained(checkout):
    root, tree = checkout
    git(root, "worktree", "remove", str(tree))
    outcome = finalize_worktree(root, tree)
    assert outcome["worktree_retained"] is False and outcome["worktree_cleanup_error"]


def test_unrelated_repository_in_named_worker_directory_is_preserved(checkout):
    root, tree = checkout
    git(root, "worktree", "remove", str(tree))
    tree.mkdir()
    git(tree, "init", "-q", "-b", "foreign")
    git(tree, "commit", "--allow-empty", "-qm", "foreign")
    with pytest.raises(ValueError, match="another Git repository"):
        _create_detached_worktree(SimpleNamespace(workdir=root), "worker")
    outcome = finalize_worktree(root, tree)
    assert outcome["worktree_retained"] and outcome["worktree_cleanup_error"]
    assert git(tree, "branch", "--show-current") == "foreign"
