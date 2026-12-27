"""Host transport for the trusted bubblewrap controller, local Linux or a pinned WSL2 distribution."""

from __future__ import annotations

import asyncio
import codecs
import ctypes
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import subprocess
import sys
import threading
import time
import weakref
from contextlib import suppress

from .base import execution_timeout
from . import native_bwrap, wsl
from ..runtime.process_env import hidden_process_creationflags


def _windows_directory(system=False) -> Path:
    buf = ctypes.create_unicode_buffer(32768)
    function = (
        getattr(ctypes, "windll").kernel32.GetSystemDirectoryW
        if system
        else getattr(ctypes, "windll").kernel32.GetWindowsDirectoryW
    )
    count = function(buf, len(buf))
    if not 0 < count < len(buf):
        raise OSError("Cannot identify the Windows system directory")
    return Path(buf.value)


def select_wsl_distribution(output: bytes, selected: str) -> str:
    text = output.decode("utf-16-le" if b"\0" in output else "utf-8-sig").lstrip("\ufeff")
    entries = []
    for line in text.splitlines():
        match = re.fullmatch(r"\s*(\*?)\s*(.*?)\s{2,}.+?\s+([12])\s*", line)
        if match:
            entries.append((match[2].strip(), match[3], bool(match[1])))
    candidates = [row for row in entries if (row[0].casefold() == selected.casefold() if selected else row[2])]
    if len(candidates) != 1 or candidates[0][1] != "2" or not candidates[0][0]:
        raise ValueError(
            "Cannot identify the selected WSL2 distribution; check wsl --list --verbose, "
            "native_wsl_distro in settings.json, and AGENT_WSL_DISTRO"
        )
    return candidates[0][0]


def wsl_binary():
    if sys.maxsize <= 2**32:
        native = _windows_directory() / "Sysnative" / "wsl.exe"
        if native.is_file():
            return str(native)
    return str(_windows_directory(system=True) / "wsl.exe")


