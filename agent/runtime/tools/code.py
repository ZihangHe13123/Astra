"""code tools — execute_python, execute_shell"""

import asyncio
import hashlib
import json
import os
import re
import shlex
import sys
import subprocess
import threading
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path, PurePosixPath

from agent.sandbox.base import foreground_time_limit
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.capabilities import capabilities_of
from agent.sandbox.native import NativeSandbox, bind_native_inventory
from .. import review_sources, shell_queries
from ..tool_scheduler import overlapping
from ..native_elevation import HostPermit
from ..native_access import DIRECTORY_SCHEMA, DirectoryPermit
from ..native_network import NETWORK_SCHEMA, NetworkPermit, origin_of
from ..mounted_execution import network_permission
from agent.sandbox.local import LocalSandbox
from agent.sandbox.router import SandboxRouter
from agent.sandbox.wsl import wsl_distribution
from .. import host_execution
from ..self_protection import HostProcessGuard
from ..hook_config import install_project_hooks
from ..shell_hardline import HardlineDenied
from ..shell_parse import Dialect, ParserBudgetExceeded
from ..shell_preflight import IncompleteShellScan, assess_shell
from ..shell_scripts import ScriptWorkspace
from ..tool_failure import ToolFailure
from ..tool_execution import ExecutionFailure, ExecutionResult, PartialResult
from ..execution_limits import COMMAND_FOREGROUND_MAX_MS, POLL_MAX_MS, goal_command_limit, validate_wait_ms

from .approval import ScopedApprovalStore
from .consequence import LABELS as CONSEQUENCE_LABELS
from .consequence import command_category, split_shell_operations as _compound_commands
from .processes import ProcessManager
from .registry import PermissionArguments, ToolPreparationError, ToolRegistry, ToolDef, approval_justification_schema
from .script_ui import inline_python_action, inline_shell_action


