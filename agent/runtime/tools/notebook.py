"""Notebook execution reuses code-tool approval and background lifecycle."""

import asyncio
import os
from dataclasses import replace
from pathlib import Path, PurePosixPath
import uuid

from .. import host_execution
from ..approval_policy import path_boundary
from ..shell_hardline import Findings, HardlineDenied, HardlineIncomplete, HostPaths, PythonState, python_effects
from ..shell_parse import Dialect
from typing import cast
from ..shell_scripts import ScriptWorkspace
from ..self_protection import HostProcessGuard
from ..tool_failure import ToolFailure
from .registry import PermissionArguments, ToolPreparationError

from .registry import ToolDef, approval_justification_schema


def notebook_code(args):
    config = {
        "path": args["path"],
        "output_path": args.get("output_path", ""),
        "start_cell": args.get("start_cell", 1),
        "end_cell": args.get("end_cell", 0),
        "skip_cells": args.get("skip_cells", []),
        "cell_timeout": args.get("cell_timeout", 600),
        "kernel_name": args.get("kernel_name", ""),
    }
    config.update(
        {
            k: args[k]
            for k in (
                "source_sha256",
                "source_version",
                "source_resolved",
                "output_resolved",
                "output_parent",
                "kernel_digest",
                "native_ipc",
                "native_loopback",
                "wsl_drive_output",
                "cell_programs",
                "selected_cells",
            )
            if k in args
        }
    )
    worker = Path(__file__).resolve().parent.parent / "notebook_worker.py"
    prelude = ""
    if "source_sha256" in config and not args.get("mounted"):
        from .. import approved_file_write

        prelude = (
            f"import runpy\n_host_pin_directory = runpy.run_path({approved_file_write.__file__!r})['pin_directory']\n"
        )
    return prelude + worker.read_text(encoding="utf-8") + "\nrun_notebook(" + repr(config) + ")\n"


def _config(args, directory, *, native=None):
    from ..notebook_worker import read_selection, kernel_identity

    def at(raw):
        return str(Path(directory) / Path(raw).expanduser())

    source = Path(at(args["path"]))
    config = {
        "path": str(source),
        "output_path": at(args["output_path"])
        if args.get("output_path")
        else str(source.resolve().with_name(source.stem + ".executed-" + uuid.uuid4().hex[:8] + ".ipynb")),
        "start_cell": args.get("start_cell", 1),
        "end_cell": args.get("end_cell", 0),
        "skip_cells": args.get("skip_cells", []),
        "cell_timeout": args.get("cell_timeout", 600),
        "kernel_name": args.get("kernel_name", ""),
    }
    if native is not None:
        for field in ("path", "output_path"):
            path = Path(config[field]).resolve()
            if (not any(path.is_relative_to(p) for p in native.writable)
                or any(path.is_relative_to(p) for p in native.private)
                or field == "output_path" and any(path.is_relative_to(p) for p in native.readonly)):
                raise ValueError("Native Notebook source and output must be in the authorized workspace")
            config["source_resolved" if field == "path" else "output_resolved"] = str(path)
        config["native_ipc"] = True
        if native.backend == "bwrap":
            config["native_loopback"] = True
    path_boundary(source)
    path_boundary(config["output_path"])
    actual, output, _, chosen, checksum, kernel, source_version = read_selection(config)
    parent = output.parent.stat()
    config.update(
        selected_cells=[i + 1 for i in chosen],
        source_resolved=str(actual),
        source_version=source_version,
        source_sha256=checksum,
        output_resolved=str(output),
        output_parent=[parent.st_dev, parent.st_ino],
        kernel_name=kernel,
        kernel_digest=kernel_identity(kernel, native=native is not None)[1],
    )
    return config


def _wsl_unc_drive(drive: str) -> bool:
    from agent.sandbox.native_bwrap import windows_identity

    return windows_identity(drive).startswith("\\\\wsl$\\")


