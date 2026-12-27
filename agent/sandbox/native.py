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
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Literal

from .base import execution_timeout
from .capabilities import SandboxCapabilities
from .local import LocalSandbox, _TimeLimitExceeded
from . import native_job, native_linux
from .native_ports import control_directory
from .native_policy import DirectoryAccess, NativeSandboxPolicy, directory_identity, path_stamp
from .native_probe import probe, scratch_directory
from .native_seatbelt import LAUNCHER, child_environment, profile


@dataclass
class _InvocationPolicy:
    policy: NativeSandboxPolicy
    watched: dict[Path, tuple[int, int, int, int] | None] | None
    check_access: Callable[[], None] | None = None


_INVOCATION: ContextVar[dict[object, _InvocationPolicy] | None] = ContextVar("native_invocation", default=None)


def _inventory_changed(watched) -> bool:
    same_leaf = getattr(watched, "same_leaf", None)

    def changed(entries):
        for path, stamp in entries:
            current = path_stamp(path)
            if current != stamp and not (same_leaf and same_leaf(path, current)):
                return True
        return False

    if sys.platform != "win32" or len(watched) < 512:
        return changed(watched.items())
    # A Windows checkout may have thousands of directory identities. Re-read
    # every witness from the filesystem before accepting the original inventory.
    from concurrent.futures import ThreadPoolExecutor

    entries = list(watched.items())
    workers = 8 if len(entries) >= 4096 else 4
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return any(pool.map(changed, (entries[i::workers] for i in range(workers))))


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


async def run_owned_job(executor, policy, argv, scratch, stdin, on_output, *, authorize=None, extra_env=None):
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
            {**child_environment(scratch, Path(policy.workspace), policy.toolchain), **(extra_env or {})},
            stdin=stdin,
            timeout=execution_timeout(executor.timeout),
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


def _entries(path) -> frozenset[tuple[str, bool]]:
    with os.scandir(path) as listing:
        return frozenset((entry.name, entry.is_dir(follow_symlinks=False)) for entry in listing)


