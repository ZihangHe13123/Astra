"""CDP isolation and uncertain-write regressions without launching a browser."""
import asyncio
import json
from unittest.mock import AsyncMock
import pytest
from agent.runtime.cdp_backend import CdpConnection, CdpBrowserBackend


def test_page_helper_runs_in_named_isolated_world():
    async def check():
        conn = CdpConnection('', page_ws_url='ws://test')
        conn.send = AsyncMock(side_effect=[
            {'frameTree': {'frame': {'id': 'main'}}},
            {'executionContextId': 17},
            {'result': {'value': None}},
            {'result': {'value': {'url':'https://example.org','title':'Test','text':'Hello','elements':[]}}},
        ])
        assert hasattr(conn, 'page_operation'), 'CDP shared helper adapter must exist'
        result = await conn.page_operation('snapshot', {})
        assert result['text'] == 'Hello'
        calls = conn.send.call_args_list
        assert calls[1].args[0] == 'Page.createIsolatedWorld'
        assert calls[1].args[1]['worldName'] == 'astra-browser-control'
        for call in calls[2:]:
            assert call.args[1]['contextId'] == 17
        assert '__astraBrowserPage' in calls[3].args[1]['expression']
    asyncio.run(check())


def test_uncertain_cdp_write_is_not_replayed():
    async def check():
        conn = CdpConnection('', page_ws_url='ws://test')
        conn.send = AsyncMock(side_effect=[{'frameTree':{'frame':{'id':'main'}}}, {'executionContextId':17}, {'result':{}}, RuntimeError('connection closed')])
        result = json.loads(await conn.click('ref:s1:1'))
        assert result['status'] == 'unknown_outcome'
        assert conn.send.await_count == 4
    asyncio.run(check())


def test_cdp_click_observes_navigation_even_if_its_document_disappears():
    async def check():
        conn = CdpConnection("", page_ws_url="ws://test")
        def frame(url):
            return {"frameTree": {"frame": {"id": "main", "url": url}}}

        start, end = "https://example.org/", "https://iana.org/"
        conn.send = AsyncMock(side_effect=[
            frame(start), {"executionContextId": 17}, {"result": {}},
            RuntimeError("Execution context destroyed"), frame(start), frame(end),
        ])
        result = json.loads(await conn.click("ref:s1:1"))
        assert result["status"] == "navigated"
        assert result["navigation"]["url"] == end
        assert result["navigation"]["crossOrigin"] and result["repeat_input"] is False
        evaluates = [call for call in conn.send.await_args_list if call.args[0] == "Runtime.evaluate"]
        assert len(evaluates) == 2  # Install the page helper, then dispatch one click.

    asyncio.run(check())


def test_live_snapshot_keeps_structured_refs_and_does_not_navigate():
    async def check():
        backend = CdpBrowserBackend(chrome_path='/fake')
        conn = AsyncMock()
        conn.page_operation.return_value = {'url':'https://new.org','title':'New','text':'Text','elements':[{'ref':'id'}]}
        conn.is_connected = True
        backend._connections['t'] = conn
        backend.ensure_connection = AsyncMock(return_value=conn)
        url,title,text = await backend.interactive_state(tab_id='t', url='https://old.org')
        assert (url,title)==('https://new.org','New')
        assert json.loads(text)['elements'][0]['ref']=='id'
        backend.ensure_connection.assert_not_called()
        conn.navigate.assert_not_called()
    asyncio.run(check())


def test_origin_assertion_rejects_missing_connection_and_changed_origin():
    async def check():
        backend = CdpBrowserBackend(chrome_path='/fake')
        assert hasattr(backend,'assert_origin'), 'origin guard must exist'
        with pytest.raises(RuntimeError):
            await backend.assert_origin(tab_id='t',expected_url='https://example.org')
        conn = AsyncMock(); conn.is_connected = True; conn.get_url.return_value='https://other.org/'
        backend._connections['t']=conn
        with pytest.raises(RuntimeError):
            await backend.assert_origin(tab_id='t',expected_url='https://example.org')
        conn.get_url.return_value='https://example.org/path'
        await backend.assert_origin(tab_id='t',expected_url='https://example.org/')
        assert '_approved_origin' not in conn.__dict__
    asyncio.run(check())


