import asyncio
import gzip
import json
import socket
import ssl

import httpx
import pytest

from agent.runtime.public_fetch import PageTLSContext, fetch_page_text, private_url_origins, resolve_page_target
from agent.runtime.react import ReActAgent
from agent.runtime.tools import web
from agent.runtime.tools.registry import ToolRegistry


def test_unapproved_private_fetch_never_dispatches_even_without_a_handler(monkeypatch):
    async def run():
        registry = ToolRegistry()
        web.register_web_tools(registry, object())
        result = await registry.execute("fetch_url", {"url": "http://127.0.0.1:1/private"})
        assert result["code"] == "approval_required" and result["not_executed"]
    asyncio.run(run())


def test_concurrent_fetches_keep_approval_scoped_to_each_request(tmp_path, monkeypatch):
    urls = ["https://allowed.test/page", "https://public.test/page", "https://denied.test/page"]
    barrier = asyncio.Barrier(2)
    seen = {}

    async def classify(url):
        return "" if url == urls[1] else "private"

    async def decide(card):
        return "once" if card["target"] == urls[0] else "deny"

    async def page(client, url, **kwargs):
        seen[url] = private_url_origins.get()
        await asyncio.wait_for(barrier.wait(), 3)
        return "page content"

    monkeypatch.setattr(web, "_public_url_problem", classify)
    monkeypatch.setattr(web, "fetch_page_text", page)
    registry = ToolRegistry(artifact_dir=tmp_path)
    registry.set_approval_handler(decide)
    web.register_web_tools(registry, None)
    agent = ReActAgent("test", object(), registry, tool_concurrency=3)

    async def scenario():
        results = await agent._execute_tool_calls([
            {"id": str(i), "name": "fetch_url", "arguments": json.dumps({"url": url})}
            for i, url in enumerate(urls)
        ])
        assert not results[0].get("error") and not results[1].get("error")
        assert results[2]["code"] == "approval_denied"
        assert seen == {urls[0]: {"https://allowed.test"}, urls[1]: set()}
        assert not private_url_origins.get()

    asyncio.run(scenario())


def test_redirect_is_rejected_before_private_target_and_origin_grant_is_scoped():
    async def run():
        seen = []
        def answer(request):
            seen.append(request)
            return httpx.Response(302, headers={"location": "http://localhost:9999/private"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            token = private_url_origins.set(frozenset({"http://127.0.0.1:9999"}))
            try:
                with pytest.raises(ValueError, match="Private page"):
                    await fetch_page_text(client, "http://127.0.0.1:9999/start", timeout=2, public_only=True)
                assert not seen
                with pytest.raises(ValueError, match="Private page"):
                    await fetch_page_text(client, "http://127.0.0.1:9999/start", timeout=2)
            finally:
                private_url_origins.reset(token)
        assert len(seen) == 1 and seen[0].url.path == "/start"
        with pytest.raises(ValueError, match="Private page"):
            await resolve_page_target("http://127.0.0.1:9999/start")
    asyncio.run(run())


def test_validated_dns_is_pinned_and_mixed_answers_are_rejected(monkeypatch):
    async def run():
        dns, requests = [], []
        def resolve(host, port, **kwargs):
            dns.append(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        monkeypatch.setattr(socket, "getaddrinfo", resolve)
        def answer(request):
            requests.append(request)
            return httpx.Response(200, stream=httpx.ByteStream(b"page"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            text = await fetch_page_text(client, "https://public.example.test/page", timeout=2)
        assert text == "page" and dns == ["public.example.test"]
        assert requests[0].url.host == "93.184.216.34"
        assert requests[0].headers["host"] == "public.example.test"
        assert requests[0].extensions["sni_hostname"] == "public.example.test"
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: resolve(*args, **kwargs) + [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))])
        with pytest.raises(ValueError, match="Private page"):
            await resolve_page_target("https://public.example.test/page")
    asyncio.run(run())


@pytest.mark.parametrize("compressed", [False, True])
def test_download_and_decompression_are_bounded(compressed):
    async def run():
        data = b"x" * 100_000
        headers = {"content-encoding": "gzip"} if compressed else {}
        if compressed:
            data = gzip.compress(data)
        def answer(request):
            return httpx.Response(200, headers=headers, stream=httpx.ByteStream(data))
        token = private_url_origins.set(frozenset({"http://127.0.0.1"}))
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
                with pytest.raises(ValueError, match="exceeds"):
                    await fetch_page_text(client, "http://127.0.0.1/", timeout=2, max_bytes=1024)
        finally:
            private_url_origins.reset(token)
    asyncio.run(run())


def test_tls_to_a_pinned_address_still_verifies_original_hostname():
    context = PageTLSContext("public.example.test")
    tls = context.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="93.184.216.34")
    assert tls.server_hostname == "public.example.test"
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED


def _page_tools(monkeypatch, content_type, body):
    client = httpx.AsyncClient

    async def allowed(url):
        return ""

    async def no_browser(*args):
        pytest.fail("a recognized download does not need a browser")

    def response(request):
        headers = {"Content-Type": content_type} if content_type else {}
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(body))

    monkeypatch.setattr(web, "_public_url_problem", allowed)
    monkeypatch.setattr(web, "create_browser_extract_fn", lambda: no_browser)
    monkeypatch.setattr(web.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(response)))
    registry = ToolRegistry()
    web.register_web_tools(registry, None)
    return registry


