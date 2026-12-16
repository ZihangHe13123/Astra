"""End-to-end dependency checks use only generated packages and a local transport."""

import asyncio
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tarfile
import zipfile

import httpx
import pytest

from agent.runtime import public_fetch
from agent.runtime.native_locks import NPM, PYPI, PythonTarget, npm_packages, python_wheels
from agent.runtime.tools.disclosure import search
from agent.runtime.tools.registry import ToolRegistry, approval_conversation_scope
from agent.runtime.tools.workspace import register_workspace_tools
from agent.sandbox.local import LocalSandbox
from agent.sandbox.native import NativeSandbox
from agent.sandbox.router import SandboxRouter

kernel = pytest.mark.skipif(sys.platform != "darwin", reason="real macOS Seatbelt and Native toolchain")
WHEEL = "locked_demo-1.2.0-py3-none-any.whl"
WHEEL_URL = f"https://{PYPI}/packages/ab/cd/{'e' * 60}/{WHEEL}"
NPM_URL = f"https://{NPM}/locked-demo/-/locked-demo-1.2.0.tgz"


def fixture_wheel():
    data = io.BytesIO()
    prefix = "locked_demo-1.2.0.dist-info/"
    entries = {
        "locked_demo/__init__.py": 'name = "wheel fixture"\n',
        prefix + "METADATA": "Metadata-Version: 2.1\nName: locked-demo\nVersion: 1.2.0\n",
        prefix + "WHEEL": "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    with zipfile.ZipFile(data, "w") as archive:
        for name, value in entries.items():
            archive.writestr(name, value)
        archive.writestr(prefix + "RECORD", "".join(name + ",,\n" for name in [*entries, prefix + "RECORD"]))
    return data.getvalue()


def uv_lock(data):
    return f'''version = 1
revision = 3
requires-python = ">=3.10"
[[package]]
name = "fixture"
version = "0.0.0"
source = {{ virtual = "." }}
dependencies = [{{name="locked-demo"}}, {{name="windows-only", marker="sys_platform == 'win32'"}}]
[[package]]
name = "locked-demo"
version = "1.2.0"
source = {{registry="https://pypi.org/simple"}}
wheels = [{{url="{WHEEL_URL}", hash="sha256:{hashlib.sha256(data).hexdigest()}", size={len(data)}}}]
'''.encode()


def fixture_tgz():
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        contents = {"package.json": '{"name":"locked-demo","version":"1.2.0","main":"index.js"}',
                    "index.js": "module.exports = 'npm fixture';"}
        for name, value in contents.items():
            metadata = tarfile.TarInfo("package/" + name)
            metadata.size = len(value)
            archive.addfile(metadata, io.BytesIO(value.encode()))
    return data.getvalue()


def npm_lock(data):
    project = {"name": "sample", "version": "0.0.1", "dependencies": {"locked-demo": "1.2.0"},
               "scripts": {"postinstall": "node fixture.cjs"}}
    integrity = base64.b64encode(hashlib.sha512(data).digest()).decode()
    return {"name": "sample", "lockfileVersion": 3, "packages": {
        "": project,
        "node_modules/locked-demo": {"version": "1.2.0", "resolved": NPM_URL, "integrity": "sha512-" + integrity},
    }}


def write_npm(root, data):
    lock = npm_lock(data)
    (root / "package.json").write_text(json.dumps(lock["packages"][""]))
    (root / "package-lock.json").write_text(json.dumps(lock))
    (root / "fixture.cjs").write_text("""
const fs = require("fs");
const answer = require("locked-demo");
let visible = false;
try { fs.readFileSync("../outside"); visible = true; } catch {}
fs.writeFileSync("postinstall-result", JSON.stringify([answer, visible]));
""")


@pytest.mark.parametrize("value", [
    "http://registry.npmjs.org/locked-demo/-/locked-demo-1.2.0.tgz",
    "https://user@registry.npmjs.org/locked-demo/-/locked-demo-1.2.0.tgz",
    NPM_URL.replace("npmjs.org", "npmjs.org.invalid"),
    NPM_URL.replace("1.2.0", "1.2.1"),
    NPM_URL + "?extra=1", NPM_URL + "#frag", "file:../elsewhere", "git+ssh://example.invalid/pkg",
    "https://127.0.0.1/p", "https://registry.npmjs.org:443/locked-demo/-/locked-demo-1.2.0.tgz",
])
def test_npm_rejects_noncanonical_urls_even_on_skipped_platforms(value):
    lock = npm_lock(b"fixture")
    lock["packages"]["node_modules/locked-demo"].update(resolved=value, optional=True, os=["aix"])
    with pytest.raises(ValueError):
        npm_packages(json.dumps(lock).encode(), json.dumps(lock["packages"][""]).encode())


@pytest.mark.parametrize("field,value", [("integrity", ""), ("integrity", "sha1-x"), ("version", "^1.2.0")])
def test_exact_npm_pin_required(field, value):
    lock = npm_lock(b"test")
    lock["packages"]["node_modules/locked-demo"][field] = value
    with pytest.raises(ValueError):
        npm_packages(json.dumps(lock).encode(), json.dumps(lock["packages"][""]).encode())


def linux():
    return PythonTarget({"python_full_version": "3.11.5", "sys_platform": "linux"}, ("py3-none-any",))


def test_wheels_use_target_environment_and_cannot_switch_to_sdist():
    raw = uv_lock(fixture_wheel())
    assert [item.label for item in python_wheels(raw, linux())] == ["locked-demo@1.2.0"]
    for before, after in (
        (b"files.pythonhosted.org", b"example.invalid"), (b"-py3-none-any", b"-cp310-cp310-win_amd64"),
        (b"locked_demo-1", b"other_name-1"), (b"-1.2.0-", b"-1.3.0-"), (b"sha256:", b"md5:"),
        (b"registry=", b"git="), (b"wheels =", b"sdist ="), (b">=3.10", b">=3.13"),
        (b"pypi.org/simple", b"example.invalid/simple"),
    ):
        with pytest.raises(ValueError):
            python_wheels(raw.replace(before, after), linux())


@pytest.fixture
def environment(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    state = base / "state"
    state.mkdir()
    control = base / "control"
    control.mkdir(mode=0o700)
    root = base / "project with spaces"
    root.mkdir()
    (base / "outside").write_text("not a project file")
    monkeypatch.setenv("ASTRA_HOME", str(state))
    for variable in ("AGENT_SETTINGS_PATH", "AGENT_SESSION_DIR", "AGENT_FILESYSTEM_CONFIG", "ASTRA_APPROVAL_DB",
                     "AGENT_MCP_CONFIG", "ASTRA_ENV_FILE"):
        monkeypatch.setenv(variable, str(state / variable))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    tgz, wheel = fixture_tgz(), fixture_wheel()
    write_npm(root, tgz)
    (root / "uv.lock").write_bytes(uv_lock(wheel))
    return root, control, {NPM_URL: tgz, WHEEL_URL: wheel}


def registered(root, control, handler=None):
    native = NativeSandbox(workdir=root, control=control, timeout=45)
    router = SandboxRouter(native, local_factory=lambda: LocalSandbox(workdir=root), docker_factory=LocalSandbox)
    registry = ToolRegistry()
    register_workspace_tools(registry, router, workdir=str(root))
    registry.approval_tier = "yolo"
    registry.set_approval_handler(handler)
    return registry, router


def network(monkeypatch, assets, *, status=200):
    requests = []
    original = httpx.AsyncClient

    def dns(host, port, **kwargs):
        assert host in (NPM, PYPI) and port == 443
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def answer(request):
        assert request.method == "GET" and request.url.host == "93.184.216.34"
        assert request.headers["host"] == request.extensions["sni_hostname"]
        assert not {"cookie", "authorization", "proxy-authorization"} & set(request.headers)
        url = str(request.url.copy_with(host=request.headers["host"]))
        requests.append(url)
        return httpx.Response(status, content=assets[url], headers={"location": "https://example.invalid/next"})

    def client(**kwargs):
        assert not kwargs["trust_env"] and isinstance(kwargs["verify"], public_fetch.PageTLSContext)
        return original(transport=httpx.MockTransport(answer), **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    return requests


async def call(registry, action="install", path="package-lock.json", scripts=False):
    return await registry.execute("native_dependencies", {"action": action, "lockfile": path, "allow_scripts": scripts})


@kernel
@pytest.mark.parametrize("linked", [False, True])
def test_missing_npm_manifest_names_the_workspace_file_before_approval(environment, monkeypatch, linked):
    root, control, assets = environment
    requests = network(monkeypatch, assets)
    cards = []
    project = root / "app"
    project.mkdir()
    write_npm(project, assets[NPM_URL])
    if linked:
        (root / "other").mkdir()
        lock = npm_lock(assets[NPM_URL])
        lock["packages"]["../other"] = {"name": "other", "version": "0.1.0"}
        lock["packages"]["node_modules/other"] = {"link": True, "resolved": "../other"}
        (project / "package-lock.json").write_text(json.dumps(lock))
        missing = "other/package.json"
    else:
        missing = "app/package.json"
        (root / missing).unlink()

    async def ask(card):
        cards.append(card)
        return "deny"

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            for action in ("plan", "install", "offline"):
                result = await call(registry, action, "app/package-lock.json")
                assert result["code"] == "dependency_manifest_missing", result
                assert missing in result["error"] and str(root) not in result["error"]
                assert "package-lock.json" in result["error"] and result["recovery_hint"]
            assert not cards and not requests and not (project / "node_modules").exists()
            assert not (control / "dependencies-v1").exists()
            if linked:
                (root / missing).write_text('{"name": "other", "version": "0.1.0"}')
            else:
                (root / missing).write_text(json.dumps(npm_lock(assets[NPM_URL])["packages"][""]))
            assert not (await call(registry, "plan", "app/package-lock.json"))["error"]
            assert not cards and not requests
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
def test_plan_offline_miss_and_denial_never_fetch(environment, monkeypatch, tier):
    root, control, assets = environment
    requests = network(monkeypatch, assets)
    cards = []

    async def ask(card):
        cards.append(card)
        return "deny"

    async def scenario():
        registry, router = registered(root, control, ask)
        registry.approval_tier = tier
        registry.disclosure = "deferred"
        approval_conversation_scope.set(("project", "branch-A"))
        try:
            assert [t.name for t in search(registry.deferred_tools(), query="离线安装依赖")] == ["native_dependencies"]
            assert "native_dependencies" not in registry.core_names()
            preview = await call(registry, "plan")
            assert json.loads(preview["output"])["missing_packages"] == ["locked-demo@1.2.0"]
            assert (await call(registry, "offline"))["code"] == "dependency_cache_miss"
            assert not cards
            assert (await call(registry))["code"] == "approval_denied"
            assert len(cards) == 1 and cards[0]["choices"] == ["once", "deny"]
            assert cards[0]["human_only"] and not cards[0]["yolo_bypass_allowed"]
            assert NPM in cards[0]["guard_summary"] and "locked-demo" in cards[0]["guard_summary"]
            assert not requests and not (root / "node_modules").exists()
            assert not (control / "dependencies-v1").exists()
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("change", ["lock", "manifest", "missing_manifest", "switch", "tier", "destination", "project"])
def test_stale_download_approval_expires_before_http(environment, monkeypatch, change):
    root, control, assets = environment
    requests = network(monkeypatch, assets)

    async def ask(card):
        if change == "switch":
            router.switch("off")
            router.switch("native")
        elif change == "tier":
            registry.approval_tier = "manual"
        elif change == "destination":
            (root / "node_modules").mkdir()
        elif change == "project":
            root.rename(root.parent / "previous")
            shutil.copytree(root.parent / "previous", root)
        elif change == "missing_manifest":
            (root / "package.json").unlink()
        else:
            path = root / ("package-lock.json" if change == "lock" else "package.json")
            path.write_text(path.read_text() + "\n")
        return "once"

    registry, router = registered(root, control, ask)

    async def scenario():
        try:
            result = await call(registry)
            assert result["error"]
            if change == "missing_manifest":
                assert result["code"] == "dependency_manifest_missing" and "package.json" in result["error"]
                assert not (root / "node_modules").exists()
            assert not requests
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("reason", ["corrupt", "redirect", "notfound", "loopback"])
def test_rejected_download_publishes_no_package_and_never_installs(environment, monkeypatch, reason):
    root, control, assets = environment
    if reason == "corrupt":
        assets[NPM_URL] = b"different bytes"
    requests = network(monkeypatch, assets, status={"redirect": 302, "notfound": 404}.get(reason, 200))
    if reason == "loopback":
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(socket.AF_INET, 1, 6, "", ("127.0.0.1", 443))])

    async def ask(card):
        return "once"

    async def scenario():
        registry, router = registered(root, control, ask)
        token = public_fetch.private_url_origins.set(frozenset({"https://" + NPM}))
        try:
            result = await call(registry)
            assert result["error"] and not (root / "node_modules").exists()
            assert requests == ([] if reason == "loopback" else [NPM_URL])
            assert not [p for p in (control / "dependencies-v1").rglob("*") if p.is_file()]
        finally:
            public_fetch.private_url_origins.reset(token)
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("path,origin,url", [("package-lock.json", NPM, NPM_URL), ("uv.lock", PYPI, WHEEL_URL)])
def test_real_offline_install_restart_reuse_isolation_and_corruption(environment, monkeypatch, path, origin, url):
    root, control, assets = environment
    requests = network(monkeypatch, assets)
    cards = []

    async def ask(card):
        cards.append(card)
        return "once"

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            first = await call(registry, path=path)
            assert not first["error"], first
            info = json.loads(first["output"])
            assert info["installed_offline"] and info["downloaded"] == 1 and info["cache_hits"] == 0
            assert requests == [url] and len(cards) == 1
            target = root / info["target"]
            assert target.is_dir()
            if origin == PYPI:
                result = await router.current.execute_shell('.venv/bin/python -I -c "import locked_demo; print(locked_demo.name)"')
                assert result["exit_code"] == 0 and "wheel fixture" in result["output"], result
            else:
                assert not (root / "postinstall-result").exists()
                assert "npm fixture" in (target / "locked-demo/index.js").read_text()
            blob, = (control / "dependencies-v1").glob("*/" + origin + "/*")
            assert blob.read_bytes() == assets[url]
            blocked = await router.current.execute_shell(f"cat '{blob}'")
            assert blocked["exit_code"] != 0
            target.rename(root / "previous install")
        finally:
            await router.close()

        registry, router = registered(root, control, ask)
        try:
            second = await call(registry, action="offline", path=path)
            assert not second["error"], second
            assert json.loads(second["output"])["downloaded"] == 0 and len(cards) == 1
            assert target.exists()
            if origin == NPM:
                requested = await call(registry, action="offline", path=path, scripts=True)
                assert not requested["error"], requested
                assert "允许在沙箱内运行安装脚本" in cards[-1]["guard_summary"]
                assert json.loads((root / "postinstall-result").read_text()) == ["npm fixture", False]
            count = len(cards)
            nested = root / "another-project"
            nested.mkdir()
            write_npm(nested, assets[NPM_URL])
            (nested / "uv.lock").write_bytes(uv_lock(assets[WHEEL_URL]))
            assert (await call(registry, action="offline", path=f"another-project/{path}"))["code"] == "dependency_cache_miss"
            blob.write_bytes(b"x" * len(assets[url]))
            failed = await call(registry, path=path)
            assert failed["code"] == "dependency_integrity" and requests == [url], failed
            assert len(cards) == count and target.exists() and router.mode == "native"
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
@pytest.mark.parametrize("rule", [
    {"kind": "tool", "pattern": "execute_shell"},
    {"kind": "domain", "pattern": NPM},
    {"kind": "command_prefix", "pattern": "npm ci"},
    {"kind": "path_prefix", "pattern": "node_modules"},
])
def test_installation_denials_precede_cards_and_downloads(environment, monkeypatch, rule):
    root, control, assets = environment
    requests = network(monkeypatch, assets)
    if rule["kind"] == "path_prefix":
        rule = {**rule, "pattern": str(root / rule["pattern"])}
    Path(os.environ["AGENT_SETTINGS_PATH"]).write_text(json.dumps({"approval_deny_rules": [{"id": "block", **rule}]}))
    cards = []

    async def ask(card):
        cards.append(card)
        return "once"

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            result = await call(registry)
            assert result["code"] == "policy_denied", result
            assert not cards and not requests
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_native_only_physical_input_and_target(environment, monkeypatch):
    root, control, assets = environment
    requests = network(monkeypatch, assets)
    cards = []

    async def ask(card):
        cards.append(card)
        return "deny"

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            for path in ("../package-lock.json", str(root / "uv.lock"), "requirements.txt"):
                assert (await call(registry, path=path))["error"]
            (root / "alias").symlink_to(root, target_is_directory=True)
            assert (await call(registry, path="alias/uv.lock"))["error"]
            (root / "node_modules").symlink_to(root.parent, target_is_directory=True)
            assert (await call(registry))["error"]
            (root / ".venv").symlink_to(root.parent, target_is_directory=True)
            assert (await call(registry, path="uv.lock"))["error"]
            (root / "package.json").write_text("{")
            assert (await call(registry, "plan"))["code"] != "dependency_manifest_missing"
            (root / "package-lock.json").unlink()
            assert (await call(registry, "plan"))["code"] != "dependency_manifest_missing"
            (root / "package-lock.json").symlink_to(root.parent / "outside")
            assert (await call(registry, "plan"))["error"]
            router.switch("off")
            assert (await call(registry, "plan", path="uv.lock"))["code"] == "sandbox_denied"
            assert not requests and not cards
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_desktop_backend_never_auto_approves_a_download(tmp_path):
    from test_auto_review import _call, _poll, _send
    from test_auto_trial import _trial

    with _trial(tmp_path, tier="auto", no_card=True, policy="permissive",
                calls=[_call("native_dependencies", lockfile="package-lock.json", action="install")]) as run:
        write_npm(run.project, fixture_tgz())
        _send(run.proc, type="command", cmd="/sandbox native")
        _poll(lambda: json.loads(run.settings.read_text()).get("sandbox_mode") == "native")
        run.start("用锁文件安装 npm 包")
        card = run.card_or_result()
        assert card["type"] == "tool_approval_request" and card["kind"] == "native_dependencies", card
        assert card["choices"] == ["once", "deny"] and NPM in card["guard_summary"]
        run.vote(card, "deny")
        assert run.result()["error"] and not run.server.posts and not run.executions()


@kernel
def test_concurrent_calls_and_cancel_do_not_replay_or_publish_partial_bytes(environment, monkeypatch):
    root, control, assets = environment
    client_class = httpx.AsyncClient
    requests = network(monkeypatch, assets)
    started = asyncio.Event()

    class Partial(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"partial"
            started.set()
            await asyncio.Event().wait()

    async def stream(_client, request, **kwargs):
        requests.append(request.url.path)
        return httpx.Response(200, stream=Partial(), request=request)

    async def ask(card):
        return "once"

    async def scenario():
        registry, router = registered(root, control, ask)
        try:
            # Delay only the transport. Keep the actual project lock and cancellation path.
            with monkeypatch.context() as transport:
                transport.setattr(client_class, "send", stream)
                first = asyncio.create_task(call(registry))
                await asyncio.wait_for(started.wait(), timeout=10)
                concurrent = await call(registry)
                assert "already running" in concurrent["error"] and len(requests) == 1
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            assert not [p for p in (control / "dependencies-v1").rglob("*") if p.is_file()]
            assert (await call(registry, "offline"))["code"] == "dependency_cache_miss"
            assert len(requests) == 1 and not (root / "node_modules").exists()
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_lock_replacement_during_download_never_reaches_install(environment, monkeypatch):
    root, control, assets = environment
    requests = network(monkeypatch, assets)
    lock = root / "package-lock.json"

    async def ask(card):
        return "once"

    async def scenario():
        registry, router = registered(root, control, ask)
        original = httpx.AsyncClient

        def replacing_client(**kwargs):
            lock.write_text(lock.read_text() + "\n")
            return original(**kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", replacing_client)
        try:
            result = await call(registry)
            assert result["error"] and "changed" in result["error"]
            assert not (root / "node_modules").exists()
            assert len(requests) <= 1
        finally:
            await router.close()

    asyncio.run(scenario())


@kernel
def test_npm_link_must_be_a_physical_workspace_project(environment, monkeypatch):
    root, control, assets = environment
    requests = network(monkeypatch, assets)
    lock = npm_lock(assets[NPM_URL])
    lock["packages"]["../other"] = {"name": "other", "version": "0.1.0"}
    lock["packages"]["node_modules/other"] = {"link": True, "resolved": "../other"}
    (root / "package-lock.json").write_text(json.dumps(lock))
    other = root.parent / "other"
    other.mkdir()
    (other / "package.json").write_text('{"name": "other", "version": "0.1.0"}')

    async def scenario():
        registry, router = registered(root, control)
        try:
            result = await call(registry, "plan")
            assert result["error"] and not requests
        finally:
            await router.close()

    asyncio.run(scenario())


def test_cache_separates_origins_and_detects_link_substitution(tmp_path):
    from agent.runtime.native_artifacts import ArtifactError, Cache

    lock = npm_lock(b"verified")
    packages, _ = npm_packages(json.dumps(lock).encode(), json.dumps(lock["packages"][""]).encode())
    cache = Cache(tmp_path.resolve(), "example", NPM)
    blob = cache.folder(create=True) / packages[0].digest
    blob.write_bytes(b"verified")
    assert cache.inspect(packages) == ((), len(b"verified"))
    assert Cache(tmp_path.resolve(), "example", PYPI).inspect(packages) == (packages, 0)
    blob.unlink()
    actual = tmp_path / "actual"
    actual.write_bytes(b"verified")
    blob.hardlink_to(actual)
    with pytest.raises(ArtifactError, match="Unsafe"):
        cache.inspect(packages)


def test_wheel_dependency_walk_follows_active_transitive_edges_and_checks_hashes():
    raw = uv_lock(fixture_wheel()).replace(
        b'[{name="locked-demo"},', b'[{name="parent"},'
    ).replace(b'[[package]]\nname = "locked-demo"', b'''[[package]]
name = "parent"
version = "2.0.0"
source = {registry="https://pypi.org/simple"}
dependencies = [{name="locked-demo"}]
wheels = [{url="https://files.pythonhosted.org/packages/ab/cd/''' + b"1" * 60 + b'''/parent-2.0.0-py3-none-any.whl", hash="sha256:''' + b"3" * 64 + b'''"}]
[[package]]
name = "locked-demo"''')
    assert {item.name for item in python_wheels(raw, linux())} == {"parent", "locked-demo"}
    with pytest.raises(ValueError, match="SHA-256"):
        python_wheels(raw.replace(b"sha256:" + b"3" * 64, b"sha256:none"), linux())
