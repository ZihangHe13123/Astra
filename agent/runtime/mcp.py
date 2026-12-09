"""Optional MCP client manager that adapts remote tools into ToolRegistry."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
from types import SimpleNamespace
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .tool_execution import PartialResult
from .tool_failure import ToolFailure
from .process_env import mark_agent_environment
from .tools.approval import ScopedApprovalStore
from .tools.consequence import classify_mcp_operation, mcp_draft
from .tools.registry import ToolDef, ToolRegistry
from .project_trust import ProjectTrust


logger = logging.getLogger(__name__)

_SAFE_NAME = re.compile(r"[^a-zA-Z0-9_-]+")
_ENV_VALUE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_MCP_ROOT_KEYS = {"servers"}
_MCP_IMAGE_EXTENSIONS = {
    "image/gif": ".gif",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
_MCP_RETRYABLE_ERROR = re.compile(
    r"\b(?:408|425|429|500|502|503|504)\b|connection|rate.?limit|temporar|timed?\s*out|timeout",
    re.IGNORECASE,
)
# JSON-RPC's own error codes: the server read the request and answered it, so the
# connection works and no result was lost. Codes an SDK makes up for a closed
# connection or its own timeout (-32000, -32001, 408) are not in this set.
_MCP_REPLY_ERROR_CODES = frozenset({-32700, -32600, -32601, -32602, -32603})
_MCP_SERVER_KEYS = {
    "enabled",
    "transport",
    "command",
    "args",
    "env",
    "url",
    "headers",
    "timeout",
    "startup_timeout",
    "risk",
    "tool_risks",
    "include_tools",
    "exclude_tools",
}
_DEFAULT_MCP_STARTUP_CONCURRENCY = 4
_MAX_MCP_STARTUP_CONCURRENCY = 8
# OpenAI-compatible and Anthropic endpoints refuse a whole request when one function
# name is longer than this (or holds a character _SAFE_NAME replaces).
_MAX_TOOL_NAME = 64
# A name that has to change anyway is made this short: the Claude Code bridge puts
# its own `mcp__astra__` in front of every tool name, and that must fit in 64 as well.
_ALTERED_TOOL_NAME = 51
_NAME_HASH_CHARS = 8
# An altered name keeps at least this much of the server name, so ordinary server
# names stay whole and `mcp__<server>__` still matches policy patterns and groups.
_ALTERED_SERVER_CHARS = 16
# /mcp shows this many renamed or skipped tools of one server and counts the rest.
_MAX_REPORTED_TOOL_NOTES = 20

# Only these registry-owned keys are added to the copy passed to permission_check; none is a
# remote argument. Refuse actual arguments colliding with them (or invoke's bound transport).
_PERMISSION_METADATA = frozenset({"__permission_call_id", "__approval_justification", "__execution_origin"})
_MCP_RESERVED_ARGUMENTS = _PERMISSION_METADATA | {"_remote_name", "_local_name", "_server", "_artifact_dir",
                                                  "_session", "_read_only", "_timeout"}


def _validate_mcp_arguments(arguments: dict) -> None:
    if not _MCP_RESERVED_ARGUMENTS.isdisjoint(arguments):
        raise ValueError("MCP argument name collides with private adapter metadata")


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_VALUE.sub(lambda match: os.getenv(match.group(1), ""), value)
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _expand_env(item) for key, item in value.items()}
    return value


def _clean_names(server: str, tool: str) -> tuple[str, str]:
    return (
        _SAFE_NAME.sub("_", server).strip("_") or "server",
        _SAFE_NAME.sub("_", tool).strip("_") or "tool",
    )


def _hashed_tool_name(server: str, tool: str, attempt: int = 0) -> str:
    """A name of at most _ALTERED_TOOL_NAME characters ending in a hash of the original pair.

    Nothing but the two original names goes into it, so a server's tool gets the same
    name in every session and after every reconnect.
    """
    clean_server, clean_tool = _clean_names(server, tool)
    digest = hashlib.sha256(f"{server}\0{tool}".encode("utf-8", "surrogatepass")).hexdigest()
    suffix = digest[attempt * _NAME_HASH_CHARS:(attempt + 1) * _NAME_HASH_CHARS]
    room = _ALTERED_TOOL_NAME - len("mcp__") - len("__") - len("_") - len(suffix)
    if len(clean_server) + len(clean_tool) > room:
        keep = min(len(clean_server), max(_ALTERED_SERVER_CHARS, room - len(clean_tool)))
        clean_server = clean_server[:keep].rstrip("_-") or clean_server[:keep]
        keep = room - len(clean_server)
        clean_tool = clean_tool[:keep].rstrip("_-") or clean_tool[:keep]
    return f"mcp__{clean_server}__{clean_tool}_{suffix}"


def mcp_tool_name(server: str, tool: str) -> str:
    """The registered name of a remote tool that shares its name with no other tool."""
    name = "mcp__{}__{}".format(*_clean_names(server, tool))
    return name if len(name) <= _MAX_TOOL_NAME else _hashed_tool_name(server, tool)


def mcp_tool_names(
    server: str,
    tools: list[str],
    taken: Callable[[str], bool] = lambda _name: False,
) -> dict[str, tuple[str, str]]:
    """For each remote tool of one server: its registered name and why that was altered.

    The reason is "" for the plain ``mcp__<server>__<tool>``, which a tool keeps unless
    it is too long, several of the server's tools would get it (then none of them
    does, so the name cannot come to mean another tool), or ``taken`` says something
    else holds it. An altered name ends in a hash of the original names. The result
    does not depend on the order of ``tools``. The name is "" when none was free.
    """
    plain = {tool: mcp_tool_name(server, tool) for tool in tools}
    sharing: dict[str, int] = {}
    for name in plain.values():
        sharing[name] = sharing.get(name, 0) + 1
    names: dict[str, tuple[str, str]] = {}
    used: set[str] = set()
    for tool, name in plain.items():
        if sharing[name] > 1 or taken(name):
            continue
        full = len("mcp__{}__{}".format(*_clean_names(server, tool)))
        why = "" if full <= _MAX_TOOL_NAME else (
            f"its full name would be {full} characters, over the limit of {_MAX_TOOL_NAME}"
        )
        names[tool] = (name, why)
        used.add(name)
    used.update(name for name, count in sharing.items() if count > 1)
    for tool in sorted(tool for tool in plain if tool not in names):
        name = plain[tool]
        why = (
            f"{sharing[name]} tools of this server would be named {name}" if sharing[name] > 1
            else f"{name} is already registered by another server or tool"
        )
        candidates = (_hashed_tool_name(server, tool, attempt) for attempt in range(64 // _NAME_HASH_CHARS))
        chosen = next((item for item in candidates if item not in used and not taken(item)), "")
        names[tool] = (chosen, why)
        used.add(chosen)
    return names


def _quoted(name: str, limit: int = 80) -> str:
    """A server's own name for something, safe to show: quoted, escaped and bounded."""
    if len(name) > limit:
        name = f"{name[:limit]}... ({len(name)} characters)"
    # A lone surrogate cannot be encoded, and this text goes into model requests.
    return json.dumps(name.encode("utf-8", "backslashreplace").decode("utf-8"), ensure_ascii=False)


