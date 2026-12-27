"""Bind one host dispatch to its checked input and the actual execution context."""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import os
import shlex
import sys
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from agent.sandbox.capabilities import WorkspaceMount, capabilities_of
from .protected_files import resolved_safety_keys
from .self_protection import HostProcessGuard
from .shell_hardline import (
    Findings,
    HardlineDenied,
    HardlineIncomplete,
    HostPaths,
    digest,
    fingerprint,
    python_effects,
    shell_effects,
)
from .shell_parse import Dialect, ParserBudgetExceeded, command_invocation
from .shell_preflight import IncompleteShellScan, ShellAssessment, assess_shell
from .shell_scripts import ScriptWorkspace
from .unicode_guard import guarded_excerpt


class _DockerLimits(NamedTuple):
    command: str
    image: str
    memory: str
    socket_id: tuple[int, int] | None
    workspace_id: tuple[int, int] | None
    git_metadata_id: tuple[int, int] | None


@dataclass(frozen=True)
class HostContext:
    workspace: str
    directory: str | None
    dialect: Dialect
    safety_paths: tuple[str, ...] = ()
    pty_generation: str = ""
    limits: tuple = ()
    mount: WorkspaceMount | None = None
    network: bool = False
    endpoint: str = ""
    native_policy: str = ""
    native_platform: str = ""
    native_readonly: tuple[str, ...] = ()
    host_elevation: str = ""
    private_reads: tuple[str, ...] = ()
    native_writable: tuple[str, ...] = ()
    shell_workdir: str | None = None

    @property
    def can_reach_host_network(self) -> bool:
        if self.mount is not None or self.native_policy:
            return self.network or bool(self.host_elevation)
        return True

    def namespace(self) -> ScriptWorkspace | None:
        root = Path(self.workspace).resolve()
        if self.mount is not None:
            from .mounted_execution import MountedWorkspace

            return MountedWorkspace(
                root,
                PurePosixPath(self.mount.guest),
                PurePosixPath(self.directory) if self.directory else None,
                mount=self.mount,
            )
        if self.native_policy and self.native_platform == "bwrap":
            from agent.sandbox.capabilities import NativeWorkspaceMount
            from .mounted_execution import MountedWorkspace

            mount = NativeWorkspaceMount(
                str(root), str(root), others=tuple((p, p) for p in self.native_writable if p != str(root))
            )
            return MountedWorkspace(
                root, PurePosixPath(str(root)), PurePosixPath(self.directory) if self.directory else None, mount=mount
            )
        if self.dialect == "wsl":
            if self.directory is None:
                return None
            if self.pty_generation:
                mapped = ScriptWorkspace.wsl(root, root, lambda _: True)
                return dataclasses.replace(mapped, cwd=PurePosixPath(self.directory)) if mapped else None
            return ScriptWorkspace.wsl(root, Path(self.directory), lambda _: True)
        return ScriptWorkspace.host(root, Path(self.directory) if self.directory else None)


def host_limits(active):
    return tuple(
        getattr(active, key, None)
        for key in ("windows_job_containment", "windows_job_max_processes", "max_memory_mb", "max_cpu_seconds")
    )


