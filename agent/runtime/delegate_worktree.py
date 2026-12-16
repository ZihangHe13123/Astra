"""Inspect a worker checkout and leave its work recoverable before removing it."""

from __future__ import annotations

import os
import re
import subprocess
from functools import partial
from pathlib import Path
from typing import Any

from agent.sandbox.native_git import delegate_command as native_git

from .process_env import hidden_process_creationflags


def _git(directory: Path, *args: str, stdin: str | None = None, native: bool = False) -> str:
    if native and os.name == "nt":
        from agent.sandbox.native_linux import selected_distro, wsl_delegate_git

        return wsl_delegate_git(directory, selected_distro(), args, stdin)
    # Binary pipes: on Windows a text-mode stdin writes "\r\n", which `git update-ref --stdin` rejects.
    command, env = (native_git(directory) if native else
                    (["git", "-C", str(directory), "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false"], None))
    proc = subprocess.run(
        [*command, *args], env=env,
        input=None if stdin is None else stdin.encode("utf-8"),
        stdin=subprocess.DEVNULL if stdin is None else None,
        capture_output=True, timeout=30, creationflags=hidden_process_creationflags(),
    )
    out = proc.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    if proc.returncode:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(err[:500] or f"git {args[0]} exited {proc.returncode}")
    return out


def verify_worker_checkout(root: Path, worktree: Path, *, native: bool = False) -> None:
    """A missing .git can make Git silently operate on the enclosing repository."""
    git = partial(_git, native=native)
    top = Path(git(worktree, "rev-parse", "--show-toplevel").rstrip("\n")).resolve()
    if worktree.is_symlink() or top != worktree.resolve() or top == root.resolve():
        raise ValueError("The worker directory is no longer its own Git worktree")
    common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if Path(git(worktree, *common).rstrip("\n")).resolve() != Path(git(root, *common).rstrip("\n")).resolve():
        raise ValueError("The worker directory belongs to another Git repository")


def finalize_worktree(root: Path, worktree: Path, *, remove_clean: bool = True, native: bool = False) -> dict[str, Any]:
    git = partial(_git, native=native)
    result: dict[str, Any] = {"worktree_path": str(worktree), "worktree_retained": True}
    try:
        verify_worker_checkout(root, worktree, native=native)
        if native and any(row.startswith("160000 ") for row in git(worktree, "ls-files", "--stage", "-z").split("\0")):
            # Preserve submodule state without running a nested repository on the host.
            return result
        status = git(worktree, "status", "--porcelain=v2", "--branch", "-z",
                      "--untracked-files=normal", "--ignored=matching", "--ignore-submodules=none")
        head, branch, dirty = "", "", False
        for row in status.split("\0"):
            if row.startswith("# branch.oid "):
                head = row.removeprefix("# branch.oid ")
            elif row.startswith("# branch.head "):
                branch = row.removeprefix("# branch.head ")
            elif row and not row.startswith("# "):
                dirty = True
                break
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head) or not branch:
            raise ValueError("Git did not identify the checkout's commit and branch state")
        result.update(worktree_head=head, worktree_branch="" if branch == "(detached)" else branch)

        # Removing a linked worktree also removes its HEAD reflog. An amend or reset
        # can leave work there even after HEAD has returned to the original branch.
        visited = dict.fromkeys([head, *git(worktree, "reflog", "show", "--format=%H", "HEAD").splitlines()])
        private = set(git(worktree, "rev-list", "--stdin", "--not", "--branches", "--tags",
                           stdin="\n".join(visited) + "\n").splitlines())
        if private:
            pins = {oid: f"refs/astra/delegate-recovery/{oid}" for oid in visited if oid in private}
            git(worktree, "update-ref", "--stdin",
                 stdin=f"verify HEAD {head}\n" + "".join(f"update {ref} {oid}\n" for oid, ref in pins.items()))
            result["worktree_ref"] = next(iter(pins.values()))
        if not remove_clean or dirty or head in private:
            return result

        # Removing this checkout would also discard a paused Git operation and
        # worktree-private refs, even if the index happens to match HEAD.
        admin = Path(git(worktree, "rev-parse", "--absolute-git-dir").rstrip("\n"))
        if any((admin / marker).exists() for marker in (
            "rebase-apply", "rebase-merge", "sequencer", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
            "BISECT_START", "index.lock", "HEAD.lock",
        )):
            return result
        if git(worktree, "for-each-ref", "--count=1", "--format=%(refname)", "refs/worktree", "refs/bisect", "refs/rewritten"):
            return result
        # Git status can hide modified files marked assume-unchanged or skip-worktree.
        if any(entry.startswith("S ") or entry[:1].islower()
               for entry in git(worktree, "ls-files", "-v", "-z").split("\0")):
            return result
        if git(worktree, "rev-parse", "--verify", "HEAD").strip() != head:
            raise ValueError("The checkout moved during inspection")
        git(root, "worktree", "remove", str(worktree))
        result.update(worktree_retained=False, worktree_path="")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        result["worktree_cleanup_error"] = str(exc)
        try:
            worktree.lstat()
        except FileNotFoundError:
            result["worktree_retained"] = False
        except OSError:
            result.pop("worktree_retained", None)
    return result
