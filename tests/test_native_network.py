"""Exercise the Native read proxy with real clients and a fixture-only upstream."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sys
from pathlib import Path

import pytest

from agent.runtime import native_network, native_proxy
from agent.runtime.approval_time import TimedApprovalDecision
from agent.runtime.native_http import Reply
from agent.runtime.tools.grants import grant_space
from agent.runtime.tools.registry import approval_conversation_scope
from test_native_directory_access import command, registered
from test_native_wsl import windows_native as windows_fixture

windows_native = windows_fixture
SITE = "https://api.example.org"
ACCESS = {"origin": SITE}
CURL = 'curl -fsS --unix-socket "$ASTRA_PROXY_SOCKET" "$ASTRA_PROXY_URL/api/read"'
if sys.platform != "darwin":
    CURL = 'curl -fsS "$ASTRA_PROXY_URL/api/read"'
mac = pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt")
kernel = pytest.mark.skipif(sys.platform != "darwin" and not (
    sys.platform == "linux" and os.geteuid() != 0 and Path("/usr/bin/bwrap").is_file()
), reason="requires Seatbelt or unprivileged Linux bubblewrap")
PYTHON = """
import http.client, os, socket
from urllib.parse import urlsplit
url = urlsplit(os.environ["ASTRA_PROXY_URL"] + "/api/read")
client = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
if path := os.getenv("ASTRA_PROXY_SOCKET"):
    client.sock = socket.socket(socket.AF_UNIX)
    client.sock.connect(path)
client.request("GET", url.path)
r = client.getresponse()
print(r.status, r.read().decode())
"""
NODE = """node -e 'const http=require("http");
http.get(process.env.ASTRA_PROXY_URL+"/api/read",{socketPath:process.env.ASTRA_PROXY_SOCKET},
r=>r.pipe(process.stdout))'"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    work, control, state = (tmp_path.resolve() / name for name in ("demo project", "control", "state"))
    for path in (work, control, state):
        path.mkdir(mode=0o700)
    monkeypatch.setenv("ASTRA_HOME", str(state))
    for key in ("AGENT_SETTINGS_PATH", "AGENT_SESSION_DIR", "AGENT_FILESYSTEM_CONFIG", "ASTRA_APPROVAL_DB",
                "AGENT_MCP_CONFIG", "ASTRA_ENV_FILE"):
        monkeypatch.setenv(key, str(state / key))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return work, control


@pytest.fixture
def upstream(monkeypatch):
    requests = []

    async def respond(request, check):
        check()
        requests.append(request)
        return Reply(200, "text/plain", b"from-public-fixture")

    monkeypatch.setattr(native_proxy, "exchange_public", respond)
    return requests


async def execute(registry, source=CURL, *, python=False, task="job", access=ACCESS, **options):
    args = {"code" if python else "command": source, **options}
    if access is not None:
        args["network_access"] = access
    return await registry.execute("execute_python" if python else "execute_shell", args, task_id=task)


@kernel
@pytest.mark.parametrize("client", ["curl", "python", "node"])
def test_real_client(project, upstream, client):
    if client != "python" and not shutil.which(client):
        pytest.skip("Requires the selected client")
    async def ask(card):
        assert card["kind"] == "native_network" and card["human_only"]
        assert card["choices"] == ["once", "task", "session", "deny"]
        return "once"

    async def scenario():
        registry, router = registered(*project, ask)
        try:
            result = await execute(registry, {"curl": CURL, "python": PYTHON, "node": NODE}[client],
                                   python=client == "python")
            assert "from-public-fixture" in result["output"] and not result["error"], result["error"] or result
            assert [request.url for request in upstream] == [SITE + "/api/read"]
            assert result["network_access"] == {"origin": SITE, "requests": 1}
            assert result["_outside_content"]
            assert "no active" in command(router, registry, "/sandbox network")[0].lower()
        finally:
            await router.close()

    asyncio.run(scenario())


async def once(card):
    return "once"


