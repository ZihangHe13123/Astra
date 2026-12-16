"""The localhost broker uses test-owned listeners, never a real browser, API or management endpoint."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

import httpx
import pytest

from agent.core.msg import ContentBlock, Msg
from agent.runtime.native_loopback import address, json_body
from agent.runtime.tools.disclosure import search
from agent.runtime.tools.grants import grant_space
from agent.runtime.tools.registry import approval_conversation_scope
from agent.sandbox.native_listeners import listener_id
from test_native_directory_access import registered
from test_tool_disclosure import ScriptedLLM, agent_with

kernel = pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt and macOS listener identity")
_SERVICE = r"""
import sys, json
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
log=Path(sys.argv[1])
class Handler(BaseHTTPRequestHandler):
    def handle_request(self):
        body=self.rfile.read(int(self.headers.get("Content-Length",0)))
        record={"path":self.path,"method":self.command,"data":body.decode(),"headers":dict(self.headers)}
        with log.open("a") as f:
            f.write(json.dumps(record)+"\n")
        response=json.dumps(record).encode()
        if self.path=="/disconnect":
            self.close_connection=True
            return
        status=200
        if self.path=="/large":response=b"x"*(1024**2+130)
        if self.path=="/redirect":status=302
        self.send_response(status)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(response)))
        self.send_header("Set-Cookie","skip=this")
        if status==302:self.send_header("Location","/rejected")
        self.end_headers()
        if self.command != "HEAD": self.wfile.write(response)
    do_GET=do_HEAD=do_POST=do_PUT=do_PATCH=do_DELETE=handle_request
    def log_message(self,*args): pass
server=ThreadingHTTPServer(("127.0.0.1",int(sys.argv[2])),Handler)
print(server.server_address[1],flush=True)
server.serve_forever()

