"""One transient launchd resource coalition per Native invocation (macOS only).

This file also runs as a trusted standalone helper under python -I -S. Its
request, readiness gate and results live outside every user-writable root.
"""

from __future__ import annotations

import codecs
from contextlib import ExitStack
import ctypes
import errno
import json
import os
import plistlib
import re
import selectors
import socket
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


class DarwinProcesses:
    def __init__(self):
        self.lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        self.lib.coalition_info_resource_usage.argtypes = [ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t]

    def version(self, pid):
        # proc_uniqidentifierinfo, public ABI size 56, p_idversion at byte 32.
        info = (ctypes.c_uint8 * 56)()
        if self.lib.proc_pidinfo(pid, 17, 0, info, 56) != 56:
            return None
        return ctypes.c_uint32.from_buffer(info, 32).value

    def coalition(self, pid):
        info = (ctypes.c_uint64 * 5)()
        if self.lib.proc_pidinfo(pid, 20, 0, info, ctypes.sizeof(info)) != ctypes.sizeof(info):
            return None
        return info[0]

    def active(self, coalition):
        counts = (ctypes.c_uint64 * 2)()
        if self.lib.coalition_info_resource_usage(coalition, counts, ctypes.sizeof(counts)):
            if ctypes.get_errno() == errno.ESRCH:
                return 0
            raise OSError(ctypes.get_errno(), "Cannot verify Native coalition accounting")
        return counts[0] - counts[1]

    def drain(self, coalition, *, keep=0):
        if sys.platform == "win32":
            raise OSError("Native coalition cleanup requires macOS")
        if not coalition or coalition <= 1 or self.coalition(os.getpid()) == coalition and keep != os.getpid():
            raise ValueError("Missing exclusive Native process ownership")
        deadline = time.monotonic() + 8
        while self.active(coalition) > bool(keep):
            if time.monotonic() >= deadline:
                raise RuntimeError("Native descendant cleanup could not be verified")
            size = max(1024, self.lib.proc_listallpids(None, 0) * 2)
            pids = (ctypes.c_int * size)()
            count = self.lib.proc_listallpids(pids, ctypes.sizeof(pids))
            if count <= 0:
                raise OSError("Cannot enumerate Native coalition members")
            for pid in pids[:count]:
                if pid <= 1 or pid == keep or self.coalition(pid) != coalition:
                    continue
                version = self.version(pid)
                if version is None or self.coalition(pid) != coalition:
                    continue
                # The kernel compares the PID version atomically with the signal.
                token = (ctypes.c_uint32 * 8)()
                token[5], token[7] = pid, version
                if self.lib.proc_signal_with_audittoken(ctypes.byref(token), signal.SIGKILL):
                    if ctypes.get_errno() not in (errno.ESRCH, errno.ENOENT):
                        raise OSError(ctypes.get_errno(), "Could not stop an owned Native process")
            time.sleep(0.015)


def _publish(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value), encoding="utf-8")
    temp.replace(path)


