"""Sandbox protocol shared by execution backends."""

from abc import ABC, abstractmethod
from collections.abc import Callable
from contextvars import ContextVar

from .capabilities import LOCAL, SandboxCapabilities


OutputCallback = Callable[[str, str], None]
foreground_time_limit: ContextVar[int | None] = ContextVar("foreground_time_limit", default=None)


def execution_timeout(default: int | None) -> int | None:
    """Read the bound for this execution only, leaving concurrent invocations alone."""
    return foreground_time_limit.get() or default


class Sandbox(ABC):
    timeout: int
    workdir: str

    @property
    def capabilities(self) -> SandboxCapabilities:
        return LOCAL

    @property
    def isolates_host_os(self) -> bool:
        return self.capabilities.isolates_host_os

    @property
    def mounts_host_workspace(self) -> bool:
        return self.capabilities.mounts_host_workspace

    @property
    def allows_network(self) -> bool:
        return self.capabilities.allows_network

    @abstractmethod
    async def execute_python(self, code: str) -> dict:
        ...

    @abstractmethod
    async def execute_shell(self, command: str, environment: str = "auto") -> dict:
        ...

    async def execute_python_stream(
        self,
        code: str,
        on_output: OutputCallback | None = None,
    ) -> dict:
        result = await self.execute_python(code)
        if on_output is not None:
            if result.get("output"):
                on_output("stdout", str(result["output"]))
            if result.get("error"):
                on_output("stderr", str(result["error"]))
        return result

    async def execute_shell_stream(
        self,
        command: str,
        environment: str = "auto",
        on_output: OutputCallback | None = None,
    ) -> dict:
        result = await self.execute_shell(command, environment=environment)
        if on_output is not None:
            if result.get("output"):
                on_output("stdout", str(result["output"]))
            if result.get("error"):
                on_output("stderr", str(result["error"]))
        return result
