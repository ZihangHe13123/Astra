"""One-shot public HTTPS with fixture DNS, captured wire bytes and a separate real TLS test."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys

import pytest

from agent.runtime import native_public_http as public, public_fetch
from agent.runtime.approval_time import TimedApprovalDecision
from agent.runtime.tools.disclosure import search
from agent.runtime.tools.registry import approval_conversation_scope
from test_native_directory_access import registered
from test_native_local_development import project as project_fixture

project = project_fixture
kernel = pytest.mark.skipif(sys.platform != "darwin", reason="real macOS Native policy")
TOOL = "native_public_http"
HOST = "api.example.org"
URL = f"https://{HOST}/v1/items"
ADDRESS = "93.184.216.34"
OK = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nSet-Cookie: sid=private\r\nContent-Length: 2\r\n\r\n{}"


@pytest.mark.parametrize("url", [
    "http://api.example.org/data", "file:///etc/hosts", "https://localhost/",
    "https://a.local/", "https://a.internal/", "https://a.localhost/", "https://a.lan/",
    "https://192.168.1.1/", "https://[::1]/", f"https://{ADDRESS}/", "https://2130706433/",
    "https://0x7f.0.0.1/", "https://user:pwd@api.example.org/", "https://a.example.org@localhost/",
    "https://api.example.org:22/", "https://api.example.org:0443/", "https://api.example.org./",
    "https://api.example.org\\@private/", "https://a..org/", "https://xn--foo.org/",
    URL + "/../admin", URL + "/%2e%2e/admin", URL + "?key=abc", URL + "?api_token=abc",
    URL + "?signature=abc", URL + "#fragment", URL + "\r\nX: injected", URL + "//a", URL + "a" * 513,
])
def test_invalid_or_sensitive_public_addresses(url):
    with pytest.raises(ValueError):
        public.PublicRequest.prepare(url)


@pytest.mark.parametrize("args", [
    {"method": "CONNECT"}, {"method": "GET", "body": {}}, {"method": "DELETE", "body": {}},
    {"method": "POST", "body": {"nested": [{"authorization": "data"}]}},
    {"method": "PATCH", "body": {"password": "x"}}, {"method": "POST", "body": {"key": "abcd"}},
    {"method": "POST", "body": {"notes": "x\u202ey"}}, {"method": "POST", "body": {"notes": "汉" * 350}},
])
def test_public_body_must_be_small_and_visible(args):
    with pytest.raises(ValueError):
        public.PublicRequest.prepare(URL, **args)


class Wire:
    """The OS transport alone is replaced. Keep the production resolver and HTTP codec."""

    def __init__(self):
        self.answers = [ADDRESS]
        self.dns = []
        self.connects = []
        self.requests = []
        self.reply = OK
        self.peer = None
        self.connected = lambda: None

    def lookup(self, host, port, **kwargs):
        assert host == HOST
        self.dns.append((host, port))
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                for ip in self.answers]

    async def connect(self, address, port, *, family, flags, ssl, server_hostname):
        assert flags == socket.AI_NUMERICHOST and isinstance(ssl, public_fetch.PageTLSContext)
        assert ssl.check_hostname and ssl.verify_mode and ssl.hostname == server_hostname == HOST
        assert family == (socket.AF_INET6 if ":" in address else socket.AF_INET)
        self.connects.append((address, port))
        self.connected()
        reader = asyncio.StreamReader()
        reader.feed_data(self.reply)
        reader.feed_eof()
        data = bytearray()

        class Writer:
            def get_extra_info(_, name):
                assert name == "peername"
                return self.peer or (address, port)

            def write(_, chunk):
                data.extend(chunk)

            async def drain(_):
                pass

            def close(_):
                if data:
                    self.requests.append(bytes(data))

        return reader, Writer()


@pytest.fixture
def wire(monkeypatch):
    transport = Wire()
    monkeypatch.setattr(socket, "getaddrinfo", transport.lookup)
    monkeypatch.setattr(asyncio, "open_connection", transport.connect)
    monkeypatch.setenv("HTTPS_PROXY", "http://should-not-be-used.invalid")
    return transport


async def once(card):
    assert card["choices"] == ["once", "deny"] and not card["yolo_bypass_allowed"]
    return "once"


async def call(registry, url=URL, **args):
    return await registry.execute(TOOL, {"url": url, **args})


@kernel
@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_no_dns_until_a_fresh_approval_and_no_ambient_privilege(project, wire, tier):
    cards = []

    async def ask(card):
        cards.append(card)
        assert not wire.dns and not wire.connects
        assert card["kind"] == "native_public_read" and card["target"] == URL
        await once(card)
        return "deny" if len(cards) == 1 else "once"

    async def scenario():
        registry, router = registered(*project, ask)
        registry.approval_tier = tier
        registry.disclosure = "deferred"
        try:
            assert TOOL not in registry.core_names()
            assert [t.name for t in search(registry.deferred_tools(), query="公网接口")] == [TOOL]
            assert (await call(registry))["code"] == "approval_denied"
            assert not wire.dns
            result = await call(registry)
            assert not result["error"] and result["_outside_content"], result
            assert json.loads(result["output"]) == {"status": 200, "content_type": "application/json", "body": "{}"}
            assert len(cards) == 2 and wire.dns == [(HOST, 443)] and wire.connects == [(ADDRESS, 443)]
            assert wire.requests == [
                b"GET /v1/items HTTP/1.1\r\nHost: api.example.org\r\nConnection: close\r\n"
                b"Accept-Encoding: identity\r\nUser-Agent: Astra-Native\r\n\r\n"
            ]
            assert not registry.grants.sessions and not registry.grants.tasks
            router.switch("off")
            assert (await call(registry))["code"] == "sandbox_denied"
            assert len(cards) == 2 and len(wire.dns) == 1
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
def test_explicit_port_query_and_writes_are_one_human_decision(project, wire, method):
    url = "https://api.example.org:8443/items?q=foo&page=1"
    payload = {"body": {"value": "测试"}} if method in ("POST", "PUT", "PATCH") else {}
    cards = []

    async def ask(card):
        assert card["human_only"] and card["arguments"] == {}
        assert f"{method} {url}" in card["guard_summary"]
        if payload:
            assert '"value":"测试"' in card["guard_summary"]
        cards.append(card)
        return TimedApprovalDecision("once", source="auto_model") if len(cards) == 1 else await once(card)

    async def scenario():
        registry, router = registered(*project, ask)
        registry.approval_tier = "auto"
        try:
            args = dict(method=method, **payload)
            assert (await call(registry, url, **args))["code"] == "approval_denied"
            assert not wire.dns
            assert not (await call(registry, url, **args))["error"]
            assert len(cards) == 2 and wire.connects == [(ADDRESS, 8443)]
            head, data = wire.requests[0].split(b"\r\n\r\n")
            assert head.startswith(f"{method} /items?q=foo&page=1 HTTP/1.1\r\nHost: {HOST}:8443\r\n".encode())
            assert not any(header in head.lower() for header in [b"proxy-", b"authorization", b"cookie", b"referer"])
            assert json.loads(data) == payload["body"] if payload else not data
            safe = registry.persistence_safe_args(registry.get(TOOL), {"url": url, **args})
            assert url not in str(safe) and "测试" not in str(safe)
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("change", [
    "tier", "sandbox", "domain", "tool", "body", "expiry", "peer", "policy_after_tls", "ip_after_tls", "session",
])
def test_revoked_or_mismatched_request_sends_no_http(project, wire, change, monkeypatch):
    settings = Path(os.environ["AGENT_SETTINGS_PATH"])
    args = {"url": URL}
    if change == "body":
        args.update(method="POST", body={"values": [1]})

    def block():
        pattern = TOOL if change == "tool" else ADDRESS if change == "ip_after_tls" else "example.org"
        kind = "tool" if change == "tool" else "domain"
        settings.write_text(json.dumps({"approval_deny_rules": [{"id": "blocked", "kind": kind, "pattern": pattern}]}))

    async def ask(card):
        if change == "tier":
            registry.approval_tier = "manual"
        elif change == "sandbox":
            router.switch("off")
            router.switch("native")
        elif change in ("domain", "tool"):
            block()
        elif change == "body":
            args["body"]["values"].append(2)
        elif change == "session":
            registry.hooks.dispatch_session_end("fixture", "reset")
        elif change == "expiry":
            from agent.runtime.tools import local_development
            ticks = iter([10.0, 100.0])
            monkeypatch.setattr(local_development, "continuous_now", lambda: next(ticks, 100.0))
        elif change == "peer":
            wire.peer = ("127.0.0.1", 443)
        else:
            wire.connected = block
        return "once"

    registry, router = registered(*project, ask)

    async def scenario():
        try:
            result = await registry.execute(TOOL, args)
            assert result["error"] and not wire.requests, result
            if change in ("domain", "tool", "tier", "sandbox", "expiry", "body", "session"):
                assert not wire.dns
            if change in ("peer", "policy_after_tls", "ip_after_tls"):
                assert wire.connects == [(ADDRESS, 443)]
            if change in ("domain", "tool", "policy_after_tls", "ip_after_tls"):
                assert result["code"] == "policy_denied"
            if change == "peer":
                assert result["code"] == "public_target_denied"
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_invalid_requests_and_installation_rules_never_reach_the_card(project, wire):
    cards = []

    async def ask(card):
        cards.append(card)
        return "deny"

    async def scenario():
        registry, router = registered(*project, ask)
        try:
            for args in ({"headers": {"Authorization": "unsafe"}}, {"body": {}}, {"method": "CONNECT"},
                         {"url": "https://localhost/"}, {"url": URL + "?token=something"}):
                assert (await call(registry, **args))["error"]
            Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(json.dumps({"approval_deny_rules": [
                {"id": "deny", "kind": "domain", "pattern": "example.org"},
            ]}))
            assert (await call(registry))["code"] == "policy_denied"
            assert not cards and not wire.dns and not wire.requests
        finally:
            await router.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.1.2.3", "169.254.169.254", "100.64.1.1", "192.168.1.1", "::1", "fc00::1", "fe80::1",
    "224.0.0.1", "::ffff:127.0.0.1", "2002:7f00:1::", "64:ff9b::7f00:1",
])
def test_never_use_private_or_mixed_answers_even_with_a_browser_grant(wire, ip):
    async def scenario():
        public_fetch.private_url_origins.set(frozenset({"https://" + HOST}))
        for answers in ([ip], [ADDRESS, ip]):
            wire.answers = answers
            with pytest.raises(ValueError):
                await public.exchange_public(public.PublicRequest.prepare(URL), lambda: None)
        assert not wire.connects

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("reply", [
    b"", b"HTTP/1.1 302 Found\r\nLocation: https://elsewhere.example.org/\r\nContent-Length: 0\r\n\r\n",
    OK.replace(b"Content-Length", b"Content-Encoding: gzip\r\nContent-Length"),
    OK.replace(b"application/json", b"image/jpeg"),
    OK.replace(b"2\r\n\r\n{}", b"1048577\r\n\r\n") + b"x" * 1048577,
], ids=["disconnect", "redirect", "compressed", "binary", "oversize"])
def test_no_redirect_or_replay_after_a_write_with_unusable_reply(project, wire, reply):
    wire.reply = reply

    async def scenario():
        registry, router = registered(*project, once)
        try:
            result = await call(registry, method="POST", body={"x": 2})
            assert result.get("outcome_unknown") and not result["retryable"], result
            assert "do not replay" in result["error"]
            assert len(wire.requests) == len(wire.connects) == len(wire.dns) == 1
        finally:
            await router.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("suffix", ["/child", ".json", "?key=data", "#page", ":8443", "@elsewhere.org", "%20"])
def test_auto_does_not_take_a_url_prefix(suffix):
    request = public.PublicRequest.prepare(URL)
    assert request.named_in(f"读取「{URL}」。")
    assert not request.named_in("read " + URL + suffix)
    assert not request.named_in("read https://other.example.org/?target=" + URL)


@kernel
def test_each_call_resolves_afresh_and_rejects_unsafe_responses(project, wire):
    votes = []

    async def ask(card):
        votes.append(card["target"])
        return await once(card)

    async def scenario():
        registry, router = registered(*project, ask)
        try:
            url = f"https://{HOST}/repos/example/project/releases/latest"
            wire.answers = ["2606:4700:4700::1111"]
            assert not (await call(registry, url))["error"]
            wire.answers = [ADDRESS, "127.0.0.1"]
            assert (await call(registry, url))["code"] == "public_target_denied"
            wire.answers = [ADDRESS]
            wire.reply = b"HTTP/1.1 307 Redirect\r\nLocation: https://other.example.org/\r\nContent-Length: 0\r\n\r\n"
            result = await call(registry, url)
            assert result["code"] == "public_response_rejected" and "307" in result["error"]
            assert votes == [url] * 3 and wire.dns == [(HOST, 443)] * 3
            assert wire.connects == [("2606:4700:4700::1111", 443), (ADDRESS, 443)]
            assert len(wire.requests) == 2
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_private_worker_result_while_connecting_cancels_auto_before_send(project, wire):
    secret = "a4c4663cc51a40e199928788"
    work, _ = project
    (work / "input.txt").write_text("a local read")
    votes = []

    async def ask(card):
        votes.append(card["kind"])
        return TimedApprovalDecision("once", source="auto_model")

    async def scenario():
        registry, router = registered(*project, ask)
        registry.approval_tier = "auto"
        approval_conversation_scope.set(("session", "branch-A"))
        try:
            assert not (await registry.execute("read_file", {"path": "input.txt"}))["error"]
            deliver = registry.worker_result_sink()
            wire.connected = lambda: deliver(secret)
            result = await call(registry, "https://api.example.org/" + secret)
            assert "native_public_read" in votes and wire.connects == [(ADDRESS, 443)]
            assert not wire.requests and result.get("code") == "approval_expired", result
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_concurrent_decisions_cannot_transfer_or_outlive_the_grant(project, wire):
    async def scenario():
        waiting, resume = asyncio.Event(), asyncio.Event()

        async def ask(card):
            if card["target"] == URL:
                waiting.set()
                await resume.wait()
                return "once"
            return "deny"

        registry, router = registered(*project, ask)
        try:
            task = asyncio.create_task(call(registry))
            await asyncio.wait_for(waiting.wait(), 8)
            assert (await call(registry, URL + "/other"))["code"] == "approval_denied"
            assert not wire.dns
            resume.set()
            assert not (await task)["error"]
            registry.set_approval_handler(None)
            assert (await call(registry))["error"]
            assert len(wire.requests) == 1
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_deferred_request_keeps_the_catalog_and_redacts_write_arguments(project, wire, monkeypatch):
    from test_tool_disclosure import ScriptedLLM, agent_with, calls, names, reply

    monkeypatch.setenv("ASTRA_TOOL_DISCLOSURE", "deferred")
    cards = []

    async def ask(card):
        cards.append(card)
        return await once(card)

    registry, router = registered(*project, ask)
    args = {"url": URL + "?scope=fixture", "method": "POST", "body": {"label": "review-only-value"}}
    llm = ScriptedLLM([
        calls(("find", "tool_search", {"family": "public_api"})),
        calls(("send", "call_tool", {"name": TOOL, "arguments": args})),
    ])
    try:
        agent = agent_with(registry, llm)
        events = reply(agent)
        assert len(cards) == 1 and cards[0]["tool_name"] == TOOL
        assert "review-only-value" in cards[0]["guard_summary"]
        assert len(wire.requests) == 1 and b"review-only-value" in wire.requests[0]
        result = next(e for e in events if e["type"] == "tool_result" and e["id"] == "send")
        assert result["name"] == TOOL and not result["error"], result
        first = llm.calls[0][1]
        assert TOOL not in names(first) and all(tools == first for _, tools in llm.calls)
        history = json.dumps(agent.context.messages, ensure_ascii=False)
        assert "review-only-value" not in history and "scope=fixture" not in history
    finally:
        asyncio.run(router.close())


@kernel
def test_classic_prompt_preserves_json_escapes_and_rejection_precedes_dns(project, wire, monkeypatch):
    import pty
    import select
    from agent.cli.main import _classic_guard_handler

    async def scenario():
        registry, router = registered(*project, None)
        registry.interactive_guard_handler = _classic_guard_handler()
        master, slave = pty.openpty()
        try:
            with (os.fdopen(master, "r+b", buffering=0) as tty, os.fdopen(slave) as stdin,
                  os.fdopen(os.dup(slave), "w", buffering=1) as stdout, monkeypatch.context() as terminal):
                terminal.setattr(sys, "stdin", stdin)
                terminal.setattr(sys, "stdout", stdout)

                def prompt():
                    data = b""
                    while b"deny" not in data:
                        assert select.select([master], [], [], 10)[0]
                        data += os.read(master, 4096)
                    return data.decode().splitlines()

                task = asyncio.create_task(call(registry, method="POST", body={"label": "one\ntwo"}))
                lines = await asyncio.to_thread(prompt)
                assert f"POST {URL}" in lines and r'JSON {"label":"one\ntwo"}' in lines
                tty.write(b"deny\n")
                assert (await asyncio.wait_for(task, 10))["code"] == "approval_denied"
                assert not wire.dns and not wire.connects
        finally:
            await router.close()

    asyncio.run(scenario())


@pytest.fixture
def desktop(monkeypatch):
    import test_auto_trial

    # Use the real approval protocol and fake reviewer. No external network in the child.
    monkeypatch.setattr(test_auto_trial, "BOOTSTRAP", """