def test_live_snapshot_does_not_recreate_lost_connection():
    async def check():
        backend = CdpBrowserBackend(chrome_path='/fake')
        backend.ensure_connection = AsyncMock()
        with pytest.raises(RuntimeError, match='connection lost'):
            await backend.interactive_state(tab_id='missing', url='https://example.org')
        backend.ensure_connection.assert_not_called()
    asyncio.run(check())


def test_cdp_compact_snapshot_keeps_target_state_and_bound_origin():
    async def check():
        backend = CdpBrowserBackend(chrome_path='/fake')
        conn = AsyncMock(); conn.is_connected = True
        snapshot = {'url':'https://example.org','text':'','textIncluded':False,
            'elements':[{'ref':'s1:0','checked':False,'indeterminate':True}]}
        conn.page_operation.return_value = snapshot
        backend._connections['t'] = conn
        backend.ensure_connection = AsyncMock()
        result = await backend.interactive_snapshot(tab_id='t',url='https://example.org/form',
            role_filter='checkbox',include_text=False)
        assert json.loads(result) == snapshot
        conn.page_operation.assert_awaited_once_with('snapshot', {
            'role_filter':'checkbox','include_text':False,'expectedOrigin':'https://example.org'})
        backend.ensure_connection.assert_not_called()
    asyncio.run(check())


def test_cdp_advertises_structured_snapshots():
    assert getattr(CdpBrowserBackend, 'structured_snapshots', False) is True


def test_concurrent_writes_bind_each_request_origin_before_awaits():
    async def check():
        backend = CdpBrowserBackend(chrome_path='/fake')
        conn = CdpConnection('', page_ws_url='ws://test')
        conn._started = True
        conn._ws = object()
        backend._connections['t'] = conn
        expressions = []
        async def send(method, params=None):
            await asyncio.sleep(0)
            # Simulate a competing approval at every transport boundary.
            conn._approved_origin = 'https://wrong.org'
            if method == 'Page.getFrameTree': return {'frameTree': {'frame': {'id': 'main'}}}
            if method == 'Page.createIsolatedWorld': return {'executionContextId': 17}
            if params['expression'].startswith('globalThis.__astraBrowserPage('):
                expressions.append(params['expression'])
                return {'result': {'value': {'status': 'observed'}}}
            return {'result': {}}
        conn.send = send
        await asyncio.gather(
            backend.interactive_click('#a',tab_id='t',url='https://a.org/path'),
            backend.interactive_type('#b','text',tab_id='t',url='https://b.org/path'),
            backend.interactive_select('#c','v',tab_id='t',url='https://c.org/path'),
        )
        for selector, origin in [('#a','https://a.org'),('#b','https://b.org'),('#c','https://c.org')]:
            expression = next(x for x in expressions if selector in x)
            assert f'"expectedOrigin": "{origin}"' in expression
        expressions.clear()
        await conn.click('#unscoped')
        assert 'wrong.org' not in expressions[0]
    asyncio.run(check())


@pytest.mark.parametrize('operation', ['wait', 'screenshot'])
def test_read_operations_use_bound_connection_without_navigation(operation):
    async def check():
        backend = CdpBrowserBackend(chrome_path='/fake')
        conn = AsyncMock(); conn.is_connected = True
        backend._connections['t'] = conn
        backend.ensure_connection = AsyncMock(return_value=conn)
        if operation == 'wait':
            await backend.interactive_wait(tab_id='t',url='https://old.org',selector='ref:s1:1')
        else:
            await backend.interactive_screenshot(tab_id='t',url='https://old.org')
        backend.ensure_connection.assert_not_called()
        backend._connections.clear()
        with pytest.raises(RuntimeError, match='connection lost'):
            if operation == 'wait': await backend.interactive_wait(tab_id='t',selector='#x')
            else: await backend.interactive_screenshot(tab_id='t')
    asyncio.run(check())