@pytest.mark.parametrize(("content_type", "declaration", "encoding"), [
    ("text/html", "<meta charset=gbk>", "gb18030"),
    ("", "<META CHARSET='GB2312'>", "gb18030"),
    ("text/html", '<meta content="text/html; charset=gbk" http-equiv="Content-Type">', "gb18030"),
    ("text/html; charset=gb2312", "<meta charset=utf-8>", "gb18030"),
    ("text/html; charset=utf-8", "<meta charset=gbk>", "utf-8"),
    ("text/html", "<meta charset=gbk>", "utf-8-sig"),
    ("text/html", "<meta charset=bad-charset>", "utf-8"),
    ("text/html", "", "gb18030"),
])
def test_public_get_and_extraction_decode_chinese_before_reading_html(monkeypatch, content_type, declaration, encoding):
    text = "朱镕基的中文资料，适合阅读。" * 12
    padding = "<!--<meta charset=utf-8>" + " " * 2100 + "-->"
    body = f"<html><head>{padding}{declaration}</head><body><main>{text}</main></body></html>".encode(encoding)
    registry = _page_tools(monkeypatch, content_type, body)
    url = "https://93.184.216.34/article"
    fetched = asyncio.run(registry.execute("fetch_url", {"url": url}))
    assert not fetched["error"] and text in fetched["output"]
    extracted = asyncio.run(registry.execute("web_extract", {"urls": [url], "provider": "http"}))
    assert not extracted["error"] and text in extracted["output"]


@pytest.mark.parametrize(("content_type", "signature"), [
    ("application/pdf", b"sample"), ("image/png", b"sample"), ("application/zip", b"sample"),
    ("text/plain", b"%PDF-1.5"), ("", b"\x89PNG\r\n\x1a\n"), ("text/html", b"PK\x03\x04"),
    ("application/octet-stream", b"sample\x00"), ("", b"\x00\x01\x02"),
    ("application/octet-stream", b"%PDF-1.7"), ("application/octet-stream", b"GIF89a"),
    ("application/octet-stream; charset=latin-1", b"sample\xff"), ("application/x-sh", b"test\x1b"),
    ("application/sql", b"-" * 8192 + b"\x00"), ("application/octet-stream", b"\xef\xbb\xbf\x00"),
])
def test_binary_download_is_a_clear_nonretryable_failure_across_page_tools(monkeypatch, content_type, signature):
    registry = _page_tools(monkeypatch, content_type, signature + b"private-payload" * 30)
    url = "https://93.184.216.34/download"
    for name, args in (("fetch_url", {"url": url}), ("extract_url", {"url": url}),
                       ("web_extract", {"urls": [url], "provider": "http"})):
        result = asyncio.run(registry.execute(name, args))
        assert result["output"] == "" and "non-text" in result["error"].lower()
        assert not result["retryable"] and "private-payload" not in str(result)


@pytest.mark.parametrize(("media", "text", "encoding"), [
    ("text/plain", "RIFF is a container format.", "utf-8"),
    ("text/plain", "问候", "utf-16"),
    ("application/json", '{"status":"正常"}', "utf-8"),
    ("application/problem+json", '{"status":404}', "utf-8"),
])
def test_mime_detection_keeps_short_text_and_json(monkeypatch, media, text, encoding):
    registry = _page_tools(monkeypatch, media, text.encode(encoding))
    result = asyncio.run(registry.execute("fetch_url", {"url": "https://93.184.216.34/status"}))
    assert not result["error"] and result["output"].endswith(text)


@pytest.mark.parametrize("media, filename, text", [
    ("application/octet-stream", "README", "运行说明，先检查设置。"),
    ("application/octet-stream", "SHA256SUMS", "a" * 64 + "  app.zip"),
    ("application/x-sh", "build.sh", "#!/bin/sh\necho hello"),
    ("application/x-shellscript", "start.sh", "echo hello"),
    ("application/sql", "query.sql", "SELECT 1;"),
    ("application/x-sql", "query.sql", "SELECT '中文';"),
])
def test_downloaded_text_is_readable_even_with_a_generic_or_script_mime(monkeypatch, media, filename, text):
    registry = _page_tools(monkeypatch, media, text.encode("utf-8"))
    result = asyncio.run(registry.execute("fetch_url", {"url": f"https://93.184.216.34/{filename}"}))
    assert not result["error"] and result["output"].endswith(text)