def context_for(
    active,
    command: str = "",
    environment: str = "auto",
    *,
    workspace=None,
    safety_paths=(),
    pty: tuple[str, str | None] | None = None,
    native_snapshot=None,
    shell_workdir: str | None = None,
) -> HostContext:
    from agent.sandbox.local import LocalSandbox
    from agent.sandbox.native import NativeSandbox
    from .native_elevation import HostOnce

    initial = Path(getattr(active, "workdir", ".")).resolve()
    root = Path(workspace or initial).resolve()
    caps = capabilities_of(active)
    if shell_workdir is not None and (caps.direct_workspace is None or pty is not None):
        raise HardlineDenied("workdir requires an ordinary confined Native shell")
    if isinstance(active, HostOnce):
        policy = active.origin_policy
        windows = policy.backend == "wsl2-bwrap"
        if windows and command and environment != "windows":
            raise HardlineDenied("Request environment=windows for one-time Windows host Shell execution")
        if (
            str(root) != policy.workspace
            or pty is not None
            or environment not in ({"auto", "windows"} if windows else {"auto", "posix"})
        ):
            raise HardlineDenied("One-time Native host execution requires its approved host workdir and dialect")
        return HostContext(
            str(root),
            str(initial),
            "cmd" if windows else "bash",
            tuple(sorted(map(str, safety_paths))),
            limits=host_limits(active),
            native_platform=policy.backend,
            host_elevation=policy.digest,
            private_reads=policy.private,
            native_writable=policy.writable,
            network=True,
        )
    if caps.direct_workspace is not None:
        policy = native_snapshot
        if policy is None:
            policy = active.execution_policy() if isinstance(active, NativeSandbox) else active.ensure_available()
        if policy.backend == "wsl2-bwrap":
            from agent.sandbox.capabilities import NativeWorkspaceMount

            if (
                environment not in {"auto", "wsl", "posix"}
                or pty is not None
                and not pty[1]
                or root != Path(policy.workspace)
            ):
                raise HardlineDenied("Native WSL2 requires the verified distro shell and workspace. "
                                     "Use environment=auto or wsl with Bash syntax and guest paths.")
            others = tuple((h, g) for h, g in policy.guest_roots if h != policy.workspace)
            mount = NativeWorkspaceMount(str(root), policy.guest_workspace, others=others)
            context = HostContext(
                str(root),
                pty[1] if pty else mount.guest,
                "bash",
                tuple(sorted(map(str, safety_paths))),
                pty_generation=pty[0] if pty else "",
                limits=host_limits(active),
                mount=mount,
                native_policy=policy.digest,
                native_platform=policy.backend,
                private_reads=policy.private,
                native_readonly=policy.readonly,
            )
            return _native_shell_directory(context, shell_workdir) if shell_workdir is not None else context
        if environment not in {"auto", "posix"} or pty is not None and not pty[1]:
            raise HardlineDenied("Native execution requires a verified POSIX shell directory")
        if root != Path(policy.workspace):
            raise HardlineDenied("Native execution workspace changed")
        context = HostContext(
            str(root),
            pty[1] if pty else str(initial),
            "bash",
            tuple(sorted(map(str, safety_paths))),
            pty_generation=pty[0] if pty else "",
            limits=host_limits(active),
            network=caps.allows_host_localhost,
            native_policy=policy.digest,
            native_platform=policy.backend,
            private_reads=policy.private,
            native_writable=policy.writable,
        )
        if shell_workdir is not None:
            if policy.backend != "bwrap":
                raise HardlineDenied("Per-call workdir requires the Linux or WSL2 Native shell")
            return _native_shell_directory(context, shell_workdir)
        return context
    if pty is None and caps.isolates_host_os and caps.mount is None:
        raise HardlineIncomplete("The private-volume backend requires its own transaction tools")
    if pty is None and caps.mount is not None:
        if environment not in {"auto", "posix"}:
            raise HardlineIncomplete("Requested shell is unavailable in the mounted container")
        from agent.sandbox.docker import git_mount
        from agent.sandbox.docker_endpoint import local_endpoint, socket_identity

        endpoint = local_endpoint(active.endpoint)
        try:
            identity = Path(caps.mount.host).stat()
            mount_id = (identity.st_dev, identity.st_ino)
        except FileNotFoundError:
            mount_id = None
        try:
            metadata = git_mount(caps.mount)
        except (ValueError, OSError) as exc:
            raise HardlineDenied("Cannot verify the Docker .git mount") from exc
        return HostContext(
            caps.mount.host,
            caps.mount.guest,
            "sh",
            tuple(sorted(map(str, safety_paths))),
            limits=_DockerLimits(active.docker_cmd, active.image, active.memory_limit, socket_identity(endpoint),
                                 mount_id, metadata[1] if metadata else None),
            mount=caps.mount,
            network=caps.allows_network,
            endpoint=endpoint,
        )
    if pty is not None:
        generation, cwd = pty
        return HostContext(
            str(root),
            cwd,
            "wsl" if sys.platform == "win32" else "bash",
            tuple(sorted(map(str, safety_paths))),
            generation,
            host_limits(active),
        )
    env = LocalSandbox.resolve_shell_environment(command, environment)
    kind: Dialect = "wsl" if env == "wsl" else "cmd" if env == "windows" else "bash"
    return HostContext(str(root), str(initial), kind, tuple(sorted(map(str, safety_paths))), limits=host_limits(active))


