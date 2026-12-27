"""Prepare non-interactive Git reads and worker checkouts without repository-supplied programs."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from .process_env import hidden_process_creationflags, inherited_environment

_GIT = (
    "git", "--no-pager", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
    "-c", "submodule.recurse=false", "-c", "log.showSignature=false", "-c", "format.pretty=medium",
    "-c", "status.submoduleSummary=false", "-c", "core.quotepath=false",
)
_READ_FLAGS = {
    "status": ("--ignore-submodules=dirty",),
    "diff": ("--ignore-submodules=dirty", "--submodule=short", "--no-ext-diff", "--no-textconv"),
    "show": ("--submodule=short", "--no-ext-diff", "--no-textconv"),
    "log": ("--no-ext-diff", "--no-textconv"),
    "branch": (),
}


def prepare_git_read(
    cwd: str | Path, args: Sequence[str], environment: Mapping[str, str],
) -> tuple[list[str], dict[str, str]]:
    """Return argv and a per-call environment, or fail before starting the read."""
    command = args[0]
    argv = [*_GIT, command, *_READ_FLAGS[command], *args[1:]]
    env = _git_environment(environment)
    if command == "diff":
        _require_repository_paths(cwd, args[1:], env)
    _disable_repository_filters(cwd, env)
    return argv, env


def prepare_worktree_git(directory: Path) -> tuple[list[str], dict[str, str]]:
    """Use the same controls when Astra creates, inspects or retires a linked checkout."""
    env = _git_environment(inherited_environment())
    _disable_repository_filters(directory, env)
    return [*_GIT, "-C", str(directory)], env


def _git_environment(environment: Mapping[str, str]) -> dict[str, str]:
    env = dict(environment)
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    return env


def _disable_repository_filters(cwd: str | Path, env: dict[str, str]) -> None:
    try:
        query = subprocess.run(
            [*_GIT, "config", "--null", "--show-scope", "--includes", "--name-only", "--get-regexp",
             r"^filter\..*\.(clean|smudge|process)$"],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
            creationflags=hidden_process_creationflags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError("Git filter lookup timed out after 5 seconds") from exc
    if query.returncode == 1:
        return
    if query.returncode != 0:
        detail = query.stderr.decode("utf-8", errors="replace").strip()
        raise OSError(f"Git filter lookup failed ({query.returncode}): {detail}")

    # --show-scope with -z emits alternating scope and key records. A driver
    # name may itself contain periods or '='. Keep its case and use separate
    # key and value slots instead of parsing it as a -c assignment.
    records = query.stdout.split(b"\0")
    if records.pop() or len(records) % 2:
        raise OSError("Incomplete Git filter configuration")
    filters = {
        os.fsdecode(key.rsplit(b".", 1)[0])
        for scope, key in zip(records[::2], records[1::2])
        if scope in {b"local", b"worktree"}
    }
    index = int(env.get("GIT_CONFIG_COUNT") or "0")
    for driver in sorted(filters):
        for key, value in (("clean", ""), ("smudge", ""), ("process", ""), ("required", "false")):
            env[f"GIT_CONFIG_KEY_{index}"] = f"{driver}.{key}"
            env[f"GIT_CONFIG_VALUE_{index}"] = value
            index += 1
    env["GIT_CONFIG_COUNT"] = str(index)


def _worktree_path(cwd: str | Path, env: Mapping[str, str], option: str) -> str:
    try:
        query = subprocess.run(
            [*_GIT, "rev-parse", "--is-inside-work-tree", option],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
            creationflags=hidden_process_creationflags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError("Git repository lookup timed out after 5 seconds") from exc
    if query.returncode != 0:
        detail = query.stderr.decode("utf-8", errors="replace").strip()
        raise OSError(f"Git needs a repository: {detail}")
    inside, sep, path = os.fsdecode(query.stdout).partition("\n")
    if not sep or inside.rstrip("\r") != "true":
        raise OSError("Git needs a working tree")
    # --show-prefix ends in a slash. Spaces (including a leading one)
    # and embedded line breaks can be part of a real directory name.
    return path.rstrip("\r\n")


def git_worktree_root(cwd: str | Path, env: Mapping[str, str]) -> Path:
    return Path(cwd, _worktree_path(cwd, env, "--show-cdup")).resolve()


def git_worktree_prefix(cwd: str | Path, env: Mapping[str, str]) -> str:
    """Return the current folder in Git's own root-relative spelling."""
    return _worktree_path(cwd, env, "--show-prefix")


def _require_repository_paths(cwd: str | Path, args: Sequence[str], env: Mapping[str, str]) -> None:
    """Refuse the forms in which `git diff` stops reading a repository.

    Outside a repository, or given two paths and no revision with one of them outside it, Git compares
    any two files on disk. That would read them without the approval a file read needs.
    """
    root = git_worktree_root(cwd, env)
    split = args.index("--") if "--" in args else len(args)
    if any(not word.startswith("-") for word in args[:split]):
        return  # With a revision, Git itself refuses a path outside the repository.
    for name in args[split + 1:]:
        path = Path(os.path.normpath(os.path.join(cwd, name)))
        if not (path.parent.resolve() / path.name).is_relative_to(root):
            raise OSError(f"This path is outside the repository: {name}")