def test_cdp_wait_uses_ref_preserving_probe():
    async def check():
        conn = CdpConnection('', page_ws_url='ws://test')
        conn.page_operation = AsyncMock(side_effect=[{'matched':False},{'matched':True}])
        conn.evaluate = AsyncMock(return_value=False)
        result = await conn.wait_for(selector='ref:s1:1',text='Ready',url_contains='/done',timeout_ms=300)
        assert result == 'Wait condition satisfied'
        conn.evaluate.assert_not_called()
        assert conn.page_operation.await_count == 2
        conn.page_operation.assert_awaited_with('probe', {'selector':'ref:s1:1','text':'Ready','urlContains':'/done'})
        conn.page_operation = AsyncMock(return_value={'status':'stale_snapshot','message':'expired'})
        assert 'stale_snapshot' in await conn.wait_for(selector='ref:old',timeout_ms=300)
        conn.page_operation.assert_awaited_once()
    asyncio.run(check())


def test_cdp_read_passes_the_offset_with_the_bound_origin():
    async def check():
        backend = CdpBrowserBackend(chrome_path='/fake')
        conn = AsyncMock(); conn.is_connected = True
        conn.page_operation.return_value = {'status':'observed','value':'rest','valueTruncated':False,'valueOffset':12000}
        backend._connections['t'] = conn
        result = await backend.interactive_read('#content',tab_id='t',url='https://example.org/long',offset=12000)
        assert json.loads(result)['valueOffset'] == 12000
        conn.page_operation.assert_awaited_once_with('read', {
            'selector':'#content','offset':12000,'expectedOrigin':'https://example.org'})
        await backend.interactive_read('#content',tab_id='t',url='https://example.org/long')
        conn.page_operation.assert_awaited_with('read', {'selector':'#content','expectedOrigin':'https://example.org'})
    asyncio.run(check())


def test_cdp_wait_timeout_reports_the_time_actually_waited_and_no_observation():
    async def check():
        conn = CdpConnection('', page_ws_url='ws://test')
        conn.page_operation = AsyncMock(return_value={'matched':False})
        # Requests are held to 100..30000 ms; the receipt names the time used, not the time asked for.
        result = json.loads(await conn.wait_for(text='never',timeout_ms=5))
        assert result['status'] == 'timeout' and 'after 100 ms' in result['message']
        assert 'after' not in result
    asyncio.run(check())


class _DialogSocket:
    """Fake CDP endpoint. A click cannot complete until the dialog is answered."""

    url = "https://example.test/fixture"

    def __init__(self, dialogs):
        self.pending = list(dialogs)
        self.responses = asyncio.Queue()
        self.answers = []
        self.clicks = 0
        self.blocked = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        return json.dumps(await self.responses.get())

    async def close(self):
        pass

    def _advance(self):
        if self.pending:
            kind, message = self.pending.pop(0)
            self.responses.put_nowait({"method": "Page.javascriptDialogOpening",
                                       "params": {"type": kind, "message": message, "defaultPrompt": "unused"}})
        else:
            self.responses.put_nowait({"id": self.blocked, "result": {"result": {"value": {
                "status": "observed", "after": {"url": self.url, "title": "Page", "text": "done"},
            }}}})
            self.blocked = None

    async def send(self, raw):
        message = json.loads(raw)
        method, params = message["method"], message.get("params", {})
        result = {}
        if method == "Page.getFrameTree":
            result = {"frameTree": {"frame": {"id": "main", "url": self.url}}}
        elif method == "Page.createIsolatedWorld":
            result = {"executionContextId": 11}
        elif method == "Page.handleJavaScriptDialog":
            self.answers.append(params)
            self._advance()  # Chrome can unblock evaluation before the command acknowledgement.
        elif method == "Runtime.evaluate":
            expression = params["expression"]
            if expression.startswith('globalThis.__astraBrowserPage("click"'):
                self.clicks += 1
                self.blocked = message["id"]
                self._advance()
                return
            if expression == "window.location.href":
                result = {"result": {"value": self.url}}
            elif expression.startswith("document.body"):
                result = {"result": {"value": "ready" if self.blocked is None else "blocked"}}
        self.responses.put_nowait({"id": message["id"], "result": result})


