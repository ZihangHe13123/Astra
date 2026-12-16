"""Code Mode ``run_code``: model-written programs that orchestrate tool calls.

A ``run_code`` program runs in a subprocess (``sys.executable -c <wrapper>``),
NOT in the agent process. The wrapper binds a ``tools`` namespace whose calls
are marshalled as JSON over the subprocess's stderr/stdin to the host, which
dispatches them through the agent's real single-tool execution path (approval,
claim, policy, hooks, postconditions all apply). This keeps the model's code
out of the agent's process, so a Python reflection escape cannot touch host
memory, the process-wide stdout, or spawn orphaned asyncio tasks that survive
cancellation.

Only what the program prints and returns comes back: prints become ``logs``
and the returned value becomes the JSON ``result``.

A tool call that needs interactive approval suspends its per-request RPC
future until the user decides; a denied, cancelled, or unanswerable decision
surfaces to the program as a ``ToolCallError`` starting with a
``[ToolApproval...]`` prefix.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import os
import signal
import sys
import traceback
from typing import Any, Awaitable, Callable, cast
from pathlib import Path
import uuid

from agent.runtime import host_execution
from agent.runtime.bounded_artifacts import positive_int_env
from agent.runtime.shell_hardline import HardlineDenied
from agent.runtime.self_protection import HostProcessGuard
from agent.runtime.process_env import hidden_process_creationflags
from agent.runtime.tool_failure import ToolFailure
from agent.runtime.tools.disclosure import DISPATCH_TOOLS
from agent.runtime.tools.registry import PermissionArguments, ToolDef, ToolPreparationError, ToolRegistry
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.docker_endpoint import bind_endpoint, docker_env
from agent.sandbox.capabilities import capabilities_of
from agent.sandbox.local import _discard_stream
from agent.sandbox.native import NativeSandbox, native_invocation
from agent.sandbox.native_ptc import NativePtcProcess, start_native_ptc
from .mounted_execution import guest_request, network_permission
from agent.sandbox.router import SandboxRouter


class ToolCallError(Exception):
    """Raised inside a run_code program when a bound tool call fails."""


class CodeRunFailed(Exception):
    """A program-run failure with a stable classification and captured logs."""

    def __init__(self, kind: str, message: str, logs: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.logs = logs


class RunFailure(str):
    """Text of a failed program run; ``kind`` is its stable classification.

    It stays a string for callers that only render it. The registered tool
    turns it into a ``ToolFailure`` so the model is not told the run succeeded.
    """

    kind: str

    def __new__(cls, kind: str, text: str):
        value = super().__new__(cls, text)
        value.kind = kind
        return value


# kind -> (the same program may be run again as it is, what to do next)
_RUN_FAILURE_RECOVERY: dict[str, tuple[bool, str]] = {
    "invalid_description": (False, "Pass a short non-empty description of what the program does."),
    "tool_call_failed": (
        False,
        "The program stopped at this tool call; calls it completed earlier were not undone. Fix the "
        "failing call or catch ToolCallError in the program, and do not repeat writes that already succeeded.",
    ),
    "exception": (
        False,
        "Fix the program. Tool calls it completed before the exception were not undone, so do not "
        "repeat writes that already succeeded.",
    ),
    "invalid_output": (False, "Return a JSON-serializable value (string, number, list or dict) or print the text."),
    "output_limit": (
        False,
        "The tool calls ran, but the returned value was dropped. Print or return less: filter or "
        "summarize in the program, and do not repeat writes that already succeeded.",
    ),
    "message_limit": (
        False,
        "Keep large data in a workspace file and pass only its path. Check earlier tool effects before retrying.",
    ),
    "timeout": (
        False,
        "Tool calls the program completed were not undone, and a call that was still running may or may "
        "not have taken effect. Check the current state before running anything again, then split the "
        "work into shorter programs.",
    ),
    "sandbox": (False, "run_code cannot start in this environment. Call the tools directly instead."),
    "unavailable": (False, "run_code cannot run in this session. Call the tools directly instead."),
}


def _run_tool_failure(failure: RunFailure) -> ToolFailure:
    """Report a failed run as a failure. The registry shortens a long text and saves it whole."""
    retryable, hint = _RUN_FAILURE_RECOVERY.get(failure.kind, _RUN_FAILURE_RECOVERY["exception"])
    return ToolFailure(
        code=f"run_code_{failure.kind}", message=str(failure), retryable=retryable, recovery_hint=hint,
    )


# These tools must remain first-class model calls so their provenance and
# backend event names stay observable. They are never callable from a PTC
# program, even when the surrounding mode also exposes run_code.
CODE_MODE_DIRECT_TOOLS = frozenset({"ask_user_question", "computer_apps", "plan_update"})
PtcProcess = asyncio.subprocess.Process | NativePtcProcess
_RPC_MESSAGE_LIMIT = 8 * 1024 * 1024
_RPC_DIAGNOSTIC_LIMIT = 8_000
_DONE_EXIT_GRACE_SECONDS = 2.0


def _nested_parameter_type(schema) -> str:
    if not isinstance(schema, dict):
        return "any"
    values = schema.get("enum")
    if isinstance(values, list) and 1 <= len(values) <= 6:
        literals = "|".join(json.dumps(value, ensure_ascii=False) for value in values)
        if len(literals) <= 48:
            return literals
    kind = schema.get("type")
    if isinstance(kind, list):
        return "|".join(_nested_parameter_type({**schema, "type": value}) for value in kind) or "any"
    if kind == "array":
        items = schema.get("items")
        return f"list[{_nested_parameter_type(items)}]" if isinstance(items, dict) else "list"
    primitives = {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "object": "dict"}
    return primitives.get(kind, "any") if isinstance(kind, str) else "any"


def format_nested_tool_signature(tool: ToolDef) -> str:
    properties = tool.parameters.get("properties") or {}
    required = tool.parameters.get("required") or []
    params = [
        f"{name}{'' if name in required else '?'}: {_nested_parameter_type(properties[name])}"
        for name in sorted(properties, key=lambda name: name not in required)
    ]
    return f"{tool.name}({', '.join(params)})"


def _max_tool_calls() -> int:
    return positive_int_env("RUN_CODE_MAX_TOOL_CALLS", 100)


def _program_tool_signature(name: str, args: dict[str, Any]) -> str:
    """Return the canonical signature used by the host-side repeat guard."""
    return f"{name}:{json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)}"


def _max_output_chars() -> int:
    return positive_int_env("RUN_CODE_MAX_OUTPUT_CHARS", 32_000)


def _render_success(logs: str, result: Any, returned: bool) -> str:
    parts: list[str] = []
    if logs.strip():
        parts.append(logs.rstrip())
    if returned:
        try:
            rendered = json.dumps(result, ensure_ascii=False, indent=2)
        except (TypeError, ValueError) as exc:
            raise CodeRunFailed(
                "invalid_output",
                f"run_code returned a value that is not JSON-serializable: {exc}",
                logs,
            )
        if rendered != "null":
            parts.append(rendered)
    if not parts:
        return "(run_code completed with no output)"
    text = "\n".join(parts)
    if len(text) > _max_output_chars():
        raise CodeRunFailed(
            "output_limit",
            f"run_code output exceeded {_max_output_chars()} characters",
            logs[:_max_output_chars()],
        )
    return text


def _logs_then(message: str, logs_text: str) -> str:
    """Place captured program output before the failure message (chronological)."""
    stripped = logs_text.rstrip()
    return f"{stripped}\n{message}" if stripped else message


# The subprocess wrapper uses a private copy of stderr for RPC. Program prints
# are buffered for the final result and ordinary stderr goes to the null device.
_PTC_WRAPPER = r'''
import os, sys

# Use only interpreter installation paths for the wrapper's imports.
_installation_roots = {
    os.path.normcase(os.path.realpath(prefix))
    for prefix in (sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix)
}

def _installed_path(entry):
    if not entry:
        return False
    real = os.path.normcase(os.path.realpath(entry))
    return any(real == root or real.startswith(root.rstrip(os.sep) + os.sep) for root in _installation_roots)

_program_path = [entry for entry in sys.path if entry != ""]
if "" in sys.path:
    _program_path.append("")
sys.path[:] = [entry for entry in sys.path if _installed_path(entry)]
import asyncio, json, io, traceback, contextlib

_requests = sys.stdin
if os.name == "nt":
    # Keep blocking RPC reads off the standard handle used by Windows child processes.
    _input_fd = os.dup(0)
    os.set_inheritable(_input_fd, False)
    _requests = os.fdopen(_input_fd, "r", encoding="utf-8")
    _null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(_null, 0)
    os.close(_null)

_protocol_fd = os.dup(2)
# Duplicating a standard stream on Windows defaults to an inheritable handle.
os.set_inheritable(_protocol_fd, False)
_protocol = os.fdopen(_protocol_fd, "w", encoding="utf-8")
_null = os.open(os.devnull, os.O_WRONLY)
os.dup2(_null, 2)
os.close(_null)

class ToolCallError(Exception):
    pass

_rpc_id = 0

def _next_id():
    global _rpc_id
    _rpc_id += 1
    return _rpc_id

def _send(msg):
    _protocol.write(json.dumps(msg) + "\n")
    _protocol.flush()

_pending = {}

class _Tools:
    def __getattr__(self, name):
        async def bound(**kwargs):
            rid = _next_id()
            fut = asyncio.get_running_loop().create_future()
            _pending[rid] = fut
            _send({"type": "tool_request", "id": rid, "name": name, "args": kwargs})
            resp = await fut
            if resp.get("error"):
                raise ToolCallError(resp["error"])
            return resp.get("output", "")
        return bound

    async def gather(self, *coros):
        return list(await asyncio.gather(*coros))

def _main():
    logs = io.StringIO()
    loop = None
    mount_resources = contextlib.ExitStack()
    try:
        spec = json.loads(_requests.readline())
        code = spec["code"]
        if mount := spec.get("mount_input"):
            import tempfile
            guard_dir = mount_resources.enter_context(tempfile.TemporaryDirectory(prefix="astra-ptc-", dir="/tmp"))
            worker = {}
            exec(mount["worker"], worker)
            mount_pins = mount_resources.enter_context(contextlib.ExitStack())
            worker["prepare_mount"](mount["checks"], guard_dir, mount_pins, native=bool(mount.get("native")))
        import threading
        sys.path[:] = _program_path
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        def _stdin_reader_loop():
            while True:
                line = _requests.readline()
                if not line:
                    break
                try:
                    resp = json.loads(line)
                except Exception:
                    continue
                fut = _pending.pop(resp.get("id"), None)
                if fut is not None and not fut.done():
                    loop.call_soon_threadsafe(fut.set_result, resp)

        threading.Thread(target=_stdin_reader_loop, daemon=True).start()
        tools = _Tools()
        wrapped = "async def __ptc_main__():\n" + "\n".join(("    " + line if line.strip() else "") for line in code.splitlines())
        # No __builtins__ key: exec injects the full builtins, so `import`, `type`,
        # and `except Exception` all work. The selected sandbox owns isolation.
        ns = {"tools": tools, "ToolCallError": ToolCallError, "asyncio": asyncio}
        exec(compile(wrapped, "<run_code>", "exec"), ns, ns)
        main = ns["__ptc_main__"]

        async def run():
            with contextlib.redirect_stdout(logs):
                return await main()

        result = loop.run_until_complete(run())
        _send({"type": "done", "result": result, "logs": logs.getvalue()})
    except BaseException as exc:
        _send({"type": "done", "error": "".join(traceback.format_exception_only(type(exc), exc)).strip(), "logs": logs.getvalue()})
    finally:
        try:
            if loop is not None:
                loop.close()
        finally:
            mount_resources.close()

_main()
'''


def _tool_allowed(agent: Any, name: str) -> bool:
    """Mirror mode allowlists and the default exposure/compatibility gate."""
    tool_def = agent.tools.get(name)
    if tool_def is None:
        return False
    if name in CODE_MODE_DIRECT_TOOLS or name in DISPATCH_TOOLS or tool_def.result_persistence == "request_local":
        return False
    allowlist = getattr(agent, "tool_allowlist", None)
    if allowlist is not None:
        return name in allowlist
    return bool(agent.tools.visible_by_default(tool_def) or tool_def.allow_hidden_execution)


def _tool_risk(agent: Any, name: str) -> str:
    tool_def = agent.tools.get(name)
    return str(getattr(tool_def, "risk", "read")) if tool_def is not None else "read"


async def _stop_program(proc: PtcProcess) -> None:
    """Stop the owned wrapper and descendants, including a Docker container."""
    if callable(stop := getattr(proc, "stop", None)):
        await cast(Callable[[], Awaitable[None]], stop)()
        return
    proc = cast(asyncio.subprocess.Process, proc)
    container_name = str(getattr(proc, "_astra_container_name", "") or "")
    if container_name:
        if proc.returncode is None:
            with suppress(ProcessLookupError, OSError):
                proc.kill()
            with suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
                await asyncio.wait_for(proc.wait(), timeout=5)
        cleanup = await asyncio.create_subprocess_exec(
            str(getattr(proc, "_astra_docker_cmd", "docker")),
            "rm", "-f", container_name,
            env=getattr(proc, "_astra_docker_env", None), stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=hidden_process_creationflags(),
        )
        with suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
            await asyncio.wait_for(cleanup.communicate(), timeout=5)
        return

    if proc.returncode is not None:
        return
    if os.name == "nt":
        killer = await asyncio.create_subprocess_exec(
            "taskkill.exe", "/PID", str(proc.pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=hidden_process_creationflags(),
        )
        with suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
            await asyncio.wait_for(killer.communicate(), timeout=5)
    else:
        with suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        with suppress(ProcessLookupError, OSError):
            proc.kill()
    with suppress(asyncio.TimeoutError, ProcessLookupError, OSError):
        await asyncio.wait_for(proc.wait(), timeout=5)


def _inspect_host_program(active, source, workspace=None, safety_paths=()):
    ctx = host_execution.context_for(active, workspace=workspace, safety_paths=safety_paths)
    return host_execution.inspect_host("ptc", source, ctx, getattr(active, "process_guard", None) or HostProcessGuard())


def _host_opted_in(active):
    return os.getenv("RUN_CODE_ALLOW_HOST", "").strip().lower() in {"1", "true", "yes", "on"}


def run_code_unavailable_reason(active) -> str:
    if isinstance(active, NativeSandbox):
        return f"Native unavailable: {active.unavailable_reason}" if active.unavailable_reason else ""
    caps = capabilities_of(active)
    if caps.direct_workspace is not None:
        return "Native run_code requires Docker; select /sandbox on"
    if caps.mount is None:
        if caps.isolates_host_os:
            return "Use the private transaction tools"
        if not _host_opted_in(active):
            return "Host PTC requires RUN_CODE_ALLOW_HOST"
    return ""


async def _spawn_program(agent: Any, source: str = "pass", receipt=None) -> PtcProcess:
    """Start the run_code wrapper in the selected execution environment."""
    sandbox = getattr(agent, "_sandbox", None)
    active = await sandbox.resolve() if isinstance(sandbox, SandboxRouter) else getattr(sandbox, "current", sandbox)
    if receipt is not None and receipt.inspection.owner is not active:
        raise CodeRunFailed("sandbox", "The selected host execution backend changed")
    if isinstance(active, NativeSandbox):
        try:
            with native_invocation(), host_execution.use_receipt(receipt):
                now = await asyncio.to_thread(host_execution.recheck, active, "ptc", source)
                policy = active.execution_policy()
                if policy.digest != now.context.native_policy:
                    raise CodeRunFailed("sandbox", "Native policy changed after preflight")
            mount_input = None
            if now.context.mount is not None:
                from . import mount_guest

                mount_input = {
                    "checks": guest_request(now),
                    "worker": Path(mount_guest.__file__).read_text(encoding="utf-8"),
                    "native": True,
                }
            native_proc = await start_native_ptc(active, policy, _PTC_WRAPPER, message_limit=_RPC_MESSAGE_LIMIT)
        except HardlineDenied as exc:
            if isinstance(exc.__cause__, SyntaxError):
                raise CodeRunFailed("exception", "SyntaxError: " + exc.__cause__.msg) from exc
            raise CodeRunFailed("sandbox", str(exc)) from exc
        except (ValueError, OSError, RuntimeError) as exc:
            raise CodeRunFailed("sandbox", str(exc)) from exc
        setattr(native_proc, "_astra_checked_source", now.executable or source)
        if mount_input is not None:
            setattr(native_proc, "_astra_mount_input", mount_input)
        return native_proc
    if capabilities_of(active).direct_workspace is not None:
        raise CodeRunFailed("sandbox", "Native run_code requires Docker; select /sandbox on")
    container_name = ""
    docker_command = ""
    now = None
    if capabilities_of(active).mount is not None:
        if not isinstance(active, DockerSandbox):
            raise CodeRunFailed("sandbox", "No PTC transport for the selected mounted backend")
        with host_execution.use_receipt(receipt):
            try:
                now = await asyncio.to_thread(host_execution.recheck, active, "ptc", source)
            except HardlineDenied as exc:
                raise CodeRunFailed(exc.code, str(exc)) from exc
        with bind_endpoint(now.context.endpoint):
            await active._ensure_image()
        host_execution.verify_mounted_backend(active, now.context)
        docker_command = active.docker_cmd
        container_name = f"astra-run-code-{uuid.uuid4().hex[:16]}"
        args = [
            active.docker_cmd, "run", "--rm", "-i", "--name", container_name,
            *active._container_options(),
            active.image,
            "python", "-c", _PTC_WRAPPER,
        ]
    else:
        if capabilities_of(active).isolates_host_os:
            raise CodeRunFailed("sandbox", "The selected private backend has no general PTC transport")
        if not _host_opted_in(active):
            raise CodeRunFailed(
                "sandbox",
                "PTC requires DockerSandbox or NativeSandbox; set RUN_CODE_ALLOW_HOST=1 only for "
                "explicitly trusted host execution",
            )
        prior = receipt.inspection.context if receipt else None
        try:
            now = await asyncio.to_thread(_inspect_host_program, active, source, prior.workspace if prior else None,
                                          prior.safety_paths if prior else ())
            if receipt is not None:
                receipt.consume(now)
            elif now.findings.notices:
                raise HardlineDenied("Host PTC requires one-time human approval")
        except HardlineDenied as exc:
            if isinstance(exc.__cause__, SyntaxError):
                raise CodeRunFailed("exception", "SyntaxError: " + exc.__cause__.msg) from exc
            raise CodeRunFailed(exc.code, str(exc)) from exc
        args = [sys.executable, "-c", _PTC_WRAPPER]
    kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.PIPE,
        # stdout is unused: program prints are captured in the wrapper and
        # returned via the `done` RPC message. DEVNULL prevents a full pipe
        # buffer from deadlocking a program that writes to stdout directly.
        "stdout": asyncio.subprocess.DEVNULL,
        "stderr": asyncio.subprocess.PIPE,
        "limit": _RPC_MESSAGE_LIMIT,
    }
    if now is not None and now.context.mount:
        kwargs["env"] = docker_env(now.context.endpoint)
    if now is not None and now.context.mount is None:
        kwargs["cwd"] = now.context.directory
    if os.name == "nt":
        kwargs["creationflags"] = hidden_process_creationflags(new_process_group=True)
    else:
        kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_exec(*args, **kwargs)
    if now is not None:
        setattr(proc, "_astra_checked_source", now.executable or source)
        if now.context.mount:
            from . import mount_guest
            setattr(proc, "_astra_mount_input", {"checks": guest_request(now), "worker": Path(mount_guest.__file__).read_text(encoding="utf-8")})
    if container_name:
        setattr(proc, "_astra_container_name", container_name)
        setattr(proc, "_astra_docker_cmd", docker_command)
        setattr(proc, "_astra_docker_env", kwargs.get("env"))
    return proc


async def _write_stdin(proc: PtcProcess, payload: dict) -> None:
    if proc.stdin is None:
        raise RuntimeError("subprocess stdin is unavailable")
    proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
    await proc.stdin.drain()


async def _handle_tool_request(
    proc: PtcProcess,
    agent: Any,
    msg: dict,
    state: dict[str, Any],
    task_id: str,
    stdin_lock: asyncio.Lock,
) -> None:
    from agent.runtime.react import tool_event_image_kind

    name = str(msg.get("name") or "")
    request_id = msg.get("id")

    async def reply(output: str, error: str) -> None:
        try:
            async with stdin_lock:
                await _write_stdin(proc, {"type": "tool_result", "id": request_id, "output": output, "error": error})
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, EOFError, OSError):
            # The program may have timed out or exited while the host-side
            # tool call was finishing. Cleanup owns the process at that point.
            return

    if not _tool_allowed(agent, name):
        await reply("", f"[ToolDisabled] Tool '{name}' is not available in the current mode.")
        return
    # Authorization (policy, static approval gate, dynamic permission_check,
    # the interactive decision) lives inside the registry execute path that
    # _execute_tool_call enters, so this task suspends here until the user
    # decides; a denied/cancelled decision returns its structured error.
    tool_def = agent.tools.get(name)
    args = dict(msg.get("args") or {})
    signature = _program_tool_signature(name, args)
    async with state["lock"]:
        state["calls"] += 1
        tool_calls = state["tool_counts"].get(name, 0) + 1
        state["tool_counts"][name] = tool_calls
        signature_calls = state["signature_counts"].get(signature, 0) + 1
        state["signature_counts"][signature] = signature_calls
        tool_limit = tool_def.max_calls_per_turn if tool_def is not None else None
        over_budget = state["calls"] > state["limit"]
        over_tool_budget = tool_limit is not None and tool_calls > tool_limit
        repeated = (
            (tool_def is None or tool_def.repeat_guard)
            and signature_calls > state["repeat_limit"]
        )
    if over_budget:
        await reply("", f"run_code program exceeded its {state['limit']}-call tool budget")
        return
    if over_tool_budget:
        await reply(
            "",
            f"[ToolBudgetExhausted] tool '{name}' reached its per-program limit "
            f"of {tool_limit} calls",
        )
        return
    if repeated:
        await reply(
            "",
            f"[ToolCircuitOpen] repeated tool call detected for '{name}' "
            f"after {state['repeat_limit']} identical calls",
        )
        return
    try:
        event = await agent._execute_tool_call(
            {"id": f"code:{request_id}", "name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            task_id=task_id,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        event = {"output": "", "error": f"{type(exc).__name__}: {exc}"}
    if tool_event_image_kind({"name": name, **event}) is not None:
        await reply(
            "",
            f"[ImageResult] {name} returned a picture for the model; a program cannot pass it on. "
            f"Call {name} outside run_code if your tool list offers it.",
        )
        return
    error = str(event.get("error") or "")
    hint = str(event.get("recovery_hint") or "").strip()
    if error and hint and hint not in error:
        # The program only receives text; without this a tool's structured
        # recovery hint would never reach the model that wrote the program.
        error = f"{error} Recovery: {hint}"
    await reply(
        str(event.get("output") or event.get("tool_output") or ""),
        error,
    )


async def execute_run_code(
    agent: Any,
    code: str,
    description: str,
    *,
    task_id: str = "",
    timeout: float | None = None,
    _host_receipt=None,
) -> str:
    """Execute a model-written program in a subprocess against the tool registry."""
    if not description.strip():
        return RunFailure("invalid_description", "[run_code] invalid description: expected a non-empty string")

    effective_timeout = timeout if timeout is not None else positive_int_env(
        "RUN_CODE_TIMEOUT_SECONDS", 120
    )
    proc: PtcProcess | None = None
    proc_reaped = False
    discard_output: asyncio.Task[None] | None = None
    tool_tasks: set[asyncio.Task[Any]] = set()
    read_tasks: set[asyncio.Task[Any]] = set()

    async def cancel_tool_tasks() -> None:
        tasks = tuple(tool_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        tool_tasks.clear()
        read_tasks.clear()

    try:
        proc = await _spawn_program(agent, code, _host_receipt)
        await _write_stdin(proc, {"code": getattr(proc, "_astra_checked_source", code), "mount_input": getattr(proc, "_astra_mount_input", None)})
        state: dict[str, Any] = {
            "calls": 0,
            "limit": _max_tool_calls(),
            "repeat_limit": 2,
            "tool_counts": {},
            "signature_counts": {},
            "lock": asyncio.Lock(),
        }
        stdin_lock = asyncio.Lock()
        write_lock = asyncio.Lock()
        final: dict[str, Any] = {"result": None, "error": "", "logs": ""}
        diagnostics = ""
        done_received = False
        stderr = proc.stderr
        if stderr is None:
            return RunFailure("exception", "[run_code] exception: subprocess stderr unavailable")

        async def drain_tool_tasks() -> None:
            tasks = tuple(read_tasks)
            if not tasks:
                return
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if task.done():
                        read_tasks.discard(task)

        def schedule_tool_task(msg: dict) -> asyncio.Task[Any]:
            task = asyncio.create_task(
                _handle_tool_request(proc, agent, msg, state, task_id, stdin_lock)
            )
            tool_tasks.add(task)
            task.add_done_callback(tool_tasks.discard)
            return task

        async def rpc_loop() -> None:
            nonlocal done_received, diagnostics, discard_output
            while True:
                try:
                    line = await stderr.readuntil(b"\n")
                except asyncio.IncompleteReadError as exc:
                    line = exc.partial
                except asyncio.LimitOverrunError as exc:
                    if isinstance(proc, asyncio.subprocess.Process):
                        # Let the subprocess pipe reach EOF during cleanup even
                        # when asyncio has paused it at the buffer limit.
                        discard_output = asyncio.create_task(_discard_stream(stderr))
                    raise CodeRunFailed(
                        "message_limit",
                        f"A message from the program to the host exceeded {_RPC_MESSAGE_LIMIT:,} bytes. "
                        "Write large data to a workspace file and pass only its path.",
                    ) from exc
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    msg = None
                if not isinstance(msg, dict):
                    tail = line[-_RPC_DIAGNOSTIC_LIMIT:].replace(b"\r\n", b"\n").decode("utf-8", errors="replace")
                    diagnostics = (diagnostics + tail)[-_RPC_DIAGNOSTIC_LIMIT:]
                    continue
                if msg.get("type") == "tool_request":
                    name = str(msg.get("name") or "")
                    risk = _tool_risk(agent, name)
                    if risk in {"read", "network"}:
                        task = schedule_tool_task(msg)
                        read_tasks.add(task)
                    else:
                        # Side-effecting tools: drain reads, then run serially.
                        await drain_tool_tasks()
                        async with write_lock:
                            await schedule_tool_task(msg)
                elif msg.get("type") == "done":
                    await drain_tool_tasks()
                    done_received = True
                    final["result"] = msg.get("result")
                    final["error"] = str(msg.get("error") or "")
                    final["logs"] = str(msg.get("logs") or "")
                    break

        loop = asyncio.get_running_loop()
        deadline = loop.time() + effective_timeout
        await asyncio.wait_for(rpc_loop(), timeout=float(effective_timeout))
        if proc.stdin is not None:
            proc.stdin.close()
        remaining = max(0.0, deadline - loop.time())
        # Once the program has answered, cleanup cannot turn that result into a timeout.
        try:
            await asyncio.wait_for(proc.wait(), min(remaining, _DONE_EXIT_GRACE_SECONDS) if done_received else remaining)
        except asyncio.TimeoutError:
            if not done_received:
                raise
        else:
            proc_reaped = True

        if not done_received:
            failure = "[run_code] exception: subprocess exited without a done message"
            detail = diagnostics.strip() or f"subprocess exited with code {proc.returncode}"
            detail_limit = _RPC_DIAGNOSTIC_LIMIT - len(failure) - 1
            return RunFailure("exception", _logs_then(failure, detail[-detail_limit:]))

        if final["error"]:
            error_text = final["error"]
            prefix = "ToolCallError:"
            if error_text.startswith(prefix):
                return RunFailure("tool_call_failed", _logs_then(
                    f"[run_code] tool call failed: {error_text[len(prefix):].strip()}",
                    final["logs"],
                ))
            if "not JSON serializable" in error_text:
                return RunFailure(
                    "invalid_output", _logs_then(f"[run_code] invalid_output: {error_text}", final["logs"]),
                )
            return RunFailure("exception", _logs_then(f"[run_code] exception: {error_text}", final["logs"]))
        return _render_success(final["logs"], final["result"], True)
    except CodeRunFailed as exc:
        return RunFailure(exc.kind, _logs_then(f"[run_code] {exc.kind}: {exc.message}", exc.logs))
    except asyncio.TimeoutError:
        return RunFailure("timeout", f"[run_code] timeout: program exceeded {effective_timeout}s")
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        detail = "".join(traceback.format_exception_only(type(exc), exc)).strip()
        return RunFailure("exception", f"[run_code] exception: {detail}")
    finally:
        await cancel_tool_tasks()
        if proc is not None and not proc_reaped:
            with suppress(Exception):
                await _stop_program(proc)
        if discard_output is not None:
            discard_output.cancel()
            await asyncio.gather(discard_output, return_exceptions=True)


def register_run_code_tool(registry: ToolRegistry, agent_getter: Callable[[], Any]) -> None:
    """Register the run_code transport bound to a lazily-resolved agent."""

    async def _run_code(code: str, description: str, _task_id: str = "", _host_receipt=None) -> str | ToolFailure:
        agent = agent_getter()
        if agent is None:
            return _run_tool_failure(RunFailure("unavailable", "[run_code] agent is not available"))
        text = await execute_run_code(agent, code, description, task_id=_task_id, _host_receipt=_host_receipt)
        if isinstance(text, RunFailure):
            return _run_tool_failure(text)
        return text

    async def bind():
        sandbox = getattr(agent_getter(), "_sandbox", None)
        return await sandbox.bind_execution() if isinstance(sandbox, (SandboxRouter, NativeSandbox)) else lambda: None

    async def manual(args):
        sandbox = getattr(agent_getter(), "_sandbox", None)
        active = getattr(sandbox, "current", sandbox)
        if reason := run_code_unavailable_reason(active):
            raise ToolPreparationError(ToolFailure("sandbox_denied", reason, False))
        root = registry.filesystem_policy.workspace if registry.filesystem_policy else None
        try:
            if capabilities_of(active).mount is not None:
                ctx = host_execution.context_for(active, safety_paths=registry.safety_config_paths)
                plan = await asyncio.to_thread(host_execution.inspect_host, "ptc", args["code"], ctx, None)
            else:
                plan = await asyncio.to_thread(_inspect_host_program, active, args["code"], root, tuple(registry.safety_config_paths))
        except HardlineDenied as exc:
            raise ToolPreparationError(ToolFailure(exc.code, str(exc), False)) from exc
        except ValueError as exc:
            raise ToolPreparationError(ToolFailure("sandbox_denied", str(exc), False)) from exc
        if isinstance(args, PermissionArguments):
            plan.owner = active
            args.host_execution = plan
        return plan.card()

    program_seconds = min(120, positive_int_env("RUN_CODE_TIMEOUT_SECONDS", 120))

    registry.register(ToolDef(
        name="run_code",
        description=(
            "Run a sandboxed Python program to orchestrate several tool calls in one step. "
            "Use it for multi-step read, edit, and test work. "
            "Pass an async function body in `code` (top-level `await` and `return` work) and a short `description`. "
            "`tools`, `ToolCallError`, and `asyncio` are bound. `await tools.<name>(<keyword args>)` returns a string. "
            f"Use `json.loads` for JSON. Tool output over {registry.whole_result_chars():,} characters "
            "is shortened by omitting the middle. Failed calls raise a catchable `ToolCallError` with the tool's error. "
            "Use `await tools.gather(tools.a(), tools.b())` or `await asyncio.gather(*coros)` for independent reads. "
            f"Keep side-effecting calls sequential. A program gets {_max_tool_calls()} calls and {program_seconds} seconds. "
            "A third call with the same tool and arguments is rejected. Approval pauses the program with "
            "the native approval prompt while the clock keeps running. A denied, cancelled, or unavailable "
            "decision raises `ToolCallError` starting with `[ToolApproval...]`. Model image results "
            "raise `ToolCallError` starting with `[ImageResult]`. Call image tools outside run_code. "
            f"Only `print(...)` and the returned JSON value come back, up to {_max_output_chars():,} characters combined. "
            "Exceeding this limit fails the run and drops its result. "
            "Native runs Python under OS isolation with a sanitized environment and no host network access. "
            "Docker uses the container's Python without the host virtualenv. The default image provides the "
            "standard library. Docker network access follows `DOCKER_NETWORK`. Explicitly enabled host execution "
            "inherits the host environment. Use an available shell tool for project test runners, "
            "long-running commands, or interactive commands."
        ),
        parameters={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "The program: the body of an async Python function.",
                },
                "description": {
                    "type": "string",
                    "description": (
                        "Clear, concise description of what this program does, 5-10 words."
                    ),
                },
            },
            "required": ["code", "description"],
        },
        fn=_run_code, bind_execution=bind, manual_approval_check=manual,
        permission_check=network_permission, permission_grant=lambda args, request, decision: None,
        sandboxed=True,
        risk="execute",
        approval="on_risk",
        group="code",
        timeout=120.0,
        max_calls_per_turn=positive_int_env("RUN_CODE_MAX_CALLS_PER_TURN", 32),
        repeat_guard=True,
    ))