def _mounted_selection(config, mount, context=None):
    from ..notebook_worker import read_selection

    source_name, source_guest, source, links = mount.resolve(config["path"], None)
    output_name, output_guest, output, output_links = mount.resolve(config["output_path"], None)
    if source is None or output is None or not mount.writable:
        raise HardlineIncomplete("Notebook input and new output require a verified writable workspace mount")
    host_config = {k: v for k, v in config.items() if k not in {"source_resolved", "output_resolved"}}
    host_config.update(path=str(source), output_path=str(output))
    from contextlib import ExitStack

    with ExitStack() as pins:
        pinned_unc = None
        if context is not None and context.native_platform == "wsl2-bwrap":
            from agent.sandbox.capabilities import NativeWorkspaceMount

            if not isinstance(mount, NativeWorkspaceMount):
                raise HardlineIncomplete("Missing verified WSL notebook mapping")
            actual, dest = source.resolve(strict=True), output.resolve()
            roots = [Path(m.host) for m in mount.views()]
            if (
                not any(actual.is_relative_to(r) for r in roots)
                or not any(dest.is_relative_to(r) for r in roots)
                or any(p.is_relative_to(h) for p in (actual, dest) for h in map(Path, context.private_reads))
                or any(dest.is_relative_to(h) for h in map(Path, context.native_readonly))
                or actual.stat().st_nlink > 1
            ):
                raise HardlineDenied("WSL Notebook source or destination is outside the authorized file boundary")
            if os.name == "nt":
                from ..approved_file_write import _windows_directory

                for ancestor in reversed(actual.parents):
                    pins.enter_context(_windows_directory(ancestor))
                pins.enter_context(_windows_directory(actual, freeze_contents=True))
                if _wsl_unc_drive(actual.drive):
                    pinned_unc = actual
            host_config.update(source_resolved=str(actual), output_resolved=str(dest))
        path_boundary(source)
        path_boundary(output)
        _, _, nb, cells, checksum, kernel, version = read_selection(host_config, pinned_wsl_unc=pinned_unc)
    parent = output.parent.stat()
    stamp = [version, [parent.st_dev, parent.st_ino], repr(links), repr(output_links)]
    if config.get("mounted_version", stamp) != stamp:
        raise HardlineIncomplete("Mounted notebook, link or output directory changed after approval")
    return source_guest, output_guest, nb, cells, checksum, kernel, stamp, output


def _mounted_config(args, ctx):
    base = PurePosixPath(ctx.directory)
    path = base / args["path"]
    output = (
        base / args["output_path"]
        if args.get("output_path")
        else path.with_name(path.stem + ".executed-" + uuid.uuid4().hex[:8] + ".ipynb")
    )
    config: dict = dict(
        path=str(path),
        output_path=str(output),
        start_cell=args.get("start_cell", 1),
        end_cell=args.get("end_cell", 0),
        skip_cells=args.get("skip_cells", []),
        cell_timeout=args.get("cell_timeout", 600),
        kernel_name=args.get("kernel_name", ""),
        mounted=True,
    )
    source, dest, _, cells, checksum, kernel, stamp, host_output = _mounted_selection(config, ctx.mount, ctx)
    if ctx.native_platform == "wsl2-bwrap" and host_output.drive.endswith(":"):
        config["wsl_drive_output"] = True
    config.update(
        source_sha256=checksum,
        source_resolved=str(source),
        output_resolved=str(dest),
        kernel_name=kernel,
        selected_cells=[i + 1 for i in cells],
        mounted_version=stamp,
    )
    return config