def selected_distro():
    if sys.platform != "win32":
        return ""
    from agent.runtime.usage import default_settings_path

    try:
        preferences = json.loads(default_settings_path().read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        preferences = {}
    configured = preferences.get("native_wsl_distro") if isinstance(preferences, dict) else None
    if configured is not None and not isinstance(configured, str):
        raise ValueError("native_wsl_distro in settings.json must be a WSL distribution name")
    selected = (configured or "").strip() or os.environ.get("AGENT_WSL_DISTRO", "").strip()
    if not wsl.registered_distributions():
        raise ValueError("Native on Windows needs a WSL2 distribution, and none is installed for this user")
    data = subprocess.check_output(
        [wsl_binary(), "--list", "--verbose"],
        stdin=subprocess.DEVNULL,
        creationflags=hidden_process_creationflags(),
        timeout=8,
    )
    return select_wsl_distribution(data, selected)


def validate_windows_root(path, distro):
    root = PureWindowsPath(path)
    if not root.is_absolute():
        raise ValueError("WSL workspace must be an absolute drive or WSL UNC path")
    if root.drive.startswith("\\\\"):
        if native_bwrap.windows_identity(root.drive) != "\\\\wsl$\\" + distro.casefold():
            raise ValueError("The WSL workspace belongs to a different distribution")


def _transport(distro):
    source = Path(native_bwrap.__file__).resolve()
    if sys.platform != "win32":
        return (
            [sys.executable, "-I", "-S", str(source)],
            b"",
            {
                **{k: os.environ[k] for k in ("HOME", "WSL_DISTRO_NAME") if k in os.environ},
                "PATH": "/usr/bin:/bin",
                "LANG": "C.UTF-8",
            },
        )
    if not distro:
        raise ValueError("WSL controller requires a named WSL2 distribution")
    # Source and request use private standard input. Never interpolate input into shell or Windows argv.
    program = source.read_bytes()
    startup = source.with_name("native_wsl_start.py").read_text(encoding="utf-8")
    from . import native_git

    git_source = Path(native_git.__file__).read_bytes()
    loader = (
        "import sys; s=sys.stdin.buffer; g={}; exec(compile(s.read(int(s.readline())), '<astra-native-git>', 'exec'),g); "
        "guest_git=g['git_paths']; guest_worktrees=g['git_worktrees']; guest_delegate_command=g['delegate_command']; "
        "guest_git_stamps=g['git_input_stamps']; "
        "exec(compile(s.read(int(s.readline())), '<astra-native-bwrap>', 'exec'))"
    )
    env = {
        k: os.environ[k]
        for k in ("SystemRoot", "WINDIR", "SystemDrive", "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP")
        if k in os.environ
    }
    return (
        [wsl_binary(), "--distribution", distro, "--cd", "/", "--exec",
         "/usr/bin/python3", "-I", "-S", "-c", startup, "start", loader],
        str(len(git_source)).encode() + b"\n" + git_source + str(len(program)).encode() + b"\n" + program,
        env,
    )


def _wsl_readonly_sources(readonly: tuple[str, ...]) -> tuple[str, ...]:
    # Bind the verified target once when a protected junction name and its target are both in the policy.
    # The host still tracks both names in the launch identities.
    protected = set(readonly)
    sources = []
    for path in readonly:
        try:
            target = str(Path(path).resolve(strict=True))
        except (OSError, RuntimeError):
            target = path
        if target == path or target not in protected:
            sources.append(path)
    return tuple(sources)


def request_for(policy):
    windows = sys.platform == "win32"
    if windows:
        policy.verify_hidden_directories()
    query = {
        "workspace": policy.workspace,
        "writable": policy.writable,
        "readonly": _wsl_readonly_sources(policy.readonly) if windows else policy.readonly,
        "private": policy.private,
        "hidden_directories": policy.hidden_directories,
        "readable": policy.readable,
        "distro": policy.distro,
        "windows": windows,
        "python": sys.executable,
        "identity": policy.launch_identity,
    }
    if windows:
        access = getattr(policy, "directory_access", None)
        if access is not None and access.mode == "read":
            query["input_directory"] = access.path
        diagnostic = _windows_directory() / "System32" / "where.exe"
        query["win_probe"] = str(diagnostic)
        with diagnostic.open("rb") as stream:
            query["win_probe_digest"] = hashlib.file_digest(stream, "sha256").hexdigest()
    return query


def _frame(prefix, request):
    data = json.dumps(request, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    if len(data) >= native_bwrap.MAX_HEADER:
        raise ValueError("Native launch request exceeds the controller's input budget")
    return prefix + data + b"\n"


def _drain_diagnostics(stream, tail):
    # WSL itself can emit warnings. Keep stderr separate from protocol frames.
    with stream:
        while chunk := stream.read1(4096):
            tail.extend(chunk)
            del tail[:-900]


def _stop_controller(process, diagnostics):
    with suppress(OSError):
        process.stdin.close()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    diagnostics.join(timeout=1)
    process.stdout.close()


class WSLVerifier:
    """Single-owner read-only controller. The NativeSandbox probe lock serializes exchanges."""

    def __init__(self, distro, transport):
        self.distro = distro
        self.transport = transport
        self.guest_pid: int | None = None
        argv, self._prefix, env = transport
        self.process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            close_fds=True, env=env, cwd=Path(sys.executable).parent,
            creationflags=hidden_process_creationflags(),
        )
        self._tail = bytearray()
        diagnostics = threading.Thread(
            target=_drain_diagnostics, args=(self.process.stderr, self._tail), daemon=True
        )
        diagnostics.start()
        self.close = weakref.finalize(self, _stop_controller, self.process, diagnostics)
        self._last_used = time.monotonic()

    @classmethod
    def acquire(cls, distro, previous):
        # Match the entire trusted bootstrap, controller sources, distro, binary
        # and environment. Retire before the guest's two-minute idle timeout.
        transport = _transport(distro)
        if previous is not None:
            if (
                previous.distro == distro and previous.transport == transport and previous.close.alive
                and previous.process.poll() is None and time.monotonic() - previous._last_used < 90
            ):
                return previous
            previous.close()
        return cls(distro, transport)

    def query(self, request, timeout):
        if request["op"] not in {"git", "git-worktrees", "inspect"} or request["distro"] != self.distro:
            raise ValueError("Unexpected Native verification request")
        token = secrets.token_hex(16)
        data = _frame(self._prefix, {"op": "verify", "id": token, "request": request})
        process = self.process
        assert process.stdin is not None and process.stdout is not None
        # Bound both pipe writes and reads. A broken exchange invalidates this
        # whole policy build. Never resend a request or reuse a partial reply.
        expired = threading.Event()

        def expire():
            expired.set()
            with suppress(OSError):
                process.kill()

        timer = threading.Timer(timeout, expire)
        timer.daemon = True
        timer.start()
        try:
            try:
                process.stdin.write(data)
                process.stdin.flush()
                reply = process.stdout.readline(native_bwrap.MAX_HEADER + 1)
            finally:
                timer.cancel()
                timer.join()
            if len(reply) > native_bwrap.MAX_HEADER or not reply.endswith(b"\n") or expired.is_set():
                raise ValueError("Missing or incomplete verification frame")
            payload = json.loads(reply)
            if not isinstance(payload, dict) or payload.get("id") != token or "result" not in payload:
                raise ValueError("Mismatched verification frame")
            pid = payload.get("pid")
            if type(pid) is not int or pid <= 0 or (self.guest_pid is not None and self.guest_pid != pid):
                raise ValueError("Invalid or changed WSL verifier PID")
            self.guest_pid = pid
        except (OSError, ValueError, RecursionError) as exc:
            self.close()
            if expired.is_set():
                raise ValueError("Native WSL verification timed out") from exc
            reason = self._tail.decode(errors="replace").strip() or str(exc)
            raise ValueError(f"Native WSL verification failed: {reason}") from exc
        self._prefix = b""
        self._last_used = time.monotonic()
        return payload["result"]


def wsl_delegate_git(directory, distro, args, stdin=None):
    argv, prefix, env = _transport(distro)
    result = subprocess.run(
        argv,
        input=_frame(
            prefix,
            {"op": "delegate-git", "distro": distro, "workspace": str(directory), "args": list(args), "stdin": stdin},
        ),
        capture_output=True,
        env=env,
        timeout=40,
        creationflags=hidden_process_creationflags(),
    )
    if result.returncode:
        raise ValueError(
            "The selected distro could not verify its Delegate worktree: "
            + result.stderr.decode(errors="replace")[-500:]
        )
    return result.stdout.decode("utf-8", "replace").replace("\r\n", "\n")


def _wsl_git_query(path, distro, operation, *, timeout=12, controller=None, **options):
    request = {"op": operation, "workspace": str(path), "distro": distro, **options}
    if controller is not None:
        result = controller.query(request, timeout)
        if operation == "git":
            expected = 3 if "roots" in options else 2
            if not isinstance(result, list) or len(result) != expected:
                raise ValueError("Invalid Native Git inventory")
            groups = result
        else:
            groups = [result]
        for group in groups:
            if not isinstance(group, list) or any(
                not isinstance(p, str) or not PureWindowsPath(p).is_absolute() for p in group
            ):
                raise ValueError("Invalid Native Git path evidence")
        if operation == "git" and result[1] and len(result[1]) < 3:
            raise ValueError("Incomplete Native Git metadata")
        return result
    argv, prefix, env = _transport(distro)
    result = subprocess.run(
        argv,
        input=_frame(prefix, request),
        capture_output=True,
        env=env,
        timeout=timeout,
        creationflags=hidden_process_creationflags(),
    )
    if result.returncode:
        raise ValueError("Cannot verify the selected distro's Native Git metadata")
    return json.loads(result.stdout)


def _has_git_checkout(path):
    return any((p / ".git").exists() for p in (path, *path.parents))


def wsl_git_paths(path, distro, *, controller=None):
    if not _has_git_checkout(path):
        return (), ()
    reads, protect = _wsl_git_query(path, distro, "git", controller=controller)
    return set(reads), tuple(Path(p) for p in protect)


def wsl_git_inventory(path, distro, roots: set[Path], *, controller=None):
    """Read the Git boundary and registered worktrees in one controller invocation."""
    if not _has_git_checkout(path):
        return (), (), ()
    reads, protect, registered = _wsl_git_query(
        path, distro, "git", timeout=24, roots=sorted(map(str, roots)), controller=controller
    )
    return set(reads), tuple(Path(p) for p in protect), tuple(Path(p) for p in registered)


def wsl_git_worktrees(path, distro, roots: set[Path], *, controller=None) -> tuple[Path, ...]:
    discovered = _wsl_git_query(path, distro, "git-worktrees", roots=sorted(map(str, roots)), controller=controller)
    return tuple(Path(p) for p in discovered)


def inspect_policy(policy, *, probe=False, controller=None):
    request = {**request_for(policy), "op": "probe" if probe else "inspect"}
    if sys.platform == "linux" and not probe:
        return native_bwrap.layout(request)[-1]
    if controller is not None and not probe:
        data = controller.query(request, 25)
    else:
        argv, prefix, env = _transport(policy.distro)
        result = subprocess.run(
            argv,
            input=_frame(prefix, request),
            capture_output=True,
            env=env,
            cwd=Path(sys.executable).parent,
            timeout=25,
            creationflags=hidden_process_creationflags(),
        )
        if result.returncode:
            raise ValueError("Cannot verify bubblewrap isolation: " + result.stderr.decode(errors="replace")[-900:])
        data = json.loads(result.stdout)
    if not isinstance(data, dict) or not re.fullmatch(r"[a-f0-9]{64}", data.get("identity", "")):
        raise ValueError("Invalid Native guest policy acknowledgement")
    if "input_directory" in request and (
        not isinstance(data.get("input_directory"), str) or not data["input_directory"].startswith("/")
    ):
        raise ValueError("Missing verified WSL read-only input directory")
    if controller is not None and (
        not isinstance(data.get("distro"), str) or data["distro"].casefold() != policy.distro.casefold()
        or not isinstance(data.get("roots"), list)
        or any(
            not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str)
            or not isinstance(pair[1], str) or not pair[1].startswith("/")
            for pair in data["roots"]
        )
        or [pair[0] for pair in data["roots"]] != list(policy.writable)
        or dict(data["roots"]).get(policy.workspace) != data.get("workspace")
    ):
        raise ValueError("Mismatched Native WSL workspace evidence")
    return data


