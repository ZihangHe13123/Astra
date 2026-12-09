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
import subprocess
import sys

from . import native_bwrap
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
            "Cannot identify the selected WSL2 distribution; check wsl --list --verbose and AGENT_WSL_DISTRO"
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
    data = subprocess.check_output(
        [wsl_binary(), "--list", "--verbose"],
        stdin=subprocess.DEVNULL,
        creationflags=hidden_process_creationflags(),
        timeout=8,
    )
    return select_wsl_distribution(data, os.environ.get("AGENT_WSL_DISTRO", "").strip())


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
    from . import native_git

    git_source = Path(native_git.__file__).read_bytes()
    loader = (
        "import sys; s=sys.stdin.buffer; g={}; exec(compile(s.read(int(s.readline())), '<astra-native-git>', 'exec'),g); "
        "guest_git=g['git_paths']; guest_worktrees=g['git_worktrees']; guest_delegate_command=g['delegate_command']; "
        "exec(compile(s.read(int(s.readline())), '<astra-native-bwrap>', 'exec'))"
    )
    env = {
        k: os.environ[k]
        for k in ("SystemRoot", "WINDIR", "SystemDrive", "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP")
        if k in os.environ
    }
    return (
        [wsl_binary(), "--distribution", distro, "--cd", "/", "--exec", "/usr/bin/python3", "-I", "-S", "-c", loader],
        str(len(git_source)).encode() + b"\n" + git_source + str(len(program)).encode() + b"\n" + program,
        env,
    )


def request_for(policy):
    windows = sys.platform == "win32"
    if windows:
        policy.verify_hidden_directories()
    query = {
        "workspace": policy.workspace,
        "writable": policy.writable,
        "readonly": policy.readonly,
        "private": policy.private,
        "hidden_directories": policy.hidden_directories,
        "readable": policy.readable,
        "distro": policy.distro,
        "windows": windows,
        "python": sys.executable,
        "identity": policy.launch_identity,
    }
    if windows:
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


def _wsl_git_query(path, distro, operation, **options):
    argv, prefix, env = _transport(distro)
    result = subprocess.run(
        argv,
        input=_frame(prefix, {"op": operation, "workspace": str(path), "distro": distro, **options}),
        capture_output=True,
        env=env,
        timeout=12,
        creationflags=hidden_process_creationflags(),
    )
    if result.returncode:
        raise ValueError("Cannot verify the selected distro's Native Git metadata")
    return json.loads(result.stdout)


def wsl_git_paths(path, distro):
    if not any((p / ".git").exists() for p in (path, *path.parents)):
        return (), ()
    reads, protect = _wsl_git_query(path, distro, "git")
    return set(reads), tuple(Path(p) for p in protect)


def wsl_git_worktrees(path, distro, roots: set[Path]) -> tuple[Path, ...]:
    discovered = _wsl_git_query(path, distro, "git-worktrees", roots=sorted(map(str, roots)))
    return tuple(Path(p) for p in discovered)


def inspect_policy(policy, *, probe=False):
    argv, prefix, env = _transport(policy.distro)
    request = {**request_for(policy), "op": "probe" if probe else "inspect"}
    if sys.platform == "linux" and not probe:
        return native_bwrap.layout(request)[-1]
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
    return data


async def run(
    executor, policy, kind, source, on_output=None, *, notebook=False, authorize=None, host_scratch=None, guard=None
):
    await asyncio.to_thread(policy.verify_launch_inputs)
    argv, prefix, env = _transport(policy.distro)
    request = {
        **request_for(policy),
        "op": "run",
        "kind": kind,
        "source": source,
        "notebook": notebook,
        "cpu": executor.max_cpu_seconds,
        "memory": executor.max_memory_mb * 1024**2 if executor.max_memory_mb else None,
        "guard": guard,
        "host": authorize is not None,
        "host_scratch": str(host_scratch or ""),
    }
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

    async def output(reader, channel):
        data = bytearray()
        decode = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while chunk := await reader.read(65536):
            data.extend(chunk)
            if on_output is not None and (piece := decode.decode(chunk)):
                on_output(channel, piece)
        if on_output is not None and (piece := decode.decode(b"", final=True)):
            on_output(channel, piece)
        return bytes(data)

    readers = asyncio.gather(output(process.stdout, "stdout"), output(process.stderr, "stderr"))

    async def stop():
        # EOF reaches the Linux owner even if the Windows client terminates; it owns its exact bwrap PID.
        control.close()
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
            await asyncio.wait_for(process.wait(), timeout=executor.timeout)
        except TimeoutError:
            expired = True
            await stop()
    except BaseException:
        try:
            await stop()
        finally:
            await asyncio.gather(readers, return_exceptions=True)
        raise
    finally:
        control.close()
    stdout, stderr = await readers
    return process.returncode, stdout, stderr, expired