def inspect_notebook(config, context, guard, paths, namespace=None):
    from ..notebook_worker import read_selection, kernel_identity
    from ..shell_scripts import commands_in_workspace

    if context.mount:
        source, output, nb, cells, _, kernel, _, _ = _mounted_selection(config, context.mount, context)
        language = config["kernel_language"]
        paths.checks["owned_outputs"].append(str(output))
    else:
        source, output, nb, cells, _, kernel, _ = read_selection(config)
        language, kernel_digest = kernel_identity(kernel, native=config.get("native_ipc") is True)
        if kernel_digest != config["kernel_digest"]:
            raise HardlineIncomplete("Notebook kernel changed after approval")
    ns = (
        replace(namespace, cwd=source.parent)
        if namespace
        else ScriptWorkspace.host(Path(context.workspace), source.parent)
    )
    found = Findings()
    python_state = PythonState(source.parent)
    python_kernel = language in {"python", "python3", "ipython"}
    if sum(len(nb.cells[i].source.encode("utf-8")) for i in cells) > 256 * 1024:
        raise HardlineIncomplete("Selected notebook code exceeds the host inspection limit")
    if python_kernel and guard is not None:
        guard.check_python("\n".join(nb.cells[i].source for i in cells if not nb.cells[i].source.startswith("%%")))
    found.policy_effects.path(str(source), source.parent, context.dialect, ns, paths)
    found.policy_effects.path(str(output), source.parent, context.dialect, ns, paths)
    paths.target(found, str(output), source.parent, context.dialect, ns, "创建 Notebook 副本", literal=True)
    for i in cells:
        code = nb.cells[i].source
        magic = ""
        shell_language = language
        if python_kernel and code.startswith(("%%bash\n", "%%sh\n")):
            magic, code = code.split("\n", 1)
            shell_language = magic[2:]
        if python_kernel and not magic:
            result = python_effects(code, python_state.cwd, ns, paths, guard, state=python_state)
            executable = result.rewrite(code) if result.edits else None
        elif shell_language in {"bash", "sh", "powershell"}:
            scoped = replace(ns, cwd=python_state.cwd) if magic else ns
            ctx = replace(
                context, directory=str(scoped.cwd) if scoped.cwd else None, dialect=cast(Dialect, shell_language)
            )
            plan = host_execution.inspect_host(
                "shell", code, ctx, guard, namespace=scoped, mounted_paths=paths if context.mount else None
            )
            if plan.shell is None or os.name == "nt" and plan.shell.local_scripts:
                raise HardlineIncomplete("Cannot pin the named script in this kernel; use the shell tool")
            result, executable = plan.findings, plan.executable
            found.versions.append(("cell_shell", i, plan.version))
            if not magic and any(
                inv.program in {"cd", "pushd", "popd", "set-location", "chdir", "sl", "eval", "source", "."}
                for _, inv, _, _ in commands_in_workspace(plan.shell.tree, ns)
            ):
                # A persistent shell kernel can change cwd between cells.
                ns = replace(ns, cwd=None)
        else:
            raise HardlineIncomplete("Cannot verify cells in the selected notebook kernel: " + language)
        found.policy_effects.extend(result.policy_effects)
        for kind, message in result.notices:
            found.add(kind, f"单元 {i + 1} · {message}")
        found.bind_paths(result.bound_paths)
        found.versions.extend(result.versions)
        if executable is not None:
            found.cell_programs[str(i)] = (magic + "\n" if magic else "") + executable
    return found


def check_direct_notebook(args, source, output):
    ctx = host_execution.HostContext(str(source.parent), str(source.parent), "bash")
    from ..notebook_worker import kernel_identity

    config = {
        **args,
        "path": str(source),
        "output_path": str(output),
        "kernel_digest": kernel_identity(args["kernel_name"])[1],
    }
    if config.get("cell_programs"):
        raise HardlineDenied("Prepared notebook writes require a bound host launch")
    result = inspect_notebook(config, ctx, HostProcessGuard(), HostPaths(source.parent))
    if result.notices:
        raise HardlineDenied("Notebook requires one-time human approval through notebook_execute")
    return result.cell_programs


def _selection_summary(config):
    from ..unicode_guard import guarded_excerpt

    cells = ", ".join(map(str, config["selected_cells"]))
    return (
        f"{guarded_excerpt(Path(config['path']).name)} · 单元 {cells} · kernel {guarded_excerpt(config['kernel_name'])}"
        f" · 新建 {guarded_excerpt(Path(config['output_path']).name)}"
    )