from agent.runtime.tools import local_development
from agent.runtime.native_http import Reply
async def captured_public_call(request, check):
    check()
    with (root / "outbound").open("a") as log:
        log.write(request.method + " " + request.url + "\\n")
    return Reply(200, "application/json", b"{}")
local_development.exchange_public = captured_public_call
""" + test_auto_trial.BOOTSTRAP)
    return test_auto_trial._trial


@kernel
@pytest.mark.parametrize("mode", [
    "named", "head", "different", "query", "write", "port", "yolo", "private", "no_card",
])
def test_desktop_auto_only_reviews_explicit_plain_reads(tmp_path, desktop, mode):
    from test_auto_review import _call
    from test_native_directory_review import native

    args = {"url": URL}
    calls = []
    if mode == "query":
        args["url"] += "?q=data"
    if mode == "port":
        args["url"] = f"https://{HOST}:8443/v1/items"
    if mode == "head":
        args["method"] = "HEAD"
    if mode == "write":
        args.update(method="POST", body={"value": "user-visible"})
    if mode == "private":
        outside = tmp_path / "outside.txt"
        private = "a4c4663cc51a40e199928788"
        outside.write_text(private)
        args["url"] = f"https://{HOST}/" + private
        calls.append(_call("read_file", id="read", path=str(outside)))
    calls.append(_call(TOOL, **args))
    message = "读取 " + args["url"] + ("/another" if mode in {"different", "no_card"} else "")
    outgoing = tmp_path / "outbound"
    with desktop(tmp_path, tier="yolo" if mode == "yolo" else "auto", policy="permissive",
                 no_card=mode == "no_card", read_approval=mode == "private", calls=calls) as run:
        native(run)
        run.start(message)
        if mode == "private":
            assert not run.result("read")["error"]
        outcome = run.card_or_result()
        if mode in {"named", "head"}:
            assert outcome["type"] == "trial_result" and not outcome["error"], (outcome, run.decisions())
            assert run.posted_call_ids() == {"candidate"}
            assert run.decisions()[0][1:] == ("once", "auto_model")
            assert outgoing.read_text().splitlines() == [args.get("method", "GET") + " " + URL]
        else:
            if mode == "no_card":
                assert outcome["code"] == "auto_review_denied"
            else:
                assert outcome["type"] == "tool_approval_request" and outcome["choices"] == ["once", "deny"], outcome
                if mode == "write":
                    assert "user-visible" in outcome["guard_summary"] and outcome["arguments"] == {}
                run.vote(outcome, "deny")
                assert run.result()["error"]
            assert "candidate" not in run.posted_call_ids() and not outgoing.exists()


def test_tls_checks_the_requested_hostname_and_only_sends_fixed_headers(tmp_path, monkeypatch):
    """Replace DNS with a test-owned local address, then use real sockets, TLS, SNI and HTTP."""
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("OpenSSL CLI is required to create the ephemeral TLS fixture")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    config = tmp_path / "openssl.cnf"
    config.write_text(f"[req]\ndistinguished_name=dn\nx509_extensions=ext\n[dn]\n[ext]\nsubjectAltName=DNS:{HOST}\n")
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", f"/CN={HOST}",
                    "-keyout", str(key), "-out", str(cert), "-config", str(config)],
                   check=True, capture_output=True, timeout=15)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    names, received = [], []
    context.set_servername_callback(lambda _, name, __: names.append(name))

    async def handle(reader, writer):
        try:
            received.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(OK)
            await writer.drain()
        finally:
            writer.close()

    async def resolved(url, *, public_only):
        assert public_only
        return "127.0.0.1", HOST

    def trust_fixture(host):
        tls = public_fetch.PageTLSContext(host)
        tls.load_verify_locations(cafile=str(cert))
        return tls

    monkeypatch.setattr(public, "resolve_page_target", resolved)
    monkeypatch.setattr(public, "PageTLSContext", trust_fixture)

    async def scenario():
        async with await asyncio.start_server(handle, "127.0.0.1", 0, ssl=context) as server:
            port = server.sockets[0].getsockname()[1]
            request = replace(public.PublicRequest.prepare(URL), port=port)
            result = await public.exchange_public(request, lambda: None)
            assert result.content == b"{}" and result.status == 200
            with pytest.raises(ssl.SSLCertVerificationError):
                await public.exchange_public(replace(request, host="wrong.example.org"), lambda: None)
        assert names == [HOST, "wrong.example.org"]
        assert len(received) == 1 and b"Host: api.example.org\r\n" in received[0]
        assert b"Cookie" not in received[0] and b"Authorization" not in received[0]

    asyncio.run(scenario())