@pytest.mark.parametrize("origin", ["", "http://api.example.org", "https://127.0.0.1",
                                    "https://svc.local", "https://a.internal", "https://a.lan",
                                    "https://x@y.example.org", SITE + ":8080", SITE + "/data",
                                    SITE + "/?admin=yes", SITE + "//", "https://*.example.org"])
def test_authority_is_one_exact_public_origin(origin):
    with pytest.raises(ValueError):
        native_network.origin_of(origin)


@kernel
@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_only_human_decisions_open_the_network(project, upstream, tier):
    votes = []

    async def ask(card):
        assert card["human_only"] and not card["yolo_bypass_allowed"] and card["target"] == SITE
        votes.append(card)
        return TimedApprovalDecision("once", source="auto_model") if len(votes) == 1 else "deny"

    async def scenario():
        registry, router = registered(*project, ask)
        registry.approval_tier = tier
        registry.policy.allowed_tools.add("execute_shell")
        try:
            assert (await execute(registry))["code"] == "approval_denied"
            assert (await execute(registry))["code"] == "approval_denied"
            assert not upstream and len(votes) == 2
            assert not registry.grants.network.entries
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_invalid_combinations_and_domain_deny_never_prompt_or_send(project, upstream):
    cards = []

    async def ask(card):
        cards.append(card)
        return "deny"

    async def scenario():
        registry, router = registered(*project, ask)
        try:
            for options in ({"unsandboxed": True}, {"background": True}, {"foreground_yield_ms": 10},
                            {"directory_access": {"mode": "read", "path": str(project[0].parent)}},
                            {"access": {"origin": SITE, "always": True}}, {"access": {"origin": "https://localhost"}},
                            {"access": {"origin": SITE + "/users"}}):
                assert (await execute(registry, **options))["error"]
            Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(json.dumps({"approval_deny_rules": [
                {"id": "deny", "kind": "domain", "pattern": "example.org"},
            ]}))
            assert (await execute(registry))["code"] == "policy_denied"
            router.switch("off")
            assert (await execute(registry))["error"]
            assert not upstream and not cards
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("scope", ["once", "task", "session"])
def test_network_grants_do_not_expand_scope_or_change_ordinary_calls(project, upstream, scope):
    votes = []

    async def ask(card):
        votes.append(card)
        return scope if len(votes) == 1 else "deny"

    async def scenario():
        registry, router = registered(*project, ask)
        registry.approval_tier = "auto"
        approval_conversation_scope.set(("main", "branch-A"))
        try:
            first = await execute(registry)
            assert not first["error"], first
            assert len(upstream) == 1
            second = await execute(registry, PYTHON, python=True)
            assert bool(second["error"]) == (scope == "once"), second
            assert len(votes) == (2 if scope == "once" else 1)
            assert "absent" in (await execute(registry, 'echo "${ASTRA_PROXY_URL:-absent}"', access=None))["output"]
            assert (await execute(registry, access={"origin": SITE + ":8443"}))["error"]
            assert (await execute(registry, access={"origin": "https://sub.api.example.org"}))["error"]
            with grant_space("channel"):
                assert (await execute(registry))["error"]
            token = approval_conversation_scope.set(("main", "branch-B"))
            try:
                assert (await execute(registry))["error"]
            finally:
                approval_conversation_scope.reset(token)
            assert bool((await execute(registry, task="another"))["error"]) == (scope != "session")
            registry.grants.end_task("job")
            assert bool((await execute(registry))["error"]) == (scope != "session")
            if scope == "session":
                assert SITE in command(router, registry, "/sandbox network")[0]
            registry.grants.end_session()
            assert (await execute(registry))["error"] and not registry.grants.network.entries
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("change", ["revoke", "session", "backend", "tier", "deadline", "rule"])
def test_pending_approval_loses_authority(project, upstream, change, monkeypatch):
    async def ask(card):
        if change == "revoke":
            assert "revoked" in command(router, registry, "/sandbox revoke-network " + SITE)[0]
        elif change == "session":
            registry.hooks.dispatch_session_end("current", "reset")
        elif change == "backend":
            router.switch("off")
            router.switch("native")
        elif change == "tier":
            registry.approval_tier = "manual"
        elif change == "deadline":
            monkeypatch.setattr(native_network, "continuous_now", lambda: float("inf"))
        else:
            Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(json.dumps({"approval_deny_rules": [
                {"id": "now", "kind": "domain", "pattern": "example.org"},
            ]}))
        return "session"

    registry, router = registered(*project, ask)

    async def scenario():
        try:
            result = await execute(registry)
            assert result.get("code") in {"approval_expired", "policy_denied"}, result
            assert not upstream and not registry.grants.network.entries
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("change", ["revoke", "tier", "task", "expire", "session", "domain"])
def test_running_program_cannot_send_after_revocation(project, upstream, change, monkeypatch):
    work, _ = project
    source = PYTHON + """
import time
from pathlib import Path
Path('first').touch()
for _ in range(150):
    if Path('continue').exists(): break
    time.sleep(.04)
""" + PYTHON
    clock = [100.]
    monkeypatch.setattr(native_network, "continuous_now", lambda: clock[0])

    async def ask(card):
        return "task" if change == "task" else "session"

    async def scenario():
        registry, router = registered(*project, ask)
        try:
            job = asyncio.create_task(execute(registry, source, python=True))
            for _ in range(200):
                if job.done() or (work / "first").exists():
                    break
                await asyncio.sleep(.04)
            assert (work / "first").exists(), job.result() if job.done() else "timeout"
            assert len(upstream) == 1
            assert SITE in command(router, registry, "/sandbox network")[0]
            if change == "revoke":
                output, error = command(router, registry, "/sandbox revoke-network " + SITE + ":443/")
                assert not error and "revoked" in output
            elif change == "tier":
                registry.approval_tier = "manual"
            elif change == "session":
                registry.hooks.dispatch_session_end("current", "reset")
            elif change == "task":
                registry.grants.end_task("job")
            elif change == "expire":
                clock[0] += native_network.TTL
            else:
                Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(json.dumps({"approval_deny_rules": [
                    {"id": "now", "kind": "domain", "pattern": "example.org"},
                ]}))
            (work / "continue").touch()
            result = await asyncio.wait_for(job, 12)
            assert "200 from-public-fixture" in result["output"] and "403" in result["output"], result
            assert len(upstream) == 1
        finally:
            (work / "continue").touch()
            await router.close()

    asyncio.run(scenario())


