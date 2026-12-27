"""LocalSandbox — 本地受限执行环境"""

import asyncio
import codecs
import io
import locale
import os
import re
import signal
import sys
import uuid
from contextlib import ExitStack, suppress
from pathlib import Path

from ..runtime.process_env import hidden_process_creationflags
from ..runtime.self_protection import HostProcessGuard
from ..runtime.workspace_artifacts import ignore_runtime_files
from .windows_job import WindowsJob, asyncio_process_handle
from .base import OutputCallback, Sandbox, execution_timeout
from .wsl import NO_WSL, wsl_distribution
from .wsl_pty import PersistentWslShell


# dsh's persistent bash tool gives one command a five-minute budget. Keep the
# ordinary host shell timeout independent: Minimal's persistent Bash needs
# enough room for real builds/tests on every supported host.
_DEFAULT_PERSISTENT_BASH_TIMEOUT = 300
_DEFAULT_PERSISTENT_WSL_TIMEOUT = _DEFAULT_PERSISTENT_BASH_TIMEOUT

# Limit the wait for an ambiguous first code-page fragment. Progress
# prompts without a newline must reach the caller before the pipe closes.
_OUTPUT_PROBE_SECONDS = 0.05
_OUTPUT_BLOCK_BYTES = 4096

# Stopping a run normally closes its pipes at once. A descendant the stop could
# not reach can keep them open, so the wait for the last bytes is bounded
# instead of lasting until that descendant exits.
_STOPPED_OUTPUT_WAIT_SECONDS = 1.0
_TREE_KILL_WAIT_SECONDS = 5.0
_GIT_STOP_GRACE_SECONDS = 0.75

SHELL_ENVIRONMENTS = {"auto", "windows", "wsl", "posix"}
WSL_COMMANDS = {
    "awk", "bash", "cat", "chmod", "chown", "cp", "df", "du", "find",
    "grep", "head", "kill", "less", "ls", "mkdir", "mv", "ps", "pwd",
    "rm", "sed", "sh", "tail", "touch", "uname", "which", "xargs",
}


def _legacy_output_encodings() -> tuple[str, ...]:
    """The host code page can differ from Python's preferred encoding in UTF-8 mode."""
    names = (locale.getpreferredencoding(False), "mbcs" if sys.platform == "win32" else "")
    return tuple(name for name in names if name and name.lower().replace("-", "").replace("_", "") != "utf8")


def _likely_utf16le(prefix: bytes) -> bool:
    odd = prefix[1::2]
    return bool(odd) and odd.count(0) * 10 >= len(odd)


def _console_line(line: bytes, fallbacks: tuple[str, ...]) -> str:
    """A command and its child can write different encodings to one pipe."""
    for name in ("utf-8", *fallbacks):
        try:
            return line.decode(name)
        except (LookupError, UnicodeDecodeError):
            continue
    return line.decode("utf-8", errors="replace")


