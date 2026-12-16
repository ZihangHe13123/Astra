"""A bounded dependency operation, discoverable outside the model's core tool set."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

import httpx

from agent.sandbox.local import SandboxError
from agent.sandbox.native import NativeSandbox
from .. import approval_policy
from ..native_artifacts import ArtifactError
from ..native_dependencies import MissingNpmManifest, Plan, install, make_plan, wsl_target
from ..native_locks import NPM
from ..tool_failure import ToolFailure
from ..unicode_guard import guarded_excerpt
from .access_scope import tool_access_scope
from .grants import current_grant_space
from .policy import evaluate_for_dispatch
from .registry import ToolDef, ToolPreparationError, ToolRegistry, approval_conversation_scope


def _dependency_failure(exc: Exception) -> ToolFailure:
    if isinstance(exc, MissingNpmManifest):
        return ToolFailure(
            "dependency_manifest_missing", str(exc), False,
            "Restore the matching package.json at the indicated workspace path or select the correct package-lock.json.",
        )
    code = "dependency_integrity" if isinstance(exc, ArtifactError) else "dependency_unavailable"
    return ToolFailure(code, str(exc), False)


def _question(plan: Plan):
    target = guarded_excerpt(plan.relative, limit=240)
    entries = plan.missing or plan.packages
    names = ", ".join(guarded_excerpt(a.label, limit=64) for a in entries[:8])
    if len(entries) > 8:
        names += f" … 共 {len(entries)} 个"
    detail = (
        f"宿主仅向 {plan.cache.origin} 请求 {len(plan.missing)} 个锁定制品，校验哈希后写入项目缓存。"
        if plan.missing else "全部来自已校验的项目缓存，本次无需联网。"
    )
    if plan.cache.origin == NPM:
        effect = "在 Native 内离线执行 npm ci，会重建 node_modules。"
        effect += "允许在沙箱内运行安装脚本。" if plan.scripts else "已关闭安装脚本。"
    else:
        effect = "在 Native 内用 uv 离线安装 wheel 到项目 .venv，可能更新其中已有的软件包。"
    summary = (
        f"{target} · 共 {len(plan.packages)} 个包\n{detail}\n{names}\n"
        f"{effect}\n计划 SHA-256 {plan.fingerprint}"
    )
    return {
        "kind": "native_dependencies", "guard_summary": summary,
        "approval_title": "允许本次依赖安装？", "reason": summary, "approval_summary": summary,
        "approval_effect": effect, "target": target, "arguments": {},
        "approval_boundary": "仅本次锁文件和制品清单，Native 仍禁止外网访问",
    }


@dataclass
class _Attempt:
    native: NativeSandbox
    scope: tuple
    plan: Plan | None = None
    args: tuple = ()
    approved: bool = False
    used: bool = False


def register_dependency_tool(registry: ToolRegistry, sandbox: Any):
    pending: ContextVar[_Attempt | None] = ContextVar("native_dependency_attempt", default=None)

    def scope():
        return (
            registry.approval_generation, registry._parent_approval_scope or approval_conversation_scope.get(),
            current_grant_space(), getattr(sandbox, "selection_generation", 0),
        )

    async def bind():
        native = getattr(sandbox, "current", sandbox)
        if not isinstance(native, NativeSandbox) or native.workspace_only:
            raise ToolPreparationError(ToolFailure(
                "sandbox_denied", "Select /sandbox native in the main workspace to manage locked dependencies.", False
            ))
        release = await sandbox.bind_execution()
        token = pending.set(_Attempt(native, scope()))

        def close():
            pending.reset(token)
            release()

        return close

    def check():
        attempt = pending.get()
        if (attempt is None or scope() != attempt.scope
                or getattr(sandbox, "current", sandbox) is not attempt.native
                or hasattr(sandbox, "is_selected") and not sandbox.is_selected(attempt.native)):
            raise ValueError("Dependency approval scope or Native selection changed")
        if registry.get("native_dependencies") is None or "native_dependencies" in registry.policy.denied_tools:
            raise ValueError("Dependency tool was withdrawn")
        current = approval_policy.current()
        if current is not None:
            current.tool_rules()
        if attempt.plan and attempt.args[1] != "plan":
            shell_access()

    def shell_access():
        shell = registry.get("execute_shell")
        allowed = tool_access_scope.get()
        if (shell is None or (allowed is not None and "execute_shell" not in allowed)
                or "execute_shell" in registry.policy.denied_tools):
            raise ValueError("Native dependency installation requires Shell access")
        registry._call_policy(shell).tool_rules()
        return shell

    def shell_policy(plan: Plan) -> bool:
        shell = shell_access()
        args = {"command": plan.command("/native-input"), "foreground_yield_ms": 0}
        policy = evaluate_for_dispatch(registry.policy, shell.name, shell.risk, shell.approval, args=args)
        hook = registry.hooks.dispatch_tool_decision(shell.name, args, shell)
        if (shell.name in registry.policy.denied_tools or policy.kind == "deny" or hook.kind == "deny"):
            raise ValueError("Shell policy denies this dependency installation")
        effects = approval_policy.Effects()
        for words in (("npm", "cache", "add"), ("npm", "ci")) if plan.cache.origin == NPM else (
            ("python", "-I", "-m", "venv"), ("uv", "pip", "install"),
        ):
            effects.add("command", words, False)
        effects.check(registry._call_policy(shell).tool_rules())
        return policy.kind == "ask" or hook.kind == "ask"

    async def prepare(args: dict):
        attempt = pending.get()
        if attempt is None:
            raise ToolPreparationError(ToolFailure("sandbox_denied", "Missing Native dispatch context", False))
        action = args.get("action", "plan")
        scripts = args.get("allow_scripts", False)
        try:
            check()
            policy = await asyncio.to_thread(attempt.native.execution_policy)
            target = None
            if policy.backend == "wsl2-bwrap" and Path(args["lockfile"]).name == "uv.lock":
                shell_access()
                target = await wsl_target(attempt.native)
            plan = await asyncio.to_thread(
                make_plan, policy, args["lockfile"], scripts, preview=action == "plan", python_target=target,
            )
            check()
            attempt.plan = plan
            attempt.args = (args["lockfile"], action, scripts, args["__permission_call_id"])
            if action == "plan":
                return None
            if action == "offline" and plan.missing:
                raise ToolPreparationError(ToolFailure(
                    "dependency_cache_miss", "Offline cache is missing " + ", ".join(a.label for a in plan.missing[:10]),
                    False, "Use install to request only the missing locked packages.",
                    details=plan.summary(),
                ))
            ask = shell_policy(plan)
            for item in plan.missing:
                approval_policy.url_boundary(item.url)
            if ask or plan.missing or plan.scripts or plan.target_stamp is not None:
                return _question(plan)
            # A fully verified cache and a fresh target require no new network or overwrite permission.
            attempt.approved = True
            return None
        except (TypeError, KeyError, AttributeError, IndexError, RecursionError) as exc:
            raise ToolPreparationError(ToolFailure("invalid_arguments", "Malformed dependency lockfile", False)) from exc
        except (ValueError, OSError, RuntimeError, SandboxError) as exc:
            raise ToolPreparationError(_dependency_failure(exc)) from exc

    def grant(args, request, decision):
        attempt = pending.get()
        if (attempt is None or not attempt.plan or not request.get("human_only")
                or request.get("kind") != "native_dependencies" or decision != "once"):
            raise ValueError("A fresh one-time dependency approval is required")
        attempt.approved = True

    async def run(lockfile: str, action: str = "plan", allow_scripts: bool = False, _permission_call_id: str = ""):
        attempt = pending.get()
        if (not attempt or not attempt.plan or attempt.used
                or attempt.args != (lockfile, action, allow_scripts, _permission_call_id)):
            return ToolFailure("approval_expired", "No matching Native dependency plan", False)
        attempt.used = True
        plan = attempt.plan
        if action == "plan":
            return json.dumps(plan.summary(), ensure_ascii=False)
        if not attempt.approved:
            return ToolFailure("approval_denied", "Dependency installation was not approved", False)
        try:
            check()
            shell_policy(plan)
            result = await install(attempt.native, plan, check)
        except (httpx.HTTPError, TimeoutError):
            return ToolFailure("dependency_download_failed", "Registry download failed or timed out. Installation did not start.", False)
        except (ValueError, OSError, RuntimeError, SandboxError) as exc:
            return _dependency_failure(exc)
        output = "\n".join(filter(None, (result["output"], result["error"])))
        if result["exit_code"] != 0:
            return ToolFailure(
                "dependency_install_failed", f"Native offline installation failed (exit {result['exit_code']}).\n{output}",
                False, "Inspect the target before retrying. Some files may already have changed.", partial=True,
            )
        return json.dumps({
            **plan.summary(), "downloaded": len(plan.missing), "installed_offline": True,
            "verified_cached": len(plan.packages), "cache_hits": len(plan.packages) - len(plan.missing),
            "output": output, "missing": 0, "missing_packages": [],
        }, ensure_ascii=False)

    registry.register(ToolDef(
        name="native_dependencies",
        description=(
            "Plan or install pinned dependencies in Native. Use the project-relative package-lock.json for npm ci "
            "or uv.lock for current-platform Python wheels into .venv. Plan inspects the private project cache. "
            "Install requests missing artifacts from npm or PyPI. Offline never downloads. Scripts default off."
        ),
        parameters={"type": "object", "properties": {
            "lockfile": {"type": "string", "description": "Workspace-relative path, e.g. ui-core/package-lock.json or uv.lock"},
            "action": {"type": "string", "enum": ["plan", "install", "offline"], "description": "Default plan"},
            "allow_scripts": {"type": "boolean", "description": "Only for npm. Run lifecycle scripts inside Native after approval."},
        }, "required": ["lockfile"], "additionalProperties": False},
        fn=run, group="code", risk="execute", approval="on_risk", sandboxed=True, cache_results=False,
        timeout=None, strict_schema=True, bind_execution=bind, private_read_check=lambda _: True,
        manual_approval_check=prepare, permission_check=lambda _: None, permission_grant=grant,
    ))