def _native_shell_directory(context: HostContext, requested: str) -> HostContext:
    """Resolve a call's starting directory inside the original workspace grant."""
    from agent.sandbox.native_policy import directory_identity

    if not requested.strip() or "\x00" in requested or "\\" in requested or (
        context.native_platform == "wsl2-bwrap" and ":" in requested
    ):
        raise HardlineDenied("Use a relative workdir or an absolute guest directory inside the Native workspace")
    mount = context.mount or WorkspaceMount(context.workspace, context.workspace)
    _, directory, host, _ = mount.resolve(requested, PurePosixPath(mount.guest))
    if host is None or not directory.is_relative_to(PurePosixPath(mount.guest)):
        raise HardlineDenied("Shell workdir is outside the verified Native workspace")
    try:
        physical, _, _ = directory_identity(host)
    except (OSError, ValueError) as exc:
        raise HardlineDenied("Shell workdir must resolve to an existing project directory") from exc
    if not physical.is_relative_to(Path(context.workspace)) or any(
        physical.is_relative_to(Path(hidden)) for hidden in context.private_reads
    ):
        raise HardlineDenied("Shell workdir is outside the accessible Native workspace")
    return dataclasses.replace(context, directory=str(directory), shell_workdir=requested)


def verify_mounted_backend(active, approved: HostContext):
    current = context_for(active, safety_paths=approved.safety_paths)
    if (current.mount, current.network, current.endpoint, current.limits) != (
        approved.mount,
        approved.network,
        approved.endpoint,
        approved.limits,
    ):
        raise HardlineDenied("Docker workspace, network, image or endpoint changed before launch")


