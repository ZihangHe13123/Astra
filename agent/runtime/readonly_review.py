"""Finite host POSIX read operations admitted by the automatic approval rule."""

from __future__ import annotations

from contextlib import ExitStack
from typing import Any
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

from agent.sandbox.native_git import git_executable
from . import approval_policy
from .approved_file_write import pin_directory
from .protected_files import protected_kind, installation_paths, safety_keys


def _version(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _open(stack, root, root_id, path, limit) -> tuple[int, tuple[int, int, int, int, int]]:
    if sys.platform == "win32":
        raise ValueError("Bounded reads require POSIX no-follow handles.")
    approval_policy.path_boundary(path)
    directory = pin_directory(stack, root, root_id, path.parent, create=False)
    fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    stack.callback(os.close, fd)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
        raise ValueError("Read is not bounded.")
    return fd, _version(st)


def _git(root, metadata, *args):
    # Git gets a private metadata directory containing just the verified inputs.
    # It cannot load project includes, aliases, filters, hooks or an alternate object store.
    with tempfile.TemporaryDirectory(prefix="astra-read-git-") as temp:
        gitdir = Path(temp)
        (gitdir / "refs").mkdir()
        (gitdir / "objects").mkdir()
        for name, data in metadata.items():
            (gitdir / name).write_bytes(data)
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": temp,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "",
            "LC_ALL": "C",
        }
        result = subprocess.run(
            [
                git_executable(),
                "--no-pager",
                "--literal-pathspecs",
                "--git-dir=" + temp,
                "--work-tree=" + str(root),
                *args,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=root,
            env=env,
            check=True,
            timeout=2,
        )
        return result.stdout


@dataclass(frozen=True)
class ReadIntent:
    root: Path
    root_id: tuple[int, int]
    operation: str
    operand: str
    identities: tuple

    @classmethod
    def prepare(cls, plan, source, args):
        if (
            not plan
            or not plan.shell
            or plan.shell.review_limit
            or plan.shell.local_scripts
            or plan.findings.notices
            or plan.context.dialect != "bash"
            or plan.context.pty_generation
            or plan.context.mount
            or plan.context.native_policy
            or plan.context.host_elevation
            or args.get("unsandboxed")
            or args.get("background")
            or args.get("foreground_yield_ms", 10000) not in (0, 10000)
        ):
            return None
        tree = plan.shell.tree
        if len(tree.commands) != 1 or tree.substitutions or tree.background:
            return None
        words = tree.commands[0].words
        # Keep even whitespace/quoting changes out of this small signed grammar.
        if (
            not words
            or source.strip() != " ".join(words)
            or not all(re.fullmatch(r"[\w./-]+", w, re.ASCII) for w in words)
        ):
            return None
        root = Path(plan.context.workspace)
        if str(root) != plan.context.directory or root == Path.home() or root == root.parent:
            return None
        op, operand = "", ""
        if words in (["pwd"], ["/bin/pwd"], ["pwd", "-P"], ["/bin/pwd", "-P"]):
            op = "pwd"
        elif words in (["git", "branch", "--show-current"], ["git", "rev-parse", "--show-toplevel"]):
            op = "branch" if words[1] == "branch" else "toplevel"
        elif len(words) == 2 and words[0] in ("cat", "/bin/cat"):
            op, operand = "cat", words[1]
            from .auto_review import _unresolved_credential_path

            path = Path(operand)
            if (
                path.is_absolute()
                or not path.parts
                or any(p.startswith((".", "-")) for p in path.parts)
                or _unresolved_credential_path(path)
                or protected_kind(
                    root / path, root / path, safety_keys(installation_paths(*map(Path, plan.context.safety_paths)))
                )
            ):
                return None
        else:
            return None
        try:
            st = root.stat()
            initial = cls(root, (st.st_dev, st.st_ino), op, operand, ())
            with ExitStack() as stack:
                ids, _, _ = initial._inputs(stack)
            return cls(root, initial.root_id, op, operand, ids)
        except (OSError, ValueError, subprocess.SubprocessError, approval_policy.PolicyDenied):
            return None

    def _inputs(self, stack) -> tuple[tuple, int | None, dict[str, Any]]:
        if self.operation == "pwd":
            approval_policy.path_boundary(self.root)
            st = self.root.stat()
            if (st.st_dev, st.st_ino) != self.root_id or self.root.resolve() != self.root:
                raise ValueError("Workspace changed.")
            return (), None, {}
        head, head_id = _open(stack, self.root, self.root_id, self.root / ".git/HEAD", 512)
        head_bytes = os.read(head, 513)
        if not re.fullmatch(rb"ref: refs/heads/[A-Za-z0-9_./-]+\n?|[a-f0-9]{40}\n?", head_bytes):
            raise ValueError("Unsupported Git HEAD.")
        metadata = {"HEAD": head_bytes}
        if self.operation != "cat":
            return (head_id,), None, metadata
        fd, file_id = _open(stack, self.root, self.root_id, self.root / self.operand, 64 * 1024)
        index, index_id = _open(stack, self.root, self.root_id, self.root / ".git/index", 4 * 1024 * 1024)
        metadata["index"] = os.read(index, index_id[2] + 1)
        record = _git(self.root, metadata, "ls-files", "--stage", "-z", "--", self.operand)
        if not re.fullmatch(
            rb"100(?:644|755) [a-f0-9]{40} 0\t" + re.escape(os.fsencode(self.operand)) + rb"\x00", record
        ):
            raise ValueError("The actual file is not a stage-zero tracked regular file.")
        return (head_id, index_id, file_id), fd, metadata

    def run(self, sandbox):
        with ExitStack() as stack:
            ids, fd, metadata = self._inputs(stack)
            if ids != self.identities:
                raise ValueError("Read set changed after approval.")
            if self.operation in {"branch", "toplevel"}:
                args = ("branch", "--show-current") if self.operation == "branch" else ("rev-parse", "--show-toplevel")
                output = _git(self.root, metadata, *args)
            else:
                command = ["/bin/cat"] if fd is not None else ["/bin/pwd", "-P"]
                data = None
                if fd is not None:
                    data = os.read(fd, ids[-1][2] + 1)
                    if len(data) != ids[-1][2] or _version(os.fstat(fd)) != ids[-1]:
                        raise ValueError("File changed during the approved read.")
                output = subprocess.run(
                    command,
                    input=data,
                    stdin=subprocess.DEVNULL if data is None else None,
                    cwd=self.root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
                    timeout=2,
                    check=True,
                ).stdout
            text, error = sandbox._decode_limited(output, b"")
            return {"output": text, "error": error, "exit_code": 0, "environment": "posix"}