@kernel
def test_real_kernel_denies_host_tcp_and_other_unix_sockets(project, upstream):
    with socket.socket() as listener, socket.socket(socket.AF_UNIX) as unrelated:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        # Outside the sandbox's own loopback, even when an HTTP grant exists.
        import tempfile
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            path = str(Path(folder).resolve() / "other.sock")
            unrelated.bind(path)
            unrelated.listen()
            source = f"""
import socket
for family, target in [(socket.AF_INET, ('127.0.0.1', {port})), (socket.AF_UNIX, {path!r})]:
    try:
        with socket.socket(family) as s:
            s.settimeout(1)
            s.connect(target)
    except OSError:
        print('blocked')
""" + PYTHON

            async def scenario():
                registry, router = registered(*project, once)
                try:
                    result = await execute(registry, source, python=True)
                    assert result["output"].count("blocked") == 2 and "200 from-public-fixture" in result["output"], result
                    import select
                    assert not select.select([listener, unrelated], [], [], 0)[0]
                    assert len(upstream) == 1
                finally:
                    await router.close()

            asyncio.run(scenario())


def test_windows_wsl_proxy_uses_the_isolated_guest(windows_native, upstream):
    root, bind = windows_native
    with bind(root) as (_, registry):
        registry.set_approval_handler(once)
        result = asyncio.run(execute(registry, PYTHON, python=True))
        assert "200 from-public-fixture" in result["output"], result
        assert [r.url for r in upstream] == [SITE + "/api/read"]