"""


class Service:
    def __init__(self, folder):
        self.log = folder / "received.jsonl"
        self.port = 0
        self.start()

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-u", "-c", _SERVICE, str(self.log), str(self.port)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
        )
        self.port = int(self.proc.stdout.readline())
        self.origin = f"http://127.0.0.1:{self.port}"
        self.url = self.origin + "/api/test"

    def stop(self):
        self.proc.terminate()
        self.proc.communicate(timeout=5)

    def received(self):
        return [json.loads(row) for row in self.log.read_text().splitlines()] if self.log.exists() else []


@pytest.fixture
def service(tmp_path):
    child = Service(tmp_path.resolve())
    try:
        yield child
    finally:
        child.stop()


@pytest.fixture
def project(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    work, ctl, state = (base / name for name in ["project with spaces", "control", "state"])
    for directory in (work, ctl, state):
        directory.mkdir(mode=0o700)
    site = work / "dist"
    site.mkdir()
    (site / "index.html").write_text('<h1>Fixture</h1><script src="/assets/app.js"></script>')
    (site / "assets").mkdir()
    (site / "assets/app.js").write_text('document.title = "ready"')
    (site / "a b.css").write_text("body {color: green}")
    (site / "settings.json").write_text('{"private":true}')
    (site / ".env").write_text("not served")
    (site / ".private.js").write_text("private")
    (site / "debug.map").write_text("source")
    sibling = base / "sibling.js"
    sibling.write_text("outside")
    (site / "link.js").symlink_to(sibling)
    (site / "hard.js").hardlink_to(sibling)
    (site / "alias").symlink_to(base, target_is_directory=True)
    monkeypatch.setenv("ASTRA_HOME", str(state))
    for variable in ("AGENT_SETTINGS_PATH", "AGENT_SESSION_DIR", "AGENT_FILESYSTEM_CONFIG", "ASTRA_APPROVAL_DB",
                     "AGENT_MCP_CONFIG", "ASTRA_ENV_FILE", "ASTRA_EMBEDDING_RUNTIME_DIR"):
        monkeypatch.setenv(variable, str(state / variable))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return work, ctl


async def once(card):
    assert card["choices"] == ["once", "deny"]
    assert not card["yolo_bypass_allowed"]
    return "once"


async def start(registry, **kwargs):
    result = await registry.execute("native_preview", {"action": "start", "directory": "dist", **kwargs})
    assert not result["error"], result
    return json.loads(result["output"])


async def request(registry, url, **kwargs):
    return await registry.execute("native_local_http", {"url": url, **kwargs})


async def check_closed(url):
    async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(url)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8900/", "http://localhost:8901/", "http://localhost:8089/",
    "http://127.0.0.1:8930/", "http://127.0.0.1:9222/", "http://localhost:22/",
    "http://127.0.0.1:65536/", "https://localhost:3000/", "http://localhost/",
    "http://user@127.0.0.1:5000/", "http://localhost.invalid:3000/", "http://127.0.0.2:3000/",
    "http://[::1]:3000/", "http://0.0.0.0:3000/", "http://192.168.0.1:3000/", "http://example.invalid:3000/",
    "http://127.0.0.1:3000/a/../b", "http://localhost:3000//path", "http://localhost:3000/%2F",
    "http://127.0.0.1:3000/a#b", "http://localhost:3000/?token=abc", "http://localhost:3000/ab\r\n",
])
def test_only_local_plain_development_http(url):
    with pytest.raises(ValueError):
        address(url)


@pytest.mark.parametrize("name", ["ASTRA_API_PORT", "ASTRA_PHONE_PORT"])
def test_configured_management_port_is_reserved(monkeypatch, name):
    monkeypatch.setenv(name, "38765")
    with pytest.raises(ValueError):
        address("http://localhost:38765/test")


def test_private_dynamic_management_descriptors_are_reserved(monkeypatch, tmp_path):
    from agent.runtime import browser_control_transport
    from agent.runtime.context_index import embedding_runtime

    monkeypatch.setattr(browser_control_transport, "default_endpoint_dir", lambda: tmp_path)
    # Written as the browser host writes it; Windows reads only a file created with a private ACL.
    browser_control_transport._write_private_json(tmp_path / "endpoint.json", {"port": 39271})
    with pytest.raises(ValueError, match="browser"):
        address("http://localhost:39271/")
    monkeypatch.setattr(embedding_runtime, "read_state", lambda _: {"port": 39272})
    with pytest.raises(ValueError, match="embedding"):
        address("http://127.0.0.1:39272/")


def test_body_is_bounded_json_without_ambient_authority():
    assert json_body("POST", {"n": 1}) == b'{"n":1}'
    for method, data in (("GET", {}), ("CONNECT", None), ("POST", {"password": "example"}),
                         ("POST", {"value": float("nan")}), ("PUT", {"v": "! " * 11000})):
        with pytest.raises(ValueError):
            json_body(method, data)


def test_new_socket_on_the_same_port_is_a_different_service(service):
    old = listener_id(service.port)
    assert old == listener_id(service.port)
    service.stop()
    service.start()
    assert old != listener_id(service.port)
    assert not service.received()


@kernel
@pytest.mark.parametrize("tier", ("manual", "auto", "yolo"))
def test_http_request_is_one_shot_and_keeps_native_offline(project, service, monkeypatch, tier):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    cards = []

    async def ask(card):
        cards.append(card)
        assert len(service.received()) == len(cards) - 1
        return await once(card)

    async def scenario():
        registry, router = registered(*project, ask)
        registry.approval_tier = tier
        approval_conversation_scope.set(("chat", "branch"))
        try:
            for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
                kwargs = {"body": {"value": "本地"}} if method in {"POST", "PATCH", "PUT"} else {}
                result = await request(registry, service.url, method=method, **kwargs)
                assert not result["error"], result
                reply = json.loads(result["output"])
                assert reply["status"] == 200 and "set-cookie" not in result["output"].lower()
                assert result["_outside_content"] == "local HTTP response"
                record = service.received()[-1]
                assert record["method"] == method and record["path"] == "/api/test"
                if kwargs:
                    assert json.loads(record["data"]) == kwargs["body"]
                if method != "HEAD":
                    assert json.loads(reply["body"])["method"] == method
                assert not {"Cookie", "Authorization", "Proxy-Authorization"} & set(record["headers"])
                if method not in {"GET", "HEAD"}:
                    assert cards[-1]["human_only"] and not cards[-1]["arguments"]
            assert len(cards) == len(service.received()) == 6
            assert not registry.grants.sessions
            assert router.mode == "native" and not router.current.capabilities.allows_host_localhost
            blocked = await router.current.execute_python(
                "import socket\ns=socket.socket()\ns.settimeout(2)\nprint(s.connect_ex(('127.0.0.1',"
                + str(service.port) + ")))"
            )
            assert blocked["exit_code"] == 0 and blocked["output"].strip() in {"1", "13"}
            assert len(service.received()) == 6
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("change", ["deny", "replace", "switch", "tier", "protected", "scope"])
def test_no_http_side_effect_before_a_current_decision(project, service, change, monkeypatch):
    cards = []

    async def ask(card):
        cards.append(card)
        assert not service.received()
        if change == "deny":
            return "deny"
        if change == "replace":
            service.stop()
            service.start()
        if change == "switch":
            router.switch("off")
            router.switch("native")
        if change == "tier":
            registry.approval_tier = "manual"
        if change == "protected":
            monkeypatch.setenv("ASTRA_API_PORT", str(service.port))
        if change == "scope":
            approval_conversation_scope.set(("moved", "later"))
        return "once"

    registry, router = registered(*project, ask)

    async def scenario():
        try:
            result = await request(registry, service.url, method="POST", body={"name": "fixture"})
            assert result["error"] and len(cards) == 1, result
            assert not service.received()
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("path", ("redirect", "disconnect", "large"))
def test_no_redirect_or_automatic_retry_on_failure(project, service, path):
    async def scenario():
        registry, router = registered(*project, once)
        try:
            result = await request(registry, service.origin + "/" + path)
            assert result["error"]
            assert [request["path"] for request in service.received()] == ["/" + path]
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_preview_only_serves_the_approved_web_snapshot(project, service):
    cards = []

    async def ask(card):
        cards.append(card)
        return await once(card)

    async def scenario():
        registry, router = registered(*project, ask)
        scope = approval_conversation_scope.set(("alpha", "main"))
        try:
            info = await start(registry, lifetime="session", api_url=service.url)
            url = info["url"]
            parsed = urlsplit(url)
            origin = f"http://{parsed.netloc}"
            assert parsed.hostname == "127.0.0.1" and parsed.port and parsed.port != service.port
            assert info["files"] == 3 and not service.received()
            assert len(cards) == 1 and cards[0]["human_only"] and service.url in cards[0]["guard_summary"]
            assert info["sha256"] in cards[0]["guard_summary"]
            async with httpx.AsyncClient(trust_env=False, timeout=4) as client:
                page = await client.get(url)
                assert page.status_code == 200 and "Fixture" in page.text
                assert "connect-src 'self'" in page.headers["content-security-policy"]
                assert page.headers["cache-control"] == "no-store"
                assert (await client.head(url + "assets/app.js")).content == b""
                # The original Vite absolute URL grants nothing on its own.
                assert (await client.get(origin + "/assets/app.js")).status_code == 404
                js = await client.get(origin + "/assets/app.js", headers={"Referer": url}, follow_redirects=True)
                assert js.status_code == 200 and "ready" in js.text
                assert "green" in (await client.get(url + "a%20b.css?v=3")).text
                assert "Fixture" in (await client.get(url + "profile", headers={"Accept": "text/html"})).text
                for path in ("settings.json", ".env", ".private.js", "debug.map", "link.js", "hard.js",
                             "alias/sibling.js", "%2e%2e/sibling.js", "assets/%2E%2E/index.html", "api/other",
                             "api/test?extra=1", "api/test/"):
                    response = await client.get(url + path)
                    assert response.status_code == 404, path
                for headers in ({"Host": "example.invalid"}, {"Origin": "https://example.invalid"},
                                {"Service-Worker": "script"}):
                    assert (await client.get(url, headers=headers)).status_code == 403
                assert (await client.post(url + "api/test")).status_code == 403
                assert not service.received()
                reply = await client.get(
                    origin + "/api/test", follow_redirects=True,
                    headers={"Referer": url, "Authorization": "not-forwarded", "Cookie": "a=1", "X-Local": "test"},
                )
                assert reply.status_code == 200 and reply.json()["path"] == "/api/test", reply.text
                assert not ({"Authorization", "Cookie", "X-Local", "Referer"} & set(reply.json()["headers"]))
                assert "set-cookie" not in reply.headers
                assert len(service.received()) == 1
                (project[0] / "dist/index.html").write_text("changed later")
                assert "Fixture" in (await client.get(url)).text
                with grant_space("channel:other"):
                    assert json.loads((await registry.execute("native_preview", {"action": "list"}))["output"]) == []
                    forbidden = await registry.execute("native_preview", {"action": "stop", "preview_id": info["preview_id"]})
                    assert forbidden["error"]
                other = approval_conversation_scope.set(("alpha", "other-branch"))
                assert json.loads((await registry.execute("native_preview", {"action": "list"}))["output"]) == []
                approval_conversation_scope.reset(other)
                listing = await registry.execute("native_preview", {"action": "list"})
                assert json.loads(listing["output"])[0]["url"] == url
                stopped = await registry.execute("native_preview", {"action": "stop", "preview_id": info["preview_id"]})
                assert json.loads(stopped["output"])["stopped"] == info["preview_id"]
                assert len(cards) == 1
                await check_closed(url)
        finally:
            approval_conversation_scope.reset(scope)
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("how", ["timeout", "session", "sandbox", "close", "policy", "hidden", "replace"])
def test_active_preview_is_revoked(project, service, how):
    async def scenario():
        registry, router = registered(*project, once)
        try:
            info = await start(registry, lifetime="session", api_url=service.url, seconds=1 if how == "timeout" else 60)
            if how == "timeout":
                await asyncio.sleep(1.1)
            elif how == "session":
                registry.hooks.dispatch_session_end("first", "reset")
            elif how == "sandbox":
                router.switch("off")
                router.switch("native")
            elif how == "close":
                await router.close()
            elif how == "policy":
                Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(json.dumps({"approval_deny_rules": [
                    {"kind": "domain", "id": "withheld", "pattern": "localhost"},
                ]}))
            elif how == "hidden":
                Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(json.dumps({
                    "native_sandbox": {"hidden_paths_by_workspace": {str(project[0]): ["dist"]}},
                }))
            elif how == "replace":
                service.stop()
                service.start()
            if how in {"replace", "policy", "hidden"}:
                async with httpx.AsyncClient(trust_env=False) as client:
                    result = await client.get(info["url"] + "api/test")
                    assert result.status_code == 410
            await check_closed(info["url"])
            assert not service.received()
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("change", ["asset", "api", "deny", "session-vote"])
def test_preview_needs_a_fresh_unchanged_decision(project, service, change):
    async def ask(card):
        if change == "asset":
            (project[0] / "dist/assets/app.js").write_text("a different script")
        if change == "api":
            service.stop()
            service.start()
        return {"deny": "deny", "session-vote": "session"}.get(change, "once")

    async def scenario():
        registry, router = registered(*project, ask)
        try:
            result = await registry.execute("native_preview", {"action": "start", "directory": "dist", "api_url": service.url})
            assert result["error"] and not service.received(), result
            assert json.loads((await registry.execute("native_preview", {"action": "list"}))["output"]) == []
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_bad_roots_and_unverified_destinations_are_never_offered(project, service):
    cards = []

    async def ask(card):
        cards.append(card)
        return "deny"

    async def scenario():
        registry, router = registered(*project, ask)
        try:
            registry.disclosure = "deferred"
            found = {t.name for t in search(registry.deferred_tools(), query="前后端联调")}
            assert {"native_local_http", "native_preview"} <= found
            assert registry.core_names().isdisjoint({"native_local_http", "native_preview"})
            for directory in ("../", str(project[0]), ".git", "dist/alias", "dist/assets", "missing"):
                assert (await registry.execute("native_preview", {"action": "start", "directory": directory}))["error"]
            for path in ("/", "/api/", "/api/test?a=1", "/not-api"):
                result = await registry.execute("native_preview", {
                    "action": "start", "directory": "dist", "api_url": service.origin + path,
                })
                assert result["error"]
            assert (await request(registry, service.url, method="POST", body={"password": "private"}))["error"]
            for tool in ("native_preview", "native_local_http"):
                assert (await registry.execute(tool, {"action": "start", "url": service.url, "headers": {}}))["error"]
            router.switch("off")
            assert (await request(registry, service.url))["code"] == "sandbox_denied"
            assert (await registry.execute("native_preview", {"action": "start", "directory": "dist"}))["code"] == "sandbox_denied"
            assert not cards and not service.received()
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("lifetime,interrupt", [("task", False), ("session", False), ("session", True)])
def test_real_react_turn_and_cancel_own_their_previews(project, stream, lifetime, interrupt, monkeypatch):
    registry, router = registered(*project, once)
    agent = agent_with(registry, ScriptedLLM([]))
    previews = []

    async def loop(msg, **kwargs):
        info = await start(registry, lifetime=lifetime)
        previews.append(info)
        async with httpx.AsyncClient(trust_env=False) as client:
            assert (await client.get(info["url"])).status_code == 200
        if interrupt:
            raise asyncio.CancelledError
        yield {"type": "done", "content": "served"}

    monkeypatch.setattr(agent, "_run_react_loop", loop)

    async def scenario():
        try:
            msg = Msg(content=[ContentBlock.text("Preview a local app")])
            try:
                if stream:
                    _ = [e async for e in agent.reply_stream(msg)]
                else:
                    await agent.reply(msg)
            except asyncio.CancelledError:
                assert interrupt
            url = previews[0]["url"]
            if not interrupt and lifetime == "session":
                async with httpx.AsyncClient(trust_env=False) as client:
                    assert (await client.get(url)).status_code == 200
                agent.end_session("reset")
            await check_closed(url)
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("mode", ["named", "different", "query", "write", "yolo"])
def test_desktop_auto_reviews_only_user_named_local_reads(tmp_path, service, mode):
    from test_auto_review import _call
    from test_auto_trial import _trial
    from test_native_directory_review import native

    args = {"url": service.url + ("?extra=1" if mode == "query" else "")}
    if mode == "write":
        args.update(method="POST", body={"value": "data"})
    with _trial(tmp_path, tier="yolo" if mode == "yolo" else "auto", policy="permissive", no_card=False,
                calls=[_call("native_local_http", **args)]) as run:
        native(run)
        run.start("请求本机 " + args["url"] + ("/elsewhere" if mode == "different" else ""))
        outcome = run.card_or_result()
        if mode == "named":
            assert outcome["type"] == "trial_result" and not outcome["error"], (outcome, run.decisions())
            assert run.posted_call_ids() == {"candidate"}
            assert run.decisions()[0][1:] == ("once", "auto_model")
            assert len(service.received()) == 1
        else:
            assert outcome["type"] == "tool_approval_request", outcome
            assert outcome["choices"] == ["once", "deny"]
            run.vote(outcome, "deny")
            assert run.result()["error"]
            assert not service.received() and not run.server.posts


@kernel
def test_connected_peer_is_verified_before_http_bytes(project, service, monkeypatch):
    original = asyncio.open_connection
    changed = []

    async def change_on_connect(*args, **kwargs):
        reader, writer = await original(*args, **kwargs)
        service.stop()
        service.start()
        changed.append(service.port)
        return reader, writer

    async def scenario():
        registry, router = registered(*project, once)
        try:
            monkeypatch.setattr(asyncio, "open_connection", change_on_connect)
            result = await request(registry, service.url, method="POST", body={"value": 3})
            assert result["code"] == "approval_expired", result
            assert changed == [service.port] and not service.received()
        finally:
            await router.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("rule", [
    {"kind": "domain", "pattern": "localhost"},
    {"kind": "domain", "pattern": "127.0.0.1"},
    {"kind": "tool", "pattern": "native_local_http"},
])
@kernel
def test_service_denial_also_restricts_preview_bridge(project, service, rule):
    cards = []

    async def ask(card):
        cards.append(card)
        return "deny"

    Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(json.dumps({"approval_deny_rules": [{"id": "block", **rule}]}))

    async def scenario():
        registry, router = registered(*project, ask)
        try:
            result = await request(registry, service.url)
            assert result["code"] == "policy_denied", result
            rejected = await registry.execute("native_preview", {
                "action": "start", "directory": "dist", "api_url": service.url,
            })
            assert rejected["code"] == "policy_denied", rejected
            assert not cards and not service.received()
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_control_commands_use_the_active_desktop_branch(tmp_path):
    from test_auto_review import _call, _send
    from test_auto_trial import _trial

    with _trial(tmp_path, tier="yolo", policy="permissive", consent=False,
                calls=[_call("native_preview", action="start", lifetime="session", directory="dist")]) as run:
        def command(text):
            _send(run.proc, type="command", cmd=text)
            result = run.wait(lambda e: e.get("type") == "tool_result" and e.get("name") == "sandbox")
            assert not result.get("error"), result
            run.wait(lambda e: e.get("type") == "done")
            return result["output"]

        (run.project / "dist").mkdir()
        (run.project / "dist/index.html").write_text("desktop test")
        command("/sandbox native")
        run.start("Preview the built site for this conversation")
        card = run.card_or_result()
        assert card.get("kind") == "native_preview" and card["choices"] == ["once", "deny"], card
        run.vote(card)
        assert not run.result()["error"]
        run.wait(lambda e: e.get("type") == "done")
        listing = command("/sandbox previews")
        assert "http://127.0.0.1:" in listing, listing
        preview_id, _, url = listing.split(" · ")
        with httpx.Client(trust_env=False, timeout=3) as client:
            assert client.get(url).text == "desktop test"
        assert preview_id in command(f"/sandbox stop-preview {preview_id}")
        assert url not in command("/sandbox previews")
        asyncio.run(check_closed(url))
        assert not run.server.posts


@kernel
def test_explicit_query_and_post_never_go_to_auto_reviewer(project, service):
    # A query is deliberately out of scope for the read-only Auto route.
    calls = []

    async def ask(card):
        assert card["kind"] == "native_local_http" and card["human_only"] and card["arguments"] == {}
        calls.append(card)
        return "once"

    async def scenario():
        registry, router = registered(*project, ask)
        try:
            result = await request(registry, service.url + "?q=test&page=1")
            assert not result["error"] and service.received()[0]["path"] == "/api/test?q=test&page=1"
            result = await request(registry, service.url, method="POST", body={"name": "case"})
            assert not result["error"] and len(calls) == 2
            assert '"name":"case"' in calls[1]["guard_summary"]
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_listener_replacement_during_live_preview_rejects_a_new_request(project, service):
    async def scenario():
        registry, router = registered(*project, once)
        try:
            info = await start(registry, api_url=service.url)
            async with httpx.AsyncClient(trust_env=False) as client:
                assert (await client.get(info["url"] + "api/test")).status_code == 200
                service.stop()
                service.start()
                assert (await client.get(info["url"] + "api/test")).status_code == 410
            assert len(service.received()) == 1
            await check_closed(info["url"])
        finally:
            await router.close()

    asyncio.run(scenario())
