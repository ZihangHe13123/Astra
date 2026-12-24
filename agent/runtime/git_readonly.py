"""Prepare non-interactive Git reads without repository-supplied programs."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from .process_env import hidden_process_creationflags

_GIT = (
    "git", "--no-pager", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
    "-c", "submodule.recurse=false", "-c", "log.showSignature=false", "-c", "format.pretty=medium",
    "-c", "status.submoduleSummary=false",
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
    env = dict(environment)
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    if command == "diff":
        _require_repository_paths(cwd, args[1:], env)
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
        return argv, env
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
    return argv, env


def _require_repository_paths(cwd: str | Path, args: Sequence[str], env: Mapping[str, str]) -> None:
    """Refuse the forms in which `git diff` stops reading a repository.

    Outside a repository, or given two paths and no revision with one of them outside it, Git compares
    any two files on disk. That would read them without the approval a file read needs.
    """
    try:
        query = subprocess.run(
            [*_GIT, "rev-parse", "--is-inside-work-tree", "--show-cdup"],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
            creationflags=hidden_process_creationflags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError("Git repository lookup timed out after 5 seconds") from exc
    if query.returncode != 0:
        detail = query.stderr.decode("utf-8", errors="replace").strip()
        raise OSError(f"git diff needs a repository: {detail}")
    split = args.index("--") if "--" in args else len(args)
    if any(not word.startswith("-") for word in args[:split]):
        return  # With a revision, Git itself refuses a path outside the repository.
    root = Path(cwd, os.fsdecode(query.stdout).partition("\n")[2].strip()).resolve()
    for name in args[split + 1:]:
        path = Path(os.path.normpath(os.path.join(cwd, name)))
        if not (path.parent.resolve() / path.name).is_relative_to(root):
            raise OSError(f"This path is outside the repository: {name}")