async def run(
    executor, policy, kind, source, on_output=None, *, notebook=False, authorize=None, host_scratch=None, guard=None,
    shell_workdir=None, permit=None, extra_env=None,
):
    await asyncio.to_thread(policy.verify_launch_inputs)
    argv, prefix, env = _transport(policy.distro)
    request = {
        **request_for(policy),
        "op": "run",
        "kind": kind,
        "source": source,
        "shell_workdir": shell_workdir,
        "notebook": notebook,
        "cpu": executor.max_cpu_seconds,
        "memory": executor.max_memory_mb * 1024**2 if executor.max_memory_mb else None,
        "guard": guard,
        "host": authorize is not None,
        "host_scratch": str(host_scratch or ""),
        "host_env": extra_env or {},
    }
    if permit is not None:
        if authorize is not None or notebook or host_scratch is not None:
            raise ValueError("Native proxy requires an isolated foreground job")
        permit.check()
        request["proxy_origin"] = permit.origin
    data = _frame(prefix, request)
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        close_fds=True,
        env=env,
        cwd=Path(sys.executable).parent,
        creationflags=hidden_process_creationflags(),
    )
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    control = process.stdin
    in_flight: asyncio.Task[bytes] | None = None

    async def output(reader, channel):
        data = bytearray()
        decode = codecs.getincrementaldecoder("utf-8")(errors="replace")
        framed = permit is not None and channel == "stdout"
        try:
            while True:
                chunk = await proxy_frame(reader) if framed else await reader.read(65536)
                if not chunk:
                    break
                data.extend(chunk)
                if on_output is not None and (piece := decode.decode(chunk)):
                    on_output(channel, piece)
        except BaseException:
            control.close()
            raise
        if on_output is not None and (piece := decode.decode(b"", final=True)):
            on_output(channel, piece)
        return bytes(data)

    async def proxy_frame(reader):
        nonlocal in_flight
        from agent.runtime.native_proxy import route

        while tag := await reader.read(1):
            size = int.from_bytes(await reader.readexactly(4), "big")
            if tag == b"O" and 0 < size <= 32768:
                return await reader.readexactly(size)
            if tag != b"Q" or not 0 < size <= 8192:
                raise ValueError("Invalid Native proxy frame")
            request_head = await reader.readexactly(size)
            if control.is_closing():
                return b""
            in_flight = asyncio.create_task(route(permit, request_head))
            try:
                response = await in_flight
            except asyncio.CancelledError:
                if control.is_closing():
                    return b""
                raise
            finally:
                in_flight = None
            control.write(len(response).to_bytes(4, "big") + response)
            await control.drain()
        return b""

    readers = asyncio.gather(output(process.stdout, "stdout"), output(process.stderr, "stderr"))

    def disconnect():
        control.close()
        if in_flight is not None:
            in_flight.cancel()

    async def stop():
        # EOF reaches the Linux owner even if the Windows client terminates; it owns its exact bwrap PID.
        disconnect()
        try:
            await asyncio.wait_for(process.wait(), 8)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise RuntimeError("The Linux controller failed to confirm cleanup")

    expired = False
    try:
        if authorize is not None:
            await asyncio.to_thread(authorize)
        process.stdin.write(data)
        await process.stdin.drain()
        try:
            await asyncio.wait_for(process.wait(), timeout=execution_timeout(executor.timeout))
        except TimeoutError:
            expired = True
            await stop()
    except BaseException:
        try:
            await stop()
        finally:
            try:
                await asyncio.wait_for(asyncio.gather(readers, return_exceptions=True), 8)
            except TimeoutError:
                pass
        raise
    finally:
        disconnect()
    try:
        # A descendant that outlived cleanup could keep the output pipes open.
        stdout, stderr = await asyncio.wait_for(readers, 8)
    except TimeoutError:
        raise RuntimeError("The Linux controller failed to confirm cleanup") from None
    return process.returncode, stdout, stderr, expired
