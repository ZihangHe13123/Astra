"""git tools — status/log/diff/add/commit/push/pull/clone/reset/revert/checkout"""

import asyncio
from dataclasses import dataclass
import inspect
import shlex
import signal
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from agent.sandbox.native import NativeSandbox
from agent.sandbox.native_git import git_executable, git_input_stamps, git_paths, path_stamp
from .. import approval_policy
from ..git_readonly import prepare_git_read
from ..process_env import hidden_process_creationflags, inherited_environment
from ..tool_failure import ToolFailure
from ..unicode_guard import guarded_excerpt
from ..workspace_artifacts import RUNTIME_DIRECTORIES, is_directory_link
from .approval import ScopedApprovalStore
from .registry import PermissionArguments, ToolPreparationError, ToolRegistry, ToolDef


_READ_ONLY_COMMANDS = {"status", "log", "diff", "show", "branch"}
_NETWORK_COMMANDS = {"push", "pull", "clone"}
# A patch can be as large as the repository. The registry shortens what the model sees and saves the rest.
_READ_OUTPUT_LIMIT = 1_000_000
_GIT_STOP_GRACE = 0.75


def _git_timeout(args: tuple[str, ...]) -> int:
    command = args[0] if args else ""
    if command in _READ_ONLY_COMMANDS:
        return 15
    if command in _NETWORK_COMMANDS:
        return 180
    return 60