def _bounded_text_preview(text: str, *, label: str, limit: int) -> str:
    """Return a bounded head/tail preview with an explicit omission marker."""
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    available = 2
    marker = ""
    for _ in range(3):
        marker = f"[{label}已截断：省略 {omitted} 字符] "
        available = max(2, limit - len(marker) - len(" … "))
        updated = len(text) - available
        if updated == omitted:
            break
        omitted = updated
    head = max(1, available // 2)
    tail = max(1, available - head)
    return f"{marker}{text[:head]} … {text[-tail:]}"


def _bounded_command_preview(command: str, limit: int = 1_000) -> str:
    """Return a bounded head/tail command preview with an explicit omission marker."""
    return _bounded_text_preview(command, label="命令", limit=limit)


def _bounded_python_preview(code: str, limit: int = 240) -> str:
    """Return a bounded head/tail Python preview with an explicit omission marker."""
    return _bounded_text_preview(code, label="代码", limit=limit)


_FOREGROUND_YIELD_DESCRIPTION = (
    "How long to wait for the run, in milliseconds, before returning a process_id and "
    "letting it continue. 0 does not yield: the run stays in the foreground and is "
    "stopped at the sandbox time limit. On the host sandbox a positive value or "
    "background=true runs without that limit; the Docker sandbox applies it to every run."
)
_BACKGROUND_DESCRIPTION = (
    "Return immediately with a process_id. Suits long builds and test runs, servers, and "
    "waiting for a condition as one command (an until-loop) instead of polling."
)


def _validate_wait_argument(args: dict, *, name: str, maximum: int) -> None:
    if name in args:
        validate_wait_ms(args[name], name=name, maximum=maximum)


def _hit_sandbox_time_limit(result: dict) -> bool:
    """Sandboxes report their own time limit as exit code -1 and a [Timeout] error.

    One that keeps the stderr written before the stop puts it ahead of that
    notice and sets ``timed_out`` instead.
    """
    return result.get("exit_code") == -1 and (
        result.get("timed_out") is True
        or str(result.get("error") or "").startswith("[Timeout]")
    )


class _StoppedExecutionResult(ExecutionResult, PartialResult):
    """Result of a run stopped at the time limit: only what it wrote until then."""


_INSPECTION_OPERATION_LABELS = {
    "检查 Git 工作区状态",
    "搜索源码或文本",
    "读取文件内容",
}


def _shell_operation_language(operation: str) -> tuple[list[str], bool]:
    """Classify one parsed operation for presentation only.

    Unknown operations remain explicit and make the complete command
    non-inspection. This copy never participates in authorization.
    """
    source = operation.lower()
    labels: list[str] = []

    def add(pattern: str, label: str, *, anchored: bool = False) -> None:
        matcher = re.match if anchored else re.search
        if matcher(pattern, source) and label not in labels:
            labels.append(label)

    add(
        r"\s*git(?:\.exe)?\s+(?:status|diff|log|show)\b",
        "检查 Git 工作区状态",
        anchored=True,
    )
    add(
        r"\s*(?:select-string|rg|ripgrep|grep|findstr)(?:\.exe)?\b",
        "搜索源码或文本",
        anchored=True,
    )
    add(r"\s*(?:get-content|cat|type)\b", "读取文件内容", anchored=True)
    add(r"(?:pytest|python\s+(?:\S+\s+)?-m\s+pytest)", "运行项目测试")
    add(r"\bruff\b", "运行代码检查")
    add(r"\b(?:npm|pnpm|yarn)\b", "运行项目命令")
    if not labels:
        return ["运行所请求的 shell 命令"], False
    inspection_only = (
        all(label in _INSPECTION_OPERATION_LABELS for label in labels)
        and not re.search(r"[&|;<>\r\n`]|\$\(", source)
    )
    return labels, inspection_only


def register_code_tools(
    registry: ToolRegistry,
    sandbox,
    *,
    task_store=None,
    on_process_event=None,
):
    bind_execution = sandbox.bind_execution if isinstance(sandbox, (SandboxRouter, NativeSandbox)) else None
    # Declarative project hooks are installed once with the core coding tools.
    # They cannot run arbitrary shell; see runtime.hook_config.
    if not getattr(registry, "_project_hooks_loaded", False):
        install_project_hooks(registry, getattr(sandbox, "workdir", "."))
        registry._project_hooks_loaded = True
    process_dir = Path(getattr(sandbox, "workdir", ".")) / ".astra" / "processes"
    initial_backend = getattr(sandbox, "current", sandbox)
    processes = ProcessManager(
        artifact_dir=process_dir,
        recover=not isinstance(initial_backend, NativeSandbox),
        task_store=task_store,
        on_event=on_process_event,
    )
    if isinstance(initial_backend, NativeSandbox):
        try:
            processes.load_directory(initial_backend.process_directory())
        except (OSError, ValueError, subprocess.SubprocessError):
            # An unavailable saved selection must still allow status and an explicit switch.
            pass
    host_approvals = ScopedApprovalStore(
        enabled=lambda: registry.approval_handler is not None or registry.interactive_guard_handler is not None,
        approved_scopes=registry.approved_permission_scopes,
    )

    def current_capabilities():
        return capabilities_of(getattr(sandbox, "current", sandbox))

    def _supervisor_sandbox_spec() -> dict | None:
        active = getattr(sandbox, "current", sandbox)
        if isinstance(active, NativeSandbox):
            return active.supervisor_spec()
        if type(active) is LocalSandbox:
            return {
                "type": "local",
                # Background/supervised tasks must not be killed by the
                # foreground sandbox timeout (default 30-60s); the user
                # manages them via process_poll/process_cancel instead.
                "timeout": None,
                "workdir": active.workdir,
                "max_output_bytes": active.max_output_bytes,
                "max_memory_mb": active.max_memory_mb,
                "max_cpu_seconds": active.max_cpu_seconds,
                "windows_job_containment": active.windows_job_containment,
                "windows_job_max_processes": active.windows_job_max_processes,
            }
        if type(active) is DockerSandbox:
            return {
                "type": "docker",
                "timeout": active.timeout,
                "workdir": active.workdir,
                "memory_limit": active.memory_limit,
                "network": active.network,
                "workspace_read_only": active.workspace_read_only,
                "docker_cmd": active.docker_cmd,
                "reuse_container": False,
                "image": active.image,
            }
        return None

    def _execution_guard(
        args: dict,
        permission_check: Callable[[dict], dict | None],
        *,
        python: bool = False,
        force_host: bool = False,
    ):
        from ..unicode_guard import guarded_excerpt, render_hidden_unicode_preview

        caps = current_capabilities()
        host = force_host or caps.direct_workspace is not None or not caps.isolates_host_os
        field = "code" if python else "command"
        source = str(args.get(field) or "")
        action = (inline_python_action(source) if python else inline_shell_action(source)) if host else None
        warning = render_hidden_unicode_preview(source)
        if warning:
            normal = permission_check(args)
            category = (normal or {}).get("consequential")
            if not category and not python:
                category = command_category([source])
            where = "Native 沙箱" if caps.direct_workspace else ("宿主机" if host else "容器")
            operation = (normal or {}).get("approval_summary") or (
                f"运行 {len(source)} 字符的 Python 程序" if python
                else _shell_approval_language(source, str(args.get("environment") or "auto"))["approval_summary"]
            )
            excerpt = guarded_excerpt(source)
            summary = f"{where} · {operation} · {warning} · {excerpt}"
            if action:
                summary += f" · {action}，脚本可直接操作界面并改变焦点"
            if category:
                summary += f" · {CONSEQUENCE_LABELS.get(category, category)}"
            return {
                "kind": "script_ui_control" if action else "invisible_unicode_obfuscation",
                "approval_title": "核对脚本中的 Unicode 字符", "_review_floor": "invisible_unicode_obfuscation",
                "guard_summary": summary, "approval_summary": summary, "reason": summary,
                "approval_effect": (normal or {}).get("approval_effect") or f"在{where}运行本次输入",
                "operation": "执行 Python" if python else "执行 shell",
                "target": str(getattr(sandbox, "workdir", ".")), "arguments": {},
                **({"consequential": category} if category else {}),
            }
        if not action:
            return None
        effect = "脚本将直接操作界面，绕过 CU 的焦点保护。你有输入时脚本可能继续操作，结束后焦点也可能留在目标应用。"
        summary = action
        normal = permission_check(args)
        category = normal.get("consequential") if normal else None
        if normal:
            operation = normal.get("approval_summary") or normal["operation"]
            if category:
                operation = f"执行{CONSEQUENCE_LABELS.get(category, category)}操作（{operation}）"
            summary = f"{action}，并{operation}"
            if normal.get("approval_effect"):
                effect = f"{effect} {normal['approval_effect']}"
        preview = _bounded_text_preview(source, label="脚本", limit=1500)
        return {
            "kind": "script_ui_control",
            "operation": summary, "target": summary, "reason": effect,
            "approval_title": "脚本直接操作界面", "approval_summary": summary,
            "approval_effect": effect, "approval_question": "允许本次脚本直接操作界面？",
            "approval_boundary": "仅限这一次调用。每次执行均需重新确认。",
            "arguments": {field: preview}, "detail": preview,
            **({"consequential": category} if category else {}),
        }

    def shell_location(
        active, command: str, environment: str, persistent: bool, pty=None, *, workdir=None, context=None
    ) -> tuple[Dialect, ScriptWorkspace | None]:
        cwd = Path(getattr(active, "workdir", ".")).resolve()
        access = registry.filesystem_policy
        root = access.workspace if access is not None else cwd

        def readable(path: Path) -> bool:
            return (
                access is None
                or access.permission_request(str(path), write=False, operation="Inspect local script") is None
            )

        if isinstance(active, NativeSandbox) and sys.platform in {"linux", "win32"}:
            ctx = context or host_execution.context_for(active, command, environment, pty=pty, shell_workdir=workdir)
            ns = ctx.namespace()
            return "bash", replace(ns, may_read=readable) if ns else None
        if persistent:
            # The PTY owns its live cwd; never guess it from the router's startup cwd.
            directory = pty[1] if pty else None
            if sys.platform == "win32":
                mapped = ScriptWorkspace.wsl(root, root, readable) if directory else None
                return "wsl", replace(mapped, cwd=PurePosixPath(directory)) if mapped and directory else None
            return "bash", ScriptWorkspace.host(root, Path(directory) if directory else None, readable)
        if capabilities_of(active).mount is not None:
            if environment not in {"auto", "posix"}:
                raise ValueError(f"Shell environment {environment!r} is unavailable in DockerSandbox")
            ctx = context or host_execution.context_for(active, command, environment)
            ns = ctx.namespace()
            return "sh", replace(ns, may_read=readable) if ns else None
        if isinstance(active, LocalSandbox) or environment == "auto":
            environment = LocalSandbox.resolve_shell_environment(command, environment)
        if environment == "wsl":
            return "wsl", ScriptWorkspace.wsl(root, cwd, readable)
        return ("cmd" if environment == "windows" else "bash"), ScriptWorkspace.host(root, cwd, readable)

    def raw_input_check(resource_check, *, python=False, force_host=False):
        async def check(args: dict):
            active = (
                await sandbox.persistent_bash_backend()
                if force_host and isinstance(sandbox, SandboxRouter)
                else getattr(sandbox, "current", sandbox)
            )
            elevate = args.get("unsandboxed", False)
            if "network_access" in args and (
                not isinstance(active, NativeSandbox) or not isinstance(args, PermissionArguments)
                or active.workspace_only or active.selection_parent is not None or force_host or elevate
                or str(args.get("__execution_origin", "")).startswith("delegate:")
                or "directory_access" in args or args.get("background") or args.get("foreground_yield_ms", 0)
            ):
                raise ToolPreparationError(ToolFailure(
                    "sandbox_denied", "network_access requires a foreground Native call in the main workspace. "
                    "Omit foreground_yield_ms or set it to 0. Do not combine with directory_access or unsandboxed.", False,
                ))
            if not isinstance(elevate, bool) or elevate and (force_host or not isinstance(active, NativeSandbox)):
                raise ToolPreparationError(ToolFailure("sandbox_denied", "unsandboxed=true requires Native execute_shell or execute_python", False))
            if "directory_access" in args and (
                elevate or force_host or not isinstance(active, NativeSandbox) or not isinstance(args, PermissionArguments)
            ):
                raise ToolPreparationError(ToolFailure(
                    "sandbox_denied", "directory_access requires a confined Native Shell or Python call", False
                ))
            workdir = args.get("workdir")
            if workdir is not None and (elevate or not isinstance(active, NativeSandbox) or python or force_host):
                raise ToolPreparationError(ToolFailure("invalid_arguments", "workdir requires an ordinary confined Native shell",
                                                      False, "Use the selected backend's project directory."))
            lifecycle = getattr(active, "persistent_context", None) if force_host else None
            pty = await lifecycle() if lifecycle else None
            stop = threading.Event()
            source = str(args.get("code" if python else "command") or "")
            environment = str(args.get("environment") or "auto").strip().lower()

            def prepare():
                plan = None
                try:
                    permit = None
                    execution_backend = active
                    if "directory_access" in args and isinstance(args, PermissionArguments):
                        args.native_directory = DirectoryPermit(active, sandbox, registry, args["directory_access"])
                    if elevate:
                        if not isinstance(args, PermissionArguments):
                            raise ValueError("One-time host execution requires a registered tool call")
                        if ("execute_python" if python else "execute_shell") in registry.policy.denied_tools:
                            raise HardlineDenied("Host execution is denied for this process")
                        permit = HostPermit(active, sandbox, registry, args, "python" if python else "shell")
                        args.native_elevation = permit
                        execution_backend = permit.host
                    # The guest and host have different Python interpreters. Only Shell has a dialect to infer.
                    shell_command = "" if python and isinstance(active, NativeSandbox) else source
                    ctx = None
                    if permit is not None:
                        ctx = host_execution.context_for(
                            execution_backend, shell_command, environment, safety_paths=registry.safety_config_paths
                        )
                    elif (
                        isinstance(active, NativeSandbox)
                        or capabilities_of(active).mounts_host_workspace
                        and not force_host
                    ):
                        ctx = host_execution.context_for(
                            active, shell_command, environment, pty=pty, safety_paths=registry.safety_config_paths,
                            shell_workdir=workdir,
                        )
                    dialect, namespace = shell_location(execution_backend, shell_command, environment, force_host, pty,
                                                        workdir=workdir, context=ctx)
                    if ctx is None:
                        root = (
                            registry.filesystem_policy.workspace
                            if registry.filesystem_policy
                            else Path(getattr(active, "workdir", ".")).resolve()
                        )
                        local_dir = (
                            pty[1]
                            if pty
                            else (None if force_host else str(Path(getattr(active, "workdir", ".")).resolve()))
                        )
                        ctx = host_execution.HostContext(
                            str(root),
                            local_dir,
                            dialect,
                            tuple(sorted(map(str, registry.safety_config_paths))),
                            pty[0] if pty else "",
                            host_execution.host_limits(active),
                        )
                    plan = host_execution.inspect_host(
                        "python" if python else "shell",
                        source,
                        ctx,
                        getattr(active, "process_guard", None) or HostProcessGuard(),
                        namespace=namespace,
                        stop=stop,
                        scanner=assess_shell,
                    )
                    if force_host and isinstance(active, NativeSandbox):
                        active.verify_pty_effects(plan)
                    plan.owner = execution_backend
                    if "network_access" in args:
                        plan.proxy_origin = origin_of(args["network_access"].get("origin"))
                        plan.findings.policy_effects.add("domain", plan.proxy_origin, True)
                    assessed = plan.shell
                    if permit is not None:
                        return plan, assessed, permit.card(plan)
                except (ParserBudgetExceeded, IncompleteShellScan, ValueError) as exc:
                    raise ToolPreparationError(
                        ToolFailure(
                            getattr(exc, "code", "shell_hardline_incomplete"),
                            str(exc),
                            False,
                            getattr(exc, "recovery_hint", "") or "Use a simpler operation or a version-checked file tool.",
                        )
                    ) from exc
                request = _execution_guard(args, resource_check, python=python, force_host=force_host)
                if plan is not None and plan.findings.notices:
                    from ..unicode_guard import sensitive_approval_text

                    extra = {kind for kind, _ in plan.findings.notices}
                    if (
                        ctx.mount is not None or ctx.native_policy or not request
                        or extra - {"invisible_unicode_obfuscation", "script_ui_control"}
                        or (plan.shell is not None and plan.shell.local_scripts)
                        or sensitive_approval_text(source)
                    ):
                        request = plan.card(request or resource_check(args))
                if assessed is None:
                    return plan, None, request
                return plan, assessed, request

            try:
                async with asyncio.timeout(30):
                    plan, assessed, request = await asyncio.to_thread(prepare)
            finally:
                stop.set()
            if isinstance(args, PermissionArguments):
                args.host_execution = plan
                if "network_access" in args:
                    try:
                        args.native_network = NetworkPermit(registry, sandbox, active, args["network_access"], plan)
                    except (ValueError, OSError) as exc:
                        raise ToolPreparationError(ToolFailure("native_network_unavailable", str(exc), False)) from exc
                if (not python and not force_host and type(active) is LocalSandbox and plan
                        and registry.approval_tier == "auto" and not (request and request.get("human_only"))):
                    from ..readonly_review import ReadIntent
                    args.read_intent = await asyncio.to_thread(ReadIntent.prepare, plan, source, args)
                if plan and plan.findings.targets:
                    args.verify_execution = plan.verify_targets
                facts = assessed.facts if assessed else None
                if (facts and assessed and plan and plan.executable and type(active) is LocalSandbox
                        and not force_host and not elevate and len(assessed.local_scripts) == 1
                        and assessed.local_scripts[0].cwd_identity is not None
                        and assessed.local_scripts[0].interpreter and not assessed.review_limit
                        and not plan.findings.notices and not request):
                    facts = replace(facts, bound_host_script=True)
                args.shell_review = facts
                if assessed is not None and pty is None and (assessed.has_candidates or assessed.review_limit):
                    def verify() -> None:
                        dialect, namespace = shell_location(active, source, environment, force_host, workdir=workdir)
                        if dialect != assessed.tree.dialect or namespace != assessed.namespace:
                            raise ValueError("The shell execution directory or namespace changed during approval")
                        assessed.verify_scripts()
                        if plan:
                            plan.verify_targets()
                    args.verify_execution = verify
            return request
        return check

    def _host_directory(args: dict) -> str:
        # The inspected execution owns the cwd. A persistent shell can have
        # changed it since launch, and a router may have another backend selected.
        plan = getattr(args, "host_execution", None)
        if plan is not None:
            return plan.context.directory or ""
        active = getattr(sandbox, "current", sandbox)
        return str(Path(getattr(active, "workdir", ".")).resolve())

    def _directory_key(directory: str) -> str:
        return hashlib.sha256(os.fsencode(directory)).hexdigest()

    def _python_permission_check(args: dict):
        if current_capabilities().isolates_host_os:
            return network_permission(args)
        code = str(args.get("code") or "")
        directory = _host_directory(args)
        return host_approvals.request(
            scope=f"host-execution:python:{_directory_key(directory)}:{hashlib.sha256(code.encode('utf-8')).hexdigest()}",
            kind="host_execution",
            operation="在受保护主机上执行 Python",
            target=directory,
            reason="Python 将在宿主机（而非隔离的 Docker 沙箱）中运行",
            detail=f"代码长度：{len(code)} 字符。",
            approval_title="在受保护主机上运行 Python",
            approval_summary=f"运行 {len(code)} 字符的 Python 程序",
            approval_effect="该代码可能读取或修改宿主机文件与进程。",
            approval_boundary="仅限本次精确的 Python 调用",
            arguments={
                "code": _bounded_python_preview(code),
                "background": str(bool(args.get("background", False))).lower(),
            },
        )

    def _shell_session_scope(command: str, environment: str, directory: str) -> tuple[str, str] | None:
        """Return a conservative Codex-style session prefix for dev commands."""
        if not directory:
            return None
        # Any shell control operator disables prefix reuse. This intentionally
        # errs on the side of another exact-command prompt, including when a
        # separator appears inside quoting that this small scanner does not
        # attempt to interpret for execution.
        if re.search(r"[&|;<>\r\n`]", command) or "$(" in command:
            return None
        try:
            tokens = [token.strip().strip('"\'') for token in shlex.split(command, posix=False)]
        except ValueError:
            return None
        if not tokens:
            return None
        executable = Path(tokens[0]).name.lower()
        prefix: list[str] | None = None
        label = ""
        if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", executable):
            if len(tokens) >= 3 and tokens[1] == "-m" and tokens[2] in {
                "pytest", "compileall", "unittest",
            }:
                prefix = tokens[:3]
            elif len(tokens) >= 2:
                script = Path(tokens[1])
                if not script.is_absolute():
                    script = Path(directory) / script
                resolved_script: Path | None = None
                try:
                    resolved_script = script.resolve()
                    workspace = Path(getattr(sandbox, "workdir", ".")).resolve()
                    inside_workspace = os.path.commonpath(
                        [str(workspace), str(resolved_script)]
                    ) == str(workspace)
                except (OSError, ValueError):
                    inside_workspace = False
                script_name = resolved_script.name.lower() if inside_workspace and resolved_script is not None else ""
                if inside_workspace and (
                    script_name.startswith("test_") or script_name.endswith("_test.py")
                ):
                    prefix = [tokens[0], "<workspace-test-script>"]
                    label = f"{tokens[0]} <any workspace test script>"
        elif executable in {"pytest", "pytest.exe", "ruff", "ruff.exe"}:
            prefix = tokens[:1]
        elif executable in {"npm", "npm.cmd", "pnpm", "pnpm.cmd", "yarn", "yarn.cmd"}:
            if len(tokens) >= 2 and tokens[1] == "test":
                prefix = tokens[:2]
            elif len(tokens) >= 3 and tokens[1] == "run" and re.match(
                r"^(?:test|lint|check|build)(?::|$)", tokens[2], re.IGNORECASE
            ):
                prefix = tokens[:3]
        elif executable in {"cargo", "go", "dotnet"} and len(tokens) >= 2:
            if tokens[1] in {"test", "check", "build"}:
                prefix = tokens[:2]
        if prefix is None:
            return None
        if not label:
            label = " ".join(prefix)
        digest = hashlib.sha256(
            f"{directory}\0{environment}\0{label}".encode("utf-8")
        ).hexdigest()
        return f"host-execution:shell-prefix:{environment}:{digest}", label

    def _shell_approval_language(
        command: str,
        environment: str,
        parts: list[str] | None = None,
        session_scope: tuple[str, str] | None = None,
    ) -> dict[str, str]:
        """Build readable copy without allowing it to change authorization."""
        operations: list[str] = []
        inspection_flags: list[bool] = []
        parsed_operations = parts if parts is not None else _compound_commands(command)
        for operation in parsed_operations or [command]:
            labels, operation_is_inspection = _shell_operation_language(operation)
            inspection_flags.append(operation_is_inspection)
            for label in labels:
                if label not in operations:
                    operations.append(label)

        operation_summary = "; ".join(operations)
        if parts is not None and len(parts) > 1:
            operation_summary += f"（{len(parts)} 项操作）"
        inspection = bool(inspection_flags) and all(inspection_flags)
        title = (
            "检查工作区状态与源码"
            if len(operations) > 1 and inspection
            else "运行主机检查命令"
            if inspection
            else "在受保护主机上运行 shell 命令"
        )
        effect = (
            "该命令看起来是检查类操作；批准前请核实展开后的完整命令。"
            if inspection
            else "该命令可能读取或修改主机状态；批准前请核实展开后的完整命令。"
        )
        boundary = f"精确命令 · {environment} · 仅本次"
        if session_scope is not None:
            boundary += f"；可选会话前缀：{session_scope[1]}"
        return {
            "approval_title": title,
            "approval_summary": operation_summary,
            "approval_effect": effect,
            "approval_boundary": boundary,
            "approval_question": f"是否允许我在宿主机上{operation_summary}？",
            "session_scope_label": session_scope[1] if session_scope is not None else "",
        }

    def _shell_permission_check(args: dict, *, force_host: bool = False):
        if (not force_host or isinstance(getattr(sandbox, "current", sandbox), NativeSandbox)) and current_capabilities().isolates_host_os:
            return network_permission(args)
        command = str(args.get("command") or "")
        environment = _persistent_bash_environment() if force_host else str(args.get("environment") or "auto")
        directory = _host_directory(args)
        session_scope = _shell_session_scope(command, environment, directory)
        inspection = getattr(args, "host_execution", None)
        tree = inspection.shell.tree if inspection and inspection.shell else None
        category = command_category([command], tree=tree)
        if category == "unknown":
            raise ToolPreparationError(ToolFailure("shell_hardline_incomplete",
                                                   "Cannot classify this shell command safely.", False))
        approvals = host_approvals
        if category:
            # No previous exact or prefix grant covers a one-call decision.
            session_scope = None
            approvals = ScopedApprovalStore(enabled=host_approvals.enabled)
        command_digest = hashlib.sha256(command.encode("utf-8")).hexdigest()
        exact_scope = f"host-execution:shell:{environment}:{_directory_key(directory)}:{command_digest}"
        if exact_scope in approvals.approved_scopes or (
            session_scope is not None
            and session_scope[0] in approvals.approved_scopes
        ):
            return None
        parts = _compound_commands(command)
        language = _shell_approval_language(command, environment, parts, session_scope)
        command_preview = _bounded_command_preview(command)
        request = approvals.request(
            scope=exact_scope,
            kind="host_execution",
            operation="在受保护主机上执行 shell 命令",
            target=command_preview,
            reason="该命令将在宿主机（而非隔离的 Docker 沙箱）中运行",
            detail=(
                f"精确命令范围；环境：{environment}；工作目录："
                f"{directory or '未知，仅限本次'}"
            ),
            **language,
            arguments={
                "command": command_preview,
                "environment": environment,
                "background": str(bool(args.get("background", False))).lower(),
            },
        )
        if request is not None:
            request["approval_workdir"] = directory
            if not directory:
                request["human_only"] = True
        if request is not None and len(parts) > 1:
            # The frontend can show exactly which independent operations are
            # covered by this prompt. Session grants remain disabled for a
            # compound command by _shell_session_scope above.
            request["compound_commands"] = [
                _bounded_command_preview(part, limit=240)
                for part in parts[:16]
            ]
            request["compound_command_count"] = len(parts)
            request["detail"] += (
                f" 复合命令共 {len(parts)} 项；操作预览已单独列出。"
            )
        if request is not None and category:
            request["consequential"] = category
        if request is not None and session_scope is not None:
            request["session_scope"] = session_scope[0]
            request["session_scope_label"] = session_scope[1]
            request["detail"] += (
                f" 选择会话授权同时允许此工作区命令前缀："
                f"{session_scope[1]}"
            )
        return request

    def _host_permission_grant(args: dict, request: dict, decision: str):
        if request.get("kind") == "native_host_once":
            if not isinstance(args, PermissionArguments) or args.native_elevation is None or not request.get("human_only"):
                raise ValueError("Unbound one-time host approval")
            args.native_elevation.grant(decision)
            return None
        if request.get("human_only") or request.get("consequential") or request.get("kind") in {
            "mounted_workspace_execution", "script_ui_control", "invisible_unicode_obfuscation", "shell_review_budget",
        }:
            return None  # The fresh answer covers this invocation only; no host scope is minted.
        grant_request = dict(request)
        if decision == "session" and request.get("session_scope"):
            grant_request["scopes"] = [
                str(request["scope"]),
                str(request["session_scope"]),
            ]
        return host_approvals.grant(args, grant_request, decision)

    def _finish_host_permission(args):
        if getattr(args, "native_network", None) is not None:
            args.native_network.finish()
        permit = getattr(args, "native_elevation", None)
        if permit is not None:
            permit.finish()

    def _python_approval_formatter(args: dict) -> dict[str, str]:
        code = str(args.get("code") or "")
        return {
            "approval_title": "在受保护主机上运行 Python",
            "approval_summary": f"运行 {len(code)} 字符的 Python 程序",
            "approval_effect": "该代码可能读取或修改宿主机文件与进程。",
            "approval_boundary": "仅限本次精确的 Python 调用",
            "approval_question": f"是否允许我在宿主机上运行这段 {len(code)} 字符的 Python 程序？",
        }

    def _shell_approval_formatter(args: dict) -> dict[str, str]:
        command = str(args.get("command") or "")
        environment = str(args.get("environment") or "auto")
        return _shell_approval_language(
            command,
            environment,
            _compound_commands(command),
            _shell_session_scope(command, environment, _host_directory(args)),
        )

    def _persistent_bash_environment() -> str:
        return "wsl" if sys.platform == "win32" else "posix"

    def _persistent_bash_permission_check(args: dict):
        return _shell_permission_check(args, force_host=True)

    def _persistent_bash_approval_formatter(args: dict) -> dict[str, str]:
        return _shell_approval_formatter({**args, "environment": _persistent_bash_environment()})

    async def _execute_python_stream(code: str, on_output):
        execute = getattr(sandbox, "execute_python_stream", None)
        if execute is not None:
            return await execute(code, on_output=on_output)
        result = await sandbox.execute_python(code)
        if result.get("output"):
            on_output("stdout", str(result["output"]))
        if result.get("error"):
            on_output("stderr", str(result["error"]))
        return result

    async def _execute_shell_stream(command: str, environment: str, on_output):
        check = goal_command_limit.get()
        token = foreground_time_limit.set(check[1] if check and check[0] == command else None)
        try:
            execute = getattr(sandbox, "execute_shell_stream", None)
            if execute is not None:
                return await execute(command, environment=environment, on_output=on_output)
            result = await sandbox.execute_shell(command, environment=environment)
        finally:
            foreground_time_limit.reset(token)
        if result.get("output"):
            on_output("stdout", str(result["output"]))
        if result.get("error"):
            on_output("stderr", str(result["error"]))
        return result

    async def _execute_persistent_bash_stream(command: str, on_output):
        execute = getattr(sandbox, "execute_persistent_bash_stream", None)
        if execute is None:
            # Keep lightweight sidecars from before the generic lifecycle.
            execute = getattr(sandbox, "execute_wsl_shell_stream", None)
        if execute is None:
            raise RuntimeError(
                "persistent Bash is unavailable while the active sandbox does not expose a sidecar"
            )
        return await execute(command, on_output=on_output)

    def _render_result(
        result: dict,
        *,
        environment: str = "",
        raise_on_failure: bool = True,
    ) -> str:
        parts = []
        if result["output"]:
            parts.append(result["output"])
        if result["error"]:
            parts.append(f"[Stderr]\n{result['error']}")
        if (
            not parts
            and not (
                result["exit_code"] != 0
                and environment
                and not raise_on_failure
            )
        ):
            parts.append(f"(Completed, exit code {result['exit_code']})")
        if result.get("artifact_path"):
            parts.append(f"[Full output artifact: {result['artifact_path']}]")
        if result.get("output_reader"):
            parts.append("[Read full output: " + json.dumps(result["output_reader"]) + "]")
        if result["exit_code"] != 0 and environment and raise_on_failure:
            resolved = result.get("environment", environment)
            raise ExecutionFailure(
                f"Shell command failed in {resolved} environment (exit code {result['exit_code']}).\n"
                + "\n".join(parts), result,
            )
        if (
            result["exit_code"] != 0
            and (not environment or not raise_on_failure)
            and not result.get("shell_reset")
        ):
            parts.append(f"[exit code: {result['exit_code']}]")
        if result.get("status") == "timed_out":
            return _StoppedExecutionResult("\n".join(parts), result)
        return ExecutionResult("\n".join(parts), result)

    async def _run_or_background(
        factory,
        *,
        kind: str,
        label: str,
        foreground_yield_ms: int,
        background: bool,
        task_id: str,
        supervisor_spec: dict | None = None,
        host_receipt=None,
        host_inspection=None,
        elevation=None,
    ):
        validate_wait_ms(foreground_yield_ms, name="foreground_yield_ms", maximum=COMMAND_FOREGROUND_MAX_MS)
        use_supervisor = (
            supervisor_spec is not None
            and (elevation is not None or background or foreground_yield_ms > 0)
        )
        if elevation is not None and not use_supervisor:
            raise ValueError("One-time host execution requires an authenticated supervisor")
        active = getattr(sandbox, "current", sandbox)
        storage = {}
        inspection = host_inspection or (host_receipt.inspection if host_receipt else None)
        if inspection and inspection.shell and inspection.shell.may_mask_pipeline_exit:
            storage["metadata"] = {"pipeline_upstream": "unverified"}
        if isinstance(active, NativeSandbox):
            directory = active.process_directory()
            storage["directory"] = directory
        if use_supervisor:
            assert supervisor_spec is not None
            if supervisor_spec["sandbox"]["type"] in {"local", "docker", "native", "native_host_once"}:
                if host_inspection is None:
                    raise RuntimeError("Missing parent host preflight")
                supervisor_spec["host_handoff"] = host_execution.transfer(host_inspection, host_receipt)
                if host_inspection.context.mount and supervisor_spec["sandbox"]["type"] == "docker":
                    supervisor_spec["sandbox"]["endpoint"] = host_inspection.context.endpoint
            if elevation is not None:
                storage["launch_permit"] = elevation
            process = await processes.start_supervised(
                supervisor_spec,
                kind=kind,
                label=label[:240],
                task_id=task_id,
                **storage,
            )
        else:
            async def keeping_output(on_output) -> dict:
                try:
                    return await factory(on_output)
                except Exception as exc:
                    # The sandbox failed after the run had written something:
                    # the failure is reported after that output, not instead of it.
                    if not process.output_chars:
                        raise
                    return processes.unfinished_result(
                        process, f"[ExecutionFailed] {type(exc).__name__}: {exc}"
                    )

            process = processes.start(
                keeping_output,
                kind=kind,
                label=label[:240],
                task_id=task_id,
                **storage,
            )
        from .registry import private_output_sink
        process.remember_private_output = private_output_sink.get()
        if background:
            processes.expose(process)
            return None, process
        try:
            completed = await processes.wait(process, foreground_yield_ms)
        except asyncio.CancelledError:
            # The call was cancelled before it returned a result or a
            # process_id, so nothing else could stop this run afterwards.
            await processes.stop_abandoned(process)
            raise
        if completed:
            processes.describe(process)
            result = process.result
            if result and process.metadata:
                result = {**result, "metadata": process.metadata}
            if result and result.get("code") == "policy_denied":
                from ..approval_policy import PolicyDenied
                detail = result.get("details") or {}
                raise PolicyDenied(detail.get("rule_id", "settings"), detail.get("cause", "matched"))
            if result and _hit_sandbox_time_limit(result):
                # The receipt must not call a stopped run completed.
                result = {**result, "status": "timed_out"}
                unlimited_when_supervised = (
                    supervisor_spec is not None
                    and supervisor_spec["sandbox"].get("timeout") is None
                )
                if not use_supervisor and unlimited_when_supervised:
                    result["error"] = (
                        f"{result['error']}. The run was in the foreground "
                        "(foreground_yield_ms=0), where the sandbox time limit applies, so it "
                        "was stopped. A positive foreground_yield_ms or background=true runs "
                        "without that limit; follow it with process_poll/process_read."
                    )
                    if kind == "shell":
                        # The agent loop forces tracked source-mutating commands to 0.
                        result["error"] += (
                            " Formatter and code-generator commands always run in the foreground."
                        )
            if result and result.get("artifact_path"):
                processes.expose(process)
                result["output_reader"] = processes.describe(process)["output_reader"]
            else:
                processes.discard_unexposed(process)
            return result, process
        else:
            processes.expose(process)
        return None, process

    def _process_result(description: dict) -> str:
        # The caller sees this status, so a run that has ended needs no later notice.
        processes.mark_reported(description)
        return ExecutionResult(processes.dumps(description), description)

    def _background_message(process, prefix: str) -> str:
        note = processes.background_note(process) if processes.background_note is not None else ""
        return f"{prefix}; " + (note or "use process_poll/process_read.")

    async def _with_receipt(receipt, fn, *args):
        with host_execution.use_receipt(receipt):
            return await fn(*args)

    async def _parent_host_check(active, kind, source, environment, receipt):
        with host_execution.use_receipt(receipt):
            return await asyncio.to_thread(host_execution.recheck, active, kind, source, environment, consume=False)

    def verify_directory(active, spec, receipt):
        if spec is not None:
            if not isinstance(active, NativeSandbox) or receipt is None or receipt.inspection.owner is not active:
                raise ValueError("Missing a verified Native directory request")
            access = active.execution_policy().directory_access
            if access is None or spec["mode"] != access.mode or Path(spec["path"]).expanduser() != Path(access.path):
                raise ValueError("Native directory request changed before execution")

    async def _network_call(active, kind, source, environment, spec, permit, receipt, task_id):
        if not isinstance(permit, NetworkPermit) or not isinstance(active, NativeSandbox):
            raise ValueError("Missing a checked Native network request.")
        permit.consume(active, spec, receipt)
        checked = await _parent_host_check(active, kind, source, environment, receipt)
        # Keep the channel in this foreground invocation. A detached supervisor
        # must never receive a copy of the live registry or its authority.
        result, _ = await _run_or_background(
            lambda output: _with_receipt(receipt, active.execute_with_network, kind, source, environment, output, permit),
            kind=kind, label=f"Native {kind} · {permit.origin}", foreground_yield_ms=0, background=False,
            task_id=task_id, host_inspection=checked,
        )
        if result is None:
            raise RuntimeError("A foreground Native network operation cannot detach.")
        review_sources.local_exit(checked.context, result)
        return _render_result(result, environment=environment if kind == "shell" else "")

    async def _execute_python(
        code: str,
        foreground_yield_ms: int = 10_000,
        background: bool = False,
        unsandboxed: bool = False,
        directory_access: dict | None = None,
        network_access: dict | None = None,
        _network_permit=None,
        _elevation=None,
        _task_id: str = "",
        _host_receipt=None,
    ) -> str:
        active = getattr(sandbox, "current", sandbox)
        verify_directory(active, directory_access, _host_receipt)
        if network_access is not None:
            return await _network_call(active, "python", code, "auto", network_access, _network_permit,
                                       _host_receipt, _task_id)
        if unsandboxed:
            if not isinstance(_elevation, HostPermit) or _elevation.native is not active or _host_receipt is None:
                raise ValueError("Missing one-time Native host permit")
            _elevation.verify_invocation("python", code, "auto", foreground_yield_ms, background)
            active = _elevation.host
            sandbox_spec = active.supervisor_spec()
        else:
            sandbox_spec = _supervisor_sandbox_spec()
        checked = await _parent_host_check(active, "python", code, "auto", _host_receipt) if isinstance(active, LocalSandbox) or capabilities_of(active).mount is not None else None
        result, process = await _run_or_background(
            lambda on_output: _with_receipt(_host_receipt, _execute_python_stream, code, on_output),
            kind="python",
            label="python code",
            foreground_yield_ms=foreground_yield_ms,
            background=background,
            task_id=_task_id,
            host_receipt=_host_receipt,
            host_inspection=checked,
            elevation=_elevation,
            supervisor_spec={
                "sandbox": sandbox_spec,
                "code": code,
            } if sandbox_spec is not None else None,
        )
        if result is None:
            return _process_result({
                **processes.describe(process),
                "message": _background_message(process, "Execution continues in the background"),
            })
        if checked and not unsandboxed:
            review_sources.local_exit(checked.context, result)
        return _render_result(result)

    async def _execute_shell(
        command: str,
        environment: str = "auto",
        foreground_yield_ms: int | None = None,
        background: bool = False,
        unsandboxed: bool = False,
        directory_access: dict | None = None,
        network_access: dict | None = None,
        _network_permit=None,
        workdir: str | None = None,
        _elevation=None,
        _task_id: str = "",
        _host_receipt=None,
        _read_intent=None,
    ) -> str | ToolFailure:
        active = getattr(sandbox, "current", sandbox)
        verify_directory(active, directory_access, _host_receipt)
        if workdir != (_host_receipt.inspection.context.shell_workdir if _host_receipt else None):
            return ToolFailure("approval_expired", "The checked Native shell working directory changed.", False)
        options: dict[str, str | int | bool] = dict(
            command=command, environment=environment, background=background,
        )
        if foreground_yield_ms is None:
            foreground_yield_ms = 10_000
        else:
            # An explicit wait requests the original execution contract even
            # when its value is equal to the default.
            options["foreground_yield_ms"] = foreground_yield_ms
        plain = not unsandboxed and directory_access is None and network_access is None and workdir is None
        query = plain and shell_queries.eligible(active, options)
        if overlapping.get() and not query:
            return ToolFailure("approval_expired", "Concurrent query changed before execution. Submit it again.", False)
        if network_access is not None:
            return await _network_call(active, "shell", command, environment, network_access, _network_permit,
                                       _host_receipt, _task_id)
        if _read_intent is not None:
            if (type(active) is not LocalSandbox or unsandboxed or background or _host_receipt is None
                    or _host_receipt.inspection.owner is not active or _host_receipt.inspection.source != command):
                return ToolFailure("approval_expired", "The approved read backend changed.", False)
            try:
                checked = await _parent_host_check(active, "shell", command, environment, _host_receipt)
                _host_receipt.consume(checked)
                result = await asyncio.to_thread(_read_intent.run, active)
            except (OSError, ValueError, subprocess.SubprocessError):
                return ToolFailure("approval_expired", "The approved read set changed.", False)
            review_sources.local_exit(checked.context, result)
            return _render_result(result, environment=environment)
        if unsandboxed:
            if not isinstance(_elevation, HostPermit) or _elevation.native is not active or _host_receipt is None:
                raise ValueError("Missing one-time Native host permit")
            _elevation.verify_invocation("shell", command, environment, foreground_yield_ms, background)
            active = _elevation.host
            sandbox_spec = active.supervisor_spec()
        else:
            sandbox_spec = _supervisor_sandbox_spec()
        checked = await _parent_host_check(active, "shell", command, environment, _host_receipt) if isinstance(active, LocalSandbox) or capabilities_of(active).mount is not None else None
        if query and checked is not None and type(active) is LocalSandbox:
            # Same final policy check and single-use receipt as a supervised command.
            # No arbitrary shell here, even if a repository shadows a system executable.
            host_execution.transfer(checked, _host_receipt)
            result = await shell_queries.run(active, command)
            review_sources.local_exit(checked.context, result)
            return _render_result(result, environment=environment)
        if plain and shell_queries.local_exclusive(active, options):
            # Worktree filters make these exclusive. Retain the approved shell
            # and its limits. A slow command yields the same running task after
            # the default wait. Explicit waits/background use the supervisor.
            sandbox_spec = None
        result, process = await _run_or_background(
            lambda on_output: _with_receipt(_host_receipt, _execute_shell_stream, command, environment, on_output),
            kind="shell",
            label=("Native → 宿主 Shell · " + hashlib.sha256(command.encode()).hexdigest()[:16] if unsandboxed else command),
            foreground_yield_ms=foreground_yield_ms,
            background=background,
            task_id=_task_id,
            host_receipt=_host_receipt,
            host_inspection=checked,
            elevation=_elevation,
            supervisor_spec={
                "sandbox": sandbox_spec,
                "command": command,
                "environment": environment,
            } if sandbox_spec is not None else None,
        )
        if result is None:
            return _process_result({
                **processes.describe(process),
                "environment": environment,
                "message": _background_message(process, "Command continues in the background"),
            })
        if checked and not unsandboxed:
            review_sources.local_exit(checked.context, result)
        return _render_result(result, environment=environment)

    async def _execute_persistent_bash(command: str, _task_id: str = "", _host_receipt=None) -> str:
        """Expose a DSH-shaped command tool without disabling Docker PTC."""
        if not command.strip():
            raise ValueError("command must be a non-empty string")
        result, process = await _run_or_background(
            lambda on_output: _with_receipt(_host_receipt, _execute_persistent_bash_stream, command, on_output),
            kind="bash",
            label=command,
            # DSH's minimal bash is a foreground tool.  Waiting here also
            # avoids leaking a process_id field into its compact schema.
            foreground_yield_ms=0,
            background=False,
            task_id=_task_id,
            host_receipt=_host_receipt,
        )
        if result is None:
            return _process_result({
                **processes.describe(process),
                "environment": _persistent_bash_environment(),
                "message": "Persistent Bash command continues in the background; use process_poll/process_read.",
            })
        # dsh's persistent bash reports non-zero exits as ordinary command
        # results. The model needs the exit code to decide whether a grep,
        # probe, or test failed; turning it into a generic tool exception loses
        # that DSH-shaped contract.
        return _render_result(
            result,
            environment=_persistent_bash_environment(),
            raise_on_failure=False,
        )

    async def _process_poll(process_id: str, wait_ms: int = 0) -> str:
        validate_wait_ms(wait_ms, name="wait_ms", maximum=POLL_MAX_MS)
        process = processes.get(process_id)
        if wait_ms and processes.status(process) == "running":
            await processes.wait(process, wait_ms)
        processes.observe(process)
        return _process_result(processes.describe(process))

    def private_log_read(args):
        try:
            proc = processes.get(args.get("process_id", ""))
        except ValueError:
            return False
        # Old, recovered logs have no live origin sink.
        return proc.remember_private_output is not None or (proc.task is None and proc.supervisor_handle is None)

    async def _process_read(
        process_id: str,
        offset: int | None = None,
        byte_offset: int | None = None,
        max_chars: int = 12_000,
        stream: str = "combined",
    ) -> str:
        if offset is not None and offset < 0:
            raise ValueError("offset must be zero or greater")
        if byte_offset is not None and byte_offset < 0:
            raise ValueError("byte_offset must be zero or greater")
        if offset is not None and byte_offset is not None:
            raise ValueError("offset and byte_offset cannot be combined")
        if max_chars < 1 or max_chars > 100_000:
            raise ValueError("max_chars must be between 1 and 100000")
        process = processes.get(process_id)
        result = processes.read(
            process,
            offset=offset,
            max_chars=max_chars,
            byte_offset=byte_offset,
            stream=stream,
        )
        from .registry import private_output_sink
        if sink := private_output_sink.get():
            sink(result["content"])
        processes.observe(process)
        # describe() refreshes the status; the reader arguments of this read say
        # where the next one continues.
        return _process_result({
            **result,
            **processes.describe(process),
            "output_reader": result["output_reader"],
        })

    async def _process_cancel(process_id: str) -> str:
        process = processes.get(process_id)
        return _process_result(await processes.cancel(process))

    async def _process_list(include_completed: bool = True) -> str:
        return processes.dumps([processes.mark_reported(item)
                                for item in processes.list(include_completed=include_completed)])

    host_option = {"type":"boolean", "default":False, "description":"Native only. Request one explicitly human-approved host execution outside the Native filesystem and network limits. Include the reason."}
    foreground_wait_validator = partial(
        _validate_wait_argument, name="foreground_yield_ms", maximum=COMMAND_FOREGROUND_MAX_MS
    )
    registry.register(ToolDef(
        name="execute_python",
        description=(
            "Run inline Python in the selected sandbox. For pytest or a named child script, use execute_shell "
            "directly with the project interpreter. Create new scripts with write_file, including temporary "
            "tests. Use edit_file/apply_patch for source edits. Computed file writes can be blocked. "
            "Long runs return a process_id "
            "after foreground_yield_ms and continue in the background. When this call may "
            "cross the host sandbox boundary, include an optional concise user-facing explanation "
            "in `reason` of why this exact operation is needed; it is shown to the user but does "
            "not change the granted permissions."
        ),
        parameters={"type": "object", "properties": {
            "code": {"type": "string", "description": "Python code"},
            "foreground_yield_ms": {
                "type": "integer", "minimum": 0, "maximum": COMMAND_FOREGROUND_MAX_MS, "default": 10000,
                "description": _FOREGROUND_YIELD_DESCRIPTION,
            },
            "background": {
                "type": "boolean", "default": False, "description": _BACKGROUND_DESCRIPTION,
            },
            "unsandboxed": host_option,
            "directory_access": DIRECTORY_SCHEMA,
            "network_access": NETWORK_SCHEMA,
            **approval_justification_schema(),
        }, "required": ["code"]},
        fn=_execute_python, sandboxed=True, risk="execute", approval="on_risk", group="code", bind_execution=bind_execution,
        argument_validator=foreground_wait_validator,
        unexpected_argument_hints={"description": "Use reason for an optional approval explanation."},
        # The selected sandbox already owns timeout/cancellation. A second
        # registry-level 30s deadline used to cut off a configured 60s run.
        timeout=None,
        manual_approval_check=raw_input_check(_python_permission_check, python=True),
        permission_check=_python_permission_check,
        permission_grant=_host_permission_grant,
        permission_finalizer=_finish_host_permission,
        approval_formatter=_python_approval_formatter,
        approval_justification=True,
    ))
    from .notebook import register_notebook_tools
    def notebook_context():
        active = getattr(sandbox, "current", sandbox)
        if not isinstance(active, LocalSandbox) and capabilities_of(active).mount is None:
            return None
        root = registry.filesystem_policy.workspace if registry.filesystem_policy else None
        return active, host_execution.context_for(active, workspace=root, safety_paths=registry.safety_config_paths)

    register_notebook_tools(registry, _execute_python, _python_permission_check, _host_permission_grant,
                            bind_execution=bind_execution, host_context=notebook_context)

    shell_description = (
        "Run a shell command and return stdout/stderr. Long runs return a process_id "
        "after foreground_yield_ms and continue in the background. "
        "Direct source rewrites through redirection, in-place shell edits, or embedded file-write "
        "APIs are blocked; use edit_file/apply_patch instead. Approved formatter and code-generator "
        "commands are allowed with automatic Git worktree change tracking and run in the foreground "
        "until the post-command snapshot is complete. "
        "Use the selected backend's project runtime for tests. On Windows Native, run python -m pytest "
        "in the verified WSL workspace. Do not install or upgrade dependencies unless the user explicitly requests it. "
        "When this call may cross the host sandbox boundary, include an optional concise user-facing "
        "explanation in `reason` of why this exact operation is needed; it is shown to the user but "
        "does not change the granted permissions"
    )
    if sys.platform == "win32" and wsl_distribution() is None:
        shell_description += (
            ". WSL is not set up on this computer. With Docker selected, commands run in the container shell. "
            "Otherwise they run in Windows cmd.exe: use its syntax and commands (dir, type, findstr, double quotes) "
            'or powershell -NoProfile -Command "...", with Windows paths. Bash and Linux commands may be missing'
        )
        environment_description = "auto uses the selected backend: cmd.exe in Local mode, the container shell in Docker."
    elif sys.platform == "win32":
        shell_description += (
            ". With Native selected, auto runs distro Bash. With Docker it uses the container shell. "
            "In Local mode, auto runs Linux-style commands in WSL Bash and all others in Windows cmd.exe"
        )
        environment_description = (
            "auto uses the selected backend. Native uses verified WSL Bash. "
            "Local accepts windows or wsl, Docker accepts posix."
        )
    else:
        shell_description += (
            ". On this POSIX host, auto uses the native POSIX shell; use environment='posix' "
            "when the target must be explicit. windows and wsl are unavailable on this host"
        )
        environment_description = (
            "Execution environment. auto uses the native POSIX shell; windows and wsl are "
            "unavailable on this host."
        )

    registry.register(ToolDef(
        name="execute_shell",
        description=(
            shell_description + ". Prefer standalone test commands to preserve exit codes. "
            "For shorter output, use the test runner's own options (e.g. pytest -q)."
        ),
        parameters={"type": "object", "properties": {
            "command": {"type": "string", "description": "Shell command"},
            "workdir": {"type": "string", "description": "Linux/WSL2 Native only. Start this call in a project "
                        "subdirectory relative to the workspace root, or its absolute guest path."},
            "environment": {
                "type": "string",
                "enum": ["auto", "windows", "wsl", "posix"],
                "default": "auto",
                "description": environment_description,
            },
            "foreground_yield_ms": {
                "type": "integer",
                "minimum": 0,
                "maximum": COMMAND_FOREGROUND_MAX_MS,
                "default": 10000,
                "description": _FOREGROUND_YIELD_DESCRIPTION,
            },
            "background": {
                "type": "boolean",
                "default": False,
                "description": _BACKGROUND_DESCRIPTION,
            },
            "unsandboxed": host_option,
            "directory_access": DIRECTORY_SCHEMA,
            "network_access": NETWORK_SCHEMA,
            **approval_justification_schema(),
        }, "required": ["command"]},
        fn=_execute_shell, sandboxed=True, risk="execute", approval="on_risk", group="code", bind_execution=bind_execution,
        shell_query=lambda args: shell_queries.eligible(getattr(sandbox, "current", sandbox), args),
        argument_validator=foreground_wait_validator,
        timeout=None,
        manual_approval_check=raw_input_check(_shell_permission_check),
        permission_check=_shell_permission_check,
        permission_grant=_host_permission_grant,
        permission_finalizer=_finish_host_permission,
        approval_formatter=_shell_approval_formatter,
        approval_justification=True,
    ))
    persistent_bash_transport = "WSL" if sys.platform == "win32" else "the native POSIX host"
    registry.register(ToolDef(
        name="bash",
        description=(
            "Run a command in the owner-scoped persistent Bash environment from the workspace. "
            "cwd and exported variables persist across calls until Minimal Mode is left or reset. "
            "This is the DSH-compatible Minimal Mode shell surface; PTC `run_code` "
            f"requires Docker. With Native selected Bash uses the verified sandbox PTY. Otherwise Bash runs through {persistent_bash_transport}, "
            "crosses the host boundary, and may require approval."
        ),
        parameters={"type": "object", "properties": {
            "command": {
                "type": "string",
                "description": "The bash command to run. Relative paths are preferred.",
            },
        }, "required": ["command"], "additionalProperties": False},
        fn=_execute_persistent_bash,
        bind_execution=partial(bind_native_inventory, sandbox),
        sandboxed=True,
        risk="execute",
        approval="on_risk",
        group="minimal",
        timeout=None,
        manual_approval_check=raw_input_check(_persistent_bash_permission_check, force_host=True),
        permission_check=_persistent_bash_permission_check,
        permission_grant=_host_permission_grant,
        approval_formatter=_persistent_bash_approval_formatter,
        expose_by_default=False,
    ))
    registry.register(ToolDef(
        name="process_poll",
        description="Check status and exit code for a background sandbox process.",
        parameters={
            "type": "object",
            "properties": {
                "process_id": {"type": "string"},
                "wait_ms": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": POLL_MAX_MS,
                    "default": 0,
                },
            },
            "required": ["process_id"],
        },
        fn=_process_poll,
        ptc_observation=True,
        argument_validator=partial(_validate_wait_argument, name="wait_ms", maximum=POLL_MAX_MS),
        risk="read",
        # Status changes over time, so identical calls in one ReAct turn must
        # not be satisfied from the registry's idempotent-result cache.
        idempotent=False,
        repeat_guard=False,
        group="code",
        timeout=None,
    ))
    registry.register(ToolDef(
        name="process_read",
        description=(
            "Read live or completed output incrementally from a background sandbox process. "
            "Without offset or byte_offset, each call continues after the previous such call "
            "(one cursor per stream). A call with offset or byte_offset reads from that "
            "position and does not move the cursor."
        ),
        parameters={
            "type": "object",
            "properties": {
                "process_id": {"type": "string"},
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Legacy character offset; prefer byte_offset for efficient explicit paging.",
                },
                "byte_offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Byte cursor returned as next_byte_offset by the previous read.",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100000,
                    "default": 12000,
                },
                "stream": {
                    "type": "string",
                    "enum": ["combined", "stdout", "stderr"],
                    "default": "combined",
                },
            },
            "required": ["process_id"],
        },
        fn=_process_read,
        unexpected_argument_hints={
            "wait_ms": (
                "Call process_poll with process_id and wait_ms to wait for status changes. "
                "Use process_read to read the available output."
            ),
        },
        private_read_check=private_log_read,
        risk="read",
        # Omitting offset and byte_offset advances the per-stream cursor.
        idempotent=False,
        repeat_guard=False,
        group="code",
        timeout=None,
    ))
    registry.register(ToolDef(
        name="process_list",
        description=(
            "List current and recovered background sandbox processes. Detached executions "
            "remain attached after backend restart while their supervisor is alive."
        ),
        parameters={
            "type": "object",
            "properties": {
                "include_completed": {"type": "boolean", "default": True},
            },
        },
        fn=_process_list,
        ptc_observation=True,
        risk="read",
        idempotent=False,
        repeat_guard=False,
        group="code",
        timeout=None,
    ))
    registry.register(ToolDef(
        name="process_cancel",
        description="Cancel one background sandbox process and wait for child cleanup.",
        parameters={
            "type": "object",
            "properties": {"process_id": {"type": "string"}},
            "required": ["process_id"],
        },
        fn=_process_cancel,
        risk="write",
        group="code",
        timeout=None,
    ))
    return processes