def _launchctl(*args):
    return subprocess.run(
        ["/bin/launchctl", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=12, cwd="/"
    )


def _domain():
    if sys.platform == "win32":
        raise OSError("Native launchd domains require macOS")
    gui = f"gui/{os.getuid()}"
    return gui if _launchctl("print", gui).returncode == 0 else f"user/{os.getuid()}"


def _peer_pid(channel):
    # Darwin sys/un.h SOL_LOCAL, LOCAL_PEERPID.
    return channel.getsockopt(0, 0x002)


def _serve(folder: Path, address: str, parent: int, version: int):
    if sys.platform == "win32":
        raise OSError("Native job handoff requires macOS")
    kernel = DarwinProcesses()
    mine = os.getpid()
    group = kernel.coalition(mine)
    if not group or kernel.coalition(parent) == group or kernel.active(group) != 1:
        raise RuntimeError("launchd did not allocate an exclusive resource coalition")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.settimeout(30)
        channel.connect(address)
        if _peer_pid(channel) != parent or kernel.version(parent) != version:
            raise RuntimeError("The Native job's owner changed")
        _publish(folder / "ready", [mine, group])
        message, fds, flags, _ = socket.recv_fds(channel, 1, 2)
        if message != b"G" or flags & socket.MSG_CTRUNC or len(fds) != 2:
            raise RuntimeError("No verified Native job handoff")
        with os.fdopen(fds[0], "rb") as metadata, os.fdopen(fds[1], "rb") as source:
            request = json.load(metadata)
            if kernel.version(parent) != version or (folder / "stop").exists():
                return
            _serve_request(folder, request, source, kernel, group, parent, version)


def _serve_request(folder, request, source, kernel, group, parent, version):
    if sys.platform == "win32":
        raise OSError("Native job limits require macOS")
    import resource

    mine = os.getpid()

    def limits():
        for which, limit in ((resource.RLIMIT_CPU, request["cpu"]), (resource.RLIMIT_AS, request["memory"])):
            if limit is not None:
                resource.setrlimit(which, (limit, limit + (which == resource.RLIMIT_CPU)))

    if request.get("terminal") or request.get("rpc"):
        serve = _serve_rpc if request.get("rpc") else _serve_terminal
        code = serve(folder, request, kernel, group, parent, version, limits)
        _publish(folder / "done", {"exit": code})
        return
    with selectors.DefaultSelector() as readers:
        child = subprocess.Popen(
            request["argv"],
            cwd=request["cwd"],
            env=request["env"],
            stdin=source,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
            start_new_session=True,
            preexec_fn=limits if request["cpu"] or request["memory"] else None,
        )
        assert child.stdout is not None and child.stderr is not None
        try:
            with (folder / "stdout").open("ab", buffering=0) as out, (folder / "stderr").open("ab", buffering=0) as err:
                for pipe, sink in ((child.stdout, out), (child.stderr, err)):
                    readers.register(pipe, selectors.EVENT_READ, sink)
                while child.poll() is None:
                    if (folder / "stop").exists() or kernel.version(parent) != version:
                        break
                    _copy_ready(readers)
                kernel.drain(group, keep=mine)
                child.wait(timeout=5)
                while readers.get_map():
                    _copy_ready(readers)
        finally:
            kernel.drain(group, keep=mine)
            child.wait(timeout=5)
            child.stdout.close()
            child.stderr.close()
    _publish(folder / "done", {"exit": child.returncode})


def _serve_terminal(folder, request, kernel, group, parent, version, limits):
    if sys.platform == "win32":
        raise OSError("Native terminal ownership requires macOS")
    import fcntl
    import select
    import termios

    with ExitStack() as held:
        master, slave = os.openpty()
        held.callback(os.close, master)
        os.set_blocking(master, False)
        attrs = termios.tcgetattr(slave)
        attrs[3] &= ~(termios.ECHO | termios.ECHONL)
        attrs[1] &= ~termios.ONLCR
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
        termios.tcsetwinsize(slave, (24, 120))

        def setup():
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            limits()

        try:
            child = subprocess.Popen(
                request["argv"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                close_fds=True,
                start_new_session=True,
                preexec_fn=setup,
                cwd=request["cwd"],
                env=request["env"],
            )
        finally:
            os.close(slave)
        try:
            incoming = os.open(folder / "stdin", os.O_RDONLY | os.O_NONBLOCK)
            held.callback(os.close, incoming)
            outgoing = os.open(folder / "stdout", os.O_WRONLY | os.O_NONBLOCK)
            held.callback(os.close, outgoing)
            to_shell, to_owner = bytearray(), bytearray()
            while child.poll() is None and not (folder / "stop").exists() and kernel.version(parent) == version:
                reads = ([master] if len(to_owner) < 65536 else []) + ([incoming] if len(to_shell) < 65536 else [])
                writes = ([outgoing] if to_owner else []) + ([master] if to_shell else [])
                ready, writable, _ = select.select(reads, writes, [], 0.025)
                if master in ready:
                    try:
                        to_owner.extend(os.read(master, 8192))
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                if incoming in ready:
                    to_shell.extend(os.read(incoming, 4096))
                if outgoing in writable:
                    del to_owner[: os.write(outgoing, to_owner[:4096])]
                if master in writable:
                    del to_shell[: os.write(master, to_shell[:4096])]
        finally:
            kernel.drain(group, keep=os.getpid())
            child.wait(timeout=5)
        return child.returncode


def _serve_rpc(folder, request, kernel, group, parent, version, limits):
    if sys.platform == "win32":
        raise OSError("Native RPC ownership requires macOS")
    import select

    with ExitStack() as held:
        incoming = os.open(folder / "stdin", os.O_RDONLY | os.O_NONBLOCK)
        held.callback(os.close, incoming)
        outgoing = os.open(folder / "stderr", os.O_WRONLY | os.O_NONBLOCK)
        held.callback(os.close, outgoing)
        child = subprocess.Popen(
            request["argv"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            close_fds=True,
            start_new_session=True,
            preexec_fn=limits if request["cpu"] or request["memory"] else None,
            cwd=request["cwd"],
            env=request["env"],
        )
        assert child.stdin is not None and child.stderr is not None
        source, sink = held.enter_context(child.stderr), held.enter_context(child.stdin)
        source_fd, sink_fd = source.fileno(), sink.fileno()
        try:
            os.set_blocking(source_fd, False)
            os.set_blocking(sink_fd, False)
            to_child, to_owner = bytearray(), bytearray()
            output_open = True
            while child.poll() is None or output_open or to_owner:
                if (folder / "stop").exists() or kernel.version(parent) != version:
                    break
                if not sink.closed and child.returncode is not None:
                    sink.close()
                if not sink.closed and not to_child and (folder / "stdin-eof").exists():
                    # The marker follows the last write. Drain bytes already in
                    # the FIFO before closing the child's input.
                    try:
                        to_child.extend(os.read(incoming, 65536))
                    except BlockingIOError:
                        pass
                    if not to_child:
                        sink.close()
                reads = []
                if output_open and len(to_owner) < 65536:
                    reads.append(source_fd)
                if not sink.closed and len(to_child) < 65536:
                    reads.append(incoming)
                writes = [outgoing] if to_owner else []
                if not sink.closed and to_child:
                    writes.append(sink_fd)
                ready, writable, _ = select.select(reads, writes, [], 0.025)
                if source_fd in ready:
                    data = os.read(source_fd, 65536)
                    if data:
                        to_owner.extend(data)
                    else:
                        output_open = False
                if incoming in ready:
                    to_child.extend(os.read(incoming, 65536))
                if outgoing in writable:
                    try:
                        del to_owner[:os.write(outgoing, to_owner)]
                    except BlockingIOError:
                        pass
                if sink_fd in writable:
                    try:
                        del to_child[:os.write(sink_fd, to_child)]
                    except BlockingIOError:
                        pass
                    except BrokenPipeError:
                        sink.close()
        finally:
            kernel.drain(group, keep=os.getpid())
            child.wait(timeout=5)
        return child.returncode


def _copy_ready(readers):
    for entry, _ in readers.select(0.025):
        data = os.read(entry.fd, 65536)
        if data:
            entry.data.write(data)
        else:
            readers.unregister(entry.fd)


class TerminalChannel:
    """Private FIFOs between the launchd PTY owner and its live caller."""

    def __init__(self, incoming, emit, capacity):
        self.capacity = capacity
        self.incoming = incoming
        self.emit = emit
        self.pending = b""
        self.fds = {}
        self.coalition = None
        self._reader: socket.socket | None = None
        self._sender: socket.socket | None = None
        self._events: selectors.BaseSelector | None = None

    def open(self, folder: Path, stack: ExitStack):
        if sys.platform == "win32":
            raise OSError("Native terminal pipes require macOS")
        for key in ("stdin", "stdout", "stderr"):
            path = folder / key
            os.mkfifo(path, 0o600)
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            stack.callback(os.close, fd)
            self.fds[key] = fd

        # Only the caller and its pump share this wakeup. The child still uses the private FIFOs.
        reader, writer = socket.socketpair()
        self._reader = stack.enter_context(reader)
        self._sender = stack.enter_context(writer)
        reader.setblocking(False)
        writer.setblocking(False)
        events = stack.enter_context(selectors.DefaultSelector())
        events.register(reader, selectors.EVENT_READ)
        for key in ("stdout", "stderr"):
            events.register(self.fds[key], selectors.EVENT_READ)
        self._events = events

    def wake(self):
        if self._sender is not None:
            try:
                self._sender.send(b"\x00")
            except OSError:
                # A full socket already wakes the reader. The owner may also have closed it.
                pass

    def wait(self, timeout):
        # macOS can coalesce background sleeps far beyond the interval. A long command
        # exchanges many acknowledgements, so wake on both input and actual shell output.
        if self._events is None or self._reader is None:
            raise RuntimeError("Native terminal channel has not opened")
        if self.pending or self.capacity() <= 0:
            time.sleep(timeout)
            return
        if not self.incoming.empty():
            return
        for key, _ in self._events.select(timeout):
            if key.fileobj is self._reader:
                self._reader.recv(4096)

    def pump(self):
        import queue

        if not self.pending:
            try:
                self.pending = self.incoming.get_nowait()
            except queue.Empty:
                pass
        if self.pending:
            try:
                written = os.write(self.fds["stdin"], self.pending[:4096])
                self.pending = self.pending[written:]
            except BlockingIOError:
                pass
        for key in ("stdout", "stderr"):
            while (room := self.capacity()) > 0:
                try:
                    data = os.read(self.fds[key], min(room, 65536))
                except BlockingIOError:
                    break
                if not data:
                    break
                self.emit(data)


class RpcChannel:
    """Raw PTC bytes between the launchd worker and its authenticated owner."""

    folder: Path
    fds: dict[str, int]

    def __init__(self, incoming, emit, capacity, on_started):
        self.incoming = incoming
        self.emit = emit
        self.capacity = capacity
        self.on_started = on_started
        self.pending = b""
        self.eof = False

    def open(self, folder, stack):
        if sys.platform == "win32":
            raise OSError("Native RPC pipes require macOS")
        self.folder = folder
        self.fds = {}
        for key in ("stdin", "stderr"):
            path = folder / key
            os.mkfifo(path, 0o600)
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            stack.callback(os.close, fd)
            self.fds[key] = fd

    def pump(self, *, final=False):
        import queue

        if not final and not self.eof:
            if not self.pending:
                try:
                    pending = self.incoming.get_nowait()
                except queue.Empty:
                    pending = b""
                if pending is None:
                    (self.folder / "stdin-eof").touch()
                    self.eof = True
                else:
                    self.pending = pending
            if self.pending:
                try:
                    written = os.write(self.fds["stdin"], self.pending[:65536])
                    self.pending = self.pending[written:]
                except BlockingIOError:
                    pass
        while (room := 65536 if final else self.capacity()) > 0:
            try:
                data = os.read(self.fds["stderr"], min(room, 65536))
            except BlockingIOError:
                break
            if not data:
                break
            self.emit(data)


def run(
    control,
    argv,
    cwd,
    env,
    *,
    stdin=b"",
    timeout=None,
    cpu=None,
    memory_mb=None,
    stop=None,
    on_output=None,
    terminal=None,
    rpc=None,
    authorize=None,
) -> tuple[int, bytes, bytes, bool]:
    if sys.platform == "win32":
        raise OSError("Native launchd jobs require macOS")
    if terminal is not None and rpc is not None:
        raise ValueError("Native terminal and RPC modes are mutually exclusive")
    kernel = DarwinProcesses()
    label = "org.astra.native." + uuid.uuid4().hex
    domain = _domain()
    job = f"{domain}/{label}"
    with tempfile.TemporaryDirectory(prefix="job-", dir=control) as name, ExitStack() as handles:
        folder = Path(name)
        owner = os.getpid()
        version = kernel.version(owner)
        if version is None:
            raise RuntimeError("Cannot verify Native execution owner")
        # The exact arguments and code travel on inherited kernel handles and never on a writable job path.
        metadata = handles.enter_context(tempfile.TemporaryFile(dir=control))
        metadata.write(
            json.dumps(
                {
                    "argv": argv,
                    "cwd": str(cwd),
                    "env": env,
                    "terminal": terminal is not None,
                    "rpc": rpc is not None,
                    "cpu": cpu,
                    "memory": memory_mb * 1024**2 if memory_mb is not None else None,
                }
            ).encode()
        )
        metadata.seek(0)
        source = handles.enter_context(tempfile.TemporaryFile(dir=control))
        source.write(stdin)
        source.seek(0)
        # Darwin limits sockaddr_un to 104 bytes. Use a private, short directory even for deeply nested worktrees.
        sockets = handles.enter_context(tempfile.TemporaryDirectory(prefix=".astra-job-", dir="/private/tmp"))
        address = str(Path(sockets) / "owner")
        server = handles.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        server.bind(address)
        server.listen(1)
        server.settimeout(5)
        if terminal is not None:
            terminal.open(folder, handles)
        elif rpc is not None:
            rpc.open(folder, handles)
        plist = folder / "launch.plist"
        plist.write_bytes(
            plistlib.dumps(
                {
                    "Label": label,
                    "ProgramArguments": [
                        sys.executable,
                        "-I",
                        "-S",
                        str(Path(__file__).resolve()),
                        str(folder),
                        address,
                        str(owner),
                        str(version),
                    ],
                    "WorkingDirectory": "/",
                    "RunAtLoad": True,
                    "KeepAlive": False,
                    "LaunchOnlyOnce": True,
                    "ExitTimeOut": 1,
                }
            )
        )
        group = None
        registered = False
        buffers = {"stdout": bytearray(), "stderr": bytearray()}
        decoders = {key: codecs.getincrementaldecoder("utf-8")(errors="replace") for key in buffers}

        def output(final=False):
            if terminal is not None:
                terminal.pump()
                return
            if rpc is not None:
                rpc.pump(final=final)
                return
            for key, buf in buffers.items():
                path = folder / key
                if path.exists():
                    with path.open("rb") as stream:
                        stream.seek(len(buf))
                        while data := stream.read(65536):
                            buf.extend(data)
                            if on_output and (value := decoders[key].decode(data)):
                                on_output(key, value)
                if final and on_output and (value := decoders[key].decode(b"", final=True)):
                    on_output(key, value)

        try:
            result = _launchctl("bootstrap", domain, str(plist))
            if result.returncode:
                raise RuntimeError("Native launchd bootstrap failed: " + result.stderr.strip())
            registered = True
            deadline = time.monotonic() + 10
            while not (folder / "ready").exists():
                if (folder / "done").exists() or time.monotonic() >= deadline:
                    raise RuntimeError("Native launchd worker could not establish ownership")
                if stop and stop.is_set():
                    raise InterruptedError("Native launch cancelled")
                time.sleep(0.02)
            pid, expected = json.loads((folder / "ready").read_text())
            state = _launchctl("print", job)
            resource = re.search(r"resource coalition = \{([^}]*)\}", state.stdout)
            if not (
                resource
                and re.search(rf"(?m)^\s*ID = {expected}\s*$", resource[1])
                and re.search(rf"(?m)^\s*name = {re.escape(label)}\s*$", resource[1])
                and re.search(rf"(?m)^\s*pid = {pid}\s*$", state.stdout)
                and expected > 1
                and expected != kernel.coalition(owner)
                and kernel.coalition(pid) == expected
                and kernel.active(expected) == 1
            ):
                raise RuntimeError("Cannot verify the launchd job's private resource coalition")
            group = expected
            if terminal is not None:
                terminal.coalition = group
            if stop and stop.is_set():
                raise InterruptedError("Native launch cancelled")
            with server.accept()[0] as channel:
                if _peer_pid(channel) != pid or kernel.coalition(pid) != group:
                    raise RuntimeError("The launchd worker differs from the verified job")
                if authorize is not None:
                    authorize()
                if stop and stop.is_set():
                    raise InterruptedError("Native launch cancelled")
                if socket.send_fds(channel, [b"G"], [metadata.fileno(), source.fileno()]) != 1:
                    raise RuntimeError("Native job handoff was interrupted")
            if rpc is not None:
                rpc.on_started()
            started = time.monotonic()
            expired = False
            stopping = None
            while not (folder / "done").exists():
                if rpc is None:
                    output()
                expired = expired or (timeout is not None and time.monotonic() - started >= timeout)
                if expired or stop and stop.is_set():
                    if stopping is None:
                        stopping = time.monotonic()
                        (folder / "stop").touch()
                    if time.monotonic() - stopping > 10:
                        raise RuntimeError("Native worker did not confirm cancellation")
                if rpc is not None and stopping is None:
                    output()
                if kernel.coalition(pid) != group and not (folder / "done").exists():
                    raise RuntimeError("Native worker stopped before confirming the result")
                if terminal is not None:
                    terminal.wait(0.02)
                else:
                    time.sleep(0.02)
            result = json.loads((folder / "done").read_text())
            if "error" in result:
                raise RuntimeError(result["error"])
            output(final=True)
            return result["exit"], bytes(buffers["stdout"]), bytes(buffers["stderr"]), expired
        finally:
            if rpc is None:
                (folder / "stop").touch(exist_ok=True)
            try:
                if registered:
                    unloaded = _launchctl("bootout", job)
                    if unloaded.returncode and _launchctl("print", job).returncode == 0:
                        raise RuntimeError("Could not unload the Native launchd job")
            finally:
                if group is not None:
                    kernel.drain(group)


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    try:
        _serve(directory, sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
    except Exception as exc:
        _publish(directory / "done", {"error": f"Native process ownership failed: {exc}"})
