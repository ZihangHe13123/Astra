"""DockerSandbox — Docker 容器化隔离执行"""

import asyncio
import codecs
import csv
import io
import json
import shlex
import stat
import sys
from pathlib import Path
import os
import uuid
from contextlib import suppress

from .base import OutputCallback, Sandbox, execution_timeout
from .capabilities import SandboxCapabilities, WorkspaceMount
from .local import SHELL_ENVIRONMENTS
from .docker_endpoint import bind_endpoint, docker_env, local_endpoint
from ..runtime.process_env import hidden_process_creationflags


_WORKSPACE_PROBE = """\
import os, sys, tempfile
with os.scandir(".") as entries:
    next(entries, None)
if sys.argv[1] == "ro":
    if not os.statvfs(".").f_flag & os.ST_RDONLY:
        raise OSError("Expected a read-only workspace mount")
else:
    with tempfile.TemporaryFile(dir=".") as sample:
        sample.write(b"astra")
        sample.seek(0)
        if sample.read() != b"astra":
            raise OSError("Workspace readback failed")
"""


def git_mount(workspace: WorkspaceMount) -> tuple[WorkspaceMount, tuple[int, int]] | None:
    """Overlay existing Git metadata without following links or creating host files."""
    if not workspace.writable:
        return None
    metadata = Path(workspace.host) / ".git"
    try:
        info = metadata.lstat()
    except FileNotFoundError:
        return None
    # Linked worktrees contain a pointer file. Mount that file, never its
    # referenced admin directory or a symlink/junction outside the workspace.
    if (not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Docker requires .git to be a regular file or directory")
    bind = WorkspaceMount(str(metadata), workspace.guest + "/.git", writable=False)
    return bind, (info.st_dev, info.st_ino)


class DockerSandbox(Sandbox):
    """Docker 沙箱——临时容器隔离执行代码"""

    IMAGE = "python:3.12-slim"
    _image_ready: set[tuple[str, str, str]] = set()
    _image_locks: dict[tuple[str, str, str], asyncio.Lock] = {}

    def __init__(self, timeout: int = 60, workdir: str = ".", memory_limit: str = "512m",
                 network: bool = False, docker_cmd: str = "docker",
                 reuse_container: bool = False, container_name: str | None = None,
                 image: str | None = None, workspace_read_only: bool = False, endpoint: str = ""):
        self.endpoint = endpoint
        self.timeout = timeout
        self.workdir = os.path.abspath(workdir)
        self.memory_limit = memory_limit
        self.workspace_read_only = workspace_read_only
        # A native Linux bind preserves numeric ownership. With all capabilities
        # dropped, container root cannot open a user's private project files.
        # Never promote an image's configured user to root on a root host.
        self._bind_user = ""
        if sys.platform == "linux" and (uid := os.geteuid()):
            self._bind_user = f"{uid}:{os.getegid()}"
        self.network = network
        self.docker_cmd = docker_cmd
        self._owner = uuid.uuid4().hex
        self._container_id = ""
        self._container_git_id: tuple[int, int] | None = None
        self._container_endpoint = ""
        self._start_lock = asyncio.Lock()
        self.reuse_container = reuse_container
        self.container_name = container_name or f"agent-sandbox-{uuid.uuid4().hex[:12]}"
        # Keep the small upstream image as the safe default, while allowing a
        # locally built project image to provide pytest and other dependencies.
        self.image = (image or os.getenv("ASTRA_DOCKER_IMAGE", "")).strip() or self.IMAGE

    @property
    def capabilities(self) -> SandboxCapabilities:
        mount = WorkspaceMount(os.path.realpath(self.workdir), writable=not self.workspace_read_only)
        return SandboxCapabilities(True, bool(self.network), mount)

    async def _ensure_image(self):
        key = (self.docker_cmd, local_endpoint(self.endpoint), self.image)
        if key in self._image_ready:
            return

        lock = self._image_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key in self._image_ready:
                return
            proc = await asyncio.create_subprocess_exec(
                self.docker_cmd, "image", "inspect", self.image,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env=docker_env(self.endpoint), creationflags=hidden_process_creationflags(),
            )
            await self._communicate_startup_process(proc)
            if proc.returncode != 0:
                pull = await asyncio.create_subprocess_exec(
                    self.docker_cmd, "pull", self.image,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    env=docker_env(self.endpoint), creationflags=hidden_process_creationflags(),
                )
                await self._communicate_startup_process(pull)
                if pull.returncode != 0:
                    raise RuntimeError(f"Failed to pull Docker image {self.image}")
            self._image_ready.add(key)

    @staticmethod
    async def _communicate_startup_process(proc: asyncio.subprocess.Process) -> None:
        """Do not leave image inspect/pull running when startup is cancelled."""
        try:
            await proc.communicate()
        except asyncio.CancelledError:
            if proc.returncode is None:
                with suppress(ProcessLookupError, OSError):
                    proc.kill()
                with suppress(ProcessLookupError, OSError):
                    await proc.wait()
            raise

    def _build_args(self, command: str, name: str = "") -> list[str]:
        return [
            self.docker_cmd, "run", "--rm", "-i",
            *(["--name", name] if name else []),
            *self._container_options(),
            self.image,
            "sh", "-c", command,
        ]

    def _container_options(self) -> list[str]:
        mount = self.capabilities.mount
        assert mount is not None
        protected = git_mount(mount)
        bindings = []
        for bind in [mount, protected[0]] if protected else [mount]:
            mount_spec = io.StringIO()
            fields = ["type=bind", "source=" + bind.host, "target=" + bind.guest]
            if not bind.writable:
                fields.append("readonly")
            csv.writer(mount_spec).writerow(fields)
            bindings.extend(("--mount", mount_spec.getvalue().rstrip("\r\n")))
        return [
            "--workdir", mount.guest,
            *bindings,
            *(["--user", self._bind_user] if self._bind_user else []),
            "--memory", self.memory_limit,
            "--network", "none" if not self.network else "bridge",
            "--security-opt", "no-new-privileges:true",
            "--cap-drop", "ALL",
            "--pids-limit", "100",
        ]

    def _build_start_args(self) -> list[str]:
        return [
            self.docker_cmd, "run", "-d", "-i", "--name", self.container_name,
            "--label", "org.astra.mount-owner="+self._owner,
            *self._container_options(),
            self.image,
            "sh",
        ]

    def _build_exec_args(self, command: str) -> list[str]:
        return [self.docker_cmd, "exec", "-i", self._container_id or self.container_name, "sh", "-c", command]

    @staticmethod
    async def _collect_stream(
        reader: asyncio.StreamReader | None,
        stream: str,
        on_output: OutputCallback | None,
    ) -> bytes:
        if reader is None:
            return b""
        chunks: list[bytes] = []
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                break
            chunks.append(chunk)
            if on_output is not None:
                text = decoder.decode(chunk, final=False)
                if text:
                    on_output(stream, text)
        if on_output is not None:
            tail = decoder.decode(b"", final=True)
            if tail:
                on_output(stream, tail)
        return b"".join(chunks)

    async def _remove_container(self, name: str) -> None:
        """Remove a container whose client was stopped, and with it everything it runs."""
        try:
            cleanup = await asyncio.create_subprocess_exec(
                self.docker_cmd, "rm", "-f", name,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env=docker_env(self.endpoint), creationflags=hidden_process_creationflags(),
            )
            await asyncio.wait_for(cleanup.communicate(), timeout=5)
        except (asyncio.TimeoutError, OSError):
            pass

    async def _exec_args(
        self,
        args: list[str],
        on_output: OutputCallback | None = None,
        *,
        container: str = "",
        data: bytes | None = None,
    ) -> dict:
        """Run one docker command. ``container`` names a one-shot container to remove when the run is stopped."""
        proc = None
        writer = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE if data is not None else None, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=docker_env(self.endpoint), creationflags=hidden_process_creationflags(),
            )
            if data is not None:
                assert proc.stdin is not None
                async def send(stream, contents):
                    try:
                        stream.write(contents)
                        await stream.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        stream.close()
                writer = asyncio.create_task(send(proc.stdin, data))
            stdout_task = asyncio.create_task(self._collect_stream(proc.stdout, "stdout", on_output))
            stderr_task = asyncio.create_task(self._collect_stream(proc.stderr, "stderr", on_output))
            try:
                await asyncio.wait_for(proc.wait(), timeout=execution_timeout(self.timeout))
                stdout, stderr = await asyncio.gather(stdout_task, stderr_task)
            except asyncio.TimeoutError:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                # Killing the client does not stop the container it started.
                if container:
                    await self._remove_container(container)
                # Keep what the run wrote before it was stopped.
                collected = await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
                stdout, stderr = (item if isinstance(item, bytes) else b"" for item in collected)
                error = stderr.decode("utf-8", errors="replace").strip()
                notice = f"[Timeout] Docker execution exceeded {execution_timeout(self.timeout)}s"
                return {
                    "output": stdout.decode("utf-8", errors="replace").strip(),
                    "error": f"{error}\n{notice}" if error else notice,
                    "exit_code": -1,
                    "timed_out": True,
                }
            except asyncio.CancelledError:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                if container:
                    await self._remove_container(container)
                await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
                raise
            return {
                "output": stdout.decode("utf-8", errors="replace").strip(),
                "error": stderr.decode("utf-8", errors="replace").strip(),
                "exit_code": proc.returncode or 0,
            }
        except asyncio.TimeoutError:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
            return {"output": "", "error": f"[Timeout] Docker execution exceeded {execution_timeout(self.timeout)}s", "exit_code": -1}
        except asyncio.CancelledError:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise

        finally:
            if writer is not None:
                writer.cancel()
                await asyncio.gather(writer, return_exceptions=True)

    def _verified_container_id(self, item):
        mount = self.capabilities.mount
        assert mount is not None
        expected = {mount.guest: mount}
        protected = git_mount(mount)
        if protected:
            expected[protected[0].guest] = protected[0]
        git_id = protected[1] if protected else None
        if self._container_id and self._container_git_id != git_id:
            raise RuntimeError("Docker .git mount changed since container startup")
        binds = [m for m in item["Mounts"] if m["Type"] == "bind"]
        if len(binds) != len(expected):
            raise RuntimeError("Unexpected Docker bind mounts")
        for bind in binds:
            target = expected.pop(bind["Destination"], None)
            source = bind["Source"].replace(os.sep, "/")
            if source.startswith("/host_mnt/"):
                source = source[len("/host_mnt") :]
            elif source.startswith("/run/desktop/mnt/host/"):
                source = source[len("/run/desktop/mnt/host") :]
            if os.name == "nt" and len(source) > 2 and source[0] == "/" and source[2] == "/":
                source = source[1] + ":" + source[2:]
            if (target is None or os.path.normcase(source) != os.path.normcase(target.host)
                    or bind["RW"] != target.writable):
                raise RuntimeError("Docker workspace bind differs from approval")
        if (
            self._container_id
            and self._container_id != item["Id"]
            or item["Config"]["Labels"].get("org.astra.mount-owner") != self._owner
            or item["Config"]["WorkingDir"] != mount.guest
            or item["Config"]["Image"] != self.image
            or self._bind_user and item["Config"].get("User") != self._bind_user
            or item["HostConfig"]["NetworkMode"] != ("bridge" if self.network else "none")
            or not item["State"]["Running"]
        ):
            raise RuntimeError("Docker owner, user, workspace, image or network differs from approval")
        self._container_git_id = git_id
        return item["Id"]

    async def _ensure_container(self):
        async with self._start_lock:
            inspect = [self.docker_cmd, "container", "inspect", self.container_name]
            info = await self._exec_args(inspect)
            created = ""
            if info["exit_code"] != 0:
                if self._container_id:
                    raise RuntimeError("The bound Docker container disappeared")
                started = await self._exec_args(self._build_start_args())
                if started["exit_code"] != 0:
                    raise RuntimeError(started["error"] or "failed to start reusable Docker sandbox")
                created = started["output"].strip()
            try:
                if created:
                    info = await self._exec_args([*inspect[:-1], created])
                if info["exit_code"] != 0:
                    raise RuntimeError("Cannot verify the running Docker container")
                (item,) = json.loads(info["output"])
                self._container_id = self._verified_container_id(item)
                self._container_endpoint = local_endpoint(self.endpoint)
            except BaseException:
                if created:
                    await self._remove_container(created)
                raise

    async def _exec(
        self,
        command: str,
        on_output: OutputCallback | None = None,
        *,
        data: bytes | None = None,
        approved=None,
    ) -> dict:
        if self.reuse_container:
            await self._ensure_container()
            if approved is not None:
                from ..runtime.host_execution import verify_mounted_backend
                verify_mounted_backend(self, approved)
            return await self._exec_args(self._build_exec_args(command), on_output=on_output, data=data)
        # Named, so that a run stopped at the limit or cancelled can be removed.
        name = f"agent-sandbox-run-{uuid.uuid4().hex[:12]}"
        return await self._exec_args(
            self._build_args(command, name),
            on_output=on_output,
            container=name,
            data=data,
        )

    async def execute_python(self, code: str) -> dict:
        return await self.execute_python_stream(code)

    async def probe_workspace(self) -> dict:
        """Check the selected bind under the same user and limits as a real invocation."""
        mode = "ro" if self.workspace_read_only else "rw"
        return await self.execute_shell(shlex.join(["python3", "-I", "-c", _WORKSPACE_PROBE, mode]))

    async def execute_python_stream(
        self,
        code: str,
        on_output: OutputCallback | None = None,
    ) -> dict:
        return await self._checked_run("python", code, "auto", on_output)

    async def _checked_run(self, kind, source, environment, on_output):
        from ..runtime import host_execution, mount_guest
        from ..runtime.mounted_execution import guest_request

        checked = await asyncio.to_thread(host_execution.recheck, self, kind, source, environment)
        with bind_endpoint(checked.context.endpoint):
            await self._ensure_image()
            host_execution.verify_mounted_backend(self, checked.context)
            program = checked.executable or source
            if kind == "shell" and not checked.guest_checks["paths"] and len(program.encode("utf-8")) <= 60000:
                return await self._exec(program, on_output=on_output, approved=checked.context)
            worker = Path(mount_guest.__file__).read_text(encoding="utf-8")
            command = shlex.join(["python3", "-I", "-c", worker + "\nraise SystemExit(launch())"])
            packet = {"checks": guest_request(checked), "kind": kind, "program": program}
            return await self._exec(
                command, on_output=on_output, data=json.dumps(packet).encode("utf-8"), approved=checked.context
            )

    async def notebook_kernel(self, name):
        from ..runtime.notebook_worker import kernel_identity
        import inspect

        await self._ensure_image()
        probe = (
            "import hashlib,json,sys\n"
            + inspect.getsource(kernel_identity)
            + "\nprint(json.dumps(kernel_identity(sys.argv[1])))"
        )
        # A trusted, read-only schema query. The actual worker verifies the same
        # kernel definition in its execution container before opening any output.
        result = await self._exec_args(
            [
                self.docker_cmd,
                "run",
                "--rm",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,size=16m",
                "--network",
                "none",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--entrypoint",
                "python3",
                self.image,
                "-I",
                "-c",
                probe,
                name,
            ]
        )
        if result["exit_code"] != 0:
            raise ValueError("Cannot verify the selected Jupyter kernel in the Docker image")
        return json.loads(result["output"])

    async def execute_shell(self, command: str, environment: str = "auto") -> dict:
        return await self.execute_shell_stream(command, environment=environment)

    async def execute_shell_stream(
        self,
        command: str,
        environment: str = "auto",
        on_output: OutputCallback | None = None,
    ) -> dict:
        requested = environment.strip().lower()
        if requested not in SHELL_ENVIRONMENTS:
            raise ValueError("Shell environment must be one of: auto, windows, wsl, posix")
        if requested == "windows":
            return {
                "output": "",
                "error": "Windows shell execution is unavailable inside DockerSandbox. Use environment='auto' or environment='posix' for the Linux container or switch /sandbox off.",
                "exit_code": -1,
            }
        if requested == "wsl":
            return {
                "output": "",
                "error": "WSL host execution is unavailable inside DockerSandbox. Switch /sandbox off before using environment='wsl'.",
                "exit_code": -1,
            }
        return await self._checked_run("shell", command, requested, on_output)

    async def close(self):
        if self._container_id:
            with bind_endpoint(self._container_endpoint):
                await self._remove_container(self._container_id)
            self._container_id = ""