@pytest.mark.parametrize(("kind", "accept"), [
    ("alert", True), ("confirm", False), ("prompt", False), ("beforeunload", False),
])
def test_cdp_click_answers_dialog_and_returns_its_message_only_with_this_action(monkeypatch, kind, accept):
    async def scenario():
        peer = _DialogSocket([(kind, "确认这一步？")])
        monkeypatch.setattr("agent.runtime.cdp_backend._open_cdp_websocket", AsyncMock(return_value=peer))
        conn = CdpConnection("", timeout=5, page_ws_url="ws://fake")
        await conn.start()
        try:
            result = json.loads(await asyncio.wait_for(conn.click("#next"), timeout=1))
            assert result["status"] == "observed" and result["after"]["text"] == "done"
            assert result["dialogs"] == [{"type": kind, "message": "确认这一步？",
                                           "action": "accepted" if accept else "dismissed"}]
            assert peer.answers == [{"accept": accept}] and peer.clicks == 1
            assert await conn.get_text() == "ready"
            assert "dialogs" not in json.loads(await conn.click("#other"))
            assert not conn._pending
        finally:
            await conn.close()

    asyncio.run(scenario())


def test_browser_click_preserves_multiple_dialog_receipts_without_replaying_input(tmp_path, monkeypatch):
    from agent.runtime.browser_session import BrowserSessionManager
    from agent.runtime.tools.browser import register_browser_tools
    from agent.runtime.tools.registry import ToolRegistry

    async def scenario():
        peer = _DialogSocket([("alert", "Please review"), ("confirm", "Proceed with submission?")])
        monkeypatch.setattr("agent.runtime.cdp_backend._open_cdp_websocket", AsyncMock(return_value=peer))
        conn = CdpConnection("", timeout=5, page_ws_url="ws://fake")
        await conn.start()
        try:
            registry = ToolRegistry()
            backend = CdpBrowserBackend("/fake/chrome")
            manager = BrowserSessionManager(path=tmp_path / "browser.db")
            register_browser_tools(registry, manager=manager, backend=backend)
            session = manager.create_session()
            manager.lifecycle.active["session_id"] = session.session_id
            tab = manager.open_tab(session.session_id, peer.url)
            backend._connections[tab.tab_id] = conn
            result = await asyncio.wait_for(registry.execute("browser_click", {"selector": "#next"}), timeout=1)
            assert not result["error"] and "Please review" in result["output"]
            assert "Proceed with submission?" in result["output"] and "dismissed" in result["output"]
            assert peer.answers == [{"accept": True}, {"accept": False}] and peer.clicks == 1
            assert await conn.get_text() == "ready" and not conn._pending
        finally:
            await conn.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_missing_dialog_acknowledgement_is_not_retried_and_leaves_no_pending_calls(monkeypatch, cancel):
    class NoAck(_DialogSocket):
        async def send(self, raw):
            message = json.loads(raw)
            if message["method"] != "Page.handleJavaScriptDialog":
                return await super().send(raw)
            self.answers.append(message["params"])
            sent.set()
            if not cancel:
                self._advance()

    async def scenario():
        peer = NoAck([("confirm", "x" * 5000)])
        monkeypatch.setattr("agent.runtime.cdp_backend._open_cdp_websocket", AsyncMock(return_value=peer))
        conn = CdpConnection("", timeout=5, page_ws_url="ws://fake")
        await conn.start()
        try:
            call = asyncio.create_task(conn.click("#next"))
            await asyncio.wait_for(sent.wait(), timeout=1)
            if cancel:
                call.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await call
            else:
                result = json.loads(await asyncio.wait_for(call, timeout=1))
                [dialog] = result["dialogs"]
                assert dialog["action"] == "unconfirmed" and dialog["truncated"] and len(dialog["message"]) < 5000
            assert peer.answers == [{"accept": False}] and peer.clicks == 1
            assert not conn._pending and not conn._dialog_tasks
        finally:
            await conn.close()

    sent = asyncio.Event()
    asyncio.run(scenario())