@dataclass
class Inspection:
    kind: str
    source: str = field(repr=False)
    context: HostContext
    findings: Findings
    version: str
    shell: ShellAssessment | None = field(default=None, repr=False)
    executable: str | None = field(default=None, repr=False)
    notebook: dict | None = field(default=None, repr=False)
    owner: object | None = field(default=None, repr=False)
    readable: tuple[str, ...] | None = field(default=None, repr=False)
    guest_checks: dict = field(default_factory=dict, repr=False)
    network_action: str = ""
    # A foreground-only proxy is bound separately to the checked inspection.
    # It is never an ambient network capability or a transferable supervisor grant.
    proxy_origin: str = ""

    def literal_io_only(self) -> bool:
        """Closed forms in a fresh Native process whose only data comes from literals."""
        import re

        if self.context.pty_generation:
            return False
        if self.kind == "shell":
            return re.fullmatch(r"(?:printf|echo) (?:[A-Za-z0-9_ .%+-]+|'[A-Za-z0-9_ .%+-]*')"
                                r"(?:\s*>>?\s*[./A-Za-z0-9_-]+)?", self.source.strip()) is not None
        if self.kind != "python":
            return False
        try:
            body = ast.parse(self.source.strip()).body
        except (SyntaxError, ValueError, RecursionError):
            return False
        if len(body) != 1:
            return False
        statement = body[0]
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value
            return (isinstance(call.func, ast.Name) and call.func.id == "print" and not call.keywords
                    and all(isinstance(arg, ast.Constant) for arg in call.args))
        if not isinstance(statement, ast.With) or len(statement.items) != 1 or len(statement.body) != 1:
            return False
        item = statement.items[0]
        opening = item.context_expr
        write = statement.body[0]
        if (not isinstance(item.optional_vars, ast.Name) or not isinstance(opening, ast.Call)
                or not isinstance(opening.func, ast.Name) or opening.func.id != "open" or opening.keywords
                or len(opening.args) != 2 or not all(isinstance(arg, ast.Constant) for arg in opening.args)
                or not isinstance(opening.args[1], ast.Constant) or opening.args[1].value not in ("a", "w", "x")
                or not isinstance(write, ast.Expr) or not isinstance(write.value, ast.Call)):
            return False
        call = write.value
        return (isinstance(call.func, ast.Attribute) and call.func.attr == "write"
                and isinstance(call.func.value, ast.Name) and call.func.value.id == item.optional_vars.id
                and not call.keywords and len(call.args) == 1 and isinstance(call.args[0], ast.Constant))

    @contextlib.contextmanager
    def pin_native_scripts(self):
        with contextlib.ExitStack() as held:
            if os.name == "nt" and self.shell is not None:
                from .approved_file_write import _windows_directory, verify_execution_script

                directories = set()
                for script in self.shell.local_scripts:
                    original = script.original_path or script.target
                    for folder in reversed(original.parents):
                        if folder not in directories:
                            held.enter_context(_windows_directory(folder))
                            directories.add(folder)
                    held.enter_context(_windows_directory(original, freeze_contents=True))
                    verify_execution_script(str(original), str(script.target), script.identity, script.sha256)
            yield

    def verify_targets(self):
        for target in self.findings.targets:
            target.verify(lambda raw: Path(raw).resolve())

    def mount_description(self) -> str:
        if self.proxy_origin:
            return f"Native · HTTPS 读取代理 {self.proxy_origin} · 禁止直接外联"
        if self.context.native_policy:
            if self.context.native_platform in {"bwrap", "wsl2-bwrap"}:
                return "Native bubblewrap · 宿主工作区 · 仅本次命名空间回环，禁止直接外联"
            return "macOS Seatbelt · 宿主工作区 · " + ("仅允许受限 TCP 回环" if self.context.network else "网络关闭")
        mount = self.context.mount
        assert mount is not None
        return f"{mount.guest} {'读写' if mount.writable else '只读'}挂载 · {'允许联网' if self.context.network else '网络关闭'}"

    def card(self, normal: dict | None = None) -> dict | None:
        if not self.findings.notices:
            return None
        normal = normal or {}
        kinds = [kind for kind, _ in self.findings.notices]
        kind = next(
            (
                k
                for k in (
                    "script_ui_control",
                    "protected_instruction_file",
                    "astra_safety_settings",
                    "invisible_unicode_obfuscation",
                    "shell_review_budget",
                )
                if k in kinds
            ),
            kinds[0],
        )
        parts = [message for _, message in self.findings.notices]
        if self.network_action:
            from .tools.consequence import LABELS

            parts.append("同时请求" + LABELS[self.network_action])
            normal = {**normal, "consequential": self.network_action}
        if normal.get("approval_summary"):
            parts.append(normal["approval_summary"])
        summary = " · ".join(dict.fromkeys(parts))
        if len(summary) > 1450:
            raise HardlineIncomplete("Too many protected effects to display in one approval; split this call")
        mounted = self.context.mount
        if mounted or self.context.native_policy:
            summary += " · " + self.mount_description()
        return {
            **({"consequential": normal["consequential"]} if normal.get("consequential") else {}),
            "approval_boundary": "仅限本次已核对的执行输入和目标。",
            "kind": kind,
            "_review_floor": kind,
            "guard_summary": summary,
            "approval_summary": summary,
            "approval_title": normal.get("approval_title")
            if normal.get("kind") == "script_ui_control"
            else ("核对挂载工作区操作" if mounted else "核对本次宿主执行"),
            "approval_effect": normal.get("approval_effect")
            or ("在容器中操作所列挂载目标" if mounted else "在宿主执行所列操作"),
            "operation": normal.get("operation") or ("操作挂载工作区" if mounted else "运行本次宿主输入"),
            "reason": summary,
            "target": guarded_excerpt(self.context.directory or "当前执行目录待核对"),
            "arguments": {},
            "detail": "",
            "preview": "",
        }


