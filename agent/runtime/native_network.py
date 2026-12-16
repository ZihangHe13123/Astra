"""Human grants for one process tree's access to one public HTTPS origin."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
from pathlib import Path

from agent.sandbox.native_policy import directory_identity
from . import approval_policy
from .approval_time import continuous_now
from .native_public_http import PublicRequest
from .unicode_guard import guarded_excerpt

NETWORK_SCHEMA = {
    "type": "object",
    "description": (
        "Native foreground only. Request a read proxy to one public HTTPS origin for this program and children. "
        "Use GET/HEAD on $ASTRA_PROXY_URL/path. On macOS also use --unix-socket \"$ASTRA_PROXY_SOCKET\" "
        "with curl or the same socket path with HTTP clients. No direct TCP, CONNECT, credentials or redirects. "
        "Incompatible with background, directory_access and unsandboxed. Omit foreground_yield_ms or use 0."
    ),
    "properties": {"origin": {"type": "string", "description": "Exact https://domain or https://domain:8443"}},
    "required": ["origin"], "additionalProperties": False,
}
MAX_REQUESTS = 32
TTL = 1800


def origin_of(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Specify one public HTTPS origin.")
    request = PublicRequest.prepare(value)
    origin = "https://" + request.host
    if request.port != 443:
        origin += f":{request.port}"
    if request.target != "/":
        raise ValueError("Use an HTTPS origin without a path, query or fragment.")
    return origin


def _owner(registry, native, context=None):
    from .tools.grants import current_grant_space
    from .tools.registry import approval_conversation_scope

    conversation = ((context.session_path, context.branch_id) if context is not None
                    else registry._parent_approval_scope or approval_conversation_scope.get())
    return (str(Path(native.workdir).resolve(strict=True)), current_grant_space(), conversation)


@dataclass(eq=False)
class Lease:
    owner: tuple
    origin: str
    boundary: tuple
    task: str
    scope: str = "pending"
    expires: float = 0


class NetworkGrants:
    """Revocation removes the exact object. Regranting cannot revive an old launch."""

    def __init__(self):
        self.entries: set[Lease] = set()

    def discard(self, matches):
        removed = {entry for entry in self.entries if matches(entry)}
        self.entries.difference_update(removed)
        return len(removed)

    def prune(self):
        now = continuous_now()
        self.discard(lambda entry: now >= entry.expires)

    def end_task(self, task):
        self.discard(lambda entry: entry.scope != "session" and entry.task == task)

    def end_session(self, space):
        self.discard(lambda entry: entry.owner[1] == space)


def network_command(router, registry, args, context=None):
    if registry is None:
        raise ValueError("Network permissions require an active tool registry.")
    owner = _owner(registry, router.current, context)
    grants = registry.grants.network
    grants.prune()
    generation = (registry.approval_generation, getattr(router, "selection_generation", 0))
    grants.discard(lambda e: e.owner == owner and e.boundary[:2] != generation)
    if args == ["network"]:
        rows = sorted(
            f"{e.origin} · {e.scope} · {max(0, int(e.expires - continuous_now()))}s"
            for e in grants.entries if e.owner == owner and e.scope != "pending"
        )
        return "\n".join(rows) or "No active Native network grants."
    if len(args) != 2 or args[0] != "revoke-network":
        raise ValueError("Use /sandbox network or /sandbox revoke-network https://domain")
    origin = origin_of(args[1])
    removed = grants.discard(lambda e: e.owner == owner and e.origin == origin)
    return f"Native network · {origin} · " + ("revoked" if removed else "no matching grant")


class NetworkPermit:
    """Never serialized to a supervisor or installed on the default sandbox."""

    def __init__(self, registry, router, native, spec, plan):
        if not isinstance(spec, dict) or set(spec) != {"origin"}:
            raise ValueError("network_access requires exactly one origin.")
        self.origin = plan.proxy_origin
        approval_policy.url_boundary(self.origin)
        self.registry, self.router, self.native = registry, router, native
        self.plan = plan
        self.tool = "execute_shell" if plan.kind == "shell" else "execute_python"
        self.owner = _owner(registry, native)
        self.grants = registry.grants.network
        self.grants.prune()
        self.boundary = self._boundary()
        self.entry = Lease(self.owner, self.origin, self.boundary, "", expires=continuous_now() + 300)
        self.grants.entries.add(self.entry)
        self.decision = ""
        self.used = False
        self.requests = 0
        self.private: Callable[[str], bool] = lambda _: False

    def _boundary(self):
        return (self.registry.approval_generation, getattr(self.router, "selection_generation", 0),
                self.plan.context.native_policy, directory_identity(Path(self.owner[0])))

    def reusable(self):
        return next((e for e in self.grants.entries
                     if e.owner == self.owner and e.origin == self.origin and e.boundary == self.boundary
                     and (e.scope == "session" or e.scope == "task" and e.task == self.entry.task)), None)

    def request(self, guard):
        source = self.plan.source
        label = "Shell" if self.plan.kind == "shell" else "Python"
        summary = (
            f"Native {label} · {self.origin} · 每次运行最多 {MAX_REQUESTS} 次 GET / HEAD\n"
            "程序及子进程可通过路径或查询参数向该站点发送工作区数据。仅允许可信程序使用。\n"
            f"本次输入 · {guarded_excerpt(source, limit=600)} · SHA-256 {hashlib.sha256(source.encode()).hexdigest()[:16]}"
        )
        boundary = "只限本次前台程序" if guard else "仅限此来源和当前项目。任务或会话授权最长 30 分钟，后续程序仍须显式申请。"
        card = {
            "kind": "native_network", "target": self.origin, "human_only": True,
            "approval_title": f"允许 Native {label} 访问 {self.origin}？",
            "approval_summary": summary, "approval_boundary": boundary,
            "approval_effect": "程序可通过请求地址外发可读数据。不会开放直接联网。",
            "approval_question": "允许程序及子进程通过 GET / HEAD 请求地址向该站点外发工作区数据吗？",
            "reason": f"Native {label} · {self.origin} · 允许程序及子进程通过请求地址外发工作区数据",
            "arguments": {},
        }
        if guard:
            card["guard_summary"] = summary + "\n" + (guard.get("guard_summary") or guard["approval_summary"])
            if guard.get("consequential"):
                card["consequential"] = guard["consequential"]
        return card

    def check(self):
        from .tools.access_scope import tool_access_scope
        from .tools.policy import evaluate_for_dispatch

        active = getattr(self.router, "current", self.router)
        if (self.registry.grants.network is not self.grants or self.entry not in self.grants.entries
                or continuous_now() >= self.entry.expires
                or self.boundary != self._boundary() or self.owner != _owner(self.registry, self.native)
                or active is not self.native or hasattr(self.router, "is_selected") and not self.router.is_selected(active)):
            raise ValueError("Native network authorization expired or was revoked.")
        tool = self.registry.get(self.tool)
        ceiling = tool_access_scope.get()
        if (tool is None or self.tool in self.registry.policy.denied_tools
                or "native_public_http" in self.registry.policy.denied_tools
                or ceiling is not None and self.tool not in ceiling):
            raise ValueError("Native network tool withdrawn.")
        if evaluate_for_dispatch(self.registry.policy, self.tool, tool.risk, tool.approval, args=self.args).kind == "deny":
            raise ValueError("Native execution was denied.")
        scope = approval_policy.current()
        if not scope or scope.tool != self.tool:
            raise ValueError("Missing Native network policy.")
        scope.check(self.args)
        for rule in scope.rules():
            if rule.kind == "tool" and rule.pattern == "native_public_http":
                raise approval_policy.PolicyDenied(rule.id)
        approval_policy.url_boundary(self.origin)

    async def approve(self, args, ask, guard, *, task_id, force, private):
        self.entry.task = task_id
        self.args = args
        self.private = private
        self.check()
        prior = None if guard or force else self.reusable()
        if prior:
            self.grants.entries.discard(self.entry)
            self.entry = prior
            self.check()
            return prior.scope
        card = self.request(guard)
        choices = ["once", "deny"] if guard else ["once", *(["task"] if self.entry.task else []), "session", "deny"]
        answer = await ask(reason=card["reason"], request=card, bypass_yolo=False, choices=choices)
        if not isinstance(answer, str) or answer not in choices[:-1]:
            return answer
        self.check()
        # Commit only when the registry dispatches the exact reviewed input.
        self.decision = answer
        self.entry.expires = continuous_now() + (300 if answer == "once" else TTL)
        return answer

    def consume(self, active, spec, receipt):
        if (self.used or (not self.decision and self.entry.scope == "pending") or active is not self.native or receipt is None
                or receipt.inspection is not self.plan or self.plan.owner is not active
                or origin_of(spec["origin"]) != self.origin):
            raise ValueError("No matching one-time Native network launch.")
        self.check()
        if self.decision:
            self.entry.scope = self.decision
        self.used = True

    def accept(self, request):
        from .tools.policy import evaluate_for_dispatch

        self.check_request(request.url)
        args = {"url": request.url, "method": request.method}
        name = "native_public_http"
        api = self.registry.get(name)
        if (name in self.registry.policy.denied_tools
                or evaluate_for_dispatch(self.registry.policy, name, "network", "on_risk", args=args).kind != "allow"
                or api is not None and self.registry.hooks.dispatch_tool_decision(name, args, api).kind != "allow"):
            raise ValueError("The public API requires independent approval or is denied.")
        if self.requests >= MAX_REQUESTS:
            raise ValueError("Native request limit reached.")
        self.requests += 1

    def check_request(self, url):
        self.check()
        if not self.used or self.private(url):
            raise ValueError("Inactive or private Native network request.")

    def finish(self):
        self.used = False
        if self.entry.scope in {"once", "pending"}:
            self.grants.entries.discard(self.entry)