def test_idle_attached_page_does_not_answer_human_dialogs(monkeypatch):
    async def scenario():
        peer = _DialogSocket([])
        monkeypatch.setattr("agent.runtime.cdp_backend._open_cdp_websocket", AsyncMock(return_value=peer))
        conn = CdpConnection("", headless=False, page_ws_url="ws://fake")
        await conn.start()
        try:
            opened = conn._event_future("Page.javascriptDialogOpening")
            peer.responses.put_nowait({"method": "Page.javascriptDialogOpening",
                                        "params": {"type": "alert", "message": "User's dialog"}})
            await asyncio.wait_for(opened, timeout=1)
            assert not peer.answers and not conn._dialog_tasks
        finally:
            await conn.close()

    asyncio.run(scenario())


class _DelayedDialogSocket(_DialogSocket):
    """Chrome suspends renderer commands until a late script dialog is resolved."""

    def __init__(self, *, acknowledge=True):
        super().__init__([])
        self.modal = False
        self.resumed = asyncio.Event()
        self.acknowledge = acknowledge
        self.waiting = []

    def open_dialog(self, kind):
        self.modal = True
        self.responses.put_nowait({"method": "Page.javascriptDialogOpening",
                                   "params": {"type": kind, "message": "after the click"}})

    async def dismiss(self):
        self.modal = False
        self.responses.put_nowait({"method": "Page.javascriptDialogClosed", "params": {}})
        for raw in self.waiting:
            await self.send(raw)
        self.waiting.clear()
        self.resumed.set()

    async def send(self, raw):
        command = json.loads(raw)
        if command["method"] == "Page.handleJavaScriptDialog":
            self.answers.append(command["params"])
            await self.dismiss()
            if self.acknowledge:
                self.responses.put_nowait({"id": command["id"], "result": {}})
        elif self.modal:
            self.waiting.append(raw)
        elif command.get("params", {}).get("expression", "").startswith('globalThis.__astraBrowserPage("snapshot"'):
            self.responses.put_nowait({"id": command["id"], "result": {"result": {"value": {"text": "ready"}}}})
        else:
            await super().send(raw)


@pytest.mark.parametrize("kind", ["alert", "confirm", "prompt", "beforeunload"])
def test_late_headless_dialog_unblocks_page_and_is_reported_once(monkeypatch, kind):
    async def scenario():
        peer = _DelayedDialogSocket()
        monkeypatch.setattr("agent.runtime.cdp_backend._open_cdp_websocket", AsyncMock(return_value=peer))
        conn = CdpConnection("", timeout=5, page_ws_url="ws://fake")
        await conn.start()
        try:
            result = json.loads(await conn.click("#go"))
            assert result["status"] == "observed" and "dialogs" not in result
            peer.open_dialog(kind)  # the caller has already received its click receipt
            assert await asyncio.wait_for(conn.get_text(), 1) == "ready"
            read = await asyncio.wait_for(conn.page_operation("snapshot", {}), 1)
            assert read["text"] == "ready"
            assert read["prior_dialogs"] == [{"type": kind, "message": "after the click",
                                               "action": "accepted" if kind == "alert" else "dismissed"}]
            assert "prior_dialogs" not in await conn.page_operation("snapshot", {})
            assert peer.answers == [{"accept": kind == "alert"}] and peer.clicks == 1
        finally:
            await conn.close()

    asyncio.run(scenario())


