"""Guarded native toolchains bound to a verified platform policy."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .capabilities import SandboxCapabilities
from .local import LocalSandbox, _TimeLimitExceeded
from . import native_linux
from .native_ports import control_directory
from .native_policy import NativeSandboxPolicy, directory_identity, path_stamp
from .native_probe import probe, scratch_directory
from .native_seatbelt import LAUNCHER, child_environment, profile


@dataclass
class _InvocationPolicy:
    policy: NativeSandboxPolicy
    watched: dict[Path, tuple[int, int, int, int] | None] | None


_INVOCATION: ContextVar[dict[object, _InvocationPolicy] | None] = ContextVar("native_invocation", default=None)


@contextmanager
def native_invocation(*, new=False):
    """Share a policy only between the stages of one dispatch."""
    if _INVOCATION.get() is not None and not new:
        yield
        return
    token = _INVOCATION.set({})
    try:
        yield
    finally:
        _INVOCATION.reset(token)


async def bind_native_inventory(sandbox) -> Callable[[], None]:
    """Bind Native preparation without switching the selected sandbox or sidecar."""
    active = getattr(sandbox, "current", sandbox)
    return await active.bind_execution() if isinstance(active, NativeSandbox) else lambda: None


async def run_owned_job(executor, policy, argv, scratch, stdin, on_output, *, authorize=None) -> tuple[int, bytes, bytes, bool]:
    if sys.platform != "darwin":
        raise ValueError("Seatbelt jobs require macOS")
    from . import native_job

    stop = threading.Event()
    loop = asyncio.get_running_loop()

    def stream(channel, value):
        if on_output is not None:
            loop.call_soon_threadsafe(on_output, channel, value)

    def authorize_job():
        policy.verify_launch_inputs()
        if authorize is not None:
            authorize()

    execution = asyncio.create_task(
        asyncio.to_thread(
            native_job.run,
            policy.control,
            argv,
            policy.workspace,
            child_environment(scratch, Path(policy.workspace)),
            stdin=stdin,
            timeout=executor.timeout,
            cpu=executor.max_cpu_seconds,
            memory_mb=executor.max_memory_mb,
            stop=stop,
            on_output=stream,
            authorize=authorize_job,
        )
    )
    try:
        return await asyncio.shield(execution)
    except asyncio.CancelledError:
        stop.set()
        await asyncio.gather(execution, return_exceptions=True)
        raise


class NativeSandbox(LocalSandbox):
    def __init__(self, *, workdir, timeout=30, control=None, workspace_only=False, **limits):
        super().__init__(workdir=str(Path(workdir).absolute()), timeout=timeout, **limits)
        self.workspace_only = workspace_only
        self.selection_parent = None
        self._worker_origin = None
        self._control = Path(control) if control is not None else None
        self._verified: NativeSandboxPolicy | None = None
        self._inputs: NativeSandboxPolicy | None = None
        self._probe_lock = threading.RLock()
        self.unavailable_reason = ""
        self._last_verification: tuple[datetime, NativeSandboxPolicy | None, str] | None = None

    @property
    def verified(self) -> bool:
        """Whether a profile has been verified, without starting a probe."""
        return self._verified is not None

    def ensure_available(self) -> NativeSandboxPolicy:
        return self._build_policy()

    def _build_policy(self, watched=None) -> NativeSandboxPolicy:
        with self._probe_lock:
            try:
                backend = {"darwin": "seatbelt", "linux": "bwrap", "win32": "wsl2-bwrap"}.get(sys.platform)
                if backend is None:
                    raise ValueError("Native requires macOS, Linux or a verified WSL2 distribution")
                policy = NativeSandboxPolicy.build(
                    self.workdir,
                    self._control or control_directory(),
                    workspace_only=self.workspace_only,
                    backend=backend,
                    distro=native_linux.selected_distro() if backend == "wsl2-bwrap" else "",
                    watched=watched,
                )
                if backend != "seatbelt":
                    evidence = native_linux.inspect_policy(policy)
                    policy = replace(
                        policy,
                        launch_identity=evidence["identity"],
                        guest_workspace=evidence["workspace"],
                        distro=evidence["distro"],
                        system=evidence["kernel"],
                        guest_roots=tuple(map(tuple, evidence["roots"])),
                        network_reason="per-invocation network namespace; only its own loopback is reachable",
                    )
                if self._worker_origin and self._worker_origin != (policy.backend, policy.distro):
                    raise ValueError("The delegating Native platform or WSL distribution changed")
                if self._inputs != policy or self._verified is None:
                    workspace = directory_identity(Path(policy.workspace))[0] if watched is not None else None
                    before_probe = path_stamp(workspace) if workspace is not None else None
                    if backend == "seatbelt":
                        verified = probe(policy)
                    else:
                        if native_linux.inspect_policy(policy, probe=True)["identity"] != policy.launch_identity:
                            raise ValueError("Native guest changed during its isolation probe")
                        verified = policy
                    # The trusted platform probe creates and removes its test directory here.
                    if watched is not None and workspace is not None and watched.get(workspace) == before_probe:
                        watched[workspace] = path_stamp(workspace)
                    self._verified, self._inputs = verified, policy
                self.unavailable_reason = ""
                self._last_verification = (datetime.now(timezone.utc), self._verified, "")
                return self._verified
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, TypeError, AttributeError) as exc:
                self._verified = None
                self.unavailable_reason = str(exc)
                self._last_verification = (datetime.now(timezone.utc), None, self.unavailable_reason)
                raise ValueError(
                    f"Native unavailable: {exc}. Check /sandbox status or select /sandbox on or off."
                ) from exc

    async def bind_execution(self) -> Callable[[], None]:
        scope = native_invocation(new=True)
        scope.__enter__()

        def release():
            scope.__exit__(None, None, None)

        return release

    def execution_policy(self) -> NativeSandboxPolicy:
        span = _INVOCATION.get()
        if span is None:
            return self.ensure_available()
        cached = span.get(self)
        if cached is not None:
            return cached.policy
        with self._probe_lock:
            if self not in span:
                watched = {}
                span[self] = _InvocationPolicy(self._build_policy(watched), watched)
            return span[self].policy

    def _verify_launch(self, policy: NativeSandboxPolicy) -> None:
        if Path(self.workdir).resolve(strict=True) != Path(policy.workspace):
            raise ValueError("Native execution workspace changed before launch")
        if policy.backend == "wsl2-bwrap" and native_linux.selected_distro() != policy.distro:
            raise ValueError("The selected WSL2 distribution changed before launch")
        policy.verify_launch_inputs()

    def verify_execution_policy(self) -> NativeSandboxPolicy:
        policy = self.execution_policy()
        try:
            self._verify_launch(policy)
            span = _INVOCATION.get()
            witness = span[self] if span is not None else None
            if witness is not None and witness.watched is not None:
                watched = witness.watched
                if any(path_stamp(path) != stamp for path, stamp in watched.items()):
                    if self._build_policy() != policy:
                        raise ValueError("Native protected paths changed before launch")
                witness.watched = None
            return policy
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as exc:
            with self._probe_lock:
                self._verified = None
                self.unavailable_reason = str(exc)
                self._last_verification = (datetime.now(timezone.utc), None, self.unavailable_reason)
            raise

    @property
    def capabilities(self):
        return SandboxCapabilities(True, False, direct_workspace=self.workdir, allows_host_localhost=False)

    @property
    def description(self):
        last = self._last_verification
        if last is None:
            return "NativeSandbox (last verification: not yet run)"
        verified_at, policy, failure = last
        if policy is None:
            return f"NativeSandbox unavailable\nLast verification (failed) at {verified_at.astimezone().isoformat(timespec='seconds')}: {failure}"
        verification = f"Last verification (passed) at {verified_at.astimezone().isoformat(timespec='seconds')}\n"
        from agent.runtime.unicode_guard import guarded_excerpt

        def show(value, *, guest=False):
            path = PurePosixPath(value) if guest else Path(value)
            if not guest and path.is_relative_to(Path.home()):
                path = Path("~") / path.relative_to(Path.home())
            return str(type(path)(*(guarded_excerpt(part, limit=100) for part in path.parts)))

        hidden = f"Hidden workspace directories: {len(policy.hidden_directories)}\n" if policy.hidden_directories else ""
        if policy.backend != "seatbelt":
            name = f"WSL2 {policy.distro}" if policy.distro else "Linux"
            return (
                f"NativeSandbox ({name} bubblewrap, kernel {policy.system}, {policy.digest[:12]})\n{verification}"
                f"Workspace: {show(policy.workspace)} → {show(policy.guest_workspace, guest=True)}; writable roots: "
                f"{', '.join(map(show, policy.writable))}; private per-call /tmp\n{hidden}"
                "Existing instructions, Git, and runtime: read-only mounts. New instruction names: tool guards. "
                "Private files masked. Direct network and host management ports: blocked. Loopback: this invocation only. "
                "Host UNIX sockets and VSOCK: blocked."
            )
        return (
            f"NativeSandbox (macOS Seatbelt v{policy.version}, {policy.digest[:12]})\n{verification}"
            f"Writable: {', '.join(map(show, policy.writable))} and per-run scratch\n{hidden}"
            "Read-only: project instructions, Git metadata, active runtime and toolchain; private state and credentials hidden\n"
            f"External network: blocked. Host localhost: blocked ({policy.network_reason}). All management ports blocked, including {', '.join(map(str, policy.ports))}."
        )

    def process_directory(self):
        control = self._control or control_directory()
        identity = os.fsencode(Path(self.workdir).resolve())
        if sys.platform == "win32":
            distro = self._verified.distro if self._verified else native_linux.selected_distro()
            identity += b"\0" + distro.casefold().encode()
        key = hashlib.sha256(identity).hexdigest()
        return control / "jobs" / key

    def delegate_workspace(self, root, *, isolated, selection_parent=None):
        policy = self.verify_execution_policy()
        root = Path(root).resolve(strict=True)
        if not isolated:
            root = directory_identity(root)[0]
            if not any(root.is_relative_to(p) for p in policy.writable) or any(
                root.is_relative_to(path) for path, _, _ in policy.hidden_directories
            ):
                raise ValueError("Native shared Delegate must stay in an approved, visible writable workspace")
        child = NativeSandbox(
            workdir=root,
            timeout=self.timeout,
            control=policy.control,
            workspace_only=self.workspace_only or isolated or str(root) != policy.workspace,
            max_output_bytes=self.max_output_bytes,
            max_memory_mb=self.max_memory_mb,
            max_cpu_seconds=self.max_cpu_seconds,
        )
        child.selection_parent = selection_parent or self.selection_parent
        child._worker_origin = (policy.backend, policy.distro)
        child.execution_policy()
        return child

    def delegate_checkout_parent(self):
        policy = self.verify_execution_policy()
        # Put worker checkouts alongside the OS-owned control directory, outside the parent's writable roots.
        parent = Path(policy.control).parent / "org.astra.worktrees" / self.process_directory().name
        if parent.resolve() != parent or any(
            parent.is_relative_to(p) or Path(p).is_relative_to(parent) for p in (*policy.writable, *policy.private)
        ):
            raise ValueError("Cannot prove an independent Native worktree write boundary")
        return parent

    def _output_directory(self):
        return self.process_directory() / "output"

    def supervisor_spec(self):
        policy = self.execution_policy()
        return {
            "type": "native",
            "workspace_only": self.workspace_only,
            "workdir": self.workdir,
            "policy": asdict(policy),
            "timeout": None,
            "max_output_bytes": self.max_output_bytes,
            "max_memory_mb": self.max_memory_mb,
            "max_cpu_seconds": self.max_cpu_seconds,
        }

    @classmethod
    def from_spec(cls, config, *, inherited=False):
        config = dict(config)
        expected = config.pop("policy")
        sandbox = cls(control=expected["control"], **config)
        if inherited:
            span = _INVOCATION.get()
            if span is None:
                raise ValueError("The Native supervisor has no invocation scope")
            policy = NativeSandboxPolicy.from_launch_record(expected)
            sandbox._verify_launch(policy)
            span[sandbox] = _InvocationPolicy(policy, None)
        elif json.dumps(asdict(sandbox.ensure_available()), sort_keys=True) != json.dumps(expected, sort_keys=True):
            raise ValueError("The supervised Native policy changed before launch")
        return sandbox

    def _checked_host(self, kind, source, environment="auto", *, pty=None):
        plan = super()._checked_host(kind, source, environment, pty=pty)
        if pty is not None:
            self.verify_pty_effects(plan)
        return plan

    @staticmethod
    def verify_pty_effects(plan):
        if plan.context.native_platform == "wsl2-bwrap" and any(
            plan.guest_checks.get(key) for key in ("paths", "files", "scripts", "trees", "git_roots")
        ):
            raise ValueError("This WSL operation needs a fresh guest preflight; use execute_shell with environment=wsl")

    async def execute_python_stream(self, code, on_output=None):
        return await self._execute_native("python", code, "auto", on_output)

    async def execute_shell_stream(self, command, environment="auto", on_output=None):
        return await self._execute_native("shell", command, environment, on_output)

    async def _execute_native(self, kind, source, environment, on_output):
        with native_invocation():
            return await self._run_native(kind, source, environment, on_output)

    async def _run_native(self, kind, source, environment, on_output):
        checked = await asyncio.to_thread(self._checked_host, kind, source, environment)
        policy = self.execution_policy()
        if policy.digest != checked.context.native_policy:
            raise ValueError("Native policy changed after preflight")
        source = checked.executable or source
        if policy.backend != "seatbelt":
            guard = None
            if policy.backend == "wsl2-bwrap":
                from agent.runtime import mount_guest
                from agent.runtime.mounted_execution import guest_request

                guard = {
                    "worker": Path(mount_guest.__file__).read_text(encoding="utf-8"),
                    "checks": guest_request(checked),
                }
            exit_code, stdout, stderr, expired = await native_linux.run(
                self,
                policy,
                kind,
                source,
                on_output,
                notebook=checked.kind == "notebook",
                guard=guard,
            )
            if expired:
                return self._time_limit_result(_TimeLimitExceeded(stdout, stderr))
            return self._native_result(exit_code, stdout, stderr)
        args = (
            ([sys.executable, "-I", "-"] if checked.kind == "notebook" else [sys.executable, "-"])
            if kind == "python"
            else ["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c", source]
        )
        with (
            scratch_directory(policy) as scratch,
            tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=policy.control, suffix=".sb") as rules,
        ):
            rules.write(profile(policy, scratch, notebook_ipc=checked.kind == "notebook"))
            rules.flush()
            exit_code, stdout, stderr, expired = await run_owned_job(
                self,
                policy,
                [LAUNCHER, "-f", rules.name, *args],
                scratch,
                source.encode() if kind == "python" else b"",
                on_output,
            )
            if expired:
                return self._time_limit_result(_TimeLimitExceeded(stdout, stderr))
        return self._native_result(exit_code, stdout, stderr)

    def _native_result(self, exit_code, stdout, stderr):
        output, error = self._decode_limited(stdout, stderr)
        if exit_code and ("Operation not permitted" in error or "Permission denied" in error):
            error += "\nNative policy may have denied this operation. Check prior effects; protected edits use version-checked file tools."
        return {
            "output": output,
            "error": error,
            "exit_code": exit_code,
            "environment": "wsl" if sys.platform == "win32" else "posix",
            "artifact_path": self._preserve_output_artifact(stdout, stderr),
        }

    async def notebook_kernel(self, name):
        """Inspect the *guest* kernelspec before preparing a Windows-hosted WSL notebook."""
        import inspect
        from agent.runtime.notebook_worker import kernel_identity, native_kernel_manager

        policy = await asyncio.to_thread(self.execution_policy)
        if policy.backend != "wsl2-bwrap":
            raise ValueError("Guest kernel mapping requires WSL2")
        program = (
            "import sys,hashlib,json\nfrom pathlib import Path\n"
            + inspect.getsource(native_kernel_manager)
            + "\n"
            + inspect.getsource(kernel_identity)
            + "\nprint(json.dumps(kernel_identity("
            + repr(name)
            + ", native=True)))"
        )
        code, out, err, expired = await native_linux.run(self, policy, "python", program, notebook=True)
        if code or expired:
            raise ValueError(
                "Cannot verify the distro's installed Python kernel: " + err.decode(errors="replace")[-350:]
            )
        language, digest = json.loads(out)
        return language, digest

    async def persistent_context(self):
        with native_invocation():
            return await super().persistent_context()

    async def execute_persistent_bash_stream(self, command, on_output=None):
        with native_invocation():
            return await super().execute_persistent_bash_stream(command, on_output)

    def _persistent_shell(self):
        if sys.platform != "darwin":
            from .native_linux_pty import LinuxBash

            if self._persistent_bash_shell is None:
                self._persistent_bash_shell = LinuxBash(self)
            return self._persistent_bash_shell
        from .native_pty import NativeBash

        if self._persistent_bash_shell is None:
            self._persistent_bash_shell = NativeBash(self)
        return self._persistent_bash_shell
