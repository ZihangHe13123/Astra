"""Scoped Native previews and individual HTTP requests. Shell networking stays unchanged."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
from typing import Any

import h11

from agent.channels.approvals import hide_credentials
from agent.sandbox.native import NativeSandbox
from agent.sandbox.native_listeners import LOOPBACK
from agent.sandbox.native_policy import directory_identity, path_stamp
from .. import approval_policy
from ..approval_time import continuous_now
from ..native_http import ResponseRejected, json_body
from ..native_loopback import Endpoint, ServiceChanged, exchange
from ..native_preview import Preview, PreviewStore, Snapshot, snapshot
from ..native_public_http import PublicRequest, PublicTargetRejected, UnknownOutcome, exchange_public, public_arguments
from ..tool_execution import OutsideContentResult
from ..tool_failure import ToolFailure
from ..unicode_guard import guarded_excerpt
from .access_scope import tool_access_scope
from .grants import current_grant_space
from .policy import evaluate_for_dispatch
from .registry import ToolDef, ToolPreparationError, ToolRegistry, approval_conversation_scope


@dataclass
class _Call:
    native: NativeSandbox
    owner: tuple
    selection: int
    generation: int
    fingerprint: str = ""
    endpoint: Endpoint | None = None
    public: PublicRequest | None = None
    assets: Snapshot | None = None
    body: bytes = b""
    deadline: float = 0
    used: bool = False


def _fingerprint(args: dict) -> str:
    values = {k: v for k, v in args.items() if not k.startswith("_") or k == "__permission_call_id"}
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _card(kind: str, title: str, target: str, summary: str, *, human=True):
    card = {
        "kind": kind, "target": target, "approval_title": title, "reason": summary,
        "approval_summary": summary, "choices": ["once", "deny"],
        "approval_boundary": "仅限这次申请。Native Shell 和 Python 的网络权限不变。",
    }
    if human:
        card.update(guard_summary=summary, human_only=True, arguments={})
    return card


def register_local_development(registry: ToolRegistry, sandbox: Any) -> None:
    store = PreviewStore()
    registry.native_previews = store
    registry.hooks.on_session_end(store.close_all)
    pending: ContextVar[_Call | None] = ContextVar("native_local_operation", default=None)

    def owner():
        return (current_grant_space(), registry._parent_approval_scope or approval_conversation_scope.get())

    async def bind():
        native = getattr(sandbox, "current", sandbox)
        if not isinstance(native, NativeSandbox) or native.workspace_only:
            raise ToolPreparationError(ToolFailure(
                "sandbox_denied", "Use /sandbox native in the main workspace for previews and API requests.", False,
            ))
        release = await sandbox.bind_execution()
        call = _Call(native, owner(), getattr(sandbox, "selection_generation", 0), registry.approval_generation)
        token = pending.set(call)

        def finish():
            pending.reset(token)
            release()

        return finish

    def live(call: _Call, *, serving=False):
        if (registry.approval_generation != call.generation
                or getattr(sandbox, "selection_generation", 0) != call.selection
                or getattr(sandbox, "current", sandbox) is not call.native
                or hasattr(sandbox, "is_selected") and not sandbox.is_selected(call.native)
                or not serving and owner() != call.owner):
            raise ValueError("The Native approval or workspace selection changed")

    def allowed(name: str, arguments: dict, *, serving=False):
        tool = registry.get(name)
        ceiling = tool_access_scope.get()
        if (tool is None or name in registry.policy.denied_tools
                or not serving and ceiling is not None and name not in ceiling):
            raise ValueError("Native tool unavailable in this scope")
        decision = evaluate_for_dispatch(registry.policy, name, tool.risk, tool.approval, args=arguments)
        if decision.kind == "deny":
            raise ValueError("Native operation denied by policy")
        return registry._call_policy(tool).tool_rules()

    def api_allowed(endpoint: Endpoint, *, serving=False):
        args = {"url": endpoint.url, "method": "GET"}
        rules = allowed("native_local_http", args, serving=serving)
        tool = registry.get("native_local_http")
        if tool is None or registry.hooks.dispatch_tool_decision("native_local_http", args, tool).kind == "deny":
            raise ValueError("The local API is denied by a tool hook")
        for rule in rules:
            if rule.kind == "domain":
                for host in (LOOPBACK, "localhost"):
                    approval_policy.check_domain(rule, f"http://{host}:{endpoint.port}/")

    async def prepare(call: _Call, name: str, args: dict):
        live(call)
        call.fingerprint = _fingerprint(args)
        if name == "native_public_http":
            call.public = public = PublicRequest.prepare(args["url"], args.get("method", "GET"), args.get("body"))
            await asyncio.to_thread(call.native.execution_policy)
            live(call)
            details = (
                f"{public.method} {public.url}\n宿主将向公网 {public.host} 的 {public.port} 端口发送一次 HTTPS 请求。"
                "不带 Cookie 或认证头，不跟随重定向。"
            )
            if public.method not in {"GET", "HEAD"}:
                details += "\n请求可能更改远端数据，发送后不能自动撤销。"
            if public.body:
                details += "\nJSON " + public.body.decode()
            card = _card("native_public_read" if public.reviewable else "native_public_http",
                         "允许这次公网 API 请求？", public.url, details, human=not public.reviewable)
            card["reason"] = f"{public.method} HTTPS · {public.host} · {public.port}"
            return card
        if name == "native_local_http":
            method = args.get("method", "GET")
            call.body = json_body(method, args.get("body"))
            url = args["url"]
            call.endpoint = endpoint = await asyncio.to_thread(Endpoint.capture, url)
            await asyncio.to_thread(call.native.execution_policy)
            live(call)
            read = method in {"GET", "HEAD"} and "?" not in url and not call.body
            details = f"{method} {endpoint.url}\n仅本机服务 {endpoint.identity[:12]} · 一次请求，不跟随重定向，不带 Cookie 或认证头。"
            if call.body:
                details += "\nJSON " + guarded_excerpt(call.body.decode(), limit=640)
                details += " · SHA-256 " + hashlib.sha256(call.body).hexdigest()
            if method not in {"GET", "HEAD"}:
                details += "\n此请求可能修改本机服务的数据。"
            return _card("native_local_read" if read else "native_local_http", "允许这次本机 API 请求？",
                         url, details, human=not read)

        action = args["action"]
        if action != "start":
            expected = {"action", "preview_id"} if action == "stop" else {"action"}
            if {k for k in args if not k.startswith("_")} != expected:
                raise ValueError("Use only action for list, and action with preview_id for stop")
            return None
        if not args.get("directory") or "preview_id" in args:
            raise ValueError("Pass a build directory containing index.html to start a preview")
        for host in (LOOPBACK, "localhost"):
            approval_policy.url_boundary(f"http://{host}/")
        policy = await asyncio.to_thread(call.native.execution_policy)
        call.assets = assets = await asyncio.to_thread(snapshot, policy, args["directory"], registry.safety_config_paths)
        label = guarded_excerpt(str(assets.directory.relative_to(policy.workspace)), limit=240)
        duration = args.get("seconds", 600)
        expiry = "本任务结束即关闭" if args.get("lifetime", "task") == "task" else "本次回复后仍可访问，会话结束即关闭"
        summary = (
            f"仅回环地址 127.0.0.1 · {label} · {len(assets.files)} 个网页资源 · {assets.size} 字节\n"
            f"最多 {duration} 秒，{expiry}。持有链接的本机浏览器可运行页面脚本。\n快照 SHA-256 {assets.digest}"
        )
        if "api_url" in args:
            call.endpoint = await asyncio.to_thread(Endpoint.capture, args["api_url"], preview=True)
            api_allowed(call.endpoint)
            summary += (
                f"\n页面脚本可读取 GET {call.endpoint.url} 的 JSON，最多 120 次。"
                f"仅限服务 {call.endpoint.identity[:12]}，不转发凭据。"
            )
        live(call)
        return _card("native_preview", "允许临时发布本机预览？", label, summary)

    def permission(name: str):
        async def check(args: dict):
            call = pending.get()
            try:
                if call is None:
                    raise ValueError("Missing Native invocation")
                return await prepare(call, name, args)
            except (ValueError, OSError, RuntimeError, RecursionError) as exc:
                if name == "native_public_http":
                    raise ToolPreparationError(ToolFailure("public_request_unavailable", str(exc), False)) from exc
                raise ToolPreparationError(ToolFailure("local_development_unavailable", str(exc), False)) from exc
        return check

    def grant(args, request, decision):
        call = pending.get()
        if (call is None or call.used or decision != "once" or call.deadline
                or request.get("kind") not in {"native_local_read", "native_local_http", "native_preview",
                                               "native_public_read", "native_public_http"}):
            raise ValueError("Native previews and API requests require a fresh, single-use decision")
        call.deadline = continuous_now() + 30

    async def run(name: str, args: dict, call_id: str):
        call = pending.get()
        if (not call or call.used or call.fingerprint != _fingerprint({**args, "__permission_call_id": call_id})):
            return ToolFailure("approval_expired", "The approved Native operation changed.", False)
        call.used = True
        live(call)
        if name == "native_preview" and args["action"] != "start":
            selected = store.for_owner(call.owner)
            if args["action"] == "list":
                return json.dumps([p.describe() for p in selected.values()])
            preview = selected.get(args["preview_id"])
            if preview is None:
                return ToolFailure("preview_unavailable", "No such active preview in this conversation.", False)
            preview.close()
            return json.dumps({"stopped": preview.id})

        def check():
            live(call)
            allowed(name, args)
            if not call.deadline or continuous_now() >= call.deadline:
                raise ValueError("The Native authorization expired")
            if name == "native_public_http":
                scope = approval_policy.current()
                if (scope is None or scope.tool != name
                        or scope.review_current is not None and not scope.review_current()
                        or scope.private_egress is not None and scope.private_egress()):
                    raise ValueError("Public request authorization changed before dispatch")
                scope.check(args)

        check()
        settings_stamp = path_stamp(registry.installation_rules.path)
        policy = await asyncio.to_thread(call.native.verify_execution_policy)
        if name in {"native_local_http", "native_public_http"}:
            if name == "native_public_http":
                assert call.public is not None
                reply = await exchange_public(call.public, check)
                source = "public HTTPS response"
            else:
                assert call.endpoint is not None
                reply = await exchange(call.endpoint, args.get("method", "GET"), call.body, check)
                source = "local HTTP response"
            return OutsideContentResult(json.dumps({
                "status": reply.status, "content_type": reply.media,
                "body": hide_credentials(reply.content.decode("utf-8", "replace")),
            }, ensure_ascii=False), source)

        assets = call.assets
        assert assets is not None
        fresh = await asyncio.to_thread(snapshot, policy, args["directory"], registry.safety_config_paths)
        if fresh.identity != assets.identity or fresh.digest != assets.digest:
            raise ValueError("Preview files changed during approval. Request a fresh snapshot.")
        endpoint = call.endpoint
        if endpoint:
            await asyncio.to_thread(endpoint.verify)
            api_allowed(endpoint)
        check()

        def serving():
            nonlocal settings_stamp
            live(call, serving=True)
            rules = allowed("native_preview", args, serving=True)
            # A directory just hidden in settings must stop being visible through an old URL.
            current = path_stamp(registry.installation_rules.path)
            if current != settings_stamp:
                policy.verify_launch_inputs()
                settings_stamp = current
            if directory_identity(assets.directory) != assets.identity:
                raise ValueError("The preview directory changed")
            for rule in rules:
                if rule.kind == "path_prefix":
                    approval_policy.check_path(rule, assets.directory, tree=True)
                if rule.kind == "domain":
                    for host in (LOOPBACK, "localhost"):
                        approval_policy.check_domain(rule, f"http://{host}/")

        def api_check():
            if endpoint:
                api_allowed(endpoint, serving=True)

        call.native.on_native_exit(store.close_all)
        preview = Preview(store, call.owner, assets, endpoint, args.get("lifetime", "task"),
                          args.get("seconds", 600), serving, api_check)
        result = await preview.open()
        return json.dumps(result, ensure_ascii=False)

    def handler(name: str):
        async def invoke(_permission_call_id: str = "", **args):
            try:
                return await run(name, args, _permission_call_id)
            except ServiceChanged as exc:
                return ToolFailure("approval_expired", str(exc), False)
            except PublicTargetRejected as exc:
                return ToolFailure("public_target_denied", str(exc), False)
            except ResponseRejected as exc:
                code = "public_response_rejected" if name == "native_public_http" else "local_service_failed"
                return ToolFailure(code, str(exc), False)
            except UnknownOutcome:
                raise  # The registry preserves unknown-outcome and no-replay semantics.
            except (OSError, h11.ProtocolError, TimeoutError) as exc:
                if name == "native_public_http":
                    return ToolFailure("public_request_failed", f"Public HTTPS request failed ({type(exc).__name__}).", False)
                return ToolFailure("local_service_failed", f"Local operation failed ({type(exc).__name__}).", False,
                                   "Check the service state before any retry. A request may already have arrived.")
            except (ValueError, RuntimeError) as exc:
                return ToolFailure("approval_expired", str(exc), False)
        return invoke

    for name, description, required, properties in [
        ("native_preview",
         "Serve a Vite/React build or static index.html snapshot on loopback only. Build inside Native first. "
         "Start defaults to task lifetime. Choose session for a link the user can open after this reply. "
         "List or stop previews in this conversation. One optional /api/... GET route can return local JSON.",
         ["action"], {
             "action": {"type": "string", "enum": ["start", "list", "stop"]},
             "directory": {"type": "string", "description": "Workspace-relative web root, e.g. dist or build"},
             "seconds": {"type": "integer", "minimum": 1, "maximum": 1800, "description": "Default 600"},
             "lifetime": {"type": "string", "enum": ["task", "session"]},
             "api_url": {"type": "string", "description": "Exact http://127.0.0.1:PORT/api/path, no query"},
             "preview_id": {"type": "string", "description": "Required only for stop"},
         }),
        ("native_local_http",
         "Make one approved HTTP request to an existing loopback-only development service. "
         "No redirects, custom headers, cookies or credentials. Returns text or JSON up to 1 MiB.",
         ["url"], {
             "url": {"type": "string", "description": "Explicit http://127.0.0.1:PORT/path or localhost, IPv4 only"},
             "method": {"type": "string", "enum": ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]},
             "body": {"type": "object", "description": "Optional JSON object for POST, PUT or PATCH, up to 16 KiB"},
         }),
        ("native_public_http",
         "Make one approved public HTTPS API request in Native. Use a public DNS name, port 443 or 8443, "
         "a plain unencoded path and optional simple query. No IP literals, credentials, custom headers, "
         "redirects or retries. Returns text or JSON up to 1 MiB. Shell and Python remain offline.",
         ["url"], {
             "url": {"type": "string", "description": "Exact https://domain/path, up to 512 ASCII characters"},
             "method": {"type": "string", "enum": ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]},
             "body": {"type": "object", "description": "Optional non-sensitive JSON for POST, PUT or PATCH, up to 1024 bytes"},
         }),
    ]:
        registry.register(ToolDef(
            name=name, description=description, fn=handler(name),
            parameters={"type": "object", "properties": properties, "required": required, "additionalProperties": False},
            group="code", risk="execute" if name == "native_preview" else "network", approval="on_risk",
            argument_persistence="request_local" if name == "native_public_http" else "durable",
            argument_redactor=public_arguments if name == "native_public_http" else None,
            timeout=None, cache_results=False, strict_schema=True, checks_network_hops=True,
            permission_authoritative=True, owns_session_grants=True, bind_execution=bind,
            permission_check=permission(name), permission_grant=grant, private_read_check=lambda _: True,
        ))
