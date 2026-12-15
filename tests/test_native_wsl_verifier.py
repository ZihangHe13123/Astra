"""Real pipe lifecycle and protocol failures, without requiring a WSL installation."""

from io import BytesIO
import json
import os
import select
import sys
from types import SimpleNamespace
from unittest.mock import ANY, Mock

import pytest

from agent.sandbox import native_bwrap, native_linux

_PEER = """
import json, os, sys, time
mode = sys.argv[1]
if mode == 'timeout':
    time.sleep(30)
assert sys.stdin.buffer.readline().startswith(b'bootstrap')
for index, raw in enumerate(sys.stdin.buffer):
    frame = json.loads(raw)
    assert frame['op'] == 'verify'
    if mode == 'disconnect':
        break
    if mode == 'refuse':
        sys.stderr.write('x' * 65536 + 'fixture rejected')
        raise SystemExit(125)
    if mode == 'partial':
        sys.stdout.write('{')
        break
    if mode == 'oversize':
        print('x' * 8192)
        break
    token = 'stale' if mode == 'wrong-id' else frame['id']
    pid = os.getpid() + (index if mode == 'changed-pid' else 0)
    print(json.dumps({'id': token, 'result': [index, frame['request']['op']], 'pid': pid}))
"""


def peer(mode="echo", prefix=b"bootstrap\n"):
    return [sys.executable, "-I", "-S", "-u", "-c", _PEER, mode], prefix, os.environ.copy()


def request(op="inspect", distro="fixture"):
    return {"op": op, "distro": distro, "windows": True}


def test_reuse_is_scoped_to_owner_distro_and_bootstrap(monkeypatch):
    transport = peer()
    monkeypatch.setattr(native_linux, "_transport", lambda _: transport)
    acquire = native_linux.WSLVerifier.acquire
    first = acquire("fixture", None)
    other = acquire("fixture", None)
    try:
        assert first.query(request(), 5) == [0, "inspect"]
        assert acquire("fixture", first) is first
        assert first.query(request("git"), 5) == [1, "git"]
        assert other.query(request(), 5) == [0, "inspect"]
        assert first.guest_pid != other.guest_pid
        transport = peer(prefix=b"bootstrap-changed\n")
        replaced = acquire("fixture", first)
        assert first.process.poll() is not None
        assert replaced.query(request(), 5) == [0, "inspect"]
        different = acquire("another", replaced)
        assert replaced.process.poll() is not None
        assert different.query(request(distro="another"), 5) == [0, "inspect"]
        different._last_used -= 180
        fresh = acquire("another", different)
        assert different.process.poll() is not None
        fresh.close()
        assert fresh.process.poll() is not None
    finally:
        first.close()
        other.close()


@pytest.mark.parametrize("failure", ["disconnect", "partial", "oversize", "wrong-id", "changed-pid", "refuse", "timeout"])
def test_faults_retire_the_pipe_and_cannot_return_stale_evidence(failure, monkeypatch):
    verifier = native_linux.WSLVerifier("fixture", peer(failure))
    try:
        if failure == "changed-pid":
            assert verifier.query(request(), 5) == [0, "inspect"]
        if failure == "oversize":
            monkeypatch.setattr(native_bwrap, "MAX_HEADER", 1024)
        expected = {"refuse": "fixture rejected", "timeout": "timed out"}.get(failure, "verification failed")
        with pytest.raises(ValueError, match=expected):
            verifier.query(request(), 0.3 if failure == "timeout" else 5)
        assert not verifier.close.alive and verifier.process.poll() is not None
    finally:
        verifier.close()


def test_both_sides_reject_non_verification_requests():
    verifier = native_linux.WSLVerifier("fixture", peer())
    try:
        for op in ("probe", "delegate-git", "run", "terminal", "ptc", "verify"):
            with pytest.raises(ValueError, match="verification request"):
                verifier.query(request(op), 5)
            with pytest.raises(ValueError, match="verification operation"):
                native_bwrap._serve_verification({"op": "verify", "id": "fixture", "request": request(op)})
        with pytest.raises(ValueError, match="verification request"):
            verifier.query(request(distro="other"), 5)
        assert verifier.query(request(), 5) == [0, "inspect"]
    finally:
        verifier.close()


def test_unexpected_workspace_or_git_evidence_is_rejected(monkeypatch):
    root = r"D:\project"
    policy = SimpleNamespace(distro="fixture", workspace=root, writable=(root,))
    monkeypatch.setattr(native_linux, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(native_linux, "request_for", lambda _: request())
    good = dict(identity="a" * 64, distro="fixture", workspace="/mnt/d/project", roots=[[root, "/mnt/d/project"]])
    controller = SimpleNamespace(query=Mock(return_value=good))
    assert native_linux.inspect_policy(policy, controller=controller) == good
    controller.query.assert_called_once_with(request(), ANY)
    for changed in (dict(distro="other"), dict(workspace="/tmp"), dict(roots=[]), dict(roots=[[root, "relative"]])):
        controller.query.return_value = {**good, **changed}
        with pytest.raises(ValueError, match="workspace evidence"):
            native_linux.inspect_policy(policy, controller=controller)
    for response in ([[], ["relative"]], [[], [root]], [[], [], []]):
        controller.query.return_value = response
        with pytest.raises(ValueError, match="Native Git"):
            native_linux._wsl_git_query(root, "fixture", "git", controller=controller)


def test_guest_rebuilds_evidence_for_every_request(monkeypatch):
    frames = [{"op": "verify", "id": token, "request": request()} for token in ("first", "second")]
    output = BytesIO()
    calls = []

    def inspect(req):
        calls.append(req)
        return ({"identity": len(calls)},)

    monkeypatch.setattr(native_bwrap, "layout", inspect)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(json.dumps(frames[1]).encode() + b"\n")))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=output))
    monkeypatch.setattr(select, "select", lambda *_: ([True], [], []))
    assert native_bwrap._serve_verification(frames[0]) == 0
    replies = [json.loads(raw) for raw in output.getvalue().splitlines()]
    assert [r["id"] for r in replies] == ["first", "second"]
    assert [r["result"]["identity"] for r in replies] == [1, 2]
    assert {r["pid"] for r in replies} == {os.getpid()}