@kernel
def test_real_clients_reject_custom_authorities_mutations_and_secrets(project, upstream):
    code = PYTHON.split('client.request')[0] + """
def request(method, target, headers=None):
    c = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
    if path:
        c.sock = socket.socket(socket.AF_UNIX)
        c.sock.connect(path)
    c.request(method, target, headers=headers or {})
    r = c.getresponse()
    print(r.status)
    r.read()
    c.close()

client.close()
for method in ('POST', 'PUT', 'DELETE', 'PATCH', 'CONNECT'):
    request(method, url.path)
for target in ('https://other.example.org/unapproved','//other.example.org/', url.path+'/../data',
               url.path+'?token=secret',url.path+'?key=private',url.path+'/%2e'):
    request('GET', target)
for headers in ({'Host':'other.example.org'},{'Authorization':'Bearer abc'},{'Cookie':'x=y'},
                {'Origin':'https://untrusted.example.org'},{'Upgrade':'websocket'}):
    request('GET', url.path, headers)
request('GET', url.path+'?page=2', {'X-Local':'private'})
"""

    async def scenario():
        registry, router = registered(*project, once)
        try:
            result = await execute(registry, code, python=True)
            assert result["output"].split() == ["403"] * 16 + ["200"], result
            assert [r.url for r in upstream] == [SITE + "/api/read?page=2"]
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_proxy_limits_reads_per_launch_and_accepts_head(project, monkeypatch):
    calls = []

    async def respond(request, check):
        check()
        calls.append(request.method)
        return Reply(200, "text/plain", b"")

    monkeypatch.setattr(native_proxy, "exchange_public", respond)
    source = "for _ in range(34):\n" + "\n".join(
        "    " + line for line in PYTHON.replace('"GET"', '"HEAD"').splitlines()
    )

    async def scenario():
        registry, router = registered(*project, once)
        try:
            result = await execute(registry, source, python=True)
            assert result["output"].split() == ["200"] * 32 + ["403", "403"], result
            assert calls == ["HEAD"] * 32
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_private_content_is_blocked_before_outbound_request(project, upstream):
    value = "trial-private-0123456789a"
    work, _ = project
    (work / "input").write_text(value)

    async def scenario():
        registry, router = registered(*project, once)
        registry.approval_tier = "auto"
        approval_conversation_scope.set(("project", "A"))
        try:
            loaded = await registry.execute("read_file", {"path": "input"})
            assert value in loaded["output"], loaded
            source = PYTHON.replace('"/api/read"', '"/" + open("input").read()')
            result = await execute(registry, source, python=True)
            assert "403" in result["output"] and not upstream, result
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_fresh_domain_guard_cannot_downgrade_human_only_execution(project, upstream):
    async def ask(card):
        assert "U+202E" in card["guard_summary"] and SITE in card["guard_summary"]
        assert card["choices"] == ["once", "deny"]
        return "session"

    async def scenario():
        registry, router = registered(*project, ask)
        try:
            result = await execute(registry, CURL + " # \u202e")
            assert result["error"] and not registry.grants.network.entries
            assert not upstream
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_revoke_after_dns_stops_the_pending_transmission(project, monkeypatch):
    waiting, resume = asyncio.Event(), asyncio.Event()
    sent = []

    async def respond(request, check):
        check()
        waiting.set()
        await resume.wait()
        check()
        sent.append(request)
        return Reply(200, "text/plain", b"wrong")

    monkeypatch.setattr(native_proxy, "exchange_public", respond)

    async def scenario():
        registry, router = registered(*project, once)
        try:
            job = asyncio.create_task(execute(registry, PYTHON, python=True))
            await asyncio.wait_for(waiting.wait(), 10)
            assert "revoked" in command(router, registry, "/sandbox revoke-network " + SITE)[0]
            resume.set()
            result = await job
            assert "403" in result["output"] and not sent, result
        finally:
            resume.set()
            await router.close()

    asyncio.run(scenario())