def _pinned_script(source, assessment, scripts, rewritten, findings, mounted=None):
    """Replace only the executable command ranges. Prefix directories and pipe consumers keep their roles."""
    from .shell_scripts import script_invocation
    from .shell_parse import split_argument_words

    remaining = list(scripts)
    if assessment.tree.dialect not in {"bash", "sh"}:
        raise HardlineIncomplete("Cannot preserve a rewritten named script in this interpreter")
    for cmd in assessment.tree.commands:
        inv = command_invocation(cmd, assessment.tree.dialect)
        candidate = script_invocation(inv, local=True)
        script = next((item for item in remaining if candidate and item.requested == candidate[0]), None)
        if script is None or candidate is None:
            continue
        remaining.remove(script)
        if not cmd.word_spans or any(Path(w).name == "xargs" for w in inv.wrappers):
            raise HardlineIncomplete("Cannot bind a generated argument vector for this script")
        direct = candidate[1] == "shebang"
        at = 0 if direct else inv.words.index(script.requested, 1)
        prefix = len(cmd.words) - len(inv.words)
        if prefix < 0 or cmd.words[prefix:] != inv.words or (at and inv.words[at - 1] == "--"):
            raise HardlineIncomplete("Cannot preserve the script's original interpreter options")
        left, right = cmd.word_spans[prefix + at]
        filename = source[left:right]
        body = rewritten.get((script.requested, str(script.target)), script.text)
        from . import approved_file_write

        check = (
            f"__import__('runpy').run_path({approved_file_write.__file__!r})['verify_execution_script']("
            f"sys.argv[1], {str(script.target)!r}, {script.identity!r}, {script.sha256!r})"
        )
        checker = sys.executable
        guest_wrapper = None
        if mounted is not None:
            raw, resolved, host = mounted.observe(script.requested, script.cwd, findings=findings)
            if host != script.target:
                raise HardlineIncomplete("Cannot bind the script filename in the container")
            key = str(raw)
            mounted.checks["scripts"][key] = [str(resolved), script.sha256]
            guest_call = (
                "__import__('runpy').run_path(__import__('os').environ['ASTRA_MOUNT_HELPER'])['script_checked']"
            )
            check = f"{guest_call}({key!r}, sys.argv[1])"
            checker = "python3"
            guest_wrapper = f"import sys; {guest_call}({key!r}, sys.argv[1], {body!r})"
        if script.kind == "python" and guest_wrapper:
            wrapper = guest_wrapper
        elif script.kind == "python":
            wrapper = (
                f"__import__('runpy').run_path({approved_file_write.__file__!r})['run_execution_script']("
                f"{body!r}, {str(script.target)!r}, {script.identity!r}, {script.sha256!r})"
            )
        elif script.kind == "shell" and all(word not in body for word in ("BASH_SOURCE", "BASH_ARGV0")):
            probe = shlex.join([checker, "-I", "-c", "import sys; " + check])
            wrapper = probe + ' "$0" || exit $?\n' + body
        else:
            raise HardlineIncomplete(
                "Cannot preserve the script's source-handle semantics; use a directly checked tool"
            )
        interpreter = split_argument_words(script.text.splitlines()[0][2:].strip()) if direct else []
        findings.edits.append((left, right, shlex.join([*interpreter, "-c", wrapper]) + " " + filename))
    if remaining:
        raise HardlineIncomplete("Cannot bind a script loaded indirectly; use a standalone interpreter call")
    return findings.rewrite(source)


def inspect_quickjs(source: str, context: HostContext) -> Inspection:
    """Bind the source of a tool-only JS realm. Each RPC has its own effect analysis."""
    if context.mount or context.native_policy or context.host_elevation or context.pty_generation:
        raise HardlineDenied("QuickJS is only available with the Local backend")
    findings = Findings()
    findings.text(source, None)
    version = fingerprint(["quickjs", digest(source), dataclasses.asdict(context), findings.notices])
    return Inspection("quickjs", source, context, findings, version)


def _ptc_body(source: str) -> str:
    """Accept a pasted indented suite without ever dedenting the inside of a token."""
    import io
    import tokenize

    # Only the first token of a logical line can carry the outer indent. Lines
    # inside strings and backslash continuations have no such leading token.
    rows = io.StringIO(source).readlines()
    margin = ""
    start = True
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type in (tokenize.COMMENT, tokenize.NL, tokenize.DEDENT, tokenize.ENDMARKER):
            continue
        if token.type == tokenize.INDENT:
            margin = margin or token.string
        elif token.type == tokenize.NEWLINE:
            start = True
        elif start:
            if not margin:
                return source
            i = token.start[0] - 1
            if not rows[i].startswith(margin):
                raise IndentationError("inconsistent outer indentation")
            rows[i] = rows[i][len(margin):]
            start = False
    return "".join(rows)


