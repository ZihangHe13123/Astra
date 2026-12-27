"""Runtime-switchable sandbox delegation."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar
from typing import cast

from ..runtime.process_env import hidden_process_creationflags
from .base import OutputCallback, Sandbox
from .capabilities import LOCAL
from .docker import DockerSandbox
from .local import LocalSandbox
from .native import NativeSandbox


class SandboxRouter(Sandbox):
    """Bind each tool call to its selected execution backend."""

    def __init__(
        self,
        initial: Sandbox | None,
        *,
        local_factory: Callable[[], LocalSandbox],
        docker_factory: Callable[[], DockerSandbox],
        native_factory: Callable[[], NativeSandbox] | None = None,
        timeout: int = 30,
        workdir: str = ".",
        warn: Callable[[str], None] | None = None,
    ):
        self._local_factory = local_factory
        self._docker_factory = docker_factory
        self._native_factory = native_factory or (lambda: NativeSandbox(timeout=self.timeout, workdir=self.workdir))
        self._sandboxes: dict[str, Sandbox] = {}
        self._sidecar_lock = asyncio.Lock()
        self._mode = "auto" if initial is None else self._mode_for(initial)
        if initial is not None:
            self._sandboxes[self._mode] = initial
        self.timeout = getattr(initial, "timeout", timeout)
        self.workdir = getattr(initial, "workdir", workdir)
        self._warn = warn
        self._automatic = initial is None
        self._auto_mode: str | None = None
        self._probe: asyncio.Task[None] | None = None
        self._bound: ContextVar[Sandbox | None] = ContextVar("sandbox_for_tool_call", default=None)
        self._closed = False
        self.selection_generation = 0

    @classmethod
    async def from_startup_mode(
        cls, mode: str, *, timeout: int, workdir: str, local_factory: Callable[[], LocalSandbox],
        docker_factory: Callable[[], DockerSandbox], warn: Callable[[str], None],
        native_factory: Callable[[], NativeSandbox] | None = None,
        verify_native: bool = True,
    ) -> SandboxRouter:
        initial: Sandbox | None = None
        if mode == "native":
            native = native_factory() if native_factory else NativeSandbox(timeout=timeout, workdir=workdir)
            if verify_native:
                try:
                    await asyncio.to_thread(native.ensure_available)
                except ValueError as exc:
                    warn(str(exc))
            initial = native
        elif mode == "true":
            # Selection is independent of engine health. Keep chat usable and
            # let each call try Docker, including after the engine comes back.
            initial = docker_factory()
            if not await _docker_available():
                warn("Docker is unavailable. Start Docker to run code. Host fallback is disabled.")
        elif mode == "false" or sys.platform == "win32":
            initial = local_factory()
        return cls(initial, local_factory=local_factory, docker_factory=docker_factory,
                   timeout=timeout, workdir=workdir, warn=warn, native_factory=native_factory)

    @staticmethod
    def _mode_for(sandbox: Sandbox) -> str:
        if isinstance(sandbox, NativeSandbox):
            return "native"
        return "docker" if isinstance(sandbox, DockerSandbox) else "local"

    @property
    def mode(self) -> str:
        return (self._auto_mode or "auto") if self._mode == "auto" else self._mode

    @property
    def enabled(self) -> bool:
        return self.mode == "docker"

    @property
    def current(self) -> Sandbox:
        bound = self._bound.get()
        if bound is not None:
            return bound
        # Metadata-only consumers can read the router's workdir and timeout
        # before selection. All execution goes through resolve().
        return self if self.mode == "auto" else self._sandboxes[self.mode]

    @property
    def description(self) -> str:
        if self.mode == "auto":
            return "Automatic sandbox (selection pending first use)"
        if self.mode == "native":
            return cast(NativeSandbox, self._sandboxes["native"]).description
        if self.enabled:
            return "DockerSandbox (ON; container required)"
        return "LocalSandbox (OFF; guarded host execution)"

    def _backend(self, mode: str) -> Sandbox:
        if mode not in self._sandboxes:
            if mode == "native":
                self._sandboxes[mode] = self._native_factory()
            elif mode == "docker":
                self._sandboxes[mode] = self._docker_factory()
            elif mode == "local":
                self._sandboxes[mode] = self._local_factory()
            else:
                raise ValueError(f"Unknown sandbox mode: {mode}")
        return self._sandboxes[mode]

    async def _select_auto(self) -> None:
        mode = "local"
        if await _docker_available():
            try:
                docker = cast(DockerSandbox, self._backend("docker"))
                result = (await docker.probe_workspace() if sys.platform == "linux"
                          else await docker.execute_python("print('ok')"))
                if result.get("exit_code") == 0:
                    mode = "docker"
                elif self._warn:
                    self._warn(f"Docker Python test failed: {str(result.get('error') or 'unknown')[:60]}")
            except Exception as exc:
                if self._warn:
                    self._warn(f"Docker init error: {exc}")
        elif self._warn:
            self._warn("Docker not available, using local sandbox.")
        self._backend(mode)
        # A concurrent explicit switch owns _mode. Cache only the auto decision.
        self._auto_mode = mode

    async def resolve(self) -> Sandbox:
        if self._closed:
            raise RuntimeError("Sandbox router is closed")
        if self.current is self:
            if self._probe is None or self._probe.cancelled():
                self._probe = asyncio.create_task(self._select_auto())
            probe = self._probe
            try:
                await asyncio.shield(probe)
            except Exception:
                if self._probe is probe:
                    self._probe = None
                raise
            if self._closed:
                raise RuntimeError("Sandbox router is closed")
        return self.current

    async def bind_execution(self) -> Callable[[], None]:
        """Keep resource approval, process supervision and execution on the same backend."""
        active = await self.resolve()
        release_native = await active.bind_execution() if isinstance(active, NativeSandbox) else None
        token = self._bound.set(active)

        def release():
            try:
                if release_native is not None:
                    release_native()
            finally:
                self._bound.reset(token)

        return release

    def switch(self, mode: str) -> str:
        normalized = mode.strip().lower()
        if normalized == "auto" and self._automatic:
            # An isolated conversation mode may restore a still-pending choice.
            if self._mode != "auto":
                if self._mode == "native":
                    self.close_persistent_bash()
                    cast(NativeSandbox, self._sandboxes["native"]).release_verifier()
                self.selection_generation += 1
            self._mode = "auto"
            return self.mode
        aliases = {
            "on": "docker",
            "true": "docker",
            "docker": "docker",
            "off": "local",
            "false": "local",
            "local": "local",
            "host": "local",
            "native": "native",
        }
        selected = aliases.get(normalized)
        if selected is None:
            raise ValueError("Sandbox mode must be native/on/off (aliases: docker/local/host)")
        active = self._backend(selected)
        if isinstance(active, NativeSandbox):
            active.ensure_available()
        if selected != self._mode and "native" in {self._mode, selected}:
            self.close_persistent_bash()
            if self._mode == "native":
                cast(NativeSandbox, self._sandboxes["native"]).release_verifier()
        if selected != self._mode:
            self.selection_generation += 1
        self._mode = selected
        self.timeout = getattr(active, "timeout", self.timeout)
        self.workdir = getattr(active, "workdir", self.workdir)
        return self._mode

    def is_selected(self, backend) -> bool:
        return not self._closed and self._sandboxes.get(self.mode) is backend

    async def execute_python(self, code: str) -> dict:
        active = await self.resolve()
        return await active.execute_python(code)

    async def execute_shell(self, command: str, environment: str = "auto") -> dict:
        active = await self.resolve()
        return await active.execute_shell(command, environment=environment)

    async def execute_python_stream(
        self,
        code: str,
        on_output: OutputCallback | None = None,
    ) -> dict:
        active = await self.resolve()
        return await active.execute_python_stream(code, on_output=on_output)

    async def execute_shell_stream(
        self,
        command: str,
        environment: str = "auto",
        on_output: OutputCallback | None = None,
    ) -> dict:
        active = await self.resolve()
        return await active.execute_shell_stream(
            command,
            environment=environment,
            on_output=on_output,
        )

    @property
    def capabilities(self):
        active = self.current
        # Until resolve() binds a backend, apply the guarded-host floor.
        return LOCAL if active is self else active.capabilities

    async def persistent_bash_backend(self) -> Sandbox:
        """The actual host sidecar, without starting its PTY or switching the main router."""
        if isinstance(self.current, NativeSandbox):
            return self.current
        async with self._sidecar_lock:
            local = self._sandboxes.get("local")
            if local is None:
                local = self._local_factory()
                self._sandboxes["local"] = local
            return local

    async def execute_persistent_bash_stream(
        self,
        command: str,
        on_output: OutputCallback | None = None,
    ) -> dict:
        """Run one command in the Minimal-owned persistent Bash sidecar.

        Minimal Mode keeps PTC on Docker, but its DSH-compatible ``bash``
        surface needs a persistent Bash shell. The sidecar is deliberately
        separate from ``current``: a bash call never silently turns Docker off
        for the rest of the agent session, and repeated calls reuse the same
        owner-scoped PTY.
        """
        local = await self.persistent_bash_backend()
        persistent_execute = getattr(local, "execute_persistent_bash_stream", None)
        legacy_persistent_execute = getattr(local, "execute_wsl_persistent_shell_stream", None)
        # A lightweight LocalSandbox double may override only the historic
        # method while inheriting the production generic implementation. Honor
        # that explicit override so older tests/integrations keep their seam.
        if (
            isinstance(local, LocalSandbox)
            and type(local).execute_persistent_bash_stream is LocalSandbox.execute_persistent_bash_stream
            and type(local).execute_wsl_persistent_shell_stream
            is not LocalSandbox.execute_wsl_persistent_shell_stream
        ):
            persistent_execute = legacy_persistent_execute
        if persistent_execute is None:
            # Keep non-LocalSandbox doubles and older implementations usable.
            persistent_execute = legacy_persistent_execute
        if persistent_execute is not None:
            return await persistent_execute(command, on_output=on_output)
        execute = getattr(local, "execute_shell_stream", None)
        if execute is None:
            # Keep lightweight test doubles and older sandbox implementations
            # usable while the production LocalSandbox supplies the PTY.
            raise RuntimeError("persistent Bash sidecar does not support shell execution")
        environment = "wsl" if sys.platform == "win32" else "posix"
        return await execute(command, environment=environment, on_output=on_output)

    async def execute_wsl_shell_stream(
        self,
        command: str,
        on_output: OutputCallback | None = None,
    ) -> dict:
        """Compatibility alias for :meth:`execute_persistent_bash_stream`."""
        return await self.execute_persistent_bash_stream(command, on_output=on_output)

    async def execute_persistent_bash(self, command: str) -> dict:
        return await self.execute_persistent_bash_stream(command)

    async def execute_wsl_shell(self, command: str) -> dict:
        return await self.execute_persistent_bash_stream(command)

    def close_persistent_bash(self) -> None:
        for name in ("native", "local"):
            backend = self._sandboxes.get(name)
            close = getattr(backend, "close_persistent_bash", None) or getattr(backend, "close_wsl_shell", None)
            if close is not None:
                close()

    def close_wsl_shell(self) -> None:
        """Compatibility alias for :meth:`close_persistent_bash`."""
        self.close_persistent_bash()

    async def close(self) -> None:
        self._closed = True
        self.selection_generation += 1
        probe = self._probe
        if probe is not None:
            if not probe.done():
                probe.cancel()
                await asyncio.gather(probe, return_exceptions=True)
            elif not probe.cancelled():
                # A cancelled waiter can leave an unobserved exception. A
                # completed task may also belong to an already-closed loop.
                probe.exception()
            self._probe = None
        seen: set[int] = set()
        for sandbox in self._sandboxes.values():
            if id(sandbox) in seen:
                continue
            seen.add(id(sandbox))
            close = getattr(sandbox, "close", None)
            if close is not None:
                result = close()
                if hasattr(result, "__await__"):
                    await result


async def _docker_available() -> bool:
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", "ps", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            creationflags=hidden_process_creationflags(),
        )
    except OSError:
        return False
    try:
        return await asyncio.wait_for(proc.wait(), timeout=10) == 0
    except (OSError, asyncio.TimeoutError):
        return False
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