@kernel
def test_parallel_ordinary_command_never_receives_the_granted_channel(project, upstream):
    work, _ = project
    source = """
import os, time
from pathlib import Path
Path('gate').write_text(os.getenv('ASTRA_PROXY_SOCKET', '') + '|' + os.environ['ASTRA_PROXY_URL'])
for _ in range(150):
    if Path('resume').exists(): break
    time.sleep(.04)
""" + PYTHON
    probe = """
import os, socket
from pathlib import Path
from urllib.parse import urlsplit
path, url = Path("gate").read_text().split("|")
assert not any(k.startswith("ASTRA_PROXY_") for k in os.environ)
try:
    if path:
        sock = socket.socket(socket.AF_UNIX)
        sock.connect(path)
    else:
        socket.create_connection(("127.0.0.1",urlsplit(url).port),1)
except OSError:
    print("blocked")
"""

    async def scenario():
        registry, router = registered(*project, once)
        try:
            job = asyncio.create_task(execute(registry, source, python=True))
            for _ in range(150):
                if (work / "gate").exists():
                    break
                await asyncio.sleep(.04)
            path = (work / "gate").read_text().split("|")[0]
            result = await execute(registry, probe, python=True, access=None, foreground_yield_ms=0)
            assert "blocked" in result["output"] and not upstream, result
            (work / "resume").touch()
            assert "from-public-fixture" in (await job)["output"]
            assert len(upstream) == 1 and (not path or not Path(path).exists())
        finally:
            (work / "resume").touch()
            await router.close()

    asyncio.run(scenario())


@mac
@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_desktop_requires_a_human_session_grant_and_revoke_takes_effect(tmp_path, tier):
    from test_auto_review import _call, _send
    from test_auto_trial import _trial
    from test_native_directory_review import native

    steps = {name: [_call("execute_shell", id=name, command='test -n "$ASTRA_PROXY_URL"', network_access=ACCESS)]
             for name in ("first", "second", "last")}
    with _trial(tmp_path, tier=tier, no_card=True, policy="permissive", turns=steps) as run:
        native(run)

        def control(text):
            _send(run.proc, type="command", cmd=text)
            result = run.wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "sandbox")
            assert not result.get("error"), result
            run.wait(lambda e: e.get("type") == "done")
            return result["output"]

        run.start("first")
        card = run.card_or_result("first")
        assert card["kind"] == "native_network" and card["human_only"] and "session" in card["choices"], card
        assert SITE in card["approval_summary"] and "外发" in card["approval_effect"]
        run.vote(card, "session")
        assert not run.result("first")["error"]
        run.wait(lambda e: e.get("type") == "done")
        assert SITE in control("/sandbox network")
        run.start("second")
        result = run.card_or_result("second")
        assert result["type"] == "trial_result" and not result["error"], result
        run.wait(lambda e: e.get("type") == "done")
        assert "revoked" in control("/sandbox revoke-network " + SITE)
        assert SITE not in control("/sandbox network")
        run.start("last")
        card = run.card_or_result("last")
        assert card["kind"] == "native_network"
        run.vote(card, "deny")
        assert run.result("last")["error"] and run.executions() == ["first", "second"]
        assert not run.server.posts