def test_visible_browser_late_dialog_waits_for_the_person_without_stalling_reads(monkeypatch):
    async def scenario():
        peer = _DelayedDialogSocket()
        monkeypatch.setattr("agent.runtime.cdp_backend._open_cdp_websocket", AsyncMock(return_value=peer))
        conn = CdpConnection("", timeout=5, page_ws_url="ws://fake", headless=False)
        await conn.start()
        try:
            await conn.click("#go")
            peer.open_dialog("confirm")
            with pytest.raises(RuntimeError, match="dialog"):
                await asyncio.wait_for(conn.get_text(), 1)
            with pytest.raises(RuntimeError, match="dialog"):
                await asyncio.wait_for(conn.get_text(), 1)
            assert peer.clicks == 1 and not peer.answers
            closed = conn._event_future("Page.javascriptDialogClosed")
            await peer.dismiss()
            await asyncio.wait_for(closed, 1)
            assert await conn.get_text() == "ready"
        finally:
            await conn.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("headless", [False, True])
def test_queued_previous_dialog_does_not_belong_to_the_next_click(monkeypatch, headless):
    async def scenario():
        peer = _DelayedDialogSocket()
        monkeypatch.setattr("agent.runtime.cdp_backend._open_cdp_websocket", AsyncMock(return_value=peer))
        conn = CdpConnection("", timeout=2, page_ws_url="ws://fake", headless=headless)
        await conn.start()
        try:
            await conn.click("#go")
            # Do not yield to the reader before the next write starts its preflight.
            peer.open_dialog("confirm")
            result = json.loads(await conn.click("#next"))
            assert "dialogs" not in result
            if headless:
                assert peer.answers == [{"accept": False}] and peer.clicks == 2
                assert result["prior_dialogs"] == [{"type": "confirm", "message": "after the click",
                                                   "action": "dismissed"}]
            else:
                assert result["status"] == "error" and "dialog" in result["message"]
                assert peer.clicks == 1 and not peer.answers
                closed = conn._event_future("Page.javascriptDialogClosed")
                await peer.dismiss()
                await asyncio.wait_for(closed, 1)
                assert await conn.get_text() == "ready"
                assert peer.clicks == 1 and not peer.answers
        finally:
            await conn.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("close_immediately", [False, True])
def test_closing_after_late_dialog_without_ack_does_not_repeat_or_leak_a_task(monkeypatch, close_immediately):
    async def scenario():
        peer = _DelayedDialogSocket(acknowledge=False)
        monkeypatch.setattr("agent.runtime.cdp_backend._open_cdp_websocket", AsyncMock(return_value=peer))
        conn = CdpConnection("", timeout=5, page_ws_url="ws://fake")
        await conn.start()
        try:
            await conn.click("#go")
            peer.open_dialog("prompt")
            await asyncio.wait_for(peer.resumed.wait(), 1)
            if not close_immediately:
                read = await asyncio.wait_for(conn.page_operation("snapshot", {}), 1)
                assert read["prior_dialogs"][0]["action"] == "unconfirmed"
                async with asyncio.timeout(1):
                    while conn._dialog_tasks:
                        await asyncio.sleep(0.01)
                assert not conn._pending
        finally:
            await asyncio.wait_for(conn.close(), 1)
        assert peer.answers == [{"accept": False}]
        assert not conn._pending and not conn._dialog_tasks

    asyncio.run(scenario())


def test_main_frame_navigation_drops_old_dialog_receipts(monkeypatch):
    async def scenario():
        peer = _DelayedDialogSocket()
        monkeypatch.setattr("agent.runtime.cdp_backend._open_cdp_websocket", AsyncMock(return_value=peer))
        conn = CdpConnection("", timeout=5, page_ws_url="ws://fake")
        await conn.start()
        try:
            await conn.click("#go")
            peer.open_dialog("alert")
            await asyncio.wait_for(peer.resumed.wait(), 1)
            changed = conn._event_future("Page.frameNavigated")
            peer.responses.put_nowait({"method": "Page.frameNavigated", "params": {"frame": {"id": "main"}}})
            await asyncio.wait_for(changed, 1)
            assert "prior_dialogs" not in await conn.page_operation("snapshot", {})
            assert peer.answers == [{"accept": True}]
        finally:
            await conn.close()

    asyncio.run(scenario())