def _terminate_process_tree(proc: subprocess.Popen) -> None:
    """Give Git's signal handler time to release its own locks before a hard stop."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=_GIT_STOP_GRACE)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    if os.name == "nt":
        if proc.poll() is not None:
            return
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
                creationflags=hidden_process_creationflags(),
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            # A helper can ignore TERM even if Git itself already exited.
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass
    try:
        proc.wait(timeout=5)
    except (subprocess.TimeoutExpired, ProcessLookupError, OSError):
        pass


def _run_git_blocking(
    args: tuple[str, ...],
    cwd: str,
    timeout: int,
    cancel_event: threading.Event | None = None,
) -> dict:
    """Run Git with file-backed output and a process-tree hard deadline."""
    proc: subprocess.Popen | None = None
    try:
        env = inherited_environment()
        directory = str(Path(cwd).resolve())
        readonly = bool(args) and args[0] in _READ_ONLY_COMMANDS
        if readonly:
            argv, env = prepare_git_read(directory, args, env)
        else:
            argv = ["git", *args]
            env["GIT_TERMINAL_PROMPT"] = "0"
        popen_kwargs = {
            "cwd": directory,
            "stdin": subprocess.DEVNULL,
            "env": env,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = hidden_process_creationflags(
                new_process_group=True,
            )
        else:
            popen_kwargs["start_new_session"] = True

        with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
            proc = subprocess.Popen(
                argv,
                stdout=stdout_file,
                stderr=stderr_file,
                **popen_kwargs,
            )
            deadline = time.monotonic() + timeout
            terminal_error = ""
            timed_out = stopped = False
            while proc.poll() is None:
                if cancel_event is not None:
                    cancelled = cancel_event.wait(timeout=0.05)
                else:
                    time.sleep(0.05)
                    cancelled = False
                if cancelled:
                    terminal_error = "[Cancelled] git command was cancelled"
                    _terminate_process_tree(proc)
                    break
                if time.monotonic() >= deadline:
                    terminal_error = f"[Timeout] git command exceeded {timeout}s"
                    timed_out = True
                    _terminate_process_tree(proc)
                    break
                if readonly and os.fstat(stdout_file.fileno()).st_size > _READ_OUTPUT_LIMIT:
                    stopped = True
                    _terminate_process_tree(proc)
                    break

            if proc.poll() is None:
                _terminate_process_tree(proc)
            stdout_file.seek(0)
            stderr_file.seek(0)
            written = stdout_file.read(_READ_OUTPUT_LIMIT + 1 if readonly else -1)
            cut = readonly and len(written) > _READ_OUTPUT_LIMIT
            if cut:
                written = written[:_READ_OUTPUT_LIMIT]
                written = written.rpartition(b"\n")[0] or written
            output = written.decode("utf-8", errors="replace").strip()
            error = stderr_file.read().decode("utf-8", errors="replace").strip()
            if terminal_error:
                return {
                    "output": output,
                    "error": terminal_error,
                    "exit_code": -1,
                    "exited": False,
                    # What git wrote before it was stopped; "error" holds the marker.
                    "stderr": error,
                    "timed_out": timed_out,
                }
            return {
                "output": output,
                "error": error,
                "exit_code": 0 if stopped else proc.returncode or 0,
                "cut": cut,
            }
    except OSError as exc:
        if proc is not None and proc.poll() is None:
            _terminate_process_tree(proc)
        return {
            "output": "",
            "error": f"[GitExecutionError] {type(exc).__name__}: {exc}",
            "exit_code": -1,
            "exited": False,
        }


async def _run_git(*args, cwd: str = ".") -> dict:
    normalized_args = tuple(str(arg) for arg in args)
    cancel_event = threading.Event()
    execution = asyncio.create_task(asyncio.to_thread(
        _run_git_blocking,
        normalized_args,
        cwd,
        _git_timeout(normalized_args),
        cancel_event,
    ))
    try:
        return await asyncio.shield(execution)
    except asyncio.CancelledError:
        cancel_event.set()
        # Cancelling to_thread does not stop the worker. Let it finish the
        # bounded cleanup before the next command can try to take the index.
        await asyncio.wait((execution,), timeout=_GIT_STOP_GRACE + 5.5)
        raise


def _cut_notice(r: dict) -> str:
    return (f"[Git output cut at {_READ_OUTPUT_LIMIT} bytes. Name files or a smaller range to see the rest.]"
            if r.get("cut") else "")


def _check_result(r: dict, compared: str) -> str | ToolFailure:
    """Git exits with 2 when --check found something, which is an answer and not a failure."""
    found = bool(r["output"]) and (r["exit_code"] == 2 or r["exit_code"] == 0 and bool(r.get("cut")))
    if not found and r["exit_code"] != 0:
        return _git_result(r, "", readonly=True)
    verdict = f"found problems in {compared}:" if found else f"found no problems in {compared}."
    return "\n".join(part for part in (_cut_notice(r), f"git diff --check {verdict}", r["output"], r["error"]) if part)


def _git_result(r: dict, empty: str, *, readonly: bool = False) -> str | ToolFailure:
    """Return git's output, or a failure when git exited non-zero or was stopped.

    Git writes progress and warnings to stderr even when it succeeds, so both
    streams are always carried.
    """
    if r["exit_code"] == 0:
        return "\n".join(part for part in (_cut_notice(r), r["output"], r["error"]) if part) or empty
    if r.get("timed_out"):
        partial = "\n".join(part for part in (r["output"], r.get("stderr", "")) if part)
        return ToolFailure(
            code="git_timeout",
            message=r["error"] + " and was stopped. " + (
                f"Its output is partial:\n{partial}" if partial else "It printed nothing."
            ),
            retryable=readonly,
            recovery_hint="" if readonly else (
                "The command may have taken effect. Check the repository state "
                "before running it again."
            ),
            partial=bool(partial),
        )
    text = "\n".join(part for part in (r["error"], r["output"]) if part)
    if not r.get("exited", True):
        # Git never returned an exit code (it could not be started, or was cancelled).
        return ToolFailure(code="git_failed", message=text, retryable=False)
    return ToolFailure(
        code="git_failed",
        message=f"git exited with code {r['exit_code']}." + (f"\n{text}" if text else ""),
        retryable=False,
        details={"exit_code": r["exit_code"]},
    )


_PATH_TOKEN = re.compile(r"\"([^\"]*)\"|'([^']*)'|(\S+)")
_ADD_FLAGS = frozenset({"-A", "--all", "-u", "--update"})
# Apply exclusions from the repository root, including workspaces in subdirectories.
_ADD_EXCLUSIONS = tuple(f":(top,glob,icase,exclude)**/.astra/{name}/**" for name in RUNTIME_DIRECTORIES)


def _add_exclusions(cwd: Path, workspace: Path) -> tuple[str, ...]:
    """Git can also reach an in-tree link target by its ordinary checkout path."""
    repo = next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), None)
    if repo is None:
        return _ADD_EXCLUSIONS
    targets = set()
    # Only inspect known runtime locations. Do not walk arbitrary project trees.
    for base in {repo, workspace, cwd}:
        if not base.is_relative_to(repo):
            continue
        directory = base / ".astra"
        linked = is_directory_link(directory)
        for name in RUNTIME_DIRECTORIES:
            leaf = directory / name
            if not linked and not is_directory_link(leaf):
                continue
            try:
                target = leaf.resolve(strict=True)
            except (FileNotFoundError, NotADirectoryError, RuntimeError):
                continue
            if not target.is_relative_to(repo) or target == repo or workspace.is_relative_to(target):
                continue
            if target.is_dir():
                # A target such as "saved [1]" must not also exclude "saved 1".
                targets.add(":(top,literal,exclude)" + target.relative_to(repo).as_posix())
    return (*_ADD_EXCLUSIONS, *sorted(targets))


def _path_tokens(files: str) -> list[str]:
    """Split a files argument on whitespace; a quoted path may contain spaces."""
    return [double or single or bare for double, single, bare in _PATH_TOKEN.findall(files)]


def _not_an_option(**named: str) -> ToolFailure | None:
    """Refuse a ref, remote or URL that git would read as one of its options."""
    for name, value in named.items():
        if str(value).startswith("-"):
            return ToolFailure(
                "invalid_arguments",
                f"{name} must not start with '-': {value!r}",
                False,
                f"Pass a real {name}; git options are not accepted here.",
            )
    return None


@dataclass(frozen=True)
class _GitCommand:
    argv: tuple[str, ...]
    cwd: str
    empty: str = ""
    exclusions: tuple[str, ...] = ()


def _git_witness(cmd: _GitCommand):
    """Pin the selected checkout, index, active ref, configuration and hooks during review."""
    cwd = Path(cmd.cwd)
    _, metadata = git_paths(cwd)
    paths = {Path(git_executable()), cwd}
    if metadata:
        _, gitdir, common, *hooks = metadata
        paths.update(git_input_stamps(metadata))
        paths.update((gitdir / "index", gitdir / "HEAD", common / "packed-refs"))
        with (gitdir / "HEAD").open("rb") as source:
            head = source.read(1024)
        if head.startswith(b"ref: refs/"):
            ref = Path(os.fsdecode(head[5:].strip()))
            if ".." not in ref.parts:
                paths.add(common / ref)
        for folder in hooks:
            # core.hooksPath can be /dev/null. Device timestamps change with unrelated writes.
            if not folder.is_dir():
                continue
            paths.add(folder)
            paths.update(folder / name for name in (
                "pre-commit", "commit-msg", "prepare-commit-msg", "post-commit", "pre-push", "post-checkout",
                "pre-merge-commit", "post-merge", "pre-rebase", "post-rewrite", "reference-transaction",
            ))
    if cmd.argv[0] == "clone":
        paths.add(Path(cmd.argv[-1]))
    if "--" in cmd.argv and cmd.argv[0] in {"add", "checkout"}:
        paths.update(cwd / p for p in cmd.argv[cmd.argv.index("--") + 1:] if p not in cmd.exclusions)
    return {path: path_stamp(path) for path in paths}


def register_git_tools(
    registry: ToolRegistry,
    workdir: str = ".",
    *,
    allow_sibling_paths: bool = True,
    sandbox=None,
):
    """注册 12 个 Git 工具，可选择是否允许工作区同级路径。"""
    root = Path(workdir).resolve()
    if os.name == "nt" and registry.filesystem_policy is None:
        from .files import FilesystemPolicy
        registry.filesystem_policy = FilesystemPolicy(root)
    approvals = ScopedApprovalStore(approved_scopes=registry.approved_permission_scopes)

    def _native():
        active = getattr(sandbox, "current", sandbox)
        return active if isinstance(active, NativeSandbox) else None

    async def _bind():
        if sandbox is not None and _native() is not None:
            return await sandbox.bind_execution()
        # Git on other backends has no Docker dependency. Don't resolve auto just to run Git.
        return lambda: None

    def _render(cmd: _GitCommand, *, write: bool) -> str:
        cwd = Path(cmd.cwd)
        relative = cwd.relative_to(root)
        executable = git_executable()
        if os.name == "nt" and not write:
            # WSL starts in the mapped workspace. Never pass a drive path to guest Git.
            return shlex.join(["/usr/bin/git", "-C", relative.as_posix(), *cmd.argv])
        argv = [executable, "-C", str(cwd), *cmd.argv]
        if os.name != "nt":
            return shlex.join(argv)
        # HostOnce uses cmd.exe on Windows. Avoid expansion or a second command.
        if any(re.search(r'["%!&|<>^\r\n\x00]', value) for value in argv):
            raise ValueError("Unsupported Windows host Git argument. Use a simple, single-line value.")
        return subprocess.list2cmdline(argv)

    def _git_policy(cmd, *, write):
        # Also match a command_prefix like "git add" when Git needs a global -C option.
        current = approval_policy.current()
        if current is not None:
            rules = current.tool_rules()
            if write:
                for rule in rules:
                    if rule.kind == "tool" and rule.pattern == "execute_shell":
                        raise approval_policy.PolicyDenied(rule.id)
            effects = approval_policy.Effects()
            effects.add("command", (git_executable(), *cmd.argv), os.name == "nt" and write)
            effects.check(rules)

    async def _read(*argv, cwd):
        native = _native()
        if native is None:
            return await _run_git(*argv, cwd=cwd)
        cmd = _GitCommand(argv, cwd)
        _git_policy(cmd, write=False)
        command = _render(cmd, write=False)
        return await native.execute_shell(command)

    def _manual_write(builder):
        async def check(args: dict):
            native = _native()
            if native is None:
                return None
            shell = registry.get("execute_shell")
            if not isinstance(args, PermissionArguments) or shell is None or shell.manual_approval_check is None:
                raise ToolPreparationError(ToolFailure("sandbox_denied", "Native Git writes require host approval.", False))
            try:
                cmd = builder(**{k: v for k, v in args.items() if not k.startswith("_")})
                if isinstance(cmd, ToolFailure):
                    raise ToolPreparationError(cmd)
                _git_policy(cmd, write=True)
                policy = await asyncio.to_thread(native.execution_policy)
                if Path(policy.workspace) != root or any(Path(cmd.cwd).is_relative_to(p) for p in policy.private):
                    raise ValueError("The requested Git checkout is not visible in this Native workspace")
                command = _render(cmd, write=True)
                stamps = await asyncio.to_thread(_git_witness, cmd)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise ToolPreparationError(ToolFailure("sandbox_denied", str(exc), False)) from exc
            # Use the Shell preflight, human-only card and authenticated single-launch gate.
            derived = PermissionArguments(
                command=command, unsandboxed=True, foreground_yield_ms=0,
                __permission_call_id=args["__permission_call_id"],
                __approval_justification=f"Git {cmd.argv[0]} 会修改仓库，可能运行 Git 钩子或联网",
            )
            request = shell.manual_approval_check(derived)
            if inspect.isawaitable(request):
                request = await request
            if not request or request.get("kind") != "native_host_once" or derived.native_elevation is None:
                raise ToolPreparationError(ToolFailure("sandbox_denied", "Missing Native Git host preflight.", False))
            args.native_elevation = derived.native_elevation
            args.host_execution = derived.host_execution
            args.shell_review = derived.shell_review
            preview = guarded_excerpt(shlex.join(cmd.argv[1:]), limit=220)
            repo = guarded_excerpt(str(Path(cmd.cwd).relative_to(root)))
            summary = f"git {cmd.argv[0]} {preview} · 仓库路径 {repo}\n{request['guard_summary']}"
            request.update(reason=summary, approval_summary=summary, guard_summary=summary)

            def verify():
                _git_policy(cmd, write=True)
                if derived.verify_execution is not None:
                    derived.verify_execution()
                try:
                    if _git_witness(cmd) != stamps:
                        raise ValueError("Git repository or target changed during approval")
                except subprocess.SubprocessError as exc:
                    raise ValueError("Cannot verify the approved Git repository") from exc

            args.verify_execution = verify
            args.native_elevation.verify_extra = verify
            return request
        return check

    def _write_handler(builder):
        async def run(*, _elevation=None, _host_receipt=None, **values):
            cmd = builder(**values)
            if isinstance(cmd, ToolFailure):
                return cmd
            if _native() is not None or _elevation is not None:
                shell = registry.get("execute_shell")
                if shell is None or _elevation is None or _host_receipt is None:
                    return ToolFailure("sandbox_denied", "Missing one-time Native Git authorization.", False)
                result = await shell.fn(
                    command=_render(cmd, write=True), unsandboxed=True, foreground_yield_ms=0,
                    _elevation=_elevation, _host_receipt=_host_receipt,
                )
            else:
                _require_git_write_enabled("git_" + cmd.argv[0], values.get("path", "."))
                result = _git_result(await _run_git(*cmd.argv, cwd=cmd.cwd), cmd.empty)
            if isinstance(result, ToolFailure) or cmd.argv[0] != "add":
                return result
            return f"Staged: {values.get('files', '.')} (excluding Astra runtime data)" + (f"\n{result}" if result else "")
        return run

    def _write_validator(builder):
        signature = inspect.signature(builder)

        def validate(args):
            signature.bind(**args)

        return validate

    def _finish_write(args):
        if getattr(args, "native_elevation", None) is not None:
            args.native_elevation.finish()

    def _safe_path(path: str = ".") -> str:
        p = Path(path)
        if not p.is_absolute():
            p = root / p
        resolved = p.resolve()
        # Always allow root descendants; ordinary registries may also allow siblings.
        if resolved == root or root in resolved.parents:
            return str(resolved)
        if allow_sibling_paths and _native() is None and (
            resolved.parent == root.parent or resolved.parent == root
        ):
            return str(resolved)
        raise ValueError(f"Path escapes workspace: {path}")

    def _git_scope(operation: str, path: str = ".") -> tuple[str, str]:
        target = _safe_path(path)
        return f"git-write:{operation}:{os.path.normcase(target)}", target

    # The model cannot set the backend's environment, so the text says who can
    # act. The same sentence is shown on the user's approval card.
    git_write_requirement = (
        "Git writes need the user's approval for this repository, or Astra "
        "started with AGENT_ALLOW_GIT_WRITE=1."
    )

    def _require_git_write_enabled(operation: str, path: str = "."):
        scope, _target = _git_scope(operation, path)
        # YOLO is the user's standing approval. The registry skips this tool's
        # prompt in that mode, so no prompt would ever grant the scope.
        if registry.yolo or os.getenv("AGENT_ALLOW_GIT_WRITE") == "1" or scope in approvals.approved_scopes:
            return
        raise PermissionError(
            f"{operation} was not run. {git_write_requirement} Tell the user and do not retry."
        )

    def _git_permission_check(operation: str):
        def check(args: dict) -> dict | None:
            scope, target = _git_scope(operation, str(args.get("path", ".")))
            if os.getenv("AGENT_ALLOW_GIT_WRITE") == "1":
                return None
            request = approvals.request(
                scope=scope,
                kind="git_write",
                operation=operation,
                target=target,
                reason=f"{operation} wants to modify Git state",
                detail=f"{operation} changes Git state. {git_write_requirement}",
            )
            category = ("publish" if operation == "git_push" else
                        "delete" if operation == "git_reset" and str(args.get("mode") or "").lower() == "hard" else "")
            if request is not None and category:
                # Pushing and discarding work are asked per call, whatever this repository was allowed.
                request["consequential"] = category
            return request
        return check

    def _git_permission_grant(args: dict, request: dict, decision: str):
        if request.get("kind") == "native_host_once":
            if not isinstance(args, PermissionArguments) or not args.native_elevation or not request.get("human_only"):
                raise ValueError("Unbound Native Git permission")
            return args.native_elevation.grant(decision)
        return approvals.grant(args, request, decision)

    # ── 只读 ──
    async def _git_status(path: str = ".") -> str | ToolFailure:
        r = await _read("status", cwd=_safe_path(path))
        return _git_result(r, "(empty status)", readonly=True)

    async def _git_log(
        path: str = ".", max_count: int = 10, target: str = "", files: list[str] | None = None,
        full_message: bool = False,
    ) -> str | ToolFailure:
        refused = _not_an_option(target=target)
        if refused:
            return refused
        args = ["log", f"--max-count={max_count}", *(["--pretty=medium"] if full_message else ["--oneline", "--graph"])]
        if target:
            args.append(target)
        if target or files:
            # The separator keeps a file name from being read as a revision, and the other way round.
            args.extend(["--", *(files or [])])
        r = await _read(*args, cwd=_safe_path(path))
        return _git_result(r, "(no commits)", readonly=True)

    async def _git_diff(
        path: str = ".", target: str = "HEAD", files: list[str] | None = None, check: bool = False,
    ) -> str | ToolFailure:
        staged, unstaged = target in {"--staged", "--cached"}, target == "--unstaged"
        refused = None if staged or unstaged else _not_an_option(target=target)
        if refused:
            return refused
        args = ["diff", *(["--check"] if check else []), *(["--cached"] if staged else [] if unstaged else [target])]
        r = await _read(*args, "--", *(files or []), cwd=_safe_path(path))
        if not check:
            return _git_result(r, "(no diff)", readonly=True)
        return _check_result(r, "the staged changes against HEAD" if staged else
                             "the unstaged changes against the index" if unstaged else
                             target if ".." in target else f"the working tree against {target}")

    async def _git_show(
        commit: str = "HEAD", path: str = ".", patch: bool = False, files: list[str] | None = None,
    ) -> str | ToolFailure:
        # --stat alone replaces the patch with the changed-file summary;
        # adding --no-patch would drop that summary too.
        refused = _not_an_option(commit=commit)
        if refused:
            return refused
        r = await _read("show", "--stat", *(["--patch"] if patch else []), commit, *(["--", *files] if files else []),
                        cwd=_safe_path(path))
        return _git_result(r, "(no output)", readonly=True)

    async def _git_branch(path: str = ".") -> str | ToolFailure:
        r = await _read("branch", "-a", cwd=_safe_path(path))
        return _git_result(r, "(no branches)", readonly=True)

    # ── 写入（安全） ──
    def _git_add(path: str = ".", files: str = ".") -> _GitCommand | ToolFailure:
        tokens = _path_tokens(files)
        # With only negative pathspecs Git would stage the entire repository.
        if not tokens:
            return ToolFailure("invalid_arguments", "Specify files to stage or '.' for the working tree.", False)
        if os.getenv("GIT_LITERAL_PATHSPECS", "").lower() not in {"", "0", "no", "off", "false"}:
            return ToolFailure("invalid_arguments", "git_add needs pathspec exclusions for Astra runtime data.", False)
        flags = [token for token in tokens if token in _ADD_FLAGS]
        paths = [token for token in tokens if token not in _ADD_FLAGS]
        # Everything after "--" is a path, so a name such as "-notes.txt" is staged, not parsed.
        cwd = _safe_path(path)
        exclusions = _add_exclusions(Path(cwd), root)
        return _GitCommand(("add", *flags, "--", *paths, *exclusions), cwd, exclusions=exclusions)

    def _git_commit(path: str = ".", message: str = "") -> _GitCommand | ToolFailure:
        if not message:
            return ToolFailure("invalid_arguments", "commit message is required", False)
        return _GitCommand(("commit", "-m", message), _safe_path(path), "(commit done)")

    def _git_push(path: str = ".", remote: str = "origin", branch: str = "") -> _GitCommand | ToolFailure:
        refused = _not_an_option(remote=remote, branch=branch)
        if refused:
            return refused
        args = ["push", remote]
        if branch:
            args.append(branch)
        return _GitCommand(tuple(args), _safe_path(path), "(pushed)")

    def _git_pull(path: str = ".", remote: str = "origin", branch: str = "") -> _GitCommand | ToolFailure:
        refused = _not_an_option(remote=remote, branch=branch)
        if refused:
            return refused
        args = ["pull", remote]
        if branch:
            args.append(branch)
        return _GitCommand(tuple(args), _safe_path(path), "(pulled)")

    def _git_clone(url: str, path: str = ".", branch: str = "") -> _GitCommand | ToolFailure:
        refused = _not_an_option(url=url, branch=branch)
        if refused:
            return refused
        args = ["clone"]
        if branch:
            args.extend(["-b", branch])
        args.extend(["--", url, _safe_path(path)])
        return _GitCommand(tuple(args), str(root), f"Cloned {url}")

    # ── 危险（改错代码时救回） ──
    def _git_checkout(path: str = ".", target: str = "", files: str = "") -> _GitCommand | ToolFailure:
        """撤销文件修改或切换分支。files='.' 恢复所有文件"""
        refused = None if target == "--" else _not_an_option(target=target)
        if refused:
            return refused
        args = ["checkout"]
        if target and target != "--":
            args.append(target)
        paths = _path_tokens(files)
        if paths or target == "--":
            # Paths go after "--" so a file is never taken for a branch or an option.
            args.extend(["--", *paths])
        return _GitCommand(tuple(args), _safe_path(path), "(checkout done)")

    def _git_revert(path: str = ".", commit: str = "") -> _GitCommand | ToolFailure:
        """安全撤销一个 commit（创建反向 commit）"""
        if not commit:
            return ToolFailure("invalid_arguments", "commit hash is required", False)
        refused = _not_an_option(commit=commit)
        if refused:
            return refused
        return _GitCommand(("revert", "--no-edit", commit), _safe_path(path), f"Reverted {commit}")

    def _git_reset(path: str = ".", target: str = "HEAD", mode: str = "mixed") -> _GitCommand | ToolFailure:
        """重置 HEAD: soft(保留修改), mixed(取消暂存), hard(丢弃修改!)"""
        if mode not in ("soft", "mixed", "hard"):
            return ToolFailure(
                "invalid_arguments", f"invalid mode '{mode}'. Use soft/mixed/hard", False,
            )
        refused = _not_an_option(target=target)
        if refused:
            return refused
        return _GitCommand(("reset", f"--{mode}", target), _safe_path(path), f"Reset {mode} to {target}")

    def _returns_repository_text(_args) -> bool:
        # These reads need no approval on any backend, so a later network call must be checked against them.
        return True

    # 注册
    # Only arguments the function cannot default are required.
    required_args = {"git_commit": ["message"], "git_clone": ["url"], "git_revert": ["commit"]}

    def only_files(what: str) -> dict:
        return {"files": {"type": "array", "items": {"type": "string"}, "description": f"Optional file paths to limit {what}"}}

    for name, fn, desc, extra_props in [
        ("git_status", _git_status, "Show working tree status", {}),
        ("git_log", _git_log, "Show commit history graph", {
            "max_count": {"type": "integer", "description": "Max commits (default: 10)"},
            "target": {"type": "string", "description": "Commit, branch or range to list, such as main..HEAD (default: HEAD)"},
            **only_files("the history to"),
            "full_message": {"type": "boolean", "description": "Show author, date and the whole message instead of one line each (default: false)"},
        }),
        ("git_show", _git_show, "Show one commit: author, date, message and the changed-file summary, and with patch=true its changes.", {
            "commit": {"type": "string", "description": "Commit hash or ref (default: HEAD)"},
            "patch": {"type": "boolean", "description": "Also print the changes (default: false)"},
            **only_files("the summary and changes to"),
        }),
        ("git_branch", _git_branch, "List branches", {}),
        ("git_add", _git_add, "Stage file(s) for commit. Use '.' to stage all.", {"files": {"type": "string", "description": "Files to stage, separated by spaces (default: '.'); put a path that contains spaces in quotes. -A and -u are accepted"}}),
        ("git_commit", _git_commit, "Commit staged changes with a message", {"message": {"type": "string", "description": "Commit message"}}),
        ("git_push", _git_push, "Push commits to remote", {"remote": {"type": "string", "description": "Remote name (default: origin)"}, "branch": {"type": "string", "description": "Branch (default: current)"}}),
        ("git_pull", _git_pull, "Pull from remote", {"remote": {"type": "string", "description": "Remote name (default: origin)"}, "branch": {"type": "string", "description": "Branch (default: current)"}}),
        ("git_clone", _git_clone, "Clone a repository", {"url": {"type": "string", "description": "Repository URL"}, "branch": {"type": "string", "description": "Branch (optional)"}}),
        ("git_checkout", _git_checkout, "⚠️ 撤销文件修改或切换分支. 改错代码时最常用的救回工具", {"target": {"type": "string", "description": "Branch/commit, or '--' for file restore"}, "files": {"type": "string", "description": "Files to restore"}}),
        ("git_revert", _git_revert, "⚠️ 创建一个新提交来撤销指定 commit 的更改（安全救回方式）", {"commit": {"type": "string", "description": "Commit hash to revert"}}),
        ("git_reset", _git_reset, "⚠️ 重置 HEAD. mode=soft(保留) mixed(取消暂存) hard(丢弃!)", {"target": {"type": "string", "description": "Ref to reset to (default: HEAD)"}, "mode": {"type": "string", "description": "soft/mixed/hard (default: mixed)"}}),
    ]:
        props = {"path": {"type": "string", "description": "Git repo path (default: current dir)"}}
        props.update(extra_props)
        readonly = name in {"git_status", "git_log", "git_diff", "git_show", "git_branch"}
        registry.register(ToolDef(
            name=name, description=desc,
            parameters={"type": "object", "properties": props, "required": required_args.get(name, [])},
            fn=fn if readonly else _write_handler(fn), sandboxed=False,
            bind_execution=_bind,
            argument_validator=None if readonly else _write_validator(fn),
            private_read_check=_returns_repository_text if readonly else None,
            manual_approval_check=None if readonly else _manual_write(fn),
            permission_finalizer=None if readonly else _finish_write,
            # _run_git owns the command-specific hard deadline and terminates
            # the whole process tree. Do not add a competing Registry timeout.
            timeout=None,
            risk="read" if readonly else "write",
            approval="never" if readonly else "on_risk",
            idempotent=readonly,
            group="git",
            # Rarely used; execute_shell covers them. AGENT_TOOL_EXPOSE brings them back.
            expose_by_default=name not in {"git_pull", "git_revert", "git_reset"},
            permission_check=None if readonly else _git_permission_check(name),
            permission_grant=None if readonly else _git_permission_grant,
        ))

    # git_diff with optional scoped files.
    registry.register(ToolDef(
        name="git_diff",
        description=(
            "Diff the working tree against a Git ref. The default target is HEAD, which "
            "shows staged and unstaged changes together; untracked files are not included. "
            "A target such as A..B compares two commits and leaves the working tree out."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Git repo path (default: current dir)"},
                "target": {"type": "string", "description": "Git ref to compare the working tree with (default: HEAD), A..B for two commits, --staged for the staged changes only, or --unstaged for the changes not staged yet"},
                "files": {"type": "array", "items": {"type": "string"}, "description": "Optional file paths to scope the diff"},
                "check": {"type": "boolean", "description": "Report only whitespace errors and leftover conflict markers in the same comparison (default: false)"},
            },
            "required": [],
        },
        fn=_git_diff, sandboxed=False, timeout=None, bind_execution=_bind,
        private_read_check=_returns_repository_text,
        risk="read", approval="never", idempotent=True, group="git",
    ))