class _StreamDecoder:
    """Probe a bounded prefix per line only on hosts with a legacy code page."""

    def __init__(self, *, diagnostics: bool = True) -> None:
        self.fallbacks = _legacy_output_encodings()
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict" if self.fallbacks else "replace")
        self.pending = b""
        self.streaming = False
        self.diagnostics = diagnostics

    def decode(self, chunk: bytes, *, final: bool) -> str:
        if not self.fallbacks:
            return self.decoder.decode(chunk, final=final)

        data, self.pending = self.pending + chunk, b""
        if (not self.streaming and data.isascii() and b"\0" not in data
                and (not self.diagnostics or data.endswith(b"\n"))):
            return data.decode("ascii")

        pieces = []
        start = 0
        while (end := data.find(b"\n", start)) >= 0:
            # wsl.exe can write a UTF-16LE diagnostic before a Linux
            # process emits UTF-8. Keep the trailing zero with its LF.
            if self.diagnostics and not self.streaming and (
                data.startswith(b"\xff\xfe", start) or data.endswith(b"\r\0", start, end)
                or _likely_utf16le(data[start:end])
            ):
                end = data.find(b"\n\0", start)
                if end < 0:
                    break
                line = data[start:end + 2].removeprefix(b"\xff\xfe")
                pieces.append(line.decode("utf-16-le", errors="replace"))
                start = end + 2
                continue
            line = data[start:end + 1]
            if self.streaming:
                pieces.append(self._decode_bytes(line, final=True))
                self.decoder = codecs.getincrementaldecoder("utf-8")()
                self.streaming = False
            else:
                pieces.append(_console_line(line, self.fallbacks))
            start = end + 1

        tail = data[start:]
        if tail and not self.streaming and not self.diagnostics:
            # ASCII stdout is unambiguous. On stderr the same bytes can
            # be part of a localized WSL diagnostic until the line ends.
            if tail.isascii():
                pieces.append(tail.decode("ascii"))
                tail = b""
            else:
                first = next(i for i, byte in enumerate(tail) if byte >= 128)
                pieces.append(tail[:first].decode("ascii"))
                tail = tail[first:]
        if self.streaming or not chunk or final or len(tail) >= _OUTPUT_BLOCK_BYTES:
            if tail or self.streaming:
                self.streaming = True
                pieces.append(self._decode_bytes(tail, final=final))
        else:
            # Some GBK characters also form valid UTF-8. Wait for a line
            # boundary or the progress deadline before choosing a decoder.
            self.pending = tail
        return "".join(pieces)

    def _decode_bytes(self, chunk: bytes, *, final: bool) -> str:
        try:
            return self.decoder.decode(chunk, final=final)
        except UnicodeDecodeError as error:
            # The UTF-8 failure includes any unfinished character from the
            # previous chunk. Replay those bytes exactly once, without
            # duplicating text that has already reached the process log.
            for name in self.fallbacks:
                try:
                    candidate = codecs.getincrementaldecoder(name)()
                    text = candidate.decode(error.object, final=final)
                except (LookupError, UnicodeDecodeError):
                    continue
                candidate.errors = "replace"
                self.decoder = candidate
                return text
            self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            return self.decoder.decode(error.object, final=final)


class SandboxError(Exception):
    pass


class _TimeLimitExceeded(asyncio.TimeoutError):
    """The time limit expired; holds what the process wrote before it was stopped."""

    def __init__(self, stdout: bytes, stderr: bytes, *, output_still_held: bool = False):
        super().__init__()
        self.stdout = stdout
        self.stderr = stderr
        # Something the run started outlived the stop and keeps its pipes open.
        self.output_still_held = output_still_held


class _CancelledWithOpenOutput(asyncio.CancelledError):
    """The caller stopped the task but at least one inherited pipe remains open."""

    output_still_held = True


# Strong references: the event loop keeps only weak ones to running tasks.
_DISCARDING: set[asyncio.Task] = set()


async def _discard_stream(reader: asyncio.StreamReader) -> None:
    """Read a pipe to its end and keep nothing."""
    try:
        while await reader.read(65536):
            pass
    except Exception:
        return


def _owns_posix_group(proc: asyncio.subprocess.Process, draining: bool, *, stopping_live_group: bool = False) -> bool:
    if sys.platform == "win32":
        return False
    if proc.pid <= 1 or proc.pid == os.getpgrp():
        return False
    try:
        group = os.getpgid(proc.pid)
    except ProcessLookupError:
        # A group keeps its ID reserved until its last member exits. During
        # the bounded stop of a verified live group, quiet children can keep
        # it alive even when the launcher and both pipes are already gone.
        if stopping_live_group:
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return False
            return True
        # A launcher already gone when the stop began needs separate proof.
        return draining and any(r is not None and not r.at_eof() for r in (proc.stdout, proc.stderr))
    # If a reaped pid exists again it is no longer our launcher.
    return proc.returncode is None and group == proc.pid