def register_notebook_tools(
    registry, execute_python, permission_check, permission_grant, *, bind_execution=None, host_context=None
):
    async def execute(
        path,
        output_path="",
        start_cell=1,
        end_cell=0,
        skip_cells=None,
        cell_timeout=600,
        kernel_name="",
        foreground_yield_ms=10000,
        background=False,
        _task_id="",
        _host_receipt=None,
    ):
        args = {
            "path": path,
            "output_path": output_path,
            "start_cell": start_cell,
            "end_cell": end_cell,
            "skip_cells": skip_cells or [],
            "cell_timeout": cell_timeout,
            "kernel_name": kernel_name,
        }
        if _host_receipt is not None:
            args = _host_receipt.inspection.notebook
            return await execute_python(
                notebook_code(args),
                foreground_yield_ms=foreground_yield_ms,
                background=background,
                _task_id=_task_id,
                _host_receipt=_host_receipt,
            )
        return await execute_python(
            notebook_code(args), foreground_yield_ms=foreground_yield_ms, background=background, _task_id=_task_id
        )

    def permission(args):
        plan = getattr(args, "host_execution", None)
        chosen = plan.notebook if plan is not None and plan.notebook is not None else args
        if plan is not None and plan.context.mount:
            from ..mounted_execution import network_permission
            request = network_permission(args)
            if request is not None:
                request["approval_summary"] += " · " + _selection_summary(chosen)
            return request
        request = permission_check({**args, "code": notebook_code(chosen)})
        if request:
            summary = f"执行 {args['path']} 的指定 cell"
            if "selected_cells" in chosen:
                summary = _selection_summary(chosen)
            request.update(
                approval_title="执行 Notebook",
                approval_summary=summary,
                approval_effect="Notebook 代码会在所选环境运行；新文件保留输出，原文件不改。",
                arguments={k: v for k, v in args.items() if not k.startswith("_")},
            )
        return request

    async def manual(args):
        if host_context is None or (bound := host_context()) is None:
            return None
        active, ctx = bound

        def inspect(config):

            access = registry.filesystem_policy

            def readable(path):
                return (
                    access is None
                    or access.permission_request(str(path), write=False, operation="Inspect local script") is None
                )

            ns = ctx.namespace()
            if ns is not None:
                ns = replace(ns, may_read=readable)
            plan = host_execution.inspect_host(
                "notebook", notebook_code(config), ctx, getattr(active, "process_guard", None), notebook=config, namespace=ns
            )
            plan.owner = active
            return plan

        try:
            if ctx.mount:
                config = await asyncio.to_thread(_mounted_config, args, ctx)
                if ctx.native_platform == "wsl2-bwrap":
                    config.update(native_ipc=True, native_loopback=True)
                    config["kernel_language"], config["kernel_digest"] = await active.notebook_kernel(
                        config["kernel_name"]
                    )
                else:
                    from agent.sandbox.docker_endpoint import bind_endpoint

                    with bind_endpoint(ctx.endpoint):
                        config["kernel_language"], config["kernel_digest"] = await active.notebook_kernel(
                            config["kernel_name"]
                        )
            else:
                policy = await asyncio.to_thread(active.execution_policy) if ctx.native_policy else None
                config = await asyncio.to_thread(_config, args, ctx.directory, native=policy)
            plan = await asyncio.to_thread(inspect, config)
        except (ValueError, OSError, ImportError) as exc:
            raise ToolPreparationError(
                ToolFailure(getattr(exc, "code", "shell_hardline_incomplete"), str(exc), False,
                            getattr(exc, "recovery_hint", ""))
            ) from exc
        if isinstance(args, PermissionArguments):
            args.host_execution = plan
        if not plan.findings.notices:
            return None
        normal = permission(args) or {"approval_summary": _selection_summary(plan.notebook)}
        return plan.card(normal)

    registry.register(ToolDef(
        name="notebook_execute",
        description=("Execute an .ipynb in a fresh Jupyter kernel using the selected sandbox. "
                     "Cell indices count ALL cells, 1-based inclusive; end_cell=0 means last cell. "
                     "Earlier cells are NOT automatically run; start from 1 for dependencies. "
                     "Writes a NEW notebook, clears stale outputs in that copy, preserves partial "
                     "results on failure and reports each cell. Existing output files are refused. "
                     "Requires nbclient/nbformat and the selected kernel; never installs dependencies. "
                     "Use process_poll/process_read/process_cancel for returned background process_id. "
                     "kernel_name selects an installed kernelspec; it is not a Python executable path."),
        parameters={"type": "object", "properties": {
            "path": {"type": "string"},
            "output_path": {"type": "string", "default": ""},
            "start_cell": {"type": "integer", "minimum": 1, "default": 1},
            "end_cell": {"type": "integer", "minimum": 0, "default": 0},
            "skip_cells": {"type": "array", "items": {"type": "integer", "minimum": 1}, "default": []},
            "cell_timeout": {"type": "integer", "minimum": 1, "maximum": 86400, "default": 600},
            "kernel_name": {"type": "string", "default": ""},
            "foreground_yield_ms": {
                "type": "integer", "minimum": 0, "maximum": 90000, "default": 10000,
                "description": (
                    "How long to wait for the run, in milliseconds, before returning a process_id "
                    "and letting it continue. 0 does not yield: the run stays in the foreground "
                    "and is stopped at the sandbox time limit. On the host sandbox a positive "
                    "value or background=true runs without that limit; the Docker sandbox "
                    "applies it to every run."
                ),
            },
            "background": {
                "type": "boolean", "default": False,
                "description": "Return immediately with a process_id.",
            },
            **approval_justification_schema(),
        }, "required": ["path"]},
        fn=execute, sandboxed=True, risk="execute", approval="on_risk", group="code",
        timeout=None, manual_approval_check=manual, permission_check=permission, permission_grant=permission_grant, bind_execution=bind_execution,
        approval_justification=True,
        # Opt-in with AGENT_TOOL_EXPOSE=notebook_execute; notebooks otherwise run
        # through execute_shell with the kernel's own environment.
        expose_by_default=False,
    ))