def inspect_host(
    kind: str,
    source: str,
    context: HostContext,
    guard: HostProcessGuard | None,
    *,
    namespace: ScriptWorkspace | None = None,
    notebook: dict | None = None,
    stop=None,
    scanner=assess_shell,
    readable=None,
    mounted_paths=None,
) -> Inspection:
    ns = namespace if namespace is not None else context.namespace()
    observed_paths = None
    if ns is not None and (readable is not None or ns.may_read is not None or context.private_reads):
        observed_paths = set()
        allowed = frozenset(readable) if readable is not None else None
        permission = ns.may_read
        private = frozenset(map(Path, context.private_reads))
        folded_private = (
            resolved_safety_keys(private) if context.native_platform in {"seatbelt", "wsl2-bwrap"} else frozenset()
        )

        def record(path):
            from .approval_policy import path_boundary
            path_boundary(path)
            if private:
                for name in (path.absolute(), path.resolve()):
                    ancestors = frozenset((name, *name.parents))
                    if private & ancestors or (folded_private and folded_private & resolved_safety_keys(ancestors)):
                        return False
            key = str(path.absolute())
            if (allowed is None or key in allowed) and (permission is None or permission(path)):
                observed_paths.add(key)
                return True
            return False

        ns = dataclasses.replace(ns, may_read=record)
    cwd = ns.cwd if ns is not None else None
    extra = tuple(map(Path, context.safety_paths))
    if context.mount:
        from .mounted_execution import MountedPaths, WslPaths

        mounted_paths = mounted_paths or (
            WslPaths(context.mount, extra)
            if context.native_platform == "wsl2-bwrap"
            else MountedPaths(context.mount, extra)
        )
        if isinstance(context.limits, _DockerLimits) and context.limits.git_metadata_id is not None:
            mounted_paths.checks["readonly_git"] = True
        guard = None
    elif guard is None:
        guard = HostProcessGuard()
    live_paths = mounted_paths
    if (
        (context.native_policy or context.host_elevation)
        and not context.mount
        and context.native_platform != "wsl2-bwrap"
    ):
        from .mounted_execution import NativePaths

        live_paths = NativePaths(
            Path(context.workspace),
            extra,
            context.native_writable,
            mapped_only=context.native_policy != "" and context.native_platform == "bwrap",
        )
    paths = live_paths or HostPaths(Path(context.workspace), safety_paths=extra)
    shell = None
    executable = None
    if kind == "shell":
        try:
            findings = Findings()
            rewritten = {}

            def hard(tree, scripts):
                nonlocal findings
                findings = shell_effects(source, tree, ns, paths, guard)
                for script in scripts:
                    scoped = dataclasses.replace(ns, cwd=script.cwd) if ns else None
                    script_source = script.text
                    if script.kind == "python":
                        import io
                        import tokenize

                        try:
                            raw = script.text.encode("utf-8")
                            encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
                            script_source = raw.decode(encoding)
                        except (SyntaxError, UnicodeError, LookupError) as exc:
                            raise HardlineIncomplete("Cannot verify the named script's encoding") from exc
                        if script_source != script.text:
                            rewritten[(script.requested, str(script.target))] = script_source
                    if script.dialect:
                        from .shell_parse import inspect_shell

                        seen = shell_effects(
                            script.text, inspect_shell(script.text, script.dialect), scoped, paths, guard
                        )
                    else:
                        filename = script.target
                        if mounted_paths is not None:
                            import posixpath

                            logical, _, _, _ = mounted_paths.mount.resolve(script.requested, script.cwd)
                            filename = PurePosixPath(posixpath.normpath(str(logical)))
                        seen = python_effects(
                            script_source, script.cwd, scoped, paths, guard, context.dialect, script=filename
                        )
                    findings.policy_effects.extend(seen.policy_effects)
                    findings.invokes_git |= seen.invokes_git
                    findings.policy_effects.path(script.requested, script.cwd, context.dialect, ns, paths)
                    if seen.edits:
                        rewritten[(script.requested, str(script.target))] = seen.rewrite(script_source)
                    for cat, text in seen.notices:
                        findings.add(cat, guarded_excerpt(script.requested) + " · " + text)
                    findings.bind_paths(seen.bound_paths)
                    findings.versions.extend(seen.versions)
                    findings.versions.append((str(script.target), script.identity, script.sha256, str(script.cwd),
                                              script.cwd_identity, script.interpreter, script.link_identity))

                return frozenset(live_paths.delete_operands) if live_paths else None

            shell = scanner(source, context.dialect, ns, safety_paths=extra, stop=stop, check_hard=hard)
            if rewritten and shell.facts is not None:
                # An encoding declaration or transformed script can differ from
                # the original UTF-8 text. Do not expand its review authority.
                shell = dataclasses.replace(shell, facts=dataclasses.replace(shell.facts, issues=("input_structure",)))
            if live_paths is not None and shell.facts is not None:
                scopes = tuple(sorted(live_paths.delete_scopes))
                facts = dataclasses.replace(shell.facts, mounted_delete_scopes=scopes)
                if shell.facts.floor in {"send", "publish", "pay"}:
                    live_paths.network_action = shell.facts.floor
                shell = dataclasses.replace(shell, facts=facts)
            # Windows can hold file and directory handles denying writes/deletes
            # while the native interpreter reopens its original script path.
            pinned = [
                s
                for s in shell.local_scripts
                if mounted_paths is not None or os.name != "nt" or (s.requested, str(s.target)) in rewritten
            ]
            if pinned:
                executable = _pinned_script(source, shell, pinned, rewritten, findings, mounted_paths)
            elif findings.edits:
                executable = findings.rewrite(source)
            if issue := shell.review_limit:
                findings.add(
                    "shell_review_budget",
                    f"{context.dialect} 常规静态审查超限（{issue.reason}，上限 {issue.limit}），"
                    f"共 {len(source)} 字符 · {guarded_excerpt(source)}",
                )
        except (ParserBudgetExceeded, IncompleteShellScan) as exc:
            raise HardlineIncomplete(str(exc)) from exc
    elif kind == "notebook":
        from .tools.notebook import inspect_notebook, notebook_code

        if notebook is None:
            raise HardlineIncomplete("Missing notebook selection")
        findings = inspect_notebook(notebook, context, guard, paths, ns)
        if "cell_programs" not in notebook:
            notebook = {**notebook, "cell_programs": findings.cell_programs}
            source = notebook_code(notebook)
        elif notebook["cell_programs"] != findings.cell_programs:
            raise HardlineIncomplete("Notebook cell effects changed before execution")
    else:
        checked_source = source
        if kind == "ptc":
            import tokenize

            try:
                checked_source = _ptc_body(source)
                # Match the isolated run_code wrapper. Parsing the body separately
                # allows top-level return/await without rewriting string constants.
                wrapper = ast.parse("async def __ptc_main__(): pass")
                function = wrapper.body[0]
                assert isinstance(function, ast.AsyncFunctionDef)
                function.body = ast.parse(checked_source, "<host PTC>").body
                if not function.body:
                    raise SyntaxError("expected a function body")
                compile(wrapper, "<host PTC>", "exec", dont_inherit=True)
            except (SyntaxError, ValueError, RecursionError, tokenize.TokenError) as exc:
                raise HardlineIncomplete("Cannot inspect the PTC function body") from exc
            if checked_source != source:
                executable = checked_source
        findings = python_effects(checked_source, cwd, ns, paths, guard, context.dialect)
        if findings.edits:
            executable = findings.rewrite(checked_source)
    from .approval_policy import CallPolicy, current, installation
    policy = current()
    if policy is None:
        from agent.cli.model_preferences import model_settings_path
        tool = {"python": "execute_python", "shell": "bash" if context.pty_generation else "execute_shell",
                "notebook": "notebook_execute", "ptc": "run_code"}[kind]
        policy = CallPolicy(installation(model_settings_path().absolute()), lambda: "manual", tool,
                            "execute", Path(context.workspace))
    findings.policy_effects.check(policy.tool_rules())
    version = fingerprint(
        [
            kind,
            digest(source),
            digest(executable or source),
            dataclasses.asdict(context),
            ns.directory_ids() if ns else (),
            str(ns.visible_root) if ns else None,
            ns.wsl_distribution if ns else None,
            findings.notices,
            findings.versions,
            notebook,
            mounted_paths.checks if mounted_paths else None,
            live_paths.network_action if live_paths and context.network else "",
        ]
    )
    return Inspection(
        kind,
        source,
        context,
        findings,
        version,
        shell,
        executable,
        notebook,
        readable=tuple(sorted(observed_paths)) if observed_paths is not None else None,
        guest_checks=mounted_paths.checks if mounted_paths else {},
        network_action=live_paths.network_action if live_paths and context.network else "",
    )