def _exception_summary(exc: BaseException) -> str:
    """Flatten an exception group into a compact status-safe description."""
    pending = [exc]
    leaves: list[str] = []
    while pending:
        current = pending.pop(0)
        children = getattr(current, "exceptions", ())
        if isinstance(children, tuple) and children:
            pending[0:0] = list(children)
            continue
        message = str(current).strip()
        summary = type(current).__name__ + (f": {message}" if message else "")
        if summary not in leaves:
            leaves.append(summary)
    return "; ".join(leaves)[:1_000]


@dataclass(frozen=True)
class MCPServerStatus:
    name: str
    state: str
    tools: int = 0
    error: str = ""
    # One line for each tool registered under an altered name or left out, with the reason.
    notes: tuple[str, ...] = ()


@dataclass
class _MCPStartupResult:
    state: str
    stack: AsyncExitStack | None = None
    session: Any = None
    deadline: float = 0.0
    timeout: float = 0.0
    response: Any = None
    error: str = ""


class MCPManager:
    @staticmethod
    async def _list_all_tools(session: Any) -> Any:
        """Finish pagination before publishing a new registry generation."""
        gathered: list[Any] = []
        seen_cursors: set[str] = set()
        cursor = None
        for _ in range(100):
            page = await session.list_tools() if cursor is None else await session.list_tools(cursor=cursor)
            remote_tools = getattr(page, "tools", None)
            if not isinstance(remote_tools, (list, tuple)):
                raise ValueError("MCP tool page must contain a tools array")
            # _register_tools leaves out a tool it cannot use and says why; one such
            # tool does not cost the server the rest of its list.
            gathered.extend(remote_tools)
            cursor = getattr(page, "nextCursor", None)
            if cursor is None:
                cursor = getattr(page, "next_cursor", None)
            if cursor is None or cursor == "":
                return SimpleNamespace(tools=gathered)
            if not isinstance(cursor, str) or cursor in seen_cursors:
                raise ValueError("MCP tool pagination returned an invalid or repeated cursor")
            seen_cursors.add(cursor)
        raise ValueError("MCP tool pagination exceeded 100 pages")

    def __init__(
        self,
        config_path: str | Path | None = None,
        max_output_chars: int = 100_000,
        startup_timeout: float | None = None,
        startup_concurrency: int | None = None,
    ):
        default = os.getenv("AGENT_MCP_CONFIG", ".astra/mcp.json")
        self.config_path = Path(config_path or default).expanduser()
        self._project_config_allowed = (
            config_path is not None
            or ProjectTrust.for_path(Path.cwd()).permits(self.config_path)
        )
        self.max_output_chars = max_output_chars
        if startup_timeout is None:
            try:
                startup_timeout = float(os.getenv("MCP_STARTUP_TIMEOUT", "15"))
            except ValueError:
                startup_timeout = 15.0
        self.startup_timeout = max(1.0, startup_timeout)
        if startup_concurrency is None:
            raw_concurrency = os.getenv(
                "MCP_STARTUP_CONCURRENCY",
                str(_DEFAULT_MCP_STARTUP_CONCURRENCY),
            )
            try:
                startup_concurrency = int(raw_concurrency)
            except ValueError:
                logger.warning(
                    "invalid MCP_STARTUP_CONCURRENCY; using %s",
                    _DEFAULT_MCP_STARTUP_CONCURRENCY,
                )
                startup_concurrency = _DEFAULT_MCP_STARTUP_CONCURRENCY
        self.startup_concurrency = min(
            _MAX_MCP_STARTUP_CONCURRENCY,
            max(1, startup_concurrency),
        )
        self.statuses: list[MCPServerStatus] = []
        self.config_warnings: list[str] = []
        self._stacks: list[AsyncExitStack] = []
        self._server_stacks: dict[str, AsyncExitStack] = {}
        self._sessions: dict[str, Any] = {}
        self._server_configs: dict[str, dict] = {}
        self._tool_names: dict[str, frozenset[str]] = {}
        self._tool_notes: dict[str, tuple[str, ...]] = {}
        self._registry: ToolRegistry | None = None
        self._background_task: asyncio.Task | None = None
        self._reconnect_event = asyncio.Event()
        self._tool_refresh_servers: set[str] = set()
        self._status_listener: Callable[[tuple[MCPServerStatus, ...]], None] | None = None
        self._closed = False

    @property
    def loaded_tools(self) -> int:
        return sum(status.tools for status in self.statuses if status.state == "ready")

    def set_status_listener(
        self,
        listener: Callable[[tuple[MCPServerStatus, ...]], None] | None,
        *,
        emit_current: bool = False,
    ) -> None:
        """Observe lifecycle changes without making MCP startup block readiness."""
        self._status_listener = listener
        if emit_current:
            self._notify_status_change()

    def _notify_status_change(self) -> None:
        listener = self._status_listener
        if listener is None:
            return
        try:
            listener(tuple(self.statuses))
        except Exception:
            logger.exception("MCP status listener failed")

    def _replace_statuses(self, statuses: list[MCPServerStatus]) -> None:
        self.statuses = statuses
        self._notify_status_change()

    @staticmethod
    async def _safe_aclose(stack: AsyncExitStack, *, context: str) -> str:
        """Close a partially started MCP stack without hiding its primary failure."""
        try:
            await stack.aclose()
        except Exception as exc:
            detail = _exception_summary(exc)
            logger.warning("MCP cleanup failed after %s: %s", context, detail, exc_info=True)
            return detail
        return ""

    async def load(self, registry: ToolRegistry) -> None:
        registry.safety_config_paths.add(self.config_path.absolute())
        self._registry = registry
        self.config_warnings = []
        if not self._project_config_allowed:
            self._replace_statuses([
                MCPServerStatus(
                    "config",
                    "disabled",
                    error="project-local MCP config is disabled until the project is trusted",
                )
            ])
            return
        if not self.config_path.exists():
            self._replace_statuses([
                MCPServerStatus("config", "disabled", error=f"not found: {self.config_path}")
            ])
            return
        try:
            payload = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            self._replace_statuses([MCPServerStatus("config", "error", error=str(exc))])
            return
        self.config_warnings = self._validate_config(payload)
        servers = payload.get("servers", {}) if isinstance(payload, dict) else {}
        if not isinstance(servers, dict):
            self._replace_statuses([
                MCPServerStatus("config", "error", error="'servers' must be an object")
            ])
            return
        try:
            import mcp  # noqa: F401 - availability check; clients are imported on demand
        except ModuleNotFoundError:
            self._replace_statuses([
                MCPServerStatus("mcp", "unavailable", error="install with: pip install -e .[mcp]")
            ])
            return

        self._server_configs.clear()
        initial_statuses = []
        for name, raw in servers.items():
            if not isinstance(raw, dict):
                initial_statuses.append(
                    MCPServerStatus(str(name), "error", error="server config must be an object")
                )
            elif raw.get("enabled", True) is False:
                initial_statuses.append(MCPServerStatus(str(name), "disabled"))
            else:
                initial_statuses.append(MCPServerStatus(str(name), "connecting"))
        self._replace_statuses(initial_statuses)

        active_servers: list[tuple[str, dict]] = []
        for name, raw in servers.items():
            if not isinstance(raw, dict):
                continue
            if raw.get("enabled", True) is False:
                continue
            server_name = str(name)
            expanded = _expand_env(raw)
            self._server_configs[server_name] = expanded
            active_servers.append((server_name, expanded))

        if active_servers:
            connections: list[tuple[str, dict, _MCPStartupResult]] = []
            tasks: list[asyncio.Task] = []
            try:
                # AsyncExitStack/anyio context ownership stays in this
                # lifecycle task; only the server handshakes below fan out.
                for name, raw in active_servers:
                    result = await self._open_one(name, raw)
                    if result.state != "connected":
                        state = "auth_required" if self._auth_failure(result.error) else "error"
                        self._set_status(name, state, error=result.error)
                        continue
                    assert result.stack is not None
                    self._stacks.append(result.stack)
                    self._server_stacks[name] = result.stack
                    self._sessions[name] = result.session
                    connections.append((name, raw, result))

                semaphore = asyncio.Semaphore(self.startup_concurrency)
                tasks = [
                    asyncio.create_task(
                        self._initialize_one(result, semaphore),
                        name=f"astra-mcp-startup:{name}",
                    )
                    for name, raw, result in connections
                ]
                results = await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                # A background lifecycle task retains ownership of accepted
                # stacks and closes them in _run_background's finally block.
                # Direct callers have no such owner, so close on cancellation.
                if self._background_task is not asyncio.current_task():
                    await self._close_stacks(context="cancelled MCP startup")
                raise
            for (name, raw, connection), result in zip(connections, results):
                if isinstance(result, asyncio.CancelledError):
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise result
                if isinstance(result, BaseException):
                    error = f"{type(result).__name__}: {result}"
                    state = "auth_required" if self._auth_failure(error) else "error"
                    await self._discard_server(name, context=f"{name} startup failure")
                    self._set_status(name, state, error=error)
                    continue
                if result.state == "ready":
                    try:
                        tools = list(getattr(result.response, "tools", []) or [])
                        registered = self._register_tools(
                            registry,
                            name,
                            connection.session,
                            tools,
                            raw,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        cleanup_warning = await self._discard_server(
                            name,
                            context=f"{name} startup registration failure",
                        )
                        error = f"{type(exc).__name__}: {exc}"
                        if cleanup_warning:
                            error += f"; cleanup warning: {cleanup_warning}"
                        state = "auth_required" if self._auth_failure(error) else "error"
                        self._set_status(name, state, error=error)
                        continue
                    self._set_status(name, "ready", tools=registered)
                    continue
                cleanup_warning = await self._discard_server(
                    name,
                    context=f"{name} startup {result.state}",
                )
                error = result.error
                if cleanup_warning:
                    error += f"; cleanup warning: {cleanup_warning}"
                state = "auth_required" if self._auth_failure(error) else "error"
                self._set_status(name, state, error=error)
        if not self.statuses:
            self._replace_statuses([MCPServerStatus("config", "ready", tools=0)])

    async def _open_one(self, name: str, raw: dict) -> _MCPStartupResult:
        stack = AsyncExitStack()
        server_timeout = self.startup_timeout
        try:
            server_timeout = max(
                1.0,
                float(raw.get("startup_timeout", self.startup_timeout)),
            )
            deadline = asyncio.get_running_loop().time() + server_timeout
            async with asyncio.timeout_at(deadline):
                session = await self._enter_server_session(name, raw, stack)
            return _MCPStartupResult(
                "connected",
                stack=stack,
                session=session,
                deadline=deadline,
                timeout=server_timeout,
            )
        except asyncio.CancelledError:
            await self._safe_aclose(stack, context=f"{name} cancelled startup")
            raise
        except TimeoutError:
            cleanup_warning = await self._safe_aclose(stack, context=f"{name} startup timeout")
            error = f"startup timed out after {server_timeout:g}s"
            if cleanup_warning:
                error += f"; cleanup warning: {cleanup_warning}"
            return _MCPStartupResult("timeout", error=error)
        except Exception as exc:
            cleanup_warning = await self._safe_aclose(stack, context=f"{name} startup failure")
            error = f"{type(exc).__name__}: {exc}"
            if cleanup_warning:
                error += f"; cleanup warning: {cleanup_warning}"
            return _MCPStartupResult("error", error=error)

    async def _initialize_one(
        self,
        connection: _MCPStartupResult,
        semaphore: asyncio.Semaphore,
    ) -> _MCPStartupResult:
        """Initialize one opened server under the startup concurrency bound."""
        async with semaphore:
            try:
                remaining = connection.deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    await connection.session.initialize()
                    response = await self._list_all_tools(connection.session)
                return _MCPStartupResult("ready", response=response)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                return _MCPStartupResult(
                    "timeout",
                    error=f"startup timed out after {connection.timeout:g}s",
                )
            except Exception as exc:
                return _MCPStartupResult("error", error=f"{type(exc).__name__}: {exc}")

    def start_background(self, registry: ToolRegistry) -> asyncio.Task:
        """Begin optional MCP initialization without delaying agent readiness."""
        if self._background_task is not None and not self._background_task.done():
            return self._background_task
        self._closed = False
        registry.safety_config_paths.add(self.config_path.absolute())
        self._registry = registry
        self._replace_statuses([MCPServerStatus("startup", "connecting")])
        self._background_task = asyncio.create_task(
            self._run_background(),
            name="astra-mcp-lifecycle",
        )
        return self._background_task

    async def _run_background(self) -> None:
        try:
            await self.load(self._registry or ToolRegistry())
            while not self._closed:
                failed = {
                    status.name
                    for status in self.statuses
                    if status.state in {"error", "auth_required"}
                    and status.name in self._server_configs
                }
                if not failed and not self._tool_refresh_servers:
                    await self._reconnect_event.wait()
                    self._reconnect_event.clear()
                elif failed and not self._tool_refresh_servers:
                    try:
                        retry_after = max(
                            1.0,
                            float(os.getenv("MCP_RECONNECT_INTERVAL", "30")),
                        )
                    except ValueError:
                        retry_after = 30.0
                    try:
                        await asyncio.wait_for(self._reconnect_event.wait(), timeout=retry_after)
                    except asyncio.TimeoutError:
                        pass
                    self._reconnect_event.clear()
                if self._closed:
                    break
                refresh = set(self._tool_refresh_servers)
                self._tool_refresh_servers.difference_update(refresh)
                for name in sorted(refresh):
                    await self._refresh_server_tools(name)
                failed = {
                    status.name
                    for status in self.statuses
                    if status.state in {"error", "auth_required"}
                    and status.name in self._server_configs
                }
                for name in sorted(failed):
                    await self._reconnect_server(name)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("MCP background lifecycle failed")
        finally:
            # AsyncExitStack/anyio cancel scopes must be exited by the same
            # lifecycle task that entered them.
            await self._close_stacks(context="background lifecycle shutdown")
            self._server_stacks.clear()
            self._sessions.clear()

    async def _close_stacks(self, *, context: str) -> None:
        while self._stacks:
            await self._safe_aclose(self._stacks.pop(), context=context)

    def request_reconnect(self, server: str | None = None) -> None:
        """Wake the lifecycle after login/config recovery or a failed tool call."""
        if server and server in self._server_configs:
            self._set_status(server, "error", error="reconnect requested")
        self._reconnect_event.set()

    def _message_handler(self, server: str):
        async def handle(message: Any) -> None:
            root = getattr(message, "root", None)
            if type(root).__name__ != "ToolListChangedNotification":
                return
            self._tool_refresh_servers.add(server)
            self._reconnect_event.set()

        return handle

    async def _refresh_server_tools(self, name: str) -> None:
        registry = self._registry
        session = self._sessions.get(name)
        raw = self._server_configs.get(name)
        if registry is None or session is None or raw is None or self._closed:
            return
        try:
            async with asyncio.timeout(max(1.0, float(raw.get("startup_timeout", self.startup_timeout)))):
                response = await self._list_all_tools(session)
            tools = list(getattr(response, "tools", []) or [])
            registered = self._register_tools(registry, name, session, tools, raw)
            self._set_status(name, "ready", tools=registered)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            # A failed listing must not tear down a working connection or
            # remove its last validated tool generation. Invocation failures
            # still trigger the normal reconnect path.
            previous = next((item for item in self.statuses if item.name == name), None)
            self._set_status(name, "ready", tools=previous.tools if previous else 0,
                             error=f"Tool refresh failed; retaining previous tools: {error}")

    def _set_status(self, name: str, state: str, *, tools: int = 0, error: str = "") -> None:
        replacement = MCPServerStatus(
            name, state, tools=tools, error=error, notes=self._tool_notes.get(name, ()),
        )
        for index, status in enumerate(self.statuses):
            if status.name == name:
                self.statuses[index] = replacement
                self._notify_status_change()
                return
        self.statuses.append(replacement)
        self._notify_status_change()

    @staticmethod
    def _auth_failure(error: str) -> bool:
        return bool(re.search(r"\b401\b|unauthori[sz]ed|oauth|authentication", error, re.IGNORECASE))

    async def _discard_server(self, name: str, *, context: str) -> str:
        self._sessions.pop(name, None)
        stack = self._server_stacks.pop(name, None)
        if stack is None:
            return ""
        if stack in self._stacks:
            self._stacks.remove(stack)
        return await self._safe_aclose(stack, context=context)

    async def _reconnect_server(self, name: str) -> None:
        registry = self._registry
        raw = self._server_configs.get(name)
        if registry is None or raw is None or self._closed:
            return
        await self._discard_server(name, context=f"{name} reconnect")
        self._set_status(name, "connecting")
        await self._connect_one(registry, name, raw)

    async def _enter_server_session(
        self,
        name: str,
        raw: dict,
        stack: AsyncExitStack,
    ) -> Any:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        transport = str(raw.get("transport", "stdio")).lower()
        if transport == "stdio":
            params = StdioServerParameters(
                command=str(raw["command"]),
                args=[str(item) for item in raw.get("args", [])],
                env=dict(mark_agent_environment({
                    **os.environ,
                    **{str(k): str(v) for k, v in raw.get("env", {}).items()},
                })),
            )
            # Redirect MCP subprocess stderr to a log file so it doesn't leak
            # into the TUI frontend as [backend] noise.
            log_dir = Path(os.getenv("AGENT_LOG_DIR", ".logs"))
            log_dir.mkdir(parents=True, exist_ok=True)
            errlog_path = log_dir / f"mcp-{name}.log"
            errlog_file = errlog_path.open("a", encoding="utf-8")
            started_at = __import__("datetime").datetime.now().isoformat()
            errlog_file.write(f"\n--- MCP server '{name}' started at {started_at} ---\n")
            errlog_file.flush()
            stack.callback(errlog_file.close)
            streams = await stack.enter_async_context(stdio_client(params, errlog=errlog_file))
        elif transport in {"http", "streamable-http"}:
            from mcp.client.streamable_http import streamablehttp_client

            streams = await stack.enter_async_context(streamablehttp_client(
                str(raw["url"]),
                headers={str(k): str(v) for k, v in raw.get("headers", {}).items()},
            ))
        else:
            raise ValueError(f"unsupported transport: {transport}")
        return await stack.enter_async_context(ClientSession(
            streams[0],
            streams[1],
            message_handler=self._message_handler(name),
        ))

    async def _connect_one(self, registry: ToolRegistry, name: str, raw: dict) -> None:
        """Connect one parsed server while keeping its registered tool names stable."""
        try:
            import mcp  # noqa: F401 - availability check
        except ModuleNotFoundError:
            self._set_status(name, "unavailable", error="install with: pip install -e .[mcp]")
            return
        stack = AsyncExitStack()
        server_timeout = max(1.0, float(raw.get("startup_timeout", self.startup_timeout)))
        try:
            async with asyncio.timeout(server_timeout):
                session = await self._enter_server_session(name, raw, stack)
                await session.initialize()
                response = await self._list_all_tools(session)
            tools = list(getattr(response, "tools", []) or [])
            registered = self._register_tools(registry, name, session, tools, raw)
            self._sessions[name] = session
            self._server_stacks[name] = stack
            self._stacks.append(stack)
            self._set_status(name, "ready", tools=registered)
        except asyncio.CancelledError:
            await self._safe_aclose(stack, context=f"{name} cancelled reconnect")
            raise
        except TimeoutError:
            cleanup_warning = await self._safe_aclose(stack, context=f"{name} startup timeout")
            error = f"startup timed out after {server_timeout:g}s"
            if cleanup_warning:
                error += f"; cleanup warning: {cleanup_warning}"
            self._set_status(name, "error", error=error)
        except Exception as exc:
            await self._safe_aclose(stack, context=f"{name} reconnect failure")
            error = f"{type(exc).__name__}: {exc}"
            state = "auth_required" if self._auth_failure(error) else "error"
            self._set_status(name, state, error=error)

    @staticmethod
    def _validate_config(payload: Any) -> list[str]:
        if not isinstance(payload, dict):
            return ["root config must be an object"]
        warnings = [f"unknown root field: {key}" for key in sorted(set(payload) - _MCP_ROOT_KEYS)]
        servers = payload.get("servers", {})
        if not isinstance(servers, dict):
            return warnings
        for name, raw in servers.items():
            if not isinstance(raw, dict):
                continue
            prefix = f"servers.{name}"
            warnings.extend(
                f"unknown or unsupported field: {prefix}.{key}"
                for key in sorted(set(raw) - _MCP_SERVER_KEYS)
            )
            if raw.get("enabled", True) is False:
                continue
            transport = str(raw.get("transport", "stdio")).lower()
            if transport == "stdio" and not raw.get("command"):
                warnings.append(f"missing required field: {prefix}.command")
            if transport in {"http", "streamable-http"} and not raw.get("url"):
                warnings.append(f"missing required field: {prefix}.url")
            for field in ("include_tools", "exclude_tools"):
                value = raw.get(field)
                if value is not None and (
                    not isinstance(value, list)
                    or any(not isinstance(item, str) or not item.strip() for item in value)
                ):
                    warnings.append(f"{prefix}.{field} must be a list of non-empty tool names")
        return warnings

    def _register_tools(
        self,
        registry: ToolRegistry,
        server: str,
        session: Any,
        tools: list[Any],
        config: dict,
    ) -> int:
        default_risk = str(config.get("risk", "network"))
        risk_overrides = config.get("tool_risks", {})
        configured_include = config.get("include_tools")
        include_tools = (
            {str(item) for item in configured_include}
            if isinstance(configured_include, list)
            else None
        )
        configured_exclude = config.get("exclude_tools")
        exclude_tools = (
            {str(item) for item in configured_exclude}
            if isinstance(configured_exclude, list)
            else set()
        )
        side_effect_approvals = ScopedApprovalStore(
            enabled=lambda: True,
            approved_scopes=registry.approved_permission_scopes,
        )
        # One unusable tool is left out with a note; the server keeps its other tools.
        notes: list[str] = []
        usable: dict[str, tuple[Any, dict]] = {}
        for remote in tools:
            remote_name = getattr(remote, "name", None)
            if not isinstance(remote_name, str) or not remote_name.strip():
                notes.append("a tool was skipped: " + (
                    "its name is empty" if isinstance(remote_name, str)
                    else f"its name is not text ({type(remote_name).__name__})"
                ))
                continue
            if (include_tools is not None and remote_name not in include_tools) or remote_name in exclude_tools:
                continue
            if remote_name in usable:
                notes.append(
                    f"a repeated {_quoted(remote_name)} was skipped: the server lists this name more than once"
                )
                continue
            schema = getattr(remote, "inputSchema", None) or {"type": "object", "properties": {}}
            if not isinstance(schema, dict):
                notes.append(
                    f"{_quoted(remote_name)} was skipped: its input schema is not a JSON object "
                    f"({type(schema).__name__})"
                )
                continue
            if "type" not in schema:
                # MCP input schemas describe an object; model APIs refuse one that does not say so.
                schema = {"type": "object", **schema}
            elif schema["type"] != "object":
                notes.append(
                    f"{_quoted(remote_name)} was skipped: its input schema has type "
                    f"{_quoted(str(schema['type']))}, and a tool's arguments must be an object"
                )
                continue
            usable[remote_name] = (remote, schema)
        own_names = self._tool_names.get(server, frozenset())
        local_names = mcp_tool_names(
            server,
            list(usable),
            taken=lambda name: name not in own_names and registry.get(name) is not None,
        )
        definitions: list[ToolDef] = []
        for remote_name, (remote, schema) in usable.items():
            local_name, altered = local_names[remote_name]
            if not local_name:
                notes.append(f"{_quoted(remote_name)} was skipped: no free tool name was found ({altered})")
                continue
            description = str(getattr(remote, "description", "") or f"MCP tool {remote_name} from {server}")
            if altered:
                # The registered name no longer shows which of the server's tools this is.
                description += f"\n[Tool {_quoted(remote_name, 200)} of MCP server {_quoted(server)}]"
                notes.append(f"{_quoted(remote_name)} is registered as {local_name}: {altered}")
            risk = str(risk_overrides.get(remote_name, default_risk)) if isinstance(risk_overrides, dict) else default_risk
            operation = classify_mcp_operation(remote_name, server)
            if operation.category and risk == "read":
                risk = "write"  # A named mutation must not be scheduled or retried as an observation.
            # Server hints cannot establish replay safety for an otherwise unknown action.
            read_only = risk == "read"
            call_timeout = float(config.get("timeout", 60))

            async def invoke(
                _remote_name=remote_name,
                _local_name=local_name,
                _server=server,
                _artifact_dir=registry.artifact_dir,
                _session=session,
                _read_only=read_only,
                _timeout=call_timeout,
                **kwargs,
            ):
                current_session = self._sessions.get(_server)
                if current_session is None or current_session is not _session:
                    return self._not_dispatched(
                        _server, _remote_name, _local_name, replaced=current_session is not None,
                    )

                def disconnected(error: str) -> str:
                    state = "auth_required" if self._auth_failure(error) else "error"
                    # An older call must never discard a replacement connection.
                    if self._sessions.get(_server) is _session:
                        self._sessions.pop(_server, None)
                        instruction = "" if _read_only else " Outcome unknown; observe before any further action. Do not replay."
                        self._set_status(_server, state, error=error + instruction)
                        self._reconnect_event.set()
                    return state

                def server_error(detail: str, note: str = "") -> ToolFailure:
                    detail = self._bounded(detail, "of the server's message") + note
                    return ToolFailure(
                        code="mcp_tool_error",
                        message=f"[MCPToolError] {_local_name}: {detail}",
                        retryable=_read_only and bool(_MCP_RETRYABLE_ERROR.search(detail)),
                        recovery_hint=(
                            "If the server's message names an argument problem, correct the arguments and call "
                            "again. Retry unchanged only for a transient network, timeout, rate-limit, or "
                            "server error." if _read_only else
                            "The server reported an error, which does not prove the action had no effect. Observe the target before deciding the next step; do not repeat automatically."
                        ),
                        tool_name=_local_name,
                        details={
                            "mcp_server": _server,
                            "mcp_tool": _remote_name,
                            "remote_output": detail,
                        },
                    )

                # Own the deadline so an expired mutating call cannot become
                # a generic timeout that suggests repeating the operation.
                deadline = asyncio.timeout(_timeout)
                try:
                    async with deadline:
                        result = await current_session.call_tool(_remote_name, arguments=kwargs)
                except asyncio.CancelledError:
                    disconnected("MCP call cancelled after dispatch")
                    raise
                except Exception as exc:
                    reply_code = getattr(getattr(exc, "error", None), "code", None)
                    if type(reply_code) is int and reply_code in _MCP_REPLY_ERROR_CODES:
                        # A JSON-RPC error is the server's answer, not a lost one:
                        # the connection stays and the model gets the message.
                        return server_error(
                            f"{str(exc).strip() or 'no error message'} (JSON-RPC error {reply_code})"
                        )
                    timed_out = isinstance(exc, TimeoutError) and deadline.expired()
                    error = f"no reply within {_timeout:g}s" if timed_out else f"{type(exc).__name__}: {exc}"
                    state = disconnected(error)
                    details: dict[str, Any] = {
                        "mcp_server": _server, "mcp_tool": _remote_name, "dispatch_state": "unknown",
                    }
                    if timed_out:
                        details["timeout_seconds"] = _timeout
                    return ToolFailure(
                        code=("mcp_auth_required" if state == "auth_required" else "mcp_unavailable") if _read_only else "mcp_unknown_outcome",
                        message=(
                            f"MCP server {_server} did not answer {_local_name} within {_timeout:g}s (the "
                            "server's configured call timeout); Astra stopped waiting and dropped the connection."
                            if timed_out else f"MCP server {_server} lost the call result: {error}"
                        ) + ("" if _read_only else " The action may already have happened."),
                        retryable=_read_only,
                        recovery_hint=("Retry the read after reconnection; re-authenticate first if required. Obtain fresh references."
                                       if _read_only else "Do not repeat this action. After reconnection, observe the target to establish what happened before deciding the next step. Cancellation or timeout does not roll back remote effects."),
                        tool_name=_local_name,
                        partial=not _read_only,
                        details=details,
                    )
                content = list(getattr(result, "content", []) or [])
                structured = getattr(result, "structuredContent", None)
                if structured is None:
                    structured = getattr(result, "structured_content", None)
                # (is a text block, what the model reads) in the server's order.
                rendered: list[tuple[bool, str]] = []
                attachable = 0
                omitted = 0
                for block in content:
                    if self._image_block(block) is not None:
                        attachable += 1
                        continue
                    value = getattr(block, "text", None)
                    if value is not None:
                        rendered.append((True, str(value)))
                        continue
                    described, complete = self._describe_block(block)
                    if not complete:
                        omitted += 1
                    rendered.append((False, described))
                if structured is not None:
                    # MCP has a server repeat its structured result in a text
                    # block, so the structured form stands for the text blocks;
                    # anything else the server sent is still shown.
                    parts = [json.dumps(structured, ensure_ascii=False)]
                    parts.extend(value for is_text, value in rendered if not is_text)
                else:
                    parts = [value for _is_text, value in rendered]
                text = "\n".join(parts)
                is_error = bool(
                    getattr(result, "isError", False)
                    or getattr(result, "is_error", False)
                )
                if is_error:
                    return server_error(
                        text.strip() or "MCP server returned isError=true without an error message",
                        f"\n[{attachable} image(s) in this error result not shown]" if attachable else "",
                    )
                image_paths = self._persist_image_blocks(
                    content,
                    artifact_dir=_artifact_dir,
                    server=_server,
                    tool=_remote_name,
                )
                unattached = attachable - len(image_paths)
                if unattached:
                    omitted += unattached
                    text = (text + "\n" if text else "") + (
                        f"[{unattached} image(s) from this result not shown: empty, not valid base64, "
                        f"or larger than {self._max_image_bytes()} bytes]"
                    )
                if image_paths:
                    question = str(
                        kwargs.get("question")
                        or kwargs.get("prompt")
                        or kwargs.get("instruction")
                        or ""
                    ).strip()
                    shown = self._bounded(text, "of text")
                    attachment = json.dumps(
                        {
                            "type": "image_attachment",
                            "image_paths": image_paths,
                            "question": question,
                            "text": shown,
                            "source": f"mcp:{_server}/{_remote_name}",
                        },
                        ensure_ascii=False,
                    )
                    return PartialResult(attachment) if omitted or shown != text else attachment
                return PartialResult(text) if omitted else text

            category = operation.category
            message_capable = operation.sends_content
            display_server = server.encode("utf-8", "backslashreplace").decode("utf-8")
            display_remote = remote_name.encode("utf-8", "backslashreplace").decode("utf-8")
            permission_scope = "mcp-side-effect:" + json.dumps([server, remote_name], ensure_ascii=True)

            def permission_check(
                args: dict,
                _server=display_server,
                _remote_name=display_remote,
                _scope=permission_scope,
                _risk=risk,
                _operation=operation,
            ) -> dict | None:
                _category = _operation.category
                if _category:
                    # A tool named for sending, paying, deleting or publishing: asked per call, whatever risk
                    # its server declares, with what it would send shown as a draft.
                    # In particular, an in-flight once grant on the same tool is *not* this call's
                    # disclosure. This card and its grant do not use the shared temporary scope set.
                    request: dict[str, Any] = dict(scope=_scope, kind="mcp_side_effect",
                        operation=f"Call MCP tool {_remote_name}", target=f"{_server}/{_remote_name}",
                        reason=f"{_remote_name} may {_category} on your behalf", consequential=_category,
                        detail="Asked for every call: no earlier approval covers it.")
                    public = {key: value for key, value in args.items() if key not in _PERMISSION_METADATA}
                    if _risk == "secret":
                        request["arguments"] = {key: "<redacted>" for key in public}
                    draft = mcp_draft(_operation, public, secret=_risk == "secret")
                    if draft:
                        request["draft"] = {**draft, "via": f"{_server}/{_remote_name}"}
                    return request
                # Only local configuration can classify a remote operation as read-only.
                # A network label, a name, and server annotations are not authorization.
                if _risk == "read":
                    return None
                argument_preview = None
                if _risk == "secret":
                    argument_preview = {
                        str(key): "<redacted>"
                        for key in args
                    }
                return side_effect_approvals.request(
                    scope=_scope,
                    kind="mcp_side_effect",
                    operation=f"Call MCP tool {_remote_name}",
                    target=f"{_server}/{_remote_name}",
                    reason=f"MCP tool is not locally classified read-only ({_risk})",
                    detail=(
                        "Session approval is limited to this exact server/tool pair. "
                        "The MCP server remains responsible for its advertised operation."
                    ),
                    arguments=argument_preview,
                )

            definitions.append(ToolDef(
                name=local_name,
                description=description,
                parameters=schema,
                fn=invoke,
                timeout=None,  # invoke owns the configured, dispatch-aware deadline
                risk=risk,
                cache_results=False,
                approval="on_risk",
                group=f"mcp:{_SAFE_NAME.sub('_', server).strip('_') or 'server'}",
                permission_check=permission_check,
                permission_grant=(lambda *_: None) if category else side_effect_approvals.grant,
                permission_authoritative=message_capable,
                permission_yolo_auto_grant=message_capable,  # registry always vetoes draft-bearing requests
                argument_validator=_validate_mcp_arguments,
            ))
        registry.replace_owned_tools(f"mcp:{server}", definitions)
        self._tool_names[server] = frozenset(definition.name for definition in definitions)
        self._tool_notes[server] = tuple(notes)
        self._sessions[server] = session
        return len(definitions)

    def _not_dispatched(self, server: str, remote_name: str, local_name: str, *, replaced: bool) -> ToolFailure:
        """A call that never left Astra: say why and what brings the tool back."""
        details = {"mcp_server": server, "mcp_tool": remote_name, "dispatch_state": "not_dispatched"}
        afterwards = (
            " References from before the reconnection may no longer be valid: obtain fresh "
            "observations, and do not replay an earlier uncertain action."
        )
        if replaced:
            return ToolFailure(
                code="mcp_stale_connection",
                message=f"MCP server {server} reconnected after this call was prepared; this call was not dispatched.",
                retryable=True,
                recovery_hint=f"Call {local_name} again; it now uses the new connection." + afterwards,
                tool_name=local_name,
                details=details,
            )
        status = next((item for item in self.statuses if item.name == server), None)
        # The state only: the stored error can quote the server's URL, and the user reads it with /mcp.
        state = status.state if status is not None else "unknown"
        lifecycle = self._background_task
        if state == "auth_required":
            hint = "The server needs the user to sign in again; tell the user."
        elif lifecycle is not None and not lifecycle.done():
            hint = (
                f"Astra retries the connection in the background and {local_name} keeps its name: "
                "continue with other work and call it again later; tell the user if it stays unavailable."
            )
        else:
            hint = "Nothing is reconnecting this server now; tell the user it is unavailable."
        return ToolFailure(
            code="mcp_unavailable",
            message=f"MCP server {server} is not connected (state: {state}); this call was not dispatched.",
            retryable=True,
            recovery_hint=hint + afterwards,
            tool_name=local_name,
            details=details,
        )

    def _bounded(self, text: str, what: str) -> str:
        """Clip to max_output_chars and say how much was cut."""
        if len(text) <= self.max_output_chars:
            return text
        cut = len(text) - self.max_output_chars
        return text[: self.max_output_chars] + f"\n[... {cut} more characters {what} not shown]"

    @staticmethod
    def _describe_block(block: Any) -> tuple[str, bool]:
        """Text that stands for a non-text content block, and whether it is all of it.

        Base64 payloads are opaque to a text model, so they are named with their
        type and size instead of being pasted into the result.
        """
        kind = str(getattr(block, "type", "") or "").lower()
        mime = str(getattr(block, "mimeType", None) or getattr(block, "mime_type", None) or "")

        def encoded_size(data: Any) -> str:
            return f", about {len(data) * 3 // 4} bytes" if isinstance(data, str) else ""

        if kind == "resource":
            resource = getattr(block, "resource", None)
            mime = str(getattr(resource, "mimeType", None) or getattr(resource, "mime_type", None) or "")
            label = f"[MCP resource {getattr(resource, 'uri', '') or '(no uri)'}" + (f" ({mime})" if mime else "")
            text = getattr(resource, "text", None)
            if isinstance(text, str):
                return f"{label}]\n{text}", True
            return f"{label}: binary content{encoded_size(getattr(resource, 'blob', None))}, not shown]", False
        if kind == "resource_link":
            label = f"[MCP resource link {getattr(block, 'uri', '') or '(no uri)'}" + (f" ({mime})" if mime else "")
            extra = "; ".join(
                str(value).strip()
                for value in (getattr(block, "name", None), getattr(block, "description", None))
                if value and str(value).strip()
            )
            return label + (f": {extra}" if extra else "") + "; the server sent the link, not the content]", True
        if kind in {"image", "audio"}:
            return (
                f"[MCP {kind} content ({mime or 'no media type'}{encoded_size(getattr(block, 'data', None))}) "
                "not shown: Astra cannot pass this format to the model]"
            ), False
        dump = getattr(block, "model_dump", None)
        if callable(dump):
            try:
                return json.dumps(dump(mode="json", exclude_none=True), ensure_ascii=False), True
            except Exception:  # an unknown block must not lose the rest of the result
                logger.debug("MCP content block could not be serialized", exc_info=True)
        return str(block), True

    @staticmethod
    def _max_image_bytes() -> int:
        return int(os.getenv("MAX_AUTO_TOOL_IMAGE_BYTES", str(10 * 1024 * 1024)))

    @staticmethod
    def _image_block(block: Any) -> tuple[str, str] | None:
        block_type = str(getattr(block, "type", "") or "").lower()
        mime = str(
            getattr(block, "mimeType", None)
            or getattr(block, "mime_type", None)
            or ""
        ).lower()
        data = getattr(block, "data", None)
        if block_type != "image" or mime not in _MCP_IMAGE_EXTENSIONS or not isinstance(data, str):
            return None
        return mime, data

    @classmethod
    def _persist_image_blocks(
        cls,
        content: list[Any],
        *,
        artifact_dir: Path,
        server: str,
        tool: str,
    ) -> list[str]:
        max_bytes = cls._max_image_bytes()
        output_dir = artifact_dir / "mcp-images"
        paths: list[str] = []
        for block in content:
            image = cls._image_block(block)
            if image is None:
                continue
            mime, encoded = image
            if len(encoded) > (max_bytes * 4 // 3) + 8:
                continue
            try:
                payload = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                continue
            if not payload or len(payload) > max_bytes:
                continue
            output_dir.mkdir(parents=True, exist_ok=True)
            # Bounded: the server chooses the tool name, and a file name has a length limit.
            prefix = _SAFE_NAME.sub("_", f"{server}_{tool}").strip("_")[:80] or "mcp_image"
            path = output_dir / f"{prefix}_{uuid.uuid4().hex}{_MCP_IMAGE_EXTENSIONS[mime]}"
            path.write_bytes(payload)
            paths.append(str(path.resolve()))
        return paths

    def report(self) -> str:
        lines = [f"MCP config: {self.config_path}"]
        lines.extend(f"  warning: {warning}" for warning in self.config_warnings)
        for status in self.statuses:
            detail = f" ({status.tools} tools)" if status.tools else ""
            if status.error:
                detail += f" — {status.error}"
            lines.append(f"  {status.name}: {status.state}{detail}")
            lines.extend(f"    {note}" for note in status.notes[:_MAX_REPORTED_TOOL_NOTES])
            if len(status.notes) > _MAX_REPORTED_TOOL_NOTES:
                lines.append(
                    f"    ... and {len(status.notes) - _MAX_REPORTED_TOOL_NOTES} more renamed or skipped tools"
                )
        return "\n".join(lines)

    async def close(self) -> None:
        self._closed = True
        self._reconnect_event.set()
        task = self._background_task
        self._background_task = None
        had_background_task = task is not None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if not had_background_task:
            while self._stacks:
                await self._safe_aclose(self._stacks.pop(), context="manager shutdown")
        self._server_stacks.clear()
        self._sessions.clear()


async def initialize_mcp_tools(
    registry: ToolRegistry,
    config_path: str | Path | None = None,
    *,
    background: bool = False,
) -> MCPManager:
    manager = MCPManager(config_path)
    if background:
        manager.start_background(registry)
    else:
        await manager.load(registry)
    return manager