@kernel
def test_changing_input_during_prompt_cannot_leave_a_grant(project, upstream):
    spec = {"origin": SITE}

    async def change(card):
        spec["origin"] = "https://other.example.org"
        return "session"

    async def scenario():
        registry, router = registered(*project, change)
        try:
            result = await execute(registry, access=spec)
            assert result.get("code") == "approval_expired", result
            assert not upstream and not registry.grants.network.entries
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_cancellation_closes_the_broker_and_reaps_the_program(project, monkeypatch):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def hold(request, check):
        check()
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(native_proxy, "exchange_public", hold)

    async def scenario():
        registry, router = registered(*project, once)
        try:
            task = asyncio.create_task(execute(registry, PYTHON, python=True))
            await asyncio.wait_for(started.wait(), 10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 12)
            await asyncio.wait_for(stopped.wait(), 2)
            assert not registry.grants.network.entries
            ordinary = await execute(registry, 'echo "${ASTRA_PROXY_URL:-absent}"', access=None, foreground_yield_ms=0)
            assert "absent" in ordinary["output"]
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_existing_public_api_deny_is_not_bypassed_by_the_read_proxy(project, upstream):
    async def scenario():
        registry, router = registered(*project, once)
        try:
            Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(json.dumps({"approval_deny_rules": [
                {"id": "public", "kind": "tool", "pattern": "native_public_http"},
            ]}))
            assert (await execute(registry))["code"] == "policy_denied"
            assert not upstream
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_frozen_conversation_does_not_gain_network_arguments(project, upstream):
    import copy
    from agent.runtime.react import ReActAgent

    cards = []

    async def deny(card):
        cards.append(card)
        return "deny"

    registry, router = registered(*project, deny)
    try:
        agent = ReActAgent("fixture", object(), registry, system_prompt="test")
        agent.context.guidance_snapshot = {"version": 1}
        agent._sandbox = router
        agent._available_tool_schemas("", set(), {}, set())
        frozen = agent.context.guidance_snapshot["tools"]["schemas"]
        for schema in frozen:
            if schema["function"]["name"] in {"execute_shell", "execute_python"}:
                schema["function"]["parameters"]["properties"].pop("network_access")
        original = copy.deepcopy(frozen)
        call = {"id": "s", "name": "execute_shell", "arguments": json.dumps({"command": CURL, "network_access": ACCESS})}
        rejected = asyncio.run(agent._execute_tool_call(call))
        assert rejected["code"] == "invalid_arguments" and not cards
        assert agent._available_tool_schemas("", set(), {}, set()) == original
        fresh = ReActAgent("fixture", object(), registry, system_prompt="test")
        fresh.context.guidance_snapshot = {"version": 1}
        fresh._sandbox = router
        fresh._available_tool_schemas("", set(), {}, set())
        assert asyncio.run(fresh._execute_tool_call(call))["code"] == "approval_denied"
        assert len(cards) == 1 and not upstream
    finally:
        asyncio.run(router.close())


def test_chat_never_accepts_a_truncated_or_nonprivate_network_prompt():
    from agent.channels.approvals import _chat_offer
    card = {"kind": "native_network", "choices": ["once", "task", "session", "deny"],
            "approval_summary": "GET " + SITE + " via script.py", "approval_boundary": "30 minutes"}
    full, allowed = _chat_offer(card, 60, private=True, limit=4000)
    assert allowed and SITE in full and "script.py" in full and "30 minutes" in full
    for limit, private in [(40, True), (4000, False)]:
        prompt, allowed = _chat_offer(card, 60, private=private, limit=limit)
        assert not allowed and "script.py" not in prompt


@pytest.mark.skipif(sys.platform != "linux", reason="verify WSL's guest guard under Linux bubblewrap")
def test_wsl_guard_and_private_relay_compose_inside_linux_namespace(project, upstream, monkeypatch):
    from agent.runtime import host_execution, mount_guest
    from agent.runtime.mounted_execution import guest_request
    from agent.sandbox import native_linux
    from agent.sandbox.capabilities import NativeWorkspaceMount

    if os.geteuid() == 0 or not Path("/usr/bin/bwrap").is_file():
        pytest.skip("Requires unprivileged bubblewrap")
    real = native_linux.run
    guarded = []

    async def with_guest(executor, policy, kind, source, on_output, **options):
        root = policy.workspace
        context = host_execution.HostContext(
            root, root, "bash", mount=NativeWorkspaceMount(root, root), native_policy=policy.digest,
            native_platform="wsl2-bwrap", private_reads=policy.private,
        )
        plan = host_execution.inspect_host(kind, source, context, None)
        options["guard"] = {"worker": Path(mount_guest.__file__).read_text(), "checks": guest_request(plan)}
        guarded.append(kind)
        return await real(executor, policy, kind, source, on_output, **options)

    monkeypatch.setattr(native_linux, "run", with_guest)

    async def scenario():
        registry, router = registered(*project, once)
        try:
            for python, source in [(True, PYTHON), (False, CURL)]:
                result = await execute(registry, source, python=python)
                assert "from-public-fixture" in result["output"], result
            assert guarded == ["python", "shell"] and len(upstream) == 2
        finally:
            await router.close()

    asyncio.run(scenario())