@dataclass
class Receipt:
    """Private to one dispatch. A matching public call ID confers no authority."""

    inspection: Inspection
    human: bool
    used: bool = False

    def consume(self, now: Inspection) -> None:
        if self.used or self.inspection.version != now.version:
            raise HardlineDenied("Approved host input, target or execution context changed or was already used")
        self.used = True
        if now.findings.notices and not self.human:
            raise HardlineDenied("Host execution requires one-time human approval")


_CURRENT: ContextVar[Receipt | None] = ContextVar("checked_host_dispatch", default=None)


@contextlib.contextmanager
def use_receipt(receipt):
    token = _CURRENT.set(receipt)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def current_receipt() -> Receipt | None:
    return _CURRENT.get()


def recheck(active, kind, source, environment="auto", *, pty=None, consume=True):
    from agent.sandbox.native import NativeSandbox

    receipt = current_receipt()
    prior = receipt.inspection if receipt else None
    if prior and prior.owner is not None and active is not prior.owner:
        raise HardlineDenied("The authorized host execution owner changed")
    policy = None
    if isinstance(active, NativeSandbox):
        if kind == "ptc" and sys.platform == "win32":
            policy = active.verify_execution_policy(ptc=True)
        else:
            policy = active.verify_execution_policy()
    ctx = context_for(
        active,
        source if kind == "shell" else "",
        environment,
        workspace=prior.context.workspace if prior else None,
        safety_paths=prior.context.safety_paths if prior else (),
        pty=pty,
        native_snapshot=policy,
        shell_workdir=prior.context.shell_workdir if prior else None,
    )
    if prior is not None and prior.kind == "notebook" and kind == "python":
        from .tools.notebook import notebook_code

        if prior.notebook is None or source != notebook_code(prior.notebook):
            raise HardlineDenied("Notebook runner or selection changed before dispatch")
        kind = "notebook"
    inspected = inspect_host(
        kind,
        source,
        ctx,
        getattr(active, "process_guard", None),
        notebook=prior.notebook if prior else None,
        readable=prior.readable if prior else None,
    )
    if receipt is not None:
        if consume:
            receipt.consume(inspected)
        elif receipt.used or prior is None or inspected.version != prior.version:
            raise HardlineDenied("Host input changed after approval")
    elif inspected.findings.notices or inspected.network_action:
        raise HardlineDenied("This host operation requires exact one-time human approval")
    return inspected


