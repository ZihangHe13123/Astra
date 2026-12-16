"""Identify one local development listener without connecting to it."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import socket
import subprocess
import sys

from .native_ports import configured_ports

LOOPBACK = "127.0.0.1"


def check_port(port: int) -> None:
    if type(port) is not int or not 1024 <= port <= 65535 or port in configured_ports():
        raise ValueError("Choose an unprivileged, non-management local development port")
    # These endpoints can move during a session. Never copy their credentials into
    # a policy, approval, tool result or error.
    from agent.runtime.browser_control_transport import _read_private_json, default_endpoint_dir
    from agent.runtime.cdp_backend import _DEFAULT_DEBUG_PORTS
    from agent.runtime.context_index import embedding_runtime

    descriptor = _read_private_json(default_endpoint_dir() / "endpoint.json")
    if port in _DEFAULT_DEBUG_PORTS or isinstance(descriptor, dict) and descriptor.get("port") == port:
        raise ValueError("The browser control endpoint is reserved")
    try:
        state = embedding_runtime.read_state(embedding_runtime.runtime_directory())
    except FileNotFoundError:
        return
    if state["port"] == port:
        raise ValueError("The embedding controller is reserved")


def _darwin(port: int):
    if sys.platform != "darwin":
        return
    # Darwin lsof's d (not D) is the opaque socket device ID. Keep the socket
    # identity as well as pid/fd so a rebind in the same process expires the grant.
    result = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-a", f"-i4TCP:{port}", "-sTCP:LISTEN", "-Fpuftdn"],
        stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=3, cwd="/",
        env={"PATH": "/usr/bin:/bin:/usr/sbin", "LC_ALL": "C"},
    )
    if result.returncode:
        return
    fields = {}
    for row in result.stdout.decode("ascii").splitlines():
        if not row:
            continue
        if row[0] in fields:
            return
        fields[row[0]] = row[1:]
    if (fields.get("n") == f"{LOOPBACK}:{port}" and fields.get("t") == "IPv4"
            and fields.get("u") == str(os.getuid()) and fields.get("p") != str(os.getpid())
            and fields.get("d", "").startswith("0x") and int(fields["d"], 16)):
        yield fields["p"], fields["f"], fields["d"]


def _linux(port: int):
    if sys.platform != "linux":
        return
    address = socket.inet_aton(LOOPBACK)[::-1].hex().upper()
    with Path("/proc/net/tcp").open(encoding="ascii") as table:
        next(table)
        for line in table:
            fields = line.split()
            local, number = fields[1].split(":")
            if int(number, 16) != port or fields[3] != "0A":
                continue
            if local == "00000000":
                raise ValueError("Wildcard listeners are not local-only services")
            if local != address or int(fields[7]) != os.getuid() or int(fields[9]) <= 0:
                continue
            inode = fields[9]
            for fd in Path("/proc/self/fd").iterdir():
                try:
                    if os.readlink(fd) == f"socket:[{inode}]":
                        raise ValueError("The runtime's own listeners are reserved")
                except FileNotFoundError:
                    continue
            yield fields[7], inode


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _ListenerRow(ctypes.Structure):
        _fields_ = [
            ("state", wintypes.DWORD), ("address", wintypes.DWORD), ("port", wintypes.DWORD),
            ("remote", wintypes.DWORD), ("remote_port", wintypes.DWORD), ("pid", wintypes.DWORD),
            ("created", ctypes.c_longlong), ("module", ctypes.c_ulonglong * 16),
        ]

    class _Table(ctypes.Structure):
        _fields_ = [("count", wintypes.DWORD), ("first", _ListenerRow)]

    def _windows(port: int):
        size = wintypes.DWORD()
        read = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
        # AF_INET, TCP_TABLE_OWNER_MODULE_LISTENER, including the socket creation timestamp.
        if read(None, ctypes.byref(size), False, socket.AF_INET, 6, 0) != 122 or not 0 < size.value <= 8 << 20:
            return
        buffer = ctypes.create_string_buffer(size.value)
        if read(buffer, ctypes.byref(size), False, socket.AF_INET, 6, 0):
            return
        count = wintypes.DWORD.from_buffer(buffer).value
        start = _Table.first.offset
        if start + count * ctypes.sizeof(_ListenerRow) > len(buffer):
            return
        for row in (_ListenerRow * count).from_buffer(buffer, start):
            if socket.ntohs(row.port & 0xffff) != port:
                continue
            if row.address == 0:
                raise ValueError("Wildcard listeners are not local-only services")
            if (row.address == int.from_bytes(socket.inet_aton(LOOPBACK), "little")
                    and row.pid not in (0, os.getpid()) and row.created > 0):
                yield str(row.pid), str(row.created)


def listener_id(port: int) -> str:
    check_port(port)
    try:
        if sys.platform == "darwin":
            owners = list(_darwin(port))
        elif sys.platform == "linux":
            owners = list(_linux(port))
        elif sys.platform == "win32":
            owners = list(_windows(port))
        else:
            owners = []
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, StopIteration):
        owners = []
    if len(owners) != 1:
        raise ValueError(f"Cannot verify one loopback-only development service at {LOOPBACK}:{port}")
    return hashlib.sha256(repr((port, owners[0])).encode()).hexdigest()