@pytest.mark.parametrize("tool", ["fetch_url", "web_extract", "extract_url"])
def test_utf8_downloads_also_reach_static_extractors(monkeypatch, tool):
    text = "Read the project notes before using the tools. 请先看使用说明。" * 12
    registry = _page_tools(monkeypatch, "Application/Octet-Stream; charset=utf-8", text.encode("utf-8-sig"))
    url = "https://93.184.216.34/README"
    args = {"urls": [url], "provider": "http"} if tool == "web_extract" else {"url": url}
    result = asyncio.run(registry.execute(tool, args))
    assert not result["error"] and "请先看使用说明" in result["output"]
    assert "\ufeff" not in result["output"]


@pytest.mark.parametrize("tool", ["fetch_url", "web_extract", "extract_url"])
@pytest.mark.parametrize("media,encoding", [
    ("application/x-sh", "utf-8"), ("text/x-shellscript", "utf-8"),
    ("text/x-sh; charset=gb2312", "gb18030"), ("text/x-sql", "utf-8-sig"),
    ("text/plain", "utf-8"),
])
def test_short_source_download_stays_literal_without_browser_fallback(monkeypatch, tool, media, encoding):
    source = "if true; then\n    echo '<title>  标题</title>'\nfi"
    registry = _page_tools(monkeypatch, media, source.encode(encoding))
    url = "https://93.184.216.34/start.sh"
    args = {"urls": [url], "provider": "http"} if tool == "web_extract" else {"url": url}
    result = asyncio.run(registry.execute(tool, args))
    assert not result["error"]
    content = json.loads(result["output"])["results"][0]["content"] if tool == "web_extract" else result["output"]
    assert source in content


@pytest.mark.parametrize("tool", ["fetch_url", "web_extract", "extract_url"])
def test_compact_chinese_article_has_enough_static_text(monkeypatch, tool):
    text = "自本周三起，请前往二号窗口办理业务。" * 3
    registry = _page_tools(monkeypatch, "text/html", f"<article>{text}</article>".encode())
    url = "https://93.184.216.34/notice"
    args = {"web_extract": {"urls": [url], "provider": "http"},
            "extract_url": {"url": url, "min_static_chars": 50}}.get(tool, {"url": url})
    result = asyncio.run(registry.execute(tool, args))
    assert not result["error"] and text in result["output"]


@pytest.mark.parametrize("body", ["<p>加载中</p>", "<p>" + "x" * 94 + "</p>",
                                   '<div id="root">' + "请启用脚本后再次尝试。" * 8 + "</div>"])
def test_compact_page_still_rejects_placeholders_and_script_shells(monkeypatch, body):
    registry = _page_tools(monkeypatch, "text/html", body.encode())
    result = asyncio.run(registry.execute("web_extract", {"urls": ["https://93.184.216.34/short"], "provider": "http"}))
    assert result["error"] and not result["output"]


def test_international_host_is_consistent_for_dns_http_tls_and_redirects(monkeypatch):
    name = "例子.测试"
    wire = "xn--fsqu00a.xn--0zwm56d"
    dns, requests, clients = [], [], []

    def resolve(domain, port, **kwargs):
        dns.append((domain, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)

    def response(req):
        requests.append((req.url.host, req.headers["Host"], req.extensions["sni_hostname"]))
        if len(requests) == 1:
            return httpx.Response(302, headers={"Location": f"https://{wire}:4443/final"})
        return httpx.Response(200, stream=httpx.ByteStream("已读".encode()))

    async def read():
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            def client_for(url):
                clients.append(url)
                return client
            return await fetch_page_text(client_for, f"https://{name}:4443/start", same_origin=True, timeout=2)

    assert asyncio.run(read()) == "已读"
    assert dns == [(wire, 4443)] * 2
    assert clients == [f"https://{wire}:4443/{path}" for path in ("start", "final")]
    assert requests == [("93.184.216.34", wire + ":4443", wire)] * 2


def test_international_host_does_not_relax_address_or_credential_checks(monkeypatch):
    def resolve(domain, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ("93.184.216.34", "127.0.0.1")]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    assert asyncio.run(web._public_url_problem("https://例子.测试/")) == "private"
    with pytest.raises(ValueError, match="Private page"):
        asyncio.run(resolve_page_target("https://例子.测试/"))
    with pytest.raises(ValueError, match="credentials"):
        asyncio.run(resolve_page_target("https://name:pass@例子.测试/"))


def test_fetch_url_preserves_a_short_chinese_notice(monkeypatch):
    text = "本馆周一闭馆，节假日期间照常开放。请提前预约。"
    registry = _page_tools(monkeypatch, "text/html", f"<p>{text}</p>".encode())
    result = asyncio.run(registry.execute("fetch_url", {"url": "https://93.184.216.34/notice"}))
    assert not result["error"] and text in result["output"]


def test_fetch_url_keeps_rejecting_a_short_rendering_placeholder(monkeypatch):
    body = '<div id="root">请启用脚本查看内容，暂时不能显示完整文章。</div><script>window.__next=1</script>'
    registry = _page_tools(monkeypatch, "text/html", body.encode())
    result = asyncio.run(registry.execute("fetch_url", {"url": "https://93.184.216.34/app"}))
    assert result["code"] == "no_static_text" and not result["output"]