def transfer(inspection: Inspection, receipt: Receipt | None) -> dict[str, Any]:
    if receipt:
        receipt.consume(inspection)
    elif inspection.findings.notices or inspection.network_action:
        raise HardlineDenied("Missing one-time human approval for this launch")
    from .approval_policy import current
    policy = current()
    if policy is not None:
        inspection.findings.policy_effects.check(policy.tool_rules())
    return {
        "policy": ({"path": str(policy.store.path), "tier": policy.tier(), "tool": policy.tool,
                    "presence": str(policy.store.presence) if policy.store.presence else None,
                    "required_file": policy.store.required_file or policy.store.path.exists()} if policy else None),
        "version": inspection.version,
        "human": bool(receipt and receipt.human),
        "workspace": inspection.context.workspace,
        "shell_workdir": inspection.context.shell_workdir,
        "safety_paths": inspection.context.safety_paths,
        "kind": inspection.kind,
        "notebook": inspection.notebook,
        "readable": inspection.readable,
    }


def receive(active, kind, source, environment, handoff):
    ctx = context_for(
        active,
        source if kind == "shell" else "",
        environment,
        workspace=handoff["workspace"],
        shell_workdir=handoff.get("shell_workdir"),
        safety_paths=handoff["safety_paths"],
    )
    if handoff["kind"] == "notebook":
        from .tools.notebook import notebook_code

        if kind != "python" or source != notebook_code(handoff["notebook"]):
            raise HardlineDenied("Invalid notebook handoff")
        kind = "notebook"
    elif kind != handoff["kind"]:
        raise HardlineDenied("Host execution kind changed in transit")
    checked = inspect_host(
        kind,
        source,
        ctx,
        getattr(active, "process_guard", None),
        notebook=handoff.get("notebook"),
        readable=handoff.get("readable"),
    )
    if handoff["version"] != checked.version:
        raise HardlineDenied("Host execution input, target or directory changed in transit")
    checked.owner = active
    return Receipt(checked, handoff["human"] is True)