class NativeSandbox(LocalSandbox):
    def __init__(self, *, workdir, timeout=30, control=None, workspace_only=False, **limits):
        super().__init__(workdir=str(Path(workdir).absolute()), timeout=timeout, **limits)
        self.workspace_only = workspace_only
        self.selection_parent = None
        self._worker_origin = None
        self._local_services: set[Callable[[], None]] = set()
        self._control = Path(control) if control is not None else None
        self._verified: NativeSandboxPolicy | None = None
        self._inputs: NativeSandboxPolicy | None = None
        self._probe_lock = threading.RLock()
        self._wsl_verifier: native_linux.WSLVerifier | None = None
        self._inventory = None
        if os.name == "nt" and sys.platform == "win32":
            from .native_windows_inventory import WindowsInventory

            self._inventory = WindowsInventory()
        self.unavailable_reason = ""
        self._last_verification: tuple[datetime, NativeSandboxPolicy | None, str] | None = None

    @property
    def verified(self) -> bool:
        """Whether a profile has been verified, without starting a probe."""
        return self._verified is not None

    def ensure_available(self) -> NativeSandboxPolicy:
        return self._build_policy()

    def on_native_exit(self, stop: Callable[[], None]) -> None:
        self._local_services.add(stop)

    def _stop_local_services(self) -> None:
        pending, self._local_services = self._local_services, set()
        for stop in pending:
            stop()

    def release_verifier(self) -> None:
        self._stop_local_services()
        with self._probe_lock:
            if self._wsl_verifier is not None:
                self._wsl_verifier.close()
                self._wsl_verifier = None
                self._verified = None
                self._last_verification = None
            if self._inventory is not None:
                self._inventory.clear()

    async def close(self) -> None:
        self._stop_local_services()
        if self._inventory is not None or self._wsl_verifier is not None:
            await asyncio.to_thread(self.release_verifier)
        await super().close()

    def _build_policy(self, watched=None, directory_access: DirectoryAccess | None = None) -> NativeSandboxPolicy:
        with self._probe_lock:
            try:
                backend = {"darwin": "seatbelt", "linux": "bwrap", "win32": "wsl2-bwrap"}.get(sys.platform)
                if backend is None:
                    raise ValueError("Native requires macOS, Linux or a verified WSL2 distribution")
                distro = native_linux.selected_distro() if backend == "wsl2-bwrap" else ""
                if backend == "wsl2-bwrap":
                    verifier = native_linux.WSLVerifier.acquire(distro, self._wsl_verifier)
                    if verifier is not self._wsl_verifier:
                        # New owner, new independent isolation probe, even for an identical workspace.
                        self._wsl_verifier = verifier
                        self._verified = None

                def build(stamps):
                    return NativeSandboxPolicy.build(
                        self.workdir,
                        self._control or control_directory(),
                        workspace_only=self.workspace_only,
                        backend=backend,
                        distro=distro,
                        watched=stamps,
                        inventory=self._inventory,
                        directory_access=directory_access,
                        controller=self._wsl_verifier,
                    )

                def inspect(candidate):
                    return native_linux.inspect_policy(candidate, controller=self._wsl_verifier)

                if backend == "wsl2-bwrap" and self._inventory is not None and self._inventory.branches:
                    from .native_windows_inventory import inspect_with_files

                    policy, evidence = inspect_with_files(build, inspect, watched)
                else:
                    policy = build(watched)
                    evidence = inspect(policy) if backend != "seatbelt" else None
                if backend != "seatbelt":
                    if evidence is None:
                        raise ValueError("Missing Native guest verification")
                    policy = replace(
                        policy,
                        launch_identity=evidence["identity"],
                        guest_workspace=evidence["workspace"],
                        distro=evidence["distro"],
                        system=evidence["kernel"],
                        guest_roots=tuple(map(tuple, evidence["roots"])),
                        guest_input=evidence.get("input_directory", ""),
                        network_reason="per-invocation network namespace; only its own loopback is reachable",
                    )
                if self._worker_origin and self._worker_origin != (policy.backend, policy.distro):
                    raise ValueError("The delegating Native platform or WSL distribution changed")
                if self._inputs != policy or self._verified is None:
                    workspace = directory_identity(Path(policy.workspace))[0] if watched is not None else None
                    before_probe = path_stamp(workspace) if workspace is not None else None
                    entries = _entries(workspace) if workspace is not None else None
                    if backend == "seatbelt":
                        verified = probe(policy)
                    else:
                        if native_linux.inspect_policy(policy, probe=True)["identity"] != policy.launch_identity:
                            raise ValueError("Native guest changed during its isolation probe")
                        verified = policy
                    # The trusted platform probe creates and removes its test directory here.
                    # Absorb only that: an entry created meanwhile keeps the old stamp and forces a rebuild.
                    if (watched is not None and workspace is not None and watched.get(workspace) == before_probe
                            and _entries(workspace) == entries):
                        watched[workspace] = path_stamp(workspace)
                    if directory_access is not None:
                        # A scoped candidate belongs only to this invocation, including its supervisor.
                        return verified
                    self._verified, self._inputs = verified, policy
                self.unavailable_reason = ""
                self._last_verification = (datetime.now(timezone.utc), self._verified, "")
                return self._verified
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, TypeError, AttributeError, KeyError) as exc:
                if directory_access is not None:
                    raise ValueError(f"Native directory unavailable: {exc}") from exc
                self.release_verifier()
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

    def prepare_directory(self, directory: DirectoryAccess, check: Callable[[], None]) -> None:
        span = _INVOCATION.get()
        if span is None or self in span or self.workspace_only:
            raise ValueError("Native needs a fresh invocation for directory access")
        watched = self._inventory.stamps() if self._inventory is not None else {}
        span[self] = _InvocationPolicy(self._build_policy(watched, directory), watched, check)

    def execution_policy(self) -> NativeSandboxPolicy:
        span = _INVOCATION.get()
        if span is None:
            return self.ensure_available()
        cached = span.get(self)
        if cached is not None:
            return cached.policy
        with self._probe_lock:
            if self not in span:
                watched = self._inventory.stamps() if self._inventory is not None else {}
                span[self] = _InvocationPolicy(self._build_policy(watched), watched)
            return span[self].policy

    def _verify_launch(self, policy: NativeSandboxPolicy, *, ptc: bool = False) -> None:
        if Path(self.workdir).resolve(strict=True) != Path(policy.workspace):
            raise ValueError("Native execution workspace changed before launch")
        if policy.backend != "wsl2-bwrap" or not ptc:
            if policy.backend == "wsl2-bwrap" and native_linux.selected_distro() != policy.distro:
                raise ValueError("The selected WSL2 distribution changed before launch")
            policy.verify_launch_inputs()
            return
        from concurrent.futures import ThreadPoolExecutor
        from contextvars import copy_context

        # Query WSL live on every launch. Input checks only read the approved
        # host snapshot and filesystem, and cannot start guest code. Join both
        # before returning. Only PTC also checks the inputs again at cold
        # launch or after claiming its unused interpreter.
        with ThreadPoolExecutor(max_workers=1) as pool:
            inputs = pool.submit(copy_context().run, policy.verify_launch_inputs)
            if native_linux.selected_distro() != policy.distro:
                raise ValueError("The selected WSL2 distribution changed before launch")
            inputs.result()

    def verify_execution_policy(self, *, ptc: bool = False) -> NativeSandboxPolicy:
        policy = self.execution_policy()
        try:
            span = _INVOCATION.get()
            witness = span[self] if span is not None else None
            if witness is not None and witness.check_access is not None:
                witness.check_access()
            watched = witness.watched if witness is not None else None
            if policy.backend == "wsl2-bwrap" and watched is not None and len(watched) >= 512:
                from concurrent.futures import ThreadPoolExecutor

                # These post-approval checks use independent inputs. Keep the
                # live distro/settings check in the caller's invocation context.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    review = pool.submit(_inventory_changed, watched)
                    self._verify_launch(policy, ptc=ptc)
                    changed = review.result()
            else:
                self._verify_launch(policy, ptc=ptc)
                changed = watched is not None and _inventory_changed(watched)
            if changed and self._build_policy(directory_access=policy.directory_access) != policy:
                raise ValueError("Native protected paths changed before launch")
            if witness is not None:
                witness.watched = None
            return policy
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as exc:
            if policy.directory_access is not None:
                raise
            with self._probe_lock:
                self.release_verifier()
                self._verified = None
                self.unavailable_reason = str(exc)
                self._last_verification = (datetime.now(timezone.utc), None, self.unavailable_reason)
            raise

    @property
    def capabilities(self):
        return SandboxCapabilities(True, False, direct_workspace=self.workdir, allows_host_localhost=False)

    @property
    def description(self):
        return self.verification_report()[1]

    def verification_report(self) -> tuple[Literal["pending", "passed", "failed"], str]:
        last = self._last_verification
        if last is None:
            return "pending", "NativeSandbox (last verification: not yet run)"
        verified_at, policy, failure = last
        if policy is None:
            return "failed", (
                f"NativeSandbox unavailable\nLast verification (failed) at {verified_at.astimezone().isoformat(timespec='seconds')}: {failure}"
            )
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
            return "passed", (
                f"NativeSandbox ({name} bubblewrap, kernel {policy.system}, {policy.digest[:12]})\n{verification}"
                f"Workspace: {show(policy.workspace)} → {show(policy.guest_workspace, guest=True)}; writable roots: "
                f"{', '.join(map(show, policy.writable))}; private per-call /tmp\n{hidden}"
                "Existing instructions, Git, and runtime: read-only mounts. New instruction names: tool guards. "
                "Private files masked. Direct network and host management ports: blocked. Loopback: this invocation only. "
                "Host UNIX sockets and VSOCK: blocked."
            )
        from .native_seatbelt import search_path
        from .native_toolchain import describe

        return "passed", (
            f"NativeSandbox (macOS Seatbelt v{policy.version}, {policy.digest[:12]})\n{verification}"
            f"Writable: {', '.join(map(show, policy.writable))} and per-run scratch\n{hidden}"
            f"{describe(policy.toolchain, search_path(Path(policy.workspace)))}\n"
            "Native applies to launched programs. File tools and built-in Git use separate host permissions.\n"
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

    async def execute_with_network(self, kind, source, environment, on_output, permit):
        with native_invocation():
            permit.check()
            return await self._run_native(kind, source, environment, on_output, permit=permit)

    async def _run_native(self, kind, source, environment, on_output, *, permit=None):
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
                shell_workdir=checked.context.directory if checked.context.shell_workdir is not None else None,
                permit=permit,
            )
            if expired:
                return self._time_limit_result(_TimeLimitExceeded(stdout, stderr))
            return self._native_result(exit_code, stdout, stderr, shell=checked.shell)
        args = (
            ([sys.executable, "-I", "-"] if checked.kind == "notebook" else [sys.executable, "-"])
            if kind == "python"
            else ["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c", source]
        )
        async with AsyncExitStack() as stack:
            scratch = stack.enter_context(scratch_directory(policy))
            rules = stack.enter_context(tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=policy.control, suffix=".sb",
            ))
            proxy_socket = None
            proxy_env = None
            if permit is not None:
                from agent.runtime.native_proxy import unix_proxy

                proxy_socket = scratch / "api.sock"
                proxy_env = await stack.enter_async_context(unix_proxy(permit, proxy_socket))
            rules.write(profile(policy, scratch, proxy_socket=proxy_socket))
            rules.flush()
            exit_code, stdout, stderr, expired = await run_owned_job(
                self,
                policy,
                [LAUNCHER, "-f", rules.name, *args],
                scratch,
                source.encode() if kind == "python" else b"",
                on_output,
                extra_env=proxy_env,
            )
            if expired:
                return self._time_limit_result(_TimeLimitExceeded(stdout, stderr))
        return self._native_result(exit_code, stdout, stderr, shell=checked.shell)

    def _native_result(self, exit_code, stdout, stderr, *, shell=None):
        output, error = self._decode_limited(stdout, stderr)
        if sys.platform == "win32" and exit_code == 126 and ("Exec format error" in error or "Exec format error" in output):
            error += "\nNative runs Linux binaries in WSL. For project Python use python or python3 in this shell."
        if exit_code and error:
            commands = shell.tree.commands if shell else []
            # A process query may pipe its output to a filter. Separate commands can fail independently.
            words = commands[0].words if commands and all(cmd.piped for cmd in commands[1:]) else []
            if words and PurePosixPath(words[0]).name in {"ps", "pgrep"}:
                error += '\nFor the Astra backend PID, use runtime_diagnostics(kind="runtime", section="startup").'
            elif "Operation not permitted" in error or "Permission denied" in error:
                error += (
                    "\nNative policy may have denied this operation. Check prior effects and "
                    'runtime_diagnostics(kind="doctor", section="sandbox"). Use version-checked file tools for protected edits.'
                )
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