async def _stop_process_tree(proc: asyncio.subprocess.Process | None, *, draining: bool = False,
                             git: bool = False) -> None:
    """Stop a run and its children, giving Git time to release its own locks.

    POSIX: the run was started as the leader of its own session, so the process
    group named by its pid can outlive both the leader and the run's
    output pipes. A descendant that moved to another group or
    session is not reached.
    Windows: ``taskkill /T`` walks the tree from the root while it is running.
    For ``wsl.exe`` that tree is the Windows side only.
    Only a process asyncio really spawned is treated this way: the pid of any
    other object does not name a tree this sandbox created.
    """
    if proc is None or (proc.returncode is not None and (not draining or sys.platform == "win32")):
        return
    try:
        if not isinstance(proc, asyncio.subprocess.Process):
            pass
        elif sys.platform == "win32":
            if git:
                # Only a shell launched in a new process group can be addressed
                # this way. A windowless host may have no console to signal.
                with suppress(OSError, ValueError, asyncio.TimeoutError):
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                    await asyncio.wait_for(proc.wait(), timeout=_GIT_STOP_GRACE_SECONDS)
                if proc.returncode is not None:
                    return
            killer = await asyncio.create_subprocess_exec(
                "taskkill.exe", "/PID", str(proc.pid), "/T", "/F",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=hidden_process_creationflags(),
            )
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(killer.communicate(), timeout=_TREE_KILL_WAIT_SECONDS)
        elif _owns_posix_group(proc, draining):
            stopping_live_group = git and proc.returncode is None
            if git:
                os.killpg(proc.pid, signal.SIGTERM)
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), timeout=_GIT_STOP_GRACE_SECONDS)
            # Confirm the original group still needs stopping after Git has
            # had a chance to release its index. A reused leader PID is excluded.
            if _owns_posix_group(proc, draining, stopping_live_group=stopping_live_group):
                os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    finally:
        if proc.returncode is None:
            with suppress(OSError):
                proc.kill()


