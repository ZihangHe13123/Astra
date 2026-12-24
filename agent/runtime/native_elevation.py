"""Invocation-local authority for the Native tools' explicit, one-time host route."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import copy
import hashlib
import os
import socket
import sys
import threading
import uuid
from pathlib import Path

from agent.sandbox.local import LocalSandbox, _TimeLimitExceeded
from agent.sandbox.native import NativeSandbox, run_owned_job
from agent.sandbox.native_git import identity_environment
from agent.sandbox.native_probe import scratch_directory

from . import host_execution
from .approval_time import continuous_now
from .shell_hardline import HardlineDenied, fingerprint
from .tools.policy import evaluate_for_dispatch, legacy_ask_denied
from .unicode_guard import guarded_excerpt


def _display_path(value):
    # Redact per component so an ordinary absolute path remains identifiable.
    path = Path(value)
    return str(Path(*(guarded_excerpt(part, limit=100) for part in path.parts)))


class HostOnce(LocalSandbox):
    """The guarded host executor. Only an authenticated supervisor can enable its launch."""

    def __init__(self, native, policy, *, timeout):
        super().__init__(
            timeout=timeout,
            workdir=policy.workspace,
            max_output_bytes=native.max_output_bytes,
            max_memory_mb=native.max_memory_mb,
            max_cpu_seconds=native.max_cpu_seconds,
        )
        self.origin = native
        self.origin_policy = policy
        self.process_guard = native.process_guard
        self.binding = {}
        self.gate: socket.socket | None = None
        self.scratch: Path | None = None

    def supervisor_spec(self):
        return {
            "type": "native_host_once",
            "origin": self.origin.supervisor_spec(),
            "timeout": self.timeout,
            "binding": self.binding,
        }

    @classmethod
    def from_spec(cls, config, *, inherited=False):
        origin = dict(config["origin"])
        if origin.pop("type") != "native":
            raise HardlineDenied("One-time host execution requires a verified Native origin")
        native = NativeSandbox.from_spec(origin, inherited=inherited)
        host = cls(native, native.execution_policy(), timeout=config["timeout"])
        host.binding = config["binding"]
        return host

    def _checked_host(self, kind, source, environment="auto", *, pty=None):
        receipt = host_execution.current_receipt()
        if self.gate is None or self.scratch is None or not receipt or not receipt.human or pty is not None:
            raise HardlineDenied("Missing one-time human authorization for this host launch")
        checked = host_execution.recheck(self, kind, source, environment, consume=False)
        gate, self.gate = self.gate, None
        gate.sendall(bytes.fromhex(fingerprint([self.binding, checked.version])))
        if gate.recv(1) != b"G":
            raise HardlineDenied("The approving runtime closed or revoked this host launch")
        return super()._checked_host(kind, source, environment)

    async def execute_shell_stream(self, command, environment="auto", on_output=None):
        return await self._execute_once("shell", command, environment, on_output)

    async def execute_python_stream(self, code, on_output=None):
        return await self._execute_once("python", code, "auto", on_output)

    async def _execute_once(self, kind, source, environment, on_output):
        if self.gate is None or self.scratch is None:
            raise HardlineDenied("Missing the one-time host launch channel")
        checked = await asyncio.to_thread(host_execution.recheck, self, kind, source, environment, consume=False)
        executable = checked.executable or source
        git_env = await asyncio.to_thread(identity_environment, Path(self.workdir), self.scratch)
        if self.origin_policy.backend == "wsl2-bwrap":
            from agent.sandbox.native_windows_host import run_once

            with checked.pin_native_scripts():
                exit_code, stdout, stderr, expired = await run_once(
                    self, kind, executable, on_output, authorize=lambda: self._checked_host(kind, source, environment),
                    extra_env=git_env,
                )
        elif self.origin_policy.backend == "bwrap":
            from agent.sandbox import native_linux

            exit_code, stdout, stderr, expired = await native_linux.run(
                self,
                self.origin_policy,
                kind,
                executable,
                on_output,
                host_scratch=self.scratch,
                extra_env=git_env,
                authorize=lambda: self._checked_host(kind, source, environment),
            )
        else:
            argv = (
                [sys.executable, "-"]
                if kind == "python"
                else ["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c", executable]
            )
            exit_code, stdout, stderr, expired = await run_owned_job(
                self,
                self.origin_policy,
                argv,
                self.scratch,
                executable.encode() if kind == "python" else b"",
                on_output,
                authorize=lambda: self._checked_host(kind, source, environment),
                extra_env=git_env,
            )
        if expired:
            return self._time_limit_result(_TimeLimitExceeded(stdout, stderr))
        output, error = self._decode_limited(stdout, stderr)
        return {
            "output": output,
            "error": error,
            "exit_code": exit_code,
            "environment": "windows" if self.origin_policy.backend == "wsl2-bwrap" else "posix",
            "artifact_path": self._preserve_output_artifact(stdout, stderr),
        }

    def _output_directory(self):
        return self.origin.process_directory() / "output"

    def attach(self, gate, stack):
        channel = getattr(socket, "fromshare")(gate) if os.name == "nt" else socket.socket(fileno=gate)
        self.gate = stack.enter_context(channel)
        private = (
            channel.family in {socket.AF_INET, socket.AF_INET6} and channel.getpeername()[0] in {"127.0.0.1", "::1"}
            if os.name == "nt"
            else channel.family == socket.AF_UNIX
        )
        if not private or channel.type != socket.SOCK_STREAM:
            raise HardlineDenied("Invalid private supervisor channel")
        channel.settimeout(30)
        self.scratch = stack.enter_context(scratch_directory(self.origin_policy))


class HostPermit:
    def __init__(self, native, router, registry, args, kind):
        from .tools.registry import approval_conversation_scope
        from .tools.grants import current_grant_space

        self.native = native
        self.router = router
        self.registry = registry
        self.tool = "execute_" + kind
        self.conversation = registry._parent_approval_scope or approval_conversation_scope.get()
        self.grant_space = current_grant_space()
        self.call_id = args["__permission_call_id"]
        self.reason = args.get("__approval_justification") or "本次操作需要宿主权限"
        self.arguments = copy.deepcopy({k: v for k, v in args.items() if not k.startswith("_")})
        self.authority = registry.approval_owner
        self.approver = self.authority.approval_handler or self.authority.interactive_guard_handler
        self.deadline = 0.0
        self.tier_generation = registry.approval_generation
        self.selection = getattr(router, "selection_generation", 0)
        self.policy = native.execution_policy()
        foreground = args.get("foreground_yield_ms", 10000)
        background = args.get("background", False)
        self.lifetime = (
            "显式后台，持续至任务结束或取消"
            if background
            else (f"前台等待 {foreground} 毫秒，超时转后台" if foreground else "前台执行，受本次超时限制")
        )
        self.host = HostOnce(native, self.policy, timeout=None if background or foreground else native.timeout)
        self.plan = None
        self.verify_extra: Callable[[], None] | None = None
        self.host.binding = {
            "nonce": uuid.uuid4().hex,
            "call": self.call_id,
            "scope": self.conversation,
            "space": self.grant_space,
            "tool": self.tool,
            "args": fingerprint(self.arguments),
            "tier_generation": self.tier_generation,
            "selection": self.selection,
            "origin": self.policy.digest,
            "lifecycle": self.lifetime,
        }
        self.state = "prepared"
        self._state_lock = threading.Lock()

    def card(self, plan):
        self.plan = plan
        source = plan.source
        floor = plan.card()
        known = [str(b.path) for b in plan.findings.targets]
        for effect in plan.findings.versions:
            if (
                isinstance(effect, (tuple, list))
                and len(effect) > 2
                and isinstance(effect[2], str)
                and effect[2].startswith("/")
            ):
                known.append(effect[2])
        evidence = "\n".join(
            (
                "Native → 本次宿主执行 · 当前账户权限",
                "本次整段程序可读写宿主文件并联网。保留宿主硬底线，后续调用仍用 Native。",
                self.lifetime
                + " · "
                + ("Python" if self.tool == "execute_python" else "Shell / " + plan.context.dialect)
                + " · "
                + _display_path(self.host.workdir),
                "申请理由：" + guarded_excerpt(self.reason, limit=180),
                "输入："
                + guarded_excerpt(source, limit=260)
                + " · SHA-256 "
                + hashlib.sha256(source.encode()).hexdigest()[:16],
            )
        )
        if known:
            evidence += "\n已识别目标：" + "、".join(_display_path(p) for p in dict.fromkeys(known))
        if floor:
            evidence += "\n" + floor["guard_summary"]
        if len(evidence) > 1900:
            raise HardlineDenied("Too many effects to disclose in one host approval; split the call")
        return {
            "kind": "native_host_once",
            "_review_floor": "native_host_once",
            "approval_title": "允许这一次宿主执行？",
            "approval_boundary": "仅本次输入和已核对的目标",
            "operation": "单次宿主执行",
            "reason": evidence,
            "target": _display_path(self.host.workdir),
            "guard_summary": evidence,
            "approval_summary": evidence,
            "approval_effect": "本次解除 Native 的文件和网络限制",
            "arguments": {},
        }

    def grant(self, decision):
        with self._state_lock:
            if decision != "once" or self.state != "prepared" or self.plan is None:
                raise HardlineDenied("This host request requires a fresh human once decision")
            self.deadline = continuous_now() + 30
            self.state = "granted"

    def verify_live(self):
        from .tools.grants import current_grant_space
        from .tools.registry import approval_conversation_scope

        scope = self.registry._parent_approval_scope or approval_conversation_scope.get()
        if self.native.selection_parent is not None:
            parent, owner, selection = self.native.selection_parent
            if not parent.is_selected(owner) or parent.selection_generation != selection:
                raise HardlineDenied("The delegating Native sandbox selection changed")
        if (
            self.state != "granted"
            or continuous_now() >= self.deadline
            or self.tier_generation != self.registry.approval_generation
            or self.approver is not (self.authority.approval_handler or self.authority.interactive_guard_handler)
            or self.approver is not (self.registry.approval_handler or self.registry.interactive_guard_handler)
            or hasattr(self.router, "is_selected")
            and not self.router.is_selected(self.native)
            or self.selection != getattr(self.router, "selection_generation", 0)
            or getattr(self.router, "current", self.router) is not self.native
            or self.conversation != scope
            or self.grant_space != current_grant_space()
        ):
            raise HardlineDenied("The one-time host approval expired or was already consumed")
        tool = self.registry.get(self.tool)
        if tool is None:
            raise HardlineDenied("Host execution tool was withdrawn")
        decision = evaluate_for_dispatch(self.registry.policy, self.tool, tool.risk, tool.approval, args=self.arguments)
        if (
            self.tool in self.registry.policy.denied_tools
            or decision.kind == "deny"
            or (decision.kind == "ask" and legacy_ask_denied(decision.reason))
            or self.registry.hooks.dispatch_tool_decision(self.tool, self.arguments, tool).kind == "deny"
        ):
            raise HardlineDenied("Host execution was denied before dispatch")

    def verify_invocation(self, kind, source, environment, foreground, background):
        self.verify_live()
        if (
            self.tool != "execute_" + kind
            or self.plan is None
            or self.plan.source != source
            or self.arguments.get("environment", "auto") != environment
            or self.arguments.get("foreground_yield_ms", 10000) != foreground
            or self.arguments.get("background", False) != background
        ):
            raise HardlineDenied("Host execution input or lifecycle changed after approval")

    def check_inputs(self):
        self.verify_live()
        if self.verify_extra is not None:
            self.verify_extra()
        if self.native.verify_execution_policy() != self.policy or self.plan is None:
            raise HardlineDenied("Native policy or workspace changed before the one-time host launch")
        self.plan.verify_targets()
        with host_execution.use_receipt(host_execution.Receipt(self.plan, True)):
            host_execution.recheck(
                self.host, self.plan.kind, self.plan.source, self.arguments.get("environment", "auto"), consume=False
            )

    def consume(self, version):
        self.verify_live()
        if self.plan is None or bytes.fromhex(fingerprint([self.host.binding, self.plan.version])) != version:
            raise HardlineDenied("The supervisor's host execution differs from the approved input")
        with self._state_lock:
            if self.state != "granted":
                raise HardlineDenied("The one-time host approval was already consumed or withdrawn")
            self.state = "consumed"

    def finish(self):
        with self._state_lock:
            self.state = "closed"