class LocalSandbox(Sandbox):
    def __init__(
        self,
        timeout: int = 30,
        workdir: str = ".",
        max_output_bytes: int = 200_000,
        max_memory_mb: int | None = None,
        max_cpu_seconds: int | None = None,
        windows_job_containment: bool | None = None,
        windows_job_max_processes: int | None = None,
    ):
        self.timeout = timeout
        self.persistent_bash_timeout = self._resolve_persistent_bash_timeout(timeout)
        # Compatibility for integrations that still inspect the WSL-named
        # configuration field.
        self.persistent_wsl_timeout = self.persistent_bash_timeout
        self.workdir = workdir
        self.max_output_bytes = max_output_bytes
        self.max_memory_mb = max_memory_mb
        self.max_cpu_seconds = max_cpu_seconds
        if windows_job_containment is None:
            windows_job_containment = os.getenv("ASTRA_WINDOWS_JOB_CONTAINMENT", "off").strip().lower() in {
                "1", "true", "yes", "on",
            }
        self.windows_job_containment = bool(windows_job_containment)
        configured_processes = windows_job_max_processes
        if configured_processes is None:
            configured_processes = int(os.getenv("ASTRA_WINDOWS_JOB_MAX_PROCESSES", "64"))
        if configured_processes < 1:
            raise ValueError("windows_job_max_processes must be positive")
        self.windows_job_max_processes = configured_processes
        self._persistent_bash_shell: PersistentWslShell | None = None
        self.process_guard = HostProcessGuard()

    @staticmethod
    def _resolve_persistent_bash_timeout(timeout: int | float | None) -> int | float | None:
        configured = (
            os.getenv("ASTRA_PERSISTENT_BASH_TIMEOUT", "").strip()
            or os.getenv("ASTRA_WSL_PERSISTENT_TIMEOUT", "").strip()
        )
        if configured:
            try:
                value = float(configured)
            except ValueError:
                value = 0.0
            if value > 0:
                return int(value) if value.is_integer() else value
        if timeout is None:
            return None
        return max(timeout, _DEFAULT_PERSISTENT_BASH_TIMEOUT)

    @staticmethod
    def _resolve_persistent_wsl_timeout(timeout: int | float | None) -> int | float | None:
        """Compatibility alias for the historic WSL-specific timeout resolver."""
        return LocalSandbox._resolve_persistent_bash_timeout(timeout)

    async def _attach_windows_job(self, proc: asyncio.subprocess.Process) -> WindowsJob | None:
        if sys.platform != "win32" or not self.windows_job_containment:
            return None
        try:
            return WindowsJob.create(
                process_handle=asyncio_process_handle(proc),
                memory_mb=self.max_memory_mb,
                cpu_seconds=self.max_cpu_seconds,
                max_processes=self.windows_job_max_processes,
            )
        except Exception as exc:
            # Opt-in containment is a safety promise: fail closed if Windows
            # refuses assignment (for example because of a restrictive parent job).
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise SandboxError(f"Windows Job containment could not be applied: {exc}") from exc

    def _limit_kwargs(self, *, new_process_group: bool = False) -> dict:
        if sys.platform == "win32":
            # The backend itself runs windowless; without CREATE_NO_WINDOW each
            # spawned python.exe/wsl.exe/cmd.exe would flash a console window.
            return {"creationflags": hidden_process_creationflags(new_process_group=new_process_group)}
        # Its own session: the run leads a process group that holds only what
        # it started, so stopping it reaches those processes and nothing else.
        kwargs: dict = {"start_new_session": True}
        if self.max_memory_mb is None and self.max_cpu_seconds is None:
            return kwargs

        def apply_limits():
            try:
                import resource

                if self.max_cpu_seconds is not None:
                    resource.setrlimit(resource.RLIMIT_CPU, (self.max_cpu_seconds, self.max_cpu_seconds + 1))
                if self.max_memory_mb is not None:
                    limit = self.max_memory_mb * 1024 * 1024
                    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
            except Exception:
                os.kill(os.getpid(), signal.SIGKILL)

        kwargs["preexec_fn"] = apply_limits
        return kwargs

    @staticmethod
    def _decode_output(data: bytes) -> str:
        """Decode shell output without assuming every Windows program emits UTF-8.

        Most tools and Linux processes use UTF-8. Some Windows console programs,
        notably localized ``wsl.exe`` diagnostics, emit UTF-16 instead.
        """
        if not data:
            return ""

        # ``wsl.exe`` can prepend a localized UTF-16LE diagnostic to UTF-8
        # stderr emitted by the Linux process. Decode the two segments
        # independently instead of interpreting the UTF-8 tail as CJK noise.
        for marker in (b"\r\x00\n\x00", b"\n\x00"):
            boundary = data.rfind(marker)
            if boundary < 0:
                continue
            split = boundary + len(marker)
            prefix, suffix = data[:split], data[split:]
            if not suffix:
                continue
            if not _likely_utf16le(prefix):
                continue
            if prefix.startswith(b"\xff\xfe"):
                prefix = prefix[2:]
            return prefix.decode("utf-16-le", errors="replace") + suffix.decode("utf-8", errors="replace")

        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            return data.decode("utf-16", errors="replace")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            pass

        # UTF-16 console text usually contains NUL bytes on one side of ASCII
        # code units. Keep this heuristic strict so arbitrary legacy byte output
        # is not silently reinterpreted as UTF-16.
        even = data[0::2]
        odd = data[1::2]
        even_nuls = even.count(0) / max(1, len(even))
        odd_nuls = odd.count(0) / max(1, len(odd))
        if max(even_nuls, odd_nuls) >= 0.10:
            encoding = "utf-16-le" if odd_nuls >= even_nuls else "utf-16-be"
            return data.decode(encoding, errors="replace")

        fallbacks = _legacy_output_encodings()
        if fallbacks:
            return "".join(_console_line(line, fallbacks) for line in io.BytesIO(data))
        return data.decode("utf-8", errors="replace")

    def _decode_limited(self, stdout: bytes, stderr: bytes) -> tuple[str, str]:
        truncated = []
        if len(stdout) > self.max_output_bytes:
            stdout = stdout[:self.max_output_bytes]
            truncated.append("stdout")
        if len(stderr) > self.max_output_bytes:
            stderr = stderr[:self.max_output_bytes]
            truncated.append("stderr")

        out = self._decode_output(stdout)
        err = self._decode_output(stderr)
        if truncated:
            err = (err + "\n" if err else "") + f"[Output truncated: {', '.join(truncated)} exceeded {self.max_output_bytes} bytes]"
        return out, err

    def _output_directory(self):
        return Path(self.workdir) / ".astra" / "process-output"

    def _preserve_output_artifact(self, stdout: bytes, stderr: bytes) -> str:
        if len(stdout) <= self.max_output_bytes and len(stderr) <= self.max_output_bytes:
            return ""
        artifact_dir = self._output_directory()
        artifact_dir.mkdir(parents=True, exist_ok=True)
        ignore_runtime_files(artifact_dir)
        artifact = artifact_dir / f"process-{uuid.uuid4().hex}.log"
        sections = []
        if stdout:
            sections.append("[Stdout]\n" + self._decode_output(stdout))
        if stderr:
            sections.append("[Stderr]\n" + self._decode_output(stderr))
        artifact.write_text("\n".join(sections), encoding="utf-8")
        return str(artifact.resolve())

    def _time_limit_result(self, exc: BaseException) -> dict:
        """Report a run stopped at the time limit with the output it had written.

        The output is bounded and preserved like that of a finished run. The
        notice stays last in ``error`` so text appended to it reads as part of it.
        """
        stdout = getattr(exc, "stdout", b"")
        stderr = getattr(exc, "stderr", b"")
        artifact_path = self._preserve_output_artifact(stdout, stderr)
        output, error = self._decode_limited(stdout, stderr)
        if error and not error.endswith("\n"):
            error += "\n"
        notice = f"[Timeout] Execution exceeded {execution_timeout(self.timeout)}s"
        if getattr(exc, "output_still_held", False):
            notice += "; a process the run started still holds its output and may still be running"
        return {
            "output": output,
            "error": f"{error}{notice}",
            "exit_code": -1,
            "timed_out": True,
            "artifact_path": artifact_path,
        }

    def check_host_processes(self, command: str, environment: str = "auto") -> None:
        resolved = self.resolve_shell_environment(command, environment)
        self.process_guard.check_shell(command, foreign_namespace=resolved == "wsl")

    def _check_dangerous(self, command: str, environment: str = "auto"):
        return self._checked_host("shell", command, environment)

    def _checked_host(self, kind, source, environment="auto", *, pty=None):
        from ..runtime.host_execution import recheck
        from ..runtime.shell_hardline import HardlineDenied
        try:
            return recheck(self, kind, source, environment, pty=pty)
        except HardlineDenied as exc:
            raise SandboxError(str(exc)) from exc

    async def _collect_stream(
        self,
        reader: asyncio.StreamReader | None,
        stream: str,
        on_output: OutputCallback | None,
        chunks: list[bytes] | None = None,
    ) -> bytes:
        """Read one pipe to its end. A caller-owned ``chunks`` keeps what was read if this is cancelled."""
        if reader is None:
            return b""
        if chunks is None:
            chunks = []
        decoder = _StreamDecoder(diagnostics=stream == "stderr")
        probe_deadline = None
        while True:
            if on_output is not None and decoder.pending:
                if probe_deadline is None:
                    probe_deadline = asyncio.get_running_loop().time() + _OUTPUT_PROBE_SECONDS
                wait = asyncio.timeout_at(probe_deadline)
                try:
                    async with wait:
                        chunk = await reader.read(_OUTPUT_BLOCK_BYTES)
                except TimeoutError:
                    if not wait.expired():
                        raise
                    if text := decoder.decode(b"", final=False):
                        on_output(stream, text)
                    probe_deadline = None
                    continue
            else:
                chunk = await reader.read(_OUTPUT_BLOCK_BYTES)
            if not chunk:
                break
            chunks.append(chunk)
            if on_output is not None:
                text = decoder.decode(chunk, final=False)
                if not decoder.pending or b"\n" in chunk:
                    probe_deadline = None
                if text:
                    on_output(stream, text)
        if on_output is not None:
            tail = decoder.decode(b"", final=True)
            if tail:
                on_output(stream, tail)
        return b"".join(chunks)

    async def _communicate_streaming(
        self,
        proc: asyncio.subprocess.Process,
        *,
        input_data: bytes | None = None,
        on_output: OutputCallback | None = None,
        git: bool = False,
    ) -> tuple[bytes, bytes]:
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        stdout_task = asyncio.create_task(
            self._collect_stream(proc.stdout, "stdout", on_output, stdout_chunks)
        )
        stderr_task = asyncio.create_task(
            self._collect_stream(proc.stderr, "stderr", on_output, stderr_chunks)
        )
        try:
            async with asyncio.timeout(execution_timeout(self.timeout)):
                if input_data is not None and proc.stdin is not None:
                    proc.stdin.write(input_data)
                    await proc.stdin.drain()
                    proc.stdin.close()
                    try:
                        await proc.stdin.wait_closed()
                    except (AttributeError, BrokenPipeError, ConnectionResetError):
                        pass
                await proc.wait()
                # A reaped launcher need not imply EOF. Keep the collectors
                # alive on timeout so the bounded stop can drain final bytes.
                await asyncio.wait((stdout_task, stderr_task))
                return stdout_task.result(), stderr_task.result()
        except asyncio.TimeoutError:
            await _stop_process_tree(proc, draining=True, git=git)
            closed = await self._settle_stopped(proc, stdout_task, stderr_task)
            raise _TimeLimitExceeded(
                b"".join(stdout_chunks),
                b"".join(stderr_chunks),
                output_still_held=not closed,
            ) from None
        except asyncio.CancelledError:
            await _stop_process_tree(proc, draining=True, git=git)
            if not await self._settle_stopped(proc, stdout_task, stderr_task):
                raise _CancelledWithOpenOutput() from None
            raise

    @staticmethod
    async def _settle_stopped(
        proc: asyncio.subprocess.Process,
        *collectors: asyncio.Task,
    ) -> bool:
        """Wait for a stopped run and its output, but not for a process the stop missed.

        Stopping the run normally closes the pipes unless something it started
        was out of reach and still holds them. That process is left running;
        its pipes stay drained so it never blocks on a full one, but nothing
        more is kept or forwarded. Returns whether the pipes closed.
        """
        waiting = [asyncio.ensure_future(proc.wait()), *collectors]
        try:
            await asyncio.wait(waiting, timeout=_STOPPED_OUTPUT_WAIT_SECONDS)
        finally:
            unfinished = [task for task in waiting if not task.done()]
            for task in unfinished:
                task.cancel()
        if not unfinished:
            return True
        await asyncio.gather(*unfinished, return_exceptions=True)
        for reader in (proc.stdout, proc.stderr):
            if reader is not None and not reader.at_eof():
                task = asyncio.create_task(_discard_stream(reader))
                _DISCARDING.add(task)
                task.add_done_callback(_DISCARDING.discard)
        return False

    @staticmethod
    def resolve_shell_environment(command: str, environment: str = "auto") -> str:
        requested = environment.strip().lower()
        if requested not in SHELL_ENVIRONMENTS:
            raise ValueError("Shell environment must be one of: auto, windows, wsl, posix")
        if sys.platform != "win32":
            if requested in {"windows", "wsl"}:
                raise ValueError(f"Shell environment '{requested}' is unavailable on a POSIX host")
            return "posix"
        if requested == "posix":
            raise ValueError("Shell environment 'posix' is unavailable on Windows")
        if requested == "windows":
            return requested
        if wsl_distribution() is None:
            # wsl.exe would only fail, or wait at its installation prompt.
            if requested == "wsl":
                raise ValueError(NO_WSL)
            return "windows"
        if requested != "auto":
            return requested

        stripped = command.lstrip()
        first = re.match(r"(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*([^\s|;&]+)", stripped)
        executable = os.path.basename(first.group(1)).lower() if first else ""
        linux_path = bool(re.search(r"(?<![A-Za-z0-9_])(?:/home/|/mnt/|/tmp/|~/|/proc/|/etc/)", command))
        wsl_unc = "\\\\wsl.localhost\\" in command.lower() or "\\\\wsl$\\" in command.lower()
        linux_syntax = "/dev/null" in command or executable in WSL_COMMANDS
        return "wsl" if linux_path or wsl_unc or linux_syntax else "windows"

    @staticmethod
    def _wsl_launcher() -> list[str]:
        distro = wsl_distribution()
        if distro is None:
            raise SandboxError(NO_WSL)
        return ["wsl.exe", "-d", distro]

    @staticmethod
    def _wsl_args(command: str) -> list[str]:
        import base64

        args = LocalSandbox._wsl_launcher()
        # Pass the command as base64 to avoid Windows argv mangling of
        # newlines/quotes/$ (heredocs, multi-line scripts, variables).
        encoded = base64.b64encode(command.encode("utf-8")).decode("ascii")
        args.extend(["--", "bash", "-lc", f"set -o pipefail; echo {encoded} | base64 -d | bash -o pipefail"])
        return args

    @staticmethod
    def _persistent_bash_args(platform: str | None = None) -> list[str]:
        """Build the host-appropriate PTY command line for persistent Bash."""
        target = platform or sys.platform
        if target == "win32":
            return LocalSandbox._wsl_launcher() + [
                "--",
                "script",
                "-qfec",
                "bash --noprofile --norc -i",
                "/dev/null",
            ]
        if target == "darwin":
            return ["script", "-q", "/dev/null", "/bin/bash", "--noprofile", "--norc", "-i"]
        return ["script", "-qfec", "bash --noprofile --norc -i", "/dev/null"]

    @staticmethod
    def _persistent_wsl_args() -> list[str]:
        """Compatibility alias for the Windows WSL persistent-Bash command."""
        return LocalSandbox._persistent_bash_args("win32")

    async def execute_python(self, code: str) -> dict:
        return await self.execute_python_stream(code)

    async def execute_python_stream(
        self,
        code: str,
        on_output: OutputCallback | None = None,
    ) -> dict:
        checked = await asyncio.to_thread(self._checked_host, "python", code)
        code = checked.executable or code
        proc = None
        job = None
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.workdir,
                env=dict(os.environ),
                **self._limit_kwargs(),
            )
            job = await self._attach_windows_job(proc)
            stdout, stderr = await self._communicate_streaming(
                proc,
                input_data=code.encode("utf-8"),
                on_output=on_output,
            )
            artifact_path = self._preserve_output_artifact(stdout, stderr)
            output, error = self._decode_limited(stdout, stderr)
            return {
                "output": output,
                "error": error,
                "exit_code": proc.returncode or 0,
                "artifact_path": artifact_path,
            }
        except asyncio.TimeoutError as exc:
            await _stop_process_tree(proc)
            return self._time_limit_result(exc)
        except asyncio.CancelledError:
            await _stop_process_tree(proc)
            raise
        finally:
            if job is not None:
                job.close()

    async def _execute_query(self, argv: list[str], env: dict[str, str]) -> dict:
        """Fixed system argv only, after the shell tool's host preflight and receipt."""
        proc = await asyncio.create_subprocess_exec(
            *argv, env=env, cwd=self.workdir, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **self._limit_kwargs(),
        )
        job = None
        try:
            job = await self._attach_windows_job(proc)
            stdout, stderr = await self._communicate_streaming(proc)
            output, error = self._decode_limited(stdout, stderr)
            return {"output": output, "error": error, "exit_code": proc.returncode or 0,
                    "environment": "windows" if sys.platform == "win32" else "posix",
                    "artifact_path": self._preserve_output_artifact(stdout, stderr)}
        except asyncio.TimeoutError as exc:
            return self._time_limit_result(exc)
        finally:
            if proc.returncode is None:
                await _stop_process_tree(proc)
            if job is not None:
                job.close()

    async def execute_shell(self, command: str, environment: str = "auto") -> dict:
        return await self.execute_shell_stream(command, environment=environment)

    async def execute_shell_stream(
        self,
        command: str,
        environment: str = "auto",
        on_output: OutputCallback | None = None,
    ) -> dict:
        checked = await asyncio.to_thread(self._check_dangerous, command, environment)
        command = checked.executable or command
        # Use the command positions already inspected for this exact launch.
        # A soft stop of an unrelated launcher can orphan a quiet helper.
        git = checked.findings.invokes_git
        # Dispatch the dialect verified against the original request. Prepared
        # shell text may contain helper paths with different routing heuristics.
        resolved_environment = {
            "wsl": "wsl",
            "cmd": "windows",
            "powershell": "windows",
            "bash": "posix",
            "sh": "posix",
        }[checked.context.dialect]
        if self.windows_job_containment and sys.platform == "win32" and resolved_environment == "wsl":
            raise SandboxError(
                "Windows Job containment does not isolate Linux processes inside WSL; "
                "use environment='windows' or DockerSandbox."
            )
        pins = ExitStack()
        proc = None
        job = None
        try:
            pins.enter_context(checked.pin_native_scripts())
            # A one-shot command has no input channel. Inheriting the backend's protocol pipe
            # can consume its next request or block startup behind a pending Windows read.
            if resolved_environment == "wsl" and sys.platform == "win32":
                proc = await asyncio.create_subprocess_exec(
                    *self._wsl_args(command),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=self.workdir,
                    env=dict(os.environ),
                    **self._limit_kwargs(new_process_group=git),
                )
            elif resolved_environment == "posix":
                proc = await asyncio.create_subprocess_exec(
                    "/bin/bash", "-o", "pipefail", "-lc", command,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=self.workdir,
                    env=dict(os.environ),
                    **self._limit_kwargs(new_process_group=git),
                )
            else:
                proc = await asyncio.create_subprocess_shell(
                    command,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=self.workdir,
                    env=dict(os.environ),
                    **self._limit_kwargs(new_process_group=git),
                )
            job = await self._attach_windows_job(proc)
            stdout, stderr = await self._communicate_streaming(proc, on_output=on_output, git=git)
            artifact_path = self._preserve_output_artifact(stdout, stderr)
            output, error = self._decode_limited(stdout, stderr)
            return {
                "output": output,
                "error": error,
                "exit_code": proc.returncode or 0,
                "environment": resolved_environment,
                "artifact_path": artifact_path,
            }
        except asyncio.TimeoutError as exc:
            await _stop_process_tree(proc)
            return {**self._time_limit_result(exc), "environment": resolved_environment}
        except asyncio.CancelledError:
            await _stop_process_tree(proc)
            raise
        finally:
            pins.close()
            if job is not None:
                job.close()

    async def execute_persistent_bash_stream(
        self,
        command: str,
        on_output: OutputCallback | None = None,
    ) -> dict:
        """Run a command in the owner-scoped persistent Bash PTY used by Minimal Mode."""
        shell = self._persistent_shell()
        with ExitStack() as pins:
            async def check(context):
                checked = await asyncio.to_thread(self._checked_host, "shell", command,
                                                   "wsl" if sys.platform == "win32" else "posix", pty=context)
                pins.enter_context(checked.pin_native_scripts())
                return checked.executable or command
            return await shell.execute(command, on_output=on_output, preflight=check)

    def _persistent_shell(self):
        if self._persistent_bash_shell is None:
            self._persistent_bash_shell = PersistentWslShell(self._persistent_bash_args(), workdir=self.workdir,
                timeout=self.persistent_bash_timeout, max_output_bytes=self.max_output_bytes,
                environment="wsl" if sys.platform == "win32" else "posix")
        return self._persistent_bash_shell

    async def persistent_context(self):
        return await self._persistent_shell().execution_context()

    async def execute_wsl_persistent_shell_stream(
        self,
        command: str,
        on_output: OutputCallback | None = None,
    ) -> dict:
        """Compatibility alias for :meth:`execute_persistent_bash_stream`."""
        return await self.execute_persistent_bash_stream(command, on_output=on_output)

    async def execute_persistent_bash(self, command: str) -> dict:
        return await self.execute_persistent_bash_stream(command)

    def close_persistent_bash(self) -> None:
        if self._persistent_bash_shell is not None:
            self._persistent_bash_shell.close_nowait()

    def close_wsl_shell(self) -> None:
        """Compatibility alias for :meth:`close_persistent_bash`."""
        self.close_persistent_bash()

    async def close(self) -> None:
        if self._persistent_bash_shell is not None:
            await self._persistent_bash_shell.close()
