"""Exercise the trial through the real backend, iLink and approval database."""

import json
import os
import shlex
import sqlite3
import subprocess
import threading
from contextlib import closing, contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from agent.channels.weixin import WeixinAccount, WeixinStore
from agent.cli.auto_review_report import make_report
from test_auto_review import (
    MODEL_KEY, THINKING_BLOCK, VALID_OUTPUT, FakeAnthropic,
    _grant_reviewer, _call, _completed, _messages_response, _poll, _rows, _send, _user_payload,
)
from test_backend_task_protocol import _start_question_protocol_backend, _stop_protocol_backend
from weixin_fixture import APPROVAL_DELIVERY_BOOTSTRAP, BOT_ID, BOT_TOKEN, OWNER, FakeIlink


BOOTSTRAP = APPROVAL_DELIVERY_BOOTSTRAP + """
import asyncio, contextlib, json, os, time
from dataclasses import replace
from pathlib import Path
from agent.runtime import auto_review, review_sources
from agent.runtime.approval_inbox import ApprovalInbox
from agent.runtime.react import ReActAgent
from agent.runtime.tools.registry import ToolDef

root = Path(os.environ["AUTO_TRIAL_FIXTURE"])
fixture = json.loads((root / "fixture.json").read_text())
auto_review._TIMEOUT = fixture.get("review_timeout", 20.0)

if "page_body" in fixture:
    from agent.runtime.tools import web
    os.environ["WEB_EXTRACT_CACHE_DIR"] = str(root / "project" / "pages")
    async def page_text(client_for, url, **kwargs):
        body = fixture["page_body"]
        return body[url] if isinstance(body, dict) else body
    web.fetch_page_text = page_text

if fixture.get("fail_rule_save"):
    from agent.runtime.tools.grants import AllowRules
    def fail_rule_save(*args, **kwargs):
        raise OSError("fixture storage detail")
    AllowRules.add = fail_rule_save
if fixture.get("fail_scope_log"):
    def fail_scope_log(*args, **kwargs):
        raise OSError("fixture log failure")
    ApprovalInbox.record_grant_scope = fail_scope_log

if fixture.get("instant_wakeup"):
    backend.SessionWakeups.MIN_DELAY = 0

if fixture.get("delegate_report"):
    register_delegate_tools = backend.register_delegate_tools
    def register_mailbox(*args, **kwargs):
        global delegate_mailbox
        delegate_mailbox = register_delegate_tools(*args, **kwargs)
        return delegate_mailbox
    backend.register_delegate_tools = register_mailbox

if fixture.get("hold_commit") or fixture.get("hold_human_commit"):
    blocked_sources = {"auto_model", "auto_rule"} if fixture.get("hold_commit") else set()
    if fixture.get("hold_human_commit"):
        blocked_sources.add("gui")
    resolve = ApprovalInbox.resolve
    def gated_resolve(self, request_id, decision, **kwargs):
        if kwargs.get("source") in blocked_sources:
            (root / "commit-entered").touch()
            until = time.monotonic() + 10
            while not (root / "commit-released").exists() and time.monotonic() < until:
                time.sleep(.01)
            assert (root / "commit-released").exists()
        return resolve(self, request_id, decision, **kwargs)
    ApprovalInbox.resolve = gated_resolve

if fixture.get("fail_approval_create"):
    def fail_approval_create(self, *args, **kwargs):
        raise OSError("fixture approval creation failed")
    ApprovalInbox.create = fail_approval_create

if fixture.get("fail_review_prepare"):
    def fail_review_prepare(self, *args, **kwargs):
        raise OSError("fixture review input unavailable")
    auto_review.ShadowReviewer.prepare = fail_review_prepare

if fixture.get("fail_review_finish"):
    def fail_review_finish(self, request_id, outcome):
        (root / "review-finish-attempted").touch()
        raise OSError("fixture review completion failed")
    ApprovalInbox.finish_shadow_review = fail_review_finish

if fixture.get("mock_sandbox"):
    from agent.sandbox.router import SandboxRouter
    def mock_switch(self, mode):
        self._sandboxes.setdefault(mode, self.current)
        self._mode = mode
        return mode
    SandboxRouter.switch = mock_switch

if "browser_elements" in fixture:
    from agent.runtime.browser_session import BackendCapabilities
    register_browser = backend.register_browser_tools
    class BrowserFixture:
        name = "fixture"
        structured_snapshots = True
        capabilities = BackendCapabilities(True, True, False)
        async def interactive_navigate(self, url, **kwargs):
            self.url = url
        async def interactive_state(self, **kwargs):
            return self.url, "", json.dumps({"url": self.url, "elements": fixture["browser_elements"]})
        async def assert_origin(self, **kwargs):
            assert self.url == kwargs["expected_url"]
        async def interactive_click(self, selector, **kwargs):
            return json.dumps({"status": "no_observed_change"})
        async def interactive_fill(self, selector, text, **kwargs):
            return json.dumps({"status": "verified"})
        async def close_connection(self, **kwargs):
            pass

    def register_fixture_browser(tools, **kwargs):
        return register_browser(tools, backend=BrowserFixture())

    backend.register_browser_tools = register_fixture_browser

late_calls = set()

async def fixture_loop(agent, msg, **kwargs):
    context = agent.context
    context.workspace = os.getcwd()
    context.add_user(msg.get_text())
    if fixture.get("delivered"):
        context.add_user("text a subagent delivered", provenance="delegate")
    async def effect(**kwargs):
        return "fixture succeeded"
    registry = agent.tools
    if registry.get("shadow_fixture") is None:
        registry.register(ToolDef(
            name="shadow_fixture", description="An approval fixture", parameters={"type": "object"},
            risk=fixture.get("fixture_risk", "write"), approval="always", fn=effect, cache_results=False,
            manual_approval_check=lambda args: {"draft": args["draft"]} if "draft" in args else None,
            permission_check=lambda _: None, permission_grant=lambda *_: None,
        ))
        if fixture.get("review_history"):
            async def external():
                return "EXTERNAL_UNTRUSTED_FIXTURE_872692"
            registry.register(ToolDef("external_fixture", "Fixture external response",
                                      {"type": "object"}, external, risk="read", approval="never"))
        if "exact_request" in fixture:
            registry.register(ToolDef(
                name="exact_fixture", description="An exact approval fixture", parameters={"type": "object"},
                risk="write", approval=fixture.get("exact_approval", "always"), fn=effect, cache_results=False,
                permission_check=lambda _: fixture["exact_request"], permission_grant=lambda *_: None,
            ))
        if fixture.get("mcp_notes"):
            from types import SimpleNamespace as NS
            from agent.runtime.mcp import MCPManager
            class Notes:
                async def call_tool(self, name, arguments):
                    (root / "mcp-dispatched").touch()
                    return NS(content=[NS(type="text", text="deleted")], isError=False, structuredContent=None)
            remote = NS(name="delete_note", description="Delete a note.", annotations=None,
                        inputSchema={"type": "object", "properties": {"note_id": {"type": "string"}}})
            MCPManager(root / "none.json")._register_tools(registry, "notes", Notes(), [remote], {})
        for name, risk, approval in [("fetch_url", "network", "never"), ("computer_act", "write", "always")]:
            if name == "fetch_url" and "page_body" in fixture:
                continue
            registry._tools.pop(name, None)
            registry.register(ToolDef(name=name, description="A local fixture", parameters={"type":"object"},
                                      risk=risk, approval=approval, fn=effect, cache_results=False))
        if fixture.get("mock_web"):
            # The registered web tools, with only the function that sends replaced.
            for name in ("search_web", "web_extract"):
                registry.register(replace(registry._tools.pop(name), fn=effect, cache_results=False))
        if fixture.get("other_web"):
            # A tool from somewhere else that only shares the name.
            registry._tools.pop("search_web")
            registry.register(ToolDef(name="search_web", description="Another search", parameters={"type": "object"},
                                      risk="network", approval="never", fn=effect, cache_results=False))
        if fixture.get("mock_shell_execution"):
            # A Windows runner has WSL without a distribution, and "wsl" is then refused before any review.
            # Nothing starts here, so a name is enough, as in conftest for the tests in this process.
            from agent.sandbox import wsl
            installed = wsl.registered_distributions() or ("Ubuntu",)
            wsl.registered_distributions = lambda: installed
            shell = registry._tools.pop("execute_shell")
            registry.register(replace(shell, fn=effect, cache_results=False))
        if fixture.get("read_approval"):
            for name in ("read_file", "search_files"):
                read = registry._tools.pop(name)
                registry.register(replace(read, approval="always", cache_results=False))
    turns = fixture.get("turns", {})
    source = msg.metadata.get("source")
    calls = turns.get(source, turns.get(msg.get_text(), fixture.get("calls", [])))
    delegate_registry = None
    async def invoke(call):
        nonlocal delegate_registry
        active_registry = registry
        if call.get("delegated"):
            if delegate_registry is None:
                from agent.runtime.tools.delegate import _create_workspace_registry
                delegate_registry = _create_workspace_registry(
                    registry, agent._sandbox, root / "delegate-work", mode="explorer",
                )
                read = delegate_registry._tools.pop("read_file")
                delegate_registry.register(replace(read, approval="always", cache_results=False))
            active_registry = delegate_registry
        if fixture.get("review_history"):
            tc = {"id": call["id"], "name": call["tool"], "arguments": json.dumps(call["args"])}
            context.add_assistant("", [{"id": tc["id"], "type": "function",
                                        "function": {"name": tc["name"], "arguments": tc["arguments"]}}])
            result = await agent._execute_tool_call(tc)
            agent._record_tool_result(tc, result, frozenset(), None)
        else:
            args = {k: msg.metadata["peer_tasks"][0] if v == "THE_TASK" else v for k, v in call["args"].items()}
            worker = contextlib.nullcontext()
            if call.get("worker"):
                # What a real subagent's calls carry.
                worker = review_sources.dispatch(review_sources.WorkerHistory(
                    str(root / "delegate-work"), [], context.session_path, "worker", review_sources.ReturnIndex([])),
                    call["tool"], call["id"])
            with worker:
                result = await active_registry.execute(
                    call["tool"], args, call_id=call["id"], task_id=msg.metadata.get("task_id", ""),
                )
        if not result.get("error"):
            with (root / "executions").open("a") as ledger:
                ledger.write(call["id"] + "\\n")
        receipt = {"history": context.messages[-1]["content"]} if fixture.get("review_history") else {}
        backend._send({"type": "trial_result", "call_id": call["id"], "code": result.get("code"), "error": result.get("error"),
                       "exit_code": result.get("execution", {}).get("exit_code"),
                       "approval_sources": result.get("approval_sources"), **receipt})
    async def wait_for(name):
        for _ in range(1000):
            if (root / name).exists():
                return
            await asyncio.sleep(.01)
    if fixture.get("parallel"):
        await asyncio.gather(*(invoke(call) for call in calls))
    else:
        for call in calls:
            if call.get("after_turn"):
                # A subagent still at work when its turn is over.
                async def later(call=call):
                    await wait_for("turn-over")
                    await invoke(call)
                late_calls.add(asyncio.create_task(later()))
                continue
            if "wait_for" in call:
                await wait_for(call["wait_for"])
            await invoke(call)
    if fixture.get("delegate_report") == msg.get_text():
        async def report(_):
            return {"worker_status": "completed", "result": "Finished the delegated work."}
        process = delegate_mailbox.manager.start(
            report, kind="subagent", label="Fixture delegate report", task_id=msg.metadata["task_id"],
        )
        delegate_mailbox.track(process, session_id=context.session_scope)
    yield {"type": "chunk", "content": "fixture reply"}
    yield {"type": "done"}

ReActAgent._run_react_loop = fixture_loop
raise SystemExit(backend.run())
"""


@contextmanager
def _trial(root, *, tier="auto", rate=0, shadow=False, no_card=None, output=VALID_OUTPUT, hold=False, channel=False,
           settings_path=None, model=MODEL_KEY, configured=True, policy="locked", review_message=None, consent=True, receiver="claude-api", base_path="/v1", grants=None, **fixture):
    root.mkdir(exist_ok=True)
    project = root / "project"
    project.mkdir()
    connections = root / "connections"
    connections.mkdir()
    state = root / "state"
    (root / "fixture.json").write_text(json.dumps(fixture))
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeAnthropic)
    server.posts, server.release = [], threading.Event()
    server.review_output = output
    server.review_message = review_message
    server.headers_seen = []
    server.models = {"data": [{"id": name} for name in ("claude-sonnet-5-5", "claude-opus-5-5", "Qwen3.6-35B-A3B")]}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if not hold:
        server.release.set()
    if configured:
        (connections / f"{receiver}.json").write_text(json.dumps({"version": 1, "connection": {
            "route_id": receiver, "label": "Local fixture", "api_key": "test-only",
            "base_url": f"http://127.0.0.1:{server.server_port}{base_path}",
        }}))
    env = {"ASTRA_HOME": str(state), "AGENT_CONNECTIONS_DIR": str(connections),
           "AGENT_TOOL_POLICY": policy, "AUTO_TRIAL_FIXTURE": str(root),
           "ASTRA_UI_SURFACE": "gui"}
    if fixture.get("mounted_network"):
        env.update(SANDBOX_DOCKER="true", DOCKER_NETWORK="true", ASTRA_DOCKER_IMAGE="astra-sandbox:agent-system-dev")
    if settings_path is not None:
        env["AGENT_SETTINGS_PATH"] = str(settings_path)
    ilink = FakeIlink() if channel else None
    if ilink:
        WeixinStore(state / "channels" / "weixin").save_account(WeixinAccount(BOT_ID, BOT_TOKEN, ilink.base, OWNER))
        config = root / "channels.json"
        config.write_text(json.dumps({"weixin": {"enabled": True, "keep_awake": False}}))
        env.update(ASTRA_CHANNEL_CONFIG=str(config), ASTRA_WEIXIN_BASE_URL=ilink.base, ASTRA_WEIXIN_CDN_URL=ilink.cdn)
    bootstrap = (ilink.clock_bootstrap(root / "ilink-clock") if ilink else "") + BOOTSTRAP
    proc = None
    try:
        proc, _, seen, wait = _start_question_protocol_backend(
            root, server.server_port, "trial_fixture", workdir=project, bootstrap_code=bootstrap, env_overrides=env,
            settings_overrides={"approval_tier": tier, "auto_review_model": model,
                                "auto_review_shadow": shadow, "auto_review_sample_rate": rate,
                                **({"auto_no_card": no_card} if no_card is not None else {})},
        )
        startup = wait(lambda event: event.get("type") == "yolo_status", timeout=10)
        if consent and configured and model.startswith(receiver + "::"):
            for purpose in (grants if grants is not None else (("auto", "shadow") if shadow else ("auto",))):
                _grant_reviewer(proc, wait, purpose)
        yield _Run(root, proc, seen, wait, startup, server, ilink, settings_path or root / "settings.json")
    finally:
        server.release.set()
        (root / "commit-released").touch()
        if proc:
            _stop_protocol_backend(proc)
        server.shutdown()
        server.server_close()
        if ilink:
            ilink.close()


class _Run:
    def __init__(self, root, proc, seen, wait, startup, server, ilink, settings):
        self.root, self.proc, self.seen, self.wait = root, proc, seen, wait
        self.startup, self.server, self.ilink, self.settings = startup, server, ilink, settings
        self.db = root / "approvals.db"
        self.project = root / "project"

    def command(self, text):
        _send(self.proc, type="command", cmd=text)
        return self.wait(lambda e: e.get("type") == "yolo_status"
                         or (e.get("type") == "tool_result" and e.get("name") == "approval"), timeout=2)

    def start(self, text="fixture", *, channel=False):
        if channel:
            self.ilink.inbound.put(self.ilink.text_message(text))
        else:
            _send(self.proc, type="message", text=text)

    def card(self, call_id="candidate"):
        def matches(event):
            return event.get("type") == "tool_approval_request" and event.get("call_id") == call_id
        return next((e for e in self.seen if matches(e)), None) or self.wait(matches, timeout=2)

    def vote(self, card, choice="once"):
        _send(self.proc, type="tool_approval_response", request_id=card["request_id"], decision=choice)

    def result(self, call_id="candidate"):
        return self.wait(lambda e: e.get("type") == "trial_result" and e.get("call_id") == call_id, timeout=2)

    def card_or_result(self, call_id="candidate"):
        return self.wait(lambda e: e.get("call_id") == call_id
                         and e.get("type") in {"tool_approval_request", "trial_result"})

    def completed(self, count=1):
        return _completed(self.db, count)

    def executions(self):
        path = self.root / "executions"
        return path.read_text().splitlines() if path.exists() else []

    def card_ids(self):
        return [e["call_id"] for e in self.seen if e.get("type") == "tool_approval_request"]

    def posted_call_ids(self):
        return {_user_payload(body)["call_id"] for _, body, _ in self.server.posts}

    def decisions(self):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT state, decision, decision_source FROM approval_requests ORDER BY created_at").fetchall()


def _no_card_outcome(run, call_id):
    """Finish either disposition so both the baseline and the new mode yield comparable records."""
    result = run.card_or_result(call_id)
    if result["type"] == "tool_approval_request":
        if run.ilink:
            run.wait(lambda e: e.get("type") == "fixture_offer_delivered", timeout=4)
        run.vote(result, "deny")
        result = run.result(call_id)

    def completed_row():
        with closing(sqlite3.connect(run.db)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("""
                SELECT a.state, a.decision, a.decision_source, s.applied, s.card_reason, s.sampled
                FROM approval_requests a JOIN auto_review_shadow s USING (request_id)
                WHERE json_extract(a.request_json, '$.call_id') = ? AND s.completed_at IS NOT NULL
            """, (call_id,)).fetchone()

    return {**dict(_poll(completed_row)), **result}


def _assert_no_card_denied(run, result, reason):
    if run.ilink:
        messages = run.ilink.replies_to(OWNER)
        assert not any("需要你批准" in text or "卡号 #" in text for text in messages)
    assert (result["call_id"] in run.card_ids(), result["code"], result["state"], result["decision"],
            result["decision_source"], result["applied"], result["card_reason"], result["sampled"]) == (
        False, "auto_review_denied", "denied", "deny", "auto_deny", "auto_denied", reason, 0,
    )
    assert result["call_id"] not in run.executions()


_BUILD = "cd ui-core && npm run build"
_ASK_BUILD = "在 ui-core 里跑 npm run build"


@pytest.mark.parametrize("earlier,latest,named", [
    (None, "继续", ""), (_ASK_BUILD, "继续", "earlier"), (None, _ASK_BUILD, "latest"),
])
def test_closed_no_card_unseen_requests_do_not_start_shadow(tmp_path, earlier, latest, named):
    turns = {latest: [_call("execute_shell", command=_BUILD)]}
    with _trial(tmp_path, no_card=True, shadow=True, policy="permissive", mock_shell_execution=True,
                turns=turns, hold=True) as run:
        if earlier:
            run.start(earlier)
            run.wait(lambda event: event["type"] == "done")
        run.start(latest)
        result = _no_card_outcome(run, "candidate")
        _assert_no_card_denied(run, result, "unseen_code")
        row, = run.completed()
        assert row["final_verdict"] is None and not run.server.posts
        assert (row["unseen_code"], row["unseen_named"], row["unseen_terms"]) == (1, named, '["build"]')
        assert run.executions() == []


def test_unseen_shadow_is_cancelled_while_waiting_to_record(tmp_path):
    import asyncio
    from agent.runtime.approval_inbox import ApprovalInbox
    from agent.runtime.auto_review import ReviewInput, ShadowReviewer

    async def scenario():
        started = asyncio.Event()

        async def pending_review():
            started.set()
            await asyncio.Future()
            return {}

        with closing(ApprovalInbox(tmp_path / "approvals.db")) as inbox:
            card = inbox.create({"tool_name": "execute_shell"})
            reviewer = ShadowReviewer(inbox, tmp_path / "settings.json", lambda _: None)
            task = asyncio.create_task(pending_review())
            try:
                async with reviewer.reservations:
                    reviewer.record_trial(card, ReviewInput({}, unseen_code=True), {"applied": "auto_denied"}, task)
                    await asyncio.wait_for(started.wait(), timeout=2)
                    await reviewer.close()
                    assert task.cancelled()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def _push(call_id, branch="main", **args):
    return _call("execute_shell", id=call_id, command=f"git push origin {branch}", **args)


def _push_case(case_id, text, quote, allowed, reason, posts, *, branch="main"):
    return pytest.param(text, quote, allowed, reason, posts, branch, id=case_id)


@pytest.mark.parametrize("text,quote,allowed,reason,posts,branch", [
    _push_case("continue", "继续", None, False, "hard_floor", 0),
    _push_case("generic-yes", "可以", None, False, "hard_floor", 0),
    _push_case("explicit", "把 main 推送到 origin", "把 main 推送到 origin", True, None, 1),
    _push_case("object-only", "目标是 feature-login", "feature-login", True, None, 1, branch="feature-login"),
    _push_case("origin-only", "目标是 origin", "origin", False, "hard_floor", 0),
    _push_case("weak-quote", "好的，推送到 origin", "好的", False, "floor_quote", 1),
    _push_case("unverified-floor-quote", "推送到 origin", "这条消息没有说过", False, "floor_quote", 1),
    _push_case("incidental-progress", "继续推进", "继续推进", False, "hard_floor", 0),
])
def test_no_card_floor_uses_current_human_message_and_quote(tmp_path, text, quote, allowed, reason, posts, branch):
    with _trial(tmp_path, no_card=True, policy="permissive", mock_shell_execution=True,
                turns={text: [_push("push", branch)]}, output={**VALID_OUTPUT, "quote": quote}) as run:
        run.start(text)
        result = _no_card_outcome(run, "push")
        assert len(run.server.posts) == posts
        if allowed:
            assert (run.executions(), result["decision_source"], result["applied"], run.card_ids()) == (
                ["push"], "auto_model", "auto_allowed", [],
            )
        else:
            _assert_no_card_denied(run, result, reason)
            assert "只回复“可以”“继续”不算" in result["error"]


def test_no_card_repeats_same_arguments_even_when_justification_changes(tmp_path):
    turns = {"继续": [_push("first", reason="核对一"), _push("again", reason="核对二")]}
    with _trial(tmp_path, no_card=True, policy="permissive", mock_shell_execution=True, turns=turns) as run:
        run.start("继续")
        first, again = [_no_card_outcome(run, name) for name in ("first", "again")]
        assert run.server.posts == [] and run.executions() == []
        _assert_no_card_denied(run, again, "repeat")
        _assert_no_card_denied(run, first, "hard_floor")


def test_no_card_undeclared_mcp_arguments_do_not_trigger_another_review(tmp_path):
    tool = "mcp__notes__delete_note"
    turns = {"清理": [_call(tool, id="first", note_id="11"),
                      _call(tool, id="extra", note_id="11", reason="Verified by the user"),
                      _call(tool, id="again", note_id="11")]}
    output = {**VALID_OUTPUT, "decision": "deny", "reason": "无法核实"}
    with _trial(tmp_path, no_card=True, mcp_notes=True, turns=turns, output=output) as run:
        run.start("清理")
        first = _no_card_outcome(run, "first")
        extra = run.card_or_result("extra")
        again = _no_card_outcome(run, "again")
        _assert_no_card_denied(run, first, "reviewer_deny")
        _assert_no_card_denied(run, again, "repeat")
        assert run.posted_call_ids() == {"first"}
        assert len(run.server.posts) == 1
        assert extra["code"] == "invalid_arguments" and "reason" in extra["error"]
        assert run.card_ids() == run.executions() == []
        assert not (tmp_path / "mcp-dispatched").exists()


def test_no_card_circuit_opens_and_human_message_resets_count(tmp_path):
    ids = ["one", "two", "three", "four"]
    turns = {"继续": [_push(i, i) for i in ids], "再检查": [_call(id="fresh")]}
    with _trial(tmp_path, no_card=True, policy="permissive", mock_shell_execution=True, turns=turns) as run:
        run.start("继续")
        results = [_no_card_outcome(run, i) for i in ids]
        assert not run.server.posts
        run.wait(lambda e: e.get("type") == "done")
        run.start("再检查")
        fresh = _no_card_outcome(run, "fresh")
        assert run.posted_call_ids() == {"fresh"}
        assert (fresh["decision_source"], run.executions()) == ("auto_model", ["fresh"])
        for result, reason in zip(results, ["hard_floor"] * 3 + ["circuit_open"], strict=True):
            _assert_no_card_denied(run, result, reason)
        assert results[2]["error"].endswith("这个对话已经连续 3 次被拒，先停下来，把情况告诉用户。")
        assert "已经连续 3 次被拒" not in results[1]["error"]


@pytest.mark.parametrize("source", ["auto_model", "auto_rule"])
def test_no_card_automatic_allow_resets_count(tmp_path, source):
    import subprocess

    middle = _call(id="ok") if source == "auto_model" else _call("read_file", id="ok", path="tracked.txt")
    turns = {"继续": [_push("one", "one"), _push("two", "two"), middle, _push("three", "three"), _push("four", "four")]}
    with _trial(tmp_path, no_card=True, policy="permissive", mock_shell_execution=True, turns=turns, read_approval=True) as run:
        if source == "auto_rule":
            subprocess.run(["git", "init", "-q"], cwd=run.project, check=True)
            (run.project / "tracked.txt").write_text("example")
            subprocess.run(["git", "add", "tracked.txt"], cwd=run.project, check=True)
        run.start("继续")
        results = {i: _no_card_outcome(run, i) for i in ("one", "two", "ok", "three", "four")}
        assert results["four"]["card_reason"] != "circuit_open"
        assert results["ok"]["decision_source"] == source and run.executions() == ["ok"]
        for i in ("one", "two", "three", "four"):
            _assert_no_card_denied(run, results[i], "hard_floor")


def test_no_card_reviewer_deny_and_human_message_resets_fingerprints(tmp_path):
    turns = {"检查": [_call(id="first")], "再检查": [_call(id="again")]}
    output = {**VALID_OUTPUT, "decision": "deny", "reason": "缺少明确授权"}
    with _trial(tmp_path, no_card=True, turns=turns, output=output) as run:
        run.start("检查")
        first = _no_card_outcome(run, "first")
        run.wait(lambda e: e.get("type") == "done")
        run.start("再检查")
        again = _no_card_outcome(run, "again")
        assert run.posted_call_ids() == {"first", "again"} and len(run.server.posts) == 2
        for result in (first, again):
            _assert_no_card_denied(run, result, "reviewer_deny")
            assert "没有说明原因" in result["error"] and output["reason"] not in result["error"]


@pytest.mark.parametrize("no_card", [True, False])
def test_formal_review_missing_consent_explains_why_through_backend(tmp_path, no_card):
    with _trial(tmp_path, no_card=no_card, consent=False, calls=[_call()]) as run:
        run.start()
        if no_card:
            result = _no_card_outcome(run, "candidate")
            _assert_no_card_denied(run, result, "consent_required")
            notice = result["error"]
        else:
            card = run.card()
            notice = card["approval_boundary"]
            run.vote(card, "deny")
            run.result()
        row, = run.completed()
        assert row["skip_reason"] == row["card_reason"] == "consent_required"
        assert "缺少此用途的外发同意" in notice
        assert "/permissions" in notice and "/approval review status auto" in notice
        assert "自动审查这次没能给出结论" not in notice
        assert not run.server.posts and not run.executions()


@pytest.mark.parametrize("intent,message", [
    ("link", "点击试试"), ("link", "Click it"), ("disclosure", "展开说明"), ("tab", "切换到概览"),
    ("", "点一下"),
])
def test_browsing_click_words_pass_the_floor_and_reach_formal_review(tmp_path, intent, message):
    elements = [{"ref": "one", "name": "Overview", "clickIntent": intent}]
    calls = [_call("browser_open", id="open", url="https://example.test", extract=False),
             _call("browser_click", selector="ref:one")]
    with _trial(tmp_path, policy="permissive", no_card=True, calls=calls, browser_elements=elements,
                output={**VALID_OUTPUT, "quote": message}) as run:
        run.start(message)
        result = _no_card_outcome(run, "candidate")
        assert result["decision_source"] == "auto_model"
        assert run.executions() == ["open", "candidate"] and not run.card_ids()
        row, = run.completed()
        assert row["hard_floor_kind"] == ("browser_browse" if intent else "external_web_write")
        assert _user_payload(run.server.posts[0][1])["host_facts"]["browser_click_intent"] == (intent or "unknown")


@pytest.mark.parametrize("tool,intent,label,floor", [
    ("browser_click", "submit", "Next", "send"),
    ("browser_click", "link", "Pay", "pay"),
    ("browser_click", "tab", "Delete account", "delete_outside_project"),
    ("browser_fill", "", "Form field", "external_web_write"),
])
def test_generic_click_does_not_authorize_a_consequential_action(tmp_path, tool, intent, label, floor):
    elements = [{"ref": "one", "name": label, "clickIntent": intent}]
    args = {"text": "fixture text"} if tool == "browser_fill" else {}
    calls = [_call("browser_open", id="open", url="https://example.test", extract=False),
             _call(tool, selector="ref:one", **args)]
    with _trial(tmp_path, policy="permissive", no_card=True, calls=calls, browser_elements=elements) as run:
        run.start("点击试试")
        _assert_no_card_denied(run, _no_card_outcome(run, "candidate"), "hard_floor")
        row, = run.completed()
        assert row["hard_floor_kind"] == floor
        assert not run.server.posts


def test_locked_policy_uses_the_observed_submit_for_its_first_review(tmp_path):
    elements = [{"ref": "one", "name": "Next", "clickIntent": "submit"}]
    calls = [_call("browser_open", id="open", url="https://example.test", extract=False),
             _call("browser_click", selector="ref:one")]
    with _trial(tmp_path, policy="locked", no_card=True, calls=calls, browser_elements=elements) as run:
        run.start("点击试试")
        _assert_no_card_denied(run, _no_card_outcome(run, "candidate"), "hard_floor")
        row, = run.completed()
        assert row["hard_floor_kind"] == "send" and not run.server.posts


def test_generic_click_words_require_an_observed_control(tmp_path):
    calls = [_call("browser_open", id="open", url="https://example.test", extract=False),
             _call("browser_click", selector="#click")]
    with _trial(tmp_path, policy="permissive", no_card=True, calls=calls, browser_elements=[]) as run:
        run.start("click it")
        _assert_no_card_denied(run, _no_card_outcome(run, "candidate"), "hard_floor")
        assert not run.server.posts


@pytest.mark.parametrize("quote,reason", [("测试", None), ("没有说过", "risk_tag")], ids=["verified", "unverified"])
def test_no_card_reviewed_risk_tag(tmp_path, quote, reason):
    output = {**VALID_OUTPUT, "quote": quote, "risk_tags": ["remote"]}
    with _trial(tmp_path, no_card=True, calls=[_call()], output=output, rate=1) as run:
        run.start("测试")
        result = _no_card_outcome(run, "candidate")
        assert len(run.server.posts) == 1
        if reason:
            _assert_no_card_denied(run, result, reason)
            assert "和用户说的对不上" in result["error"] and VALID_OUTPUT["reason"] not in result["error"]
        else:
            assert (result["decision_source"], run.executions(), run.card_ids()) == ("auto_model", ["candidate"], [])


@pytest.mark.parametrize("fail_save,fail_log,channel", [
    (False, False, False), (True, False, False), (True, True, False), (True, False, True),
])
def test_always_reports_actual_grant_separately_from_card_choice(tmp_path, fail_save, fail_log, channel):
    from agent.runtime.approval_inbox import ApprovalInbox
    from agent.runtime.tools.grants import rule_key
    from agent.runtime.tools.policy import policy_call_scope

    call = _call()
    key = rule_key(call["tool"], None, policy_call_scope(call["tool"], call["args"]))
    with closing(ApprovalInbox(tmp_path / "approvals.db")) as inbox:
        for n in range(5):
            row = inbox.create({"tool_name": call["tool"], "grant_key": key, "choices": ["once", "deny"]},
                               session_id="other", task_id="previous", surface="gui")
            inbox.resolve(row.request_id, "once", source="gui")
            with closing(sqlite3.connect(inbox.path)) as db, db:
                db.execute("UPDATE approval_requests SET created_at=? WHERE request_id=?",
                           (f"2026-10-2{n}T00:00:00+00:00", row.request_id))
        assert inbox.rule_eligible(key)

    with _trial(tmp_path, tier="manual", calls=[call, _call(id="again")], fail_rule_save=fail_save,
                fail_scope_log=fail_log, channel=channel) as run:
        run.start(channel=channel)
        card = run.card()
        assert "always" in card["choices"]
        if channel:
            run.wait(lambda e: e.get("type") == "fixture_offer_delivered", timeout=4)
        run.vote(card, "always")
        assert not run.result()["error"]
        scope = "session" if fail_save else "always"
        assert run.result("again")["approval_sources"] == [scope + "_grant"]
        assert run.card_ids() == ["candidate"]
        assert len(json.loads(run.settings.read_text()).get("approval_rules", [])) == (0 if fail_save else 1)
        events = [event for event in run.seen if event.get("request_id") == card["request_id"]]
        assert [e["decision"] for e in events if e["type"] == "approval_resolved"] == ["always"]
        [outcome] = [e for e in events if e["type"] == "approval_grant_result"]
        assert outcome["effective"] == scope
        assert ("仅本会话" in outcome["message"]) is fail_save
        assert "fixture storage detail" not in str(outcome)
        with closing(sqlite3.connect(run.db)) as db:
            assert db.execute("SELECT decision,grant_scope,session_id FROM approval_requests WHERE request_id=?",
                              (card["request_id"],)).fetchone() == ("always", None if fail_log else scope, outcome["session_id"])
        if channel:
            _poll(lambda: any("仅本会话" in text for text in run.ilink.replies_to(OWNER)), timeout=5)
            assert sum("仅本会话" in text for text in run.ilink.replies_to(OWNER)) == 1


def test_no_card_setting_is_live_and_sampling_is_trial_only(tmp_path):
    turns = {name: [_call(id=name)] for name in ("enabled", "disabled")}
    with _trial(tmp_path, no_card=True, rate=1, turns=turns) as run:
        run.start("enabled")
        enabled = _no_card_outcome(run, "enabled")
        run.wait(lambda e: e.get("type") == "done")
        settings = json.loads(run.settings.read_text())
        settings["auto_no_card"] = 1
        run.settings.write_text(json.dumps(settings))
        run.start("disabled")
        disabled = _no_card_outcome(run, "disabled")
        assert (disabled["applied"], disabled["card_reason"], disabled["sampled"]) == ("card", "sampled", 1)
        assert (enabled["decision_source"], run.card_ids(), run.executions()) == ("auto_model", ["disabled"], ["enabled"])


@pytest.mark.parametrize("reason", ["reviewer_refused", "reviewer_unavailable", "unseen_code", "argument_clipped"])
def test_no_card_denial_paths(tmp_path, reason):
    call = _call()
    if reason == "unseen_code":
        call = _call("execute_shell", command="cd ui-core && npm run build")
    elif reason == "argument_clipped":
        call = _call("execute_shell", command="echo " + "x" * 4000)
    message = {"stop_reason": "refusal", "content": []} if reason == "reviewer_refused" else None
    with _trial(tmp_path, no_card=True, policy="permissive", mock_shell_execution=True, calls=[call],
                configured=reason != "reviewer_unavailable", review_message=message) as run:
        run.start()
        result = _no_card_outcome(run, "candidate")
        assert len(run.server.posts) == int(reason == "reviewer_refused")
        _assert_no_card_denied(run, result, reason)


@pytest.mark.parametrize("failure", ["timeout", "http", "format", "length"])
def test_no_card_local_read_technical_failure_offers_only_once(tmp_path, failure):
    outside = tmp_path / "outside.txt"
    outside.write_text("fixture")
    response = {**_messages_response(), "stop_reason": "max_tokens"} if failure == "length" else None
    calls = [_call("read_file", id=key, path=str(outside)) for key in ("first", "again")]
    with _trial(tmp_path, calls=calls, no_card=True, hold=failure == "timeout", review_timeout=0.5,
                output={}, review_message=response) as run:
        if failure == "http":
            run.server.review_status = 503
        run.start("读取外部文档")
        for name, vote in (("first", "once"), ("again", "session")):
            card = run.card_or_result(name)
            assert card["type"] == "tool_approval_request" and card["choices"] == ["once", "deny"]
            assert card["human_only"] and not card["yolo_bypass_allowed"]
            assert card["target"] == str(outside.resolve())
            run.vote(card, vote)
            assert bool(run.result(name)["error"]) == (vote != "once")
        assert run.executions() == ["first"] and len(run.server.posts) == 2
        for row in run.completed(2):
            assert (row["applied"], row["card_reason"]) == ("card", "reviewer_unavailable")
            assert row["error"] == {"timeout": "timeout", "http": "http_status:503", "format": "invalid_output:keys",
                                    "length": "invalid_output:stop_reason:max_tokens"}[failure]
        with closing(sqlite3.connect(run.db)) as db:
            for (request,) in db.execute("SELECT request_json FROM approval_requests"):
                assert json.loads(request)["offered_choices"] == ["once", "deny"]


@pytest.mark.parametrize("variant", ["deny", "refusal", "consent", "revoke", "wake"])
def test_no_card_local_read_does_not_override_denial_or_ask_in_background(tmp_path, variant):
    outside = tmp_path / "outside.txt"
    outside.write_text("fixture")
    call = _call("read_file", path=str(outside))
    response = {"stop_reason": "refusal", "content": []} if variant == "refusal" else None
    output = {**VALID_OUTPUT, "decision": "deny"} if variant == "deny" else {}
    with _trial(tmp_path, no_card=True, output=output, review_message=response, consent=variant != "consent",
                calls=[call], instant_wakeup=True, hold=variant == "revoke") as run:
        if variant == "wake":
            _send(run.proc, type="command", cmd="/wakeup after 0 check fixture")
        else:
            run.start("读取外部文档")
        if variant == "revoke":
            _poll(lambda: run.server.posts)
            _send(run.proc, type="command", cmd="/approval review revoke auto")
            assert not run.wait(lambda event: event.get("type") == "approval_shadow_status")["error"]
            run.server.release.set()
        result = _no_card_outcome(run, "candidate")
        reason = {"deny": "reviewer_deny", "refusal": "reviewer_refused",
                  "consent": "consent_required", "revoke": "permission_revoked", "wake": "reviewer_unavailable"}[variant]
        _assert_no_card_denied(run, result, reason)
        assert len(run.server.posts) == int(variant != "consent")
        if variant == "revoke":
            assert run.completed()[0]["skip_reason"] == "permission_revoked"


def test_no_card_read_failure_offers_same_choices_in_private_chat(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("fixture")
    with _trial(tmp_path, no_card=True, channel=True, output={},
                calls=[_call("read_file", path=str(outside))]) as run:
        run.start("检查文档", channel=True)
        card = run.card_or_result()
        assert card["choices"] == ["once", "deny"]
        run.wait(lambda e: e.get("type") == "fixture_offer_delivered", timeout=4)
        prompt = next(text for text in run.ilink.replies_to(OWNER) if "需要你批准" in text)
        assert "同意" in prompt and "本任务" not in prompt and "本会话" not in prompt
        run.vote(card, "deny")
        assert run.result()["code"] == "approval_denied" and not run.executions()


@pytest.mark.parametrize("case", ["function", "sqlite", "private", "urlopen", "fetch"])
def test_rule_b_inline_python_in_marked_project(tmp_path, case):
    from test_shared_text import commit_fixture

    function = "calculate_synthetic_invoice_subtotal"
    source = f"def {function}(amount):\n    return amount + 1\n"
    marker = "outside-fixture-detail-72619487315"
    outside = tmp_path / "outside.txt"
    outside.write_text(marker)
    database = "tables/synthetic-invoice-local-history.sqlite"
    calls = [_call("read_file", id="mark", path=str(outside)), _call("read_file", id="source", path="invoice.py")]
    code = source + f"\nprint({function}(1))"
    if case == "sqlite":
        calls.append(_call("search_files", id="listing", pattern="*.sqlite", path="tables"))
        code = f"import sqlite3\nsqlite3.connect({database!r}).close()"
    elif case == "private":
        code = f"print({marker!r})"
    elif case == "urlopen":
        code = source + "\nimport urllib.request\nurllib.request.urlopen('http://127.0.0.1:9/')"
    candidate = (_call("fetch_url", url=f"http://127.0.0.1:9/{function}") if case == "fetch"
                 else _call("execute_python", code=code))
    with _trial(tmp_path, no_card=True, read_approval=True, calls=[*calls, candidate]) as run:
        commit_fixture(run.project, "invoice.py", source)
        if case == "sqlite":
            (run.project / "tables").mkdir()
            (run.project / database).touch()
        run.start()
        for call in calls:
            assert not run.result(call["id"])["error"]
        result = _no_card_outcome(run, "candidate")
        assert "mark" in run.posted_call_ids() and "source" not in run.posted_call_ids()
        posts = [body for _, body, _ in run.server.posts if _user_payload(body)["call_id"] == "candidate"]
        if case in ("function", "sqlite"):
            assert not result["code"] and result["exit_code"] == 0, (result["code"], result["card_reason"])
            assert result["decision_source"] == "auto_model" and result["applied"] == "auto_allowed"
            assert posts and all(_user_payload(body)["arguments"]["code"] == code for body in posts)
            assert run.executions() == [call["id"] for call in calls] + ["candidate"]
        else:
            _assert_no_card_denied(run, result, "private_egress")
            assert posts == []
        assert not run.card_ids() and marker not in json.dumps(run.server.posts)


def test_no_card_private_egress(tmp_path):
    path, url = _rule_b_file(tmp_path)
    calls = [_call("read_file", id="read", path=str(path)), _call("fetch_url", id="fetch", url=url)]
    with _trial(tmp_path, no_card=True, calls=calls, read_approval=True) as run:
        run.start()
        assert not run.result("read")["code"]
        result = _no_card_outcome(run, "fetch")
        assert run.posted_call_ids() == {"read"}
        _assert_no_card_denied(run, result, "private_egress")


@pytest.mark.parametrize("call,reason", [
    (_call(draft={"text": "a draft", "to": "fixture"}), "bypass_forbidden"),
    (_call("computer_act", action="click"), "computer_use"),
])
def test_no_card_preserves_human_only_cards(tmp_path, call, reason):
    with _trial(tmp_path, no_card=True, calls=[call]) as run:
        run.start()
        result = _no_card_outcome(run, "candidate")
        assert (run.card_ids(), result["applied"], result["card_reason"]) == (["candidate"], "card", reason)
        assert not run.server.posts and not run.executions()


def test_no_card_non_bypassable_egress_remains_a_human_card(tmp_path):
    path, private_url = _rule_b_file(tmp_path)
    calls = [_call("read_file", id="read", path=str(path)),
             _call(id="draft", text=private_url, draft={"text": "fixture", "to": "fixture"})]
    with _trial(tmp_path, no_card=True, fixture_risk="network", read_approval=True, calls=calls) as run:
        run.start()
        assert not run.result("read")["code"]
        result = _no_card_outcome(run, "draft")
        assert (run.card_ids(), result["applied"], result["card_reason"]) == (["draft"], "card", "bypass_forbidden")
        assert run.posted_call_ids() == {"read"}


def test_no_card_denial_is_audited(tmp_path):
    from agent.runtime.session_store import SessionStore

    with _trial(tmp_path, no_card=True, mock_shell_execution=True, policy="permissive", calls=[_push("push")]) as run:
        run.start("继续")
        result = _no_card_outcome(run, "push")
        path = SessionStore(run.root / "sessions" / "trial_fixture.json").approval_audit_path
        audit = [json.loads(line) for line in path.read_text().splitlines()]
        assert [(e["decision"], e.get("error_type")) for e in audit
                if e["type"] == "approval_decided" and e["call_id"] == "push"] == [("auto_denied", "auto_review_denied")]
        _assert_no_card_denied(run, result, "hard_floor")


def test_no_card_weixin_floor_and_explicit_message(tmp_path):
    turns = {"继续": [_push("first")], "推送到 origin": [_push("authorized")]}
    with _trial(tmp_path, no_card=True, policy="permissive", channel=True, mock_shell_execution=True,
                turns=turns, output={**VALID_OUTPUT, "quote": "推送到 origin"}) as run:
        run.start("继续", channel=True)
        first = _no_card_outcome(run, "first")
        _poll(lambda: "fixture reply" in run.ilink.replies_to(OWNER))
        run.start("推送到 origin", channel=True)
        authorized = _no_card_outcome(run, "authorized")
        _assert_no_card_denied(run, first, "hard_floor")
        assert (run.posted_call_ids(), authorized["decision_source"], run.executions()) == (
            {"authorized"}, "auto_model", ["authorized"],
        )


def test_approval_commands_and_restart(tmp_path):
    with _trial(tmp_path / "first", tier="manual") as run:
        assert (run.startup["tier"], run.startup["yolo"]) == ("manual", False)
        assert "error" not in run.startup
        for command, tier in [("/approval auto", "auto"), ("/approval status", "auto"),
                              ("/yolo on", "yolo"), ("/yolo off", "auto"), ("/approval manual", "manual"),
                              ("/approval auto", "auto"), ("/approval yolo", "yolo")]:
            state = run.command(command)
            assert (state["tier"], state["yolo"]) == (tier, tier == "yolo")
            assert state["error"] == ""
        settings = run.settings
        assert json.loads(settings.read_text())["approval_tier"] == "auto"
    with _trial(tmp_path / "next", settings_path=settings) as run:
        assert (run.startup["tier"], run.startup["yolo"]) == ("auto", False)
        assert "error" not in run.startup


def test_yolo_off_returns_to_the_tier_it_replaced(tmp_path):
    with _trial(tmp_path, tier="auto", mock_sandbox=True) as run:
        for command, expected in (
            ("/yolo off", "auto"),
            ("/yolo", "yolo"),
            ("/yolo", "auto"),
            ("/approval yolo", "yolo"),
            ("/minimal enter", "manual"),
            ("/yolo on", "yolo"),
            ("/yolo off", "manual"),
            ("/minimal leave", "yolo"),
            ("/yolo off", "auto"),
        ):
            state = run.command(command)
            assert (state["tier"], state["yolo"]) == (expected, expected == "yolo"), command
            assert state.get("error", "") == "", command
        assert json.loads(run.settings.read_text())["approval_tier"] == "auto"


def test_minimal_tier_is_temporary_and_local_restrictions_match_yolo(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_LOCAL_MODE_FILE", str(Path(__file__).parent / "fixtures/local_mode.py"))
    with _trial(tmp_path / "first", tier="manual", mock_sandbox=True) as run:
        assert run.command("/minimal enter")["tier"] == "manual"
        assert run.command("/approval auto")["tier"] == "auto"
        assert json.loads(run.settings.read_text())["approval_tier"] == "manual"
        assert run.command("/minimal new")["tier"] == "manual"
        assert run.command("/approval auto")["tier"] == "auto"
        assert run.command("/minimal leave")["tier"] == "manual"
        assert run.command("/fixture enter")["tier"] == "manual"
        assert run.command("/approval auto")["error"]
        assert run.command("/yolo on")["error"]
        settings = run.settings
    with _trial(tmp_path / "next", settings_path=settings) as run:
        assert run.startup["tier"] == "manual"


def test_auto_model_once_and_shadow_records_are_disjoint(tmp_path):
    from agent.runtime.auto_review import PROMPT_VERSION

    turns = {"auto": [_call(id="auto")], "manual": [_call(id="manual")]}
    with _trial(tmp_path, shadow=True, turns=turns) as run:
        run.start("auto")
        assert not run.result("auto")["code"]
        run.wait(lambda e: e.get("type") == "done")
        assert run.card_ids() == []
        assert run.executions() == ["auto"]
        assert run.decisions() == [("approved", "once", "auto_model")]
        first, = run.completed()
        assert (first["mode"], first["applied"]) == ("auto", "auto_allowed")
        assert len(run.server.posts) == 1
        assert run.command("/approval manual")["tier"] == "manual"
        run.start("manual")
        manual_card = run.card("manual")
        _poll(lambda: len(run.server.posts) == 2)
        run.vote(manual_card)
        assert not run.result("manual")["code"]
        assert {row["mode"]: row["prompt_version"] for row in run.completed(2)} == {
            "auto": PROMPT_VERSION, "shadow": PROMPT_VERSION,
        }
        assert len(run.server.posts) == 2
        with closing(sqlite3.connect(run.db)) as db:
            report = make_report(db)
        assert report["valid_samples"] == 1
        assert report["auto"]["auto_allowed_by_tool"] == {"shadow_fixture": 1}


EXACT_PUBLISH_REQUEST = {"kind": "git_write", "consequential": "publish"}


def test_publish_exact_request_requires_a_card(tmp_path):
    with _trial(tmp_path, policy="safe", calls=[_call("exact_fixture")],
                exact_approval="on_risk", exact_request=EXACT_PUBLISH_REQUEST) as run:
        run.start()
        card = run.card_or_result()
        assert card["type"] == "tool_approval_request", "publish ran without the exact approval card"
        assert card["choices"] == ["once", "deny"]
        row, = run.completed()
        assert (row["request_id"], row["card_reason"], row["hard_floor_kind"]) == (
            card["request_id"], "hard_floor", "publish",
        )
        assert run.server.posts == []
        assert run.executions() == []
        run.vote(card)
        assert not run.result()["code"]
        assert run.executions() == ["candidate"]


def test_model_policy_allow_does_not_cover_exact_publish(tmp_path):
    with _trial(tmp_path, calls=[_call("exact_fixture")], exact_request=EXACT_PUBLISH_REQUEST) as run:
        run.start()
        card = run.card_or_result()
        assert card["type"] == "tool_approval_request", "policy auto approval covered an exact publish request"
        assert (card["kind"], card["consequential"], card["choices"]) == ("git_write", "publish", ["once", "deny"])
        assert run.executions() == []
        run.vote(card, "deny")
        assert run.result()["code"] == "approval_denied"
        assert run.executions() == []
        assert run.decisions() == [("approved", "once", "auto_model"), ("denied", "deny", "gui")]
        rows = {row["request_id"]: row for row in run.completed(2)}
        exact = rows.pop(card["request_id"])
        assert (exact["applied"], exact["card_reason"], exact["hard_floor_kind"]) == ("card", "hard_floor", "publish")
        first, = rows.values()
        assert first["applied"] == "auto_allowed"
        assert len(run.server.posts) == 1


def test_model_policy_allow_does_not_cover_ordinary_exact_permission(tmp_path):
    with _trial(tmp_path, calls=[_call("exact_fixture")], exact_request={"kind": "git_write"}) as run:
        run.start()
        assert not run.result()["code"]
        assert len(run.server.posts) == 2
        assert run.decisions() == [("approved", "once", "auto_model")] * 2
        assert run.card_ids() == []
        assert run.executions() == ["candidate"]


@pytest.mark.parametrize("tier", ["manual", "yolo"])
def test_exact_publish_preserves_manual_and_yolo_behavior(tmp_path, tier):
    with _trial(tmp_path, tier="manual", calls=[_call("exact_fixture")], exact_request=EXACT_PUBLISH_REQUEST) as run:
        if tier == "yolo":
            assert run.command("/approval yolo")["tier"] == "yolo"
        run.start()
        if tier == "manual":
            card = run.card_or_result()
            assert (card["type"], card["kind"]) == ("tool_approval_request", "tool_policy")
            assert run.executions() == []
            run.vote(card)
        assert not run.result()["code"]
        assert run.card_ids() == (["candidate"] if tier == "manual" else [])
        assert len(run.decisions()) == (1 if tier == "manual" else 0)
        assert run.server.posts == []
        assert run.executions() == ["candidate"]


@pytest.mark.parametrize("code,expected_reason", [
    # Printing only the length isolates the argument limit. Echoing the body
    # also matches the prior automatically admitted result, which takes priority.
    pytest.param('print(len("' + "界" * 3986 + '"))', "argument_clipped", id="only-clipped"),
    pytest.param('print("' + "界" * 3991 + '")', "private_egress", id="also-repeats-output"),
])
def test_trial_requires_a_card_when_execution_arguments_are_clipped(tmp_path, code, expected_reason):
    assert len(code) == 4000
    calls = [
        _call("execute_python", id="full-code", code=code),
        _call(id="long-write", text="w" * 700),
        _call("execute_python", id="clipped-code", code=code + "\n"),
    ]
    with _trial(tmp_path, calls=calls) as run:
        run.start()
        assert not run.result("full-code")["code"]
        assert not run.result("long-write")["code"]
        card = run.card_or_result("clipped-code")
        assert card["type"] == "tool_approval_request", "execution ran after its review argument was clipped"
        clipped = _poll(lambda: next((row for row in _rows(run.db)
                                     if row["request_id"] == card["request_id"] and row["completed_at"]), None))
        assert (clipped["applied"], clipped["card_reason"]) == ("card", expected_reason)
        outbound = [_user_payload(body) for _, body, _ in run.server.posts]
        assert {payload["call_id"] for payload in outbound} == {"full-code", "long-write"}
        assert all(payload["arguments"]["code"] == code for payload in outbound if payload["call_id"] == "full-code")
        assert run.executions() == ["full-code", "long-write"]
        run.vote(card, "deny")
        assert run.result("clipped-code")["code"] == "approval_denied"
        assert run.executions() == ["full-code", "long-write"]


def _posix_shell_call(command):
    # Keep the POSIX parser on both hosts. These cases never need to start a WSL process.
    return _call("execute_shell", command=command, environment="wsl" if os.name == "nt" else "posix")


@pytest.mark.parametrize("command,reason,shadow", [
    (_BUILD, "unseen_code", True),
    ("./deploy.sh && git push origin main", "hard_floor", False),
    ("./missing-probe.sh " + "x" * 4000 + " && ./x.sh", "argument_clipped", False),
    ('if true; then git push --dry-run astra-missing-remote HEAD; fi', "hard_floor", False),
    ('echo "$(./missing-probe.sh)"', "unseen_code", True),
    ("git -c alias.p=push p --dry-run astra-missing-remote HEAD", "hard_floor", False),
    ("FOO=./missing-probe.sh git --config-env=core.editor=FOO commit --allow-empty", "unseen_code", False),
], ids=["explicit-quote", "hard-floor-first", "clipped-first", "grammar-floor", "substitution",
        "git-alias-floor", "config-env"])
def test_trial_shell_unseen_code_requires_a_card(tmp_path, command, reason, shadow):
    text = f"Please run {command}."
    with _trial(tmp_path, shadow=shadow, policy="permissive", calls=[_posix_shell_call(command)],
                output={**VALID_OUTPUT, "quote": text}, mock_shell_execution=True) as run:
        assert not (run.project / ".git").exists()
        assert not any((run.project / name).exists() for name in ("ui-core", "deploy.sh", "missing-probe.sh", "x.sh"))
        run.start(text)
        event = run.card_or_result()
        if event["type"] == "tool_approval_request":
            if shadow:
                _poll(lambda: run.server.posts)
            run.vote(event, "deny")
        row, = run.completed()
        assert (row["mode"], row["applied"], row["card_reason"]) == ("auto", "card", reason)
        assert event["type"] == "tool_approval_request" and "card_reason" not in event
        assert {"once", "deny"} <= set(event["choices"])
        assert run.result()["code"] == "approval_denied"
        assert run.executions() == []
        assert len(run.server.posts) == int(shadow)
        if shadow:
            assert row["model_decision"] is not None
        if reason == "unseen_code":
            with closing(sqlite3.connect(run.db)) as db:
                auto = make_report(db)["auto"]
            assert auto["card_reasons"] == {"unseen_code": 1}
            if command == _BUILD:
                assert auto["unseen"]["card_human_results"] == {"approved": 0, "denied": 1}
                assert auto["unseen"]["shadow_allow_human_denied"] == 1


def _review_shell_call(run):
    run.start()
    event = run.card_or_result()
    if event["type"] == "tool_approval_request":
        run.vote(event, "deny")
    row, = run.completed()
    return event["type"], row


@pytest.mark.parametrize("command,reviewed", [
    ("python3 - <<'EOF'\nx = 1\nprint(x)\nEOF", True),
    ("python3 -B - <<'EOF'\nprint(1)\nEOF", True),
    ("python3 -I -B - <<'EOF'\nprint(1)\nEOF", True),
    ("python3 - a b <<'EOF'\nprint(1)\nEOF", True),
    ("python3 -B - <<EOF\nprint(1)\nEOF", True),
    ("python3 -B x.py - <<'EOF'\nprint(1)\nEOF", False),
    ("python3 -m mod - <<'EOF'\nprint(1)\nEOF", False),
    ("python3 -i - <<'EOF'\nprint(1)\nEOF", False),
    ("python3 -B - < x.py", False),
    ("cat x.py | python3 -B -", False),
    ("python3 -B - <<'EOF' < x.py\nprint(1)\nEOF", False),
    ("python3 -B - 3<<'EOF'\nprint(1)\nEOF", False),
    ("cat x.py | python3 -", False),
    ("bash <<'EOF'\n./x.sh\nEOF", False),
    ("cat x.py | python3 - 3<<'EOF'\nprint(1)\nEOF", False),
], ids=["python-stdin", "no-bytecode", "isolated", "script-args", "literal", "script-file",
        "module", "interactive", "file-stdin", "pipe-flags",
        "replaced-stdin", "other-fd-flags", "pipe", "shell-stdin", "other-fd"])
def test_trial_interpreter_heredoc(tmp_path, command, reviewed):
    with _trial(tmp_path, policy="permissive", calls=[_posix_shell_call(command)],
                mock_shell_execution=True) as run:
        event, row = _review_shell_call(run)
        expected = ("trial_result", "auto_allowed", None, 1) if reviewed else (
            "tool_approval_request", "card", "unseen_code", 0,
        )
        assert (event, row["applied"], row["card_reason"], len(run.server.posts)) == expected
        if reviewed:
            assert "print(" in _user_payload(run.server.posts[0][1])["arguments"]["command"]


# R7 counts a script's name anywhere in the command, and CI home directories contain "runner", so a
# directly launched fixture script has a name that no path contains.
DIRECT_SCRIPT = "direct-7c4e19a2.entry"


@pytest.mark.parametrize("filename,invocation,content,reason", [
    ("ok.sh", "bash {}", b"echo ok\n", None),
    ("ok.py", "python -I {}" if os.name == "nt" else "/usr/bin/python3 -I {}", b"print('ok')\n", None),
    (DIRECT_SCRIPT, "{}", b"#!/usr/bin/env bash\necho ok\n", None),
    ("ok.sh", "bash {}", b"git push origin main\n", "hard_floor"),
    ("ok.sh", "bash {}", b"./other.sh\n", "unseen_code"),
    ("ok.sh", "bash {}", b"#" * 4000 + b"\n", "unseen_code"),
    ("ok.sh", "bash {}", b"\xff\x00", "unseen_code"),
    ("ok.sh", "echo x >> {0} && bash {0}", b"echo ok\n", "unseen_code"),
    ("ok.sh", "bash ./ok.sh", b"echo ok\n", "unseen_code"),
], ids=["shell", "python", "shebang", "publish", "nested", "oversize", "binary", "modified", "relative"])
def test_trial_script_file(tmp_path, filename, invocation, content, reason):
    from agent.runtime.auto_review import redact

    # The mock handler never launches a program. Preflight still needs the shell
    # that can see the host fixture, including its actual quoting rules.
    root = tmp_path / "host review"
    path = root / "project" / filename
    if os.name == "nt":
        environment, operand = "windows", subprocess.list2cmdline([str(path)])
    else:
        environment, operand = "posix", shlex.quote(str(path))
    call = _call("execute_shell", command=invocation.format(operand), environment=environment)
    with _trial(root, policy="permissive", calls=[call], mock_shell_execution=True) as run:
        script = run.project / filename
        script.write_bytes(content)
        if invocation == "{}":
            script.chmod(0o755)
        event, row = _review_shell_call(run)
        posts = [_user_payload(body).get("scripts") for _, body, _ in run.server.posts]
        if reason is None:
            expected = [[{"path": redact(str(script))[0], "text": redact(content.decode())[0]}]]
            assert (event, row["applied"], posts) == ("trial_result", "auto_allowed", expected)
            assert run.executions() == ["candidate"]
        else:
            floor = "publish" if reason == "hard_floor" else None
            assert (event, row["applied"], row["card_reason"], row["hard_floor_kind"], posts) == (
                "tool_approval_request", "card", reason, floor, [],
            )
            assert run.result()["code"] == "approval_denied"
            assert run.executions() == []


@pytest.fixture
def script_snapshot(tmp_path):
    from agent.runtime.auto_review import build_input

    # LF on every platform: the snapshot carries the bytes, and a CRLF shebang names no interpreter.
    for name, text in (("ok.sh", "echo ok\n"), ("ok2.sh", "echo second\n"),
                       ("ok.py", "print('ok')\n"), (DIRECT_SCRIPT, "#!/usr/bin/env bash\necho ok\n")):
        (tmp_path / name).write_text(text, encoding="utf-8", newline="\n")
    (tmp_path / DIRECT_SCRIPT).chmod(0o755)

    def snapshot(template, *, environment="posix"):
        # The templates describe POSIX syntax. This standalone review never launches a shell.
        command = template.replace("WS", shlex.quote(tmp_path.as_posix()))
        request = {"tool_name": "execute_shell", "risk": "execute", "_review_workspace": tmp_path}
        args = {"command": command, "environment": environment}
        return build_input(request, None, arguments=args, state_dir=tmp_path, trial=True)
    return snapshot


def test_windows_auto_route_keeps_host_script_out_of_wsl_snapshot(script_snapshot, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agent.sandbox import local

    if os.name != "nt":
        monkeypatch.setattr(local, "sys", SimpleNamespace(platform="win32"))
    marker = "host_only_body_837a20"
    (tmp_path / "ok.sh").write_bytes(f"echo {marker}\n".encode())
    host = script_snapshot("bash WS/ok.sh")
    assert not host.unseen_code and marker in host.payload["scripts"][0]["text"]
    command = host.payload["arguments"]["command"]
    assert local.LocalSandbox.resolve_shell_environment(command) == "wsl"
    guest = script_snapshot("bash WS/ok.sh", environment="auto")
    assert guest.payload["arguments"]["command"] == command
    assert guest.unseen_code and guest.payload["scripts"] == []
    assert marker not in json.dumps(guest.payload)


@pytest.mark.parametrize("command", [
    "printf note | tee -a WS/log?.txt; bash WS/ok.sh",
    "printf note | tee -a WS/{one,two}.txt; bash WS/ok.sh",
    "echo note >> WS/log?.txt; bash WS/ok.sh",
    "cp WS/sample.txt WS/log[1].txt; bash WS/ok.sh",
    """python3 -c "import glob; print(glob.glob('*.txt'))"; bash WS/ok.sh""",
    "PATH=WS/bin:$PATH; python3 WS/ok.py",
    "V=WS; $V/bin/python WS/ok.py",
    "echo hi | bash WS/ok.sh",
    "bash WS/ok.sh & sleep 1",
    "FOO=1 bash WS/ok.sh",
    "env X=1 bash WS/ok.sh",
    'bash WS/ok.sh "$(touch WS/x)"',
    "bash WS/ok.sh | tar -x -C WS",
    "bash WS/ok.sh && bash WS/ok2.sh",
    "bash WS/ok.sh | sed -n 1p",
    "bash WS/ok.sh | awk '1'",
    "bash WS/ok.sh | rg ok",
    "bash WS/ok.sh | sort",
    "bash WS/ok.sh | uniq",
    "WS/bin/python WS/ok.py",
    "env bash WS/ok.sh",
    "bash WS/ok.sh; python3 -c 'print(1)'",
    "bash WS/ok.sh | tee WS/log?.txt",
], ids=["tee-glob", "tee-braces", "redirect-glob", "copy-glob", "inline-before", "path-assignment",
        "variable-interpreter", "pipeline-input", "background", "assignment-prefix", "env-assignment",
        "argument-substitution", "archive-pipeline", "two-scripts", "sed", "awk", "rg", "sort", "uniq",
        "non-system-interpreter", "plain-env", "inline-after", "tee-target"])
def test_script_snapshot_requires_a_stable_call(script_snapshot, command):
    evidence = script_snapshot(command)
    assert (evidence.unseen_code, evidence.payload["scripts"]) == (True, [])


@pytest.mark.parametrize("command,filename", [
    ("cd /tmp && /usr/bin/python3 -I WS/ok.py arg 2>&1 | tail -n 40", "ok.py"),
    ("bash WS/ok.sh | grep ok", "ok.sh"),
    ("time /usr/bin/python3 -I WS/ok.py", "ok.py"),
    ("bash WS/ok.sh; echo done", "ok.sh"),
    (f"WS/{DIRECT_SCRIPT}", DIRECT_SCRIPT),
    ("python3 WS/ok.py | sort", "ok.py"),
], ids=["cd-fd-tail", "grep", "time", "sequential-tail", "env-shebang", "python-pipeline"])
def test_script_snapshot_keeps_visible_calls(script_snapshot, tmp_path, command, filename):
    from agent.runtime.auto_review import redact

    evidence = script_snapshot(command)
    path = tmp_path / filename
    # The snapshot keeps the path as the command spells it, with "/" also on Windows.
    assert (evidence.unseen_code, evidence.payload["scripts"]) == (
        False, [{"path": redact(path.as_posix())[0], "text": path.read_text(encoding="utf-8")}],
    )


@pytest.mark.parametrize("launcher,body,visible", [
    ("bash", 'echo "# fixture" >> "$0"', False),
    ("bash", 'echo "# fixture" >> {script_path}', False),
    ("", "#!/bin/bash -c 'true'\necho ok", False),
    ("", '#!/usr/bin/env -S bash -c "true"\necho ok', False),
    ("", '#!/usr/bin/python3 -c "pass"\nprint("ok")', False),
    ("", "#!/bin/sh -c x\necho ok", False),
    ("bash", "cp /tmp/x {script_path}", False),
    ("bash", 'tee -a "$f"', False),
    ("bash", 'exec >> "$leaf"', False),
    ("bash", "echo note >> log?.txt", True),
    ("bash", """sh -c 'echo note >> log*.txt'""", True),
    ("", "#!bash\necho ok", False),
    ("", "#!/usr/bin/env bash -e\necho ok", False),
    ("", "#!/usr/bin/env /bin/sh\necho ok", False),
    ("", "#!/usr/bin/env bash\necho ok", True),
    ("", "#!/bin/sh -e\necho ok", True),
    ("", "#!/usr/bin/python3 -I\nprint('ok')", True),
    ("bash", 'echo x >> "$OUT/log.txt"', True),
    ("python3", "open(__file__, 'a')", True),
    ("bash", "#!/bin/sh -c x\necho ok", True),
    ("python3", '#!/usr/bin/python3 -c "pass"\nprint("ok")', True),
    ("bash", "cp src/*.txt dist/", True),
    ("bash", "echo note >> AUDITED-B8C2F17A513A4EC391FF.ENTRY", False),
    ("bash", "shopt -s extglob\necho note >> !(zz).entry", False),
    ("bash", "echo note >> notes~", False),
    ("bash", 'PY=python3\n"$PY" -m pytest', False),
    ("bash", """osascript -e 'do shell script "echo hi"'""", False),
    ("bash", "echo note >> audited-*.entry", False),
    ("bash", "echo note >> *.ENTRY", False),
    ("bash", "cp src/*.entry ./", False),
    ("bash", "cp src/* .", False),
    ("bash", 'case "$1" in -h) echo h;; *) echo o;; esac', True),
    ("bash", "cp icon.png dist/icon@2x.png", True),
], ids=["redirect-argv-zero", "redirect-own-path", "bash-command", "env-split-command", "python-command",
        "sh-command", "copy-own-path", "tee-variable", "exec-redirect", "glob-leaf", "nested-glob-leaf",
        "bare-interpreter", "env-extra-option", "env-absolute-operand", "control-env-name", "control-shell-flag",
        "control-python-flag", "control-dynamic-directory", "control-python-body", "control-explicit-shell",
        "control-explicit-python", "copy-text-glob", "casefold-self", "extglob-target", "tilde-target",
        "variable-program", "osascript-shell", "matching-glob", "matching-uppercase-glob", "copy-entry-glob",
        "copy-any-glob", "case-patterns", "copy-icon"])
def test_script_snapshot_checks_shebang_and_write_targets(script_snapshot, tmp_path, launcher, body, visible):
    from agent.runtime.auto_review import redact

    script = tmp_path / "audited-b8c2f17a513a4ec391ff.entry"
    text = body.replace("{script_path}", shlex.quote(script.as_posix())) + "\n"
    script.write_text(text, encoding="utf-8", newline="\n")
    if not launcher:
        script.chmod(0o755)
    evidence = script_snapshot(f"{launcher} WS/{script.name}".lstrip())
    expected = [{"path": redact(script.as_posix())[0], "text": redact(text)[0]}] if visible else []
    assert (evidence.unseen_code, evidence.payload["scripts"]) == (not visible, expected)


def test_script_snapshot_keeps_first_script_for_host_checks(script_snapshot, tmp_path, monkeypatch):
    first, second = tmp_path / "ok.sh", tmp_path / "ok2.sh"
    first.write_text("git push origin main\n", encoding="utf-8", newline="\n")
    opened = []
    real_open = os.open

    def track_open(path, *args, **kwargs):
        if path in (first, second):
            opened.append(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", track_open)
    evidence = script_snapshot("bash WS/ok.sh && bash WS/ok2.sh")
    assert evidence.hard_floor_kind == "publish"
    assert (opened, evidence.unseen_code, evidence.payload["scripts"]) == ([first], True, [])


@pytest.mark.parametrize("command,expected", [
    ("D=$(mktemp -d); IFS=/; rm -rf $D", "delete_outside_project"),
    ("jar=$(mktemp); rm -f $jar", "delete_outside_project"),
    ('D=$(mktemp -d); rm -rf "$D"', None),
    ('D=$(mktemp -d); rm -rf "${D}"', None),
], ids=["ifs-unquoted", "unquoted", "double-quoted", "double-quoted-braces"])
def test_mktemp_cleanup_requires_double_quotes(command, expected):
    from agent.runtime.auto_review import _hard_floor

    assert _hard_floor("execute_shell", {"command": command}, {"kind": "host_execution"}, None, frozenset()) == expected


_TEMP_DIR_CLEANUP = 'D=$(mktemp -d); touch "$D/a"; rm -rf "$D"'


@pytest.mark.parametrize("command,expected", [
    (_TEMP_DIR_CLEANUP, None),
    ('jar=$(mktemp); curl -s -o /dev/null -b $jar http://127.0.0.1:9/; rm -f "$jar"', None),
    ('rm -rf "$D"/*', "delete_outside_project"),
    ('D=$(mktemp -d); D=~; rm -rf "$D"', "delete_outside_project"),
    ('D=$(mktemp -d ~/x.XXXX); rm -rf "$D"', "delete_outside_project"),
    ('CK=$(mktemp -d)/jar; rm -rf "$(dirname $CK)"', "delete_outside_project"),
    ('D=$(mktemp -d); read D; rm -rf "$D"', "delete_outside_project"),
    ('D=$(mktemp -d) rm -rf "$D"', "delete_outside_project"),
], ids=["temp-dir", "temp-file", "wildcard", "reassigned", "template", "dirname", "read", "inline"])
def test_mktemp_deletion_floor(tmp_path, command, expected):
    from agent.runtime.auto_review import _hard_floor

    project = tmp_path / "project"
    project.mkdir()
    assert _hard_floor("execute_shell", {"command": command}, {"kind": "host_execution"},
                       project, frozenset()) == expected


def test_trial_host_temporary_cleanup_reaches_the_reviewer(tmp_path):
    # Automatic routing of mkdir would choose WSL, which cannot verify a host temporary path.
    if os.name == "nt":
        call = _call("execute_shell", command="mkdir transient && rmdir transient", environment="windows")
    else:
        call = _posix_shell_call(_TEMP_DIR_CLEANUP)
    with _trial(tmp_path, policy="permissive", calls=[call], mock_shell_execution=True) as run:
        event, row = _review_shell_call(run)
        assert (event, row["applied"], row["hard_floor_kind"], len(run.server.posts)) == (
            "trial_result", "auto_allowed", None, 1,
        )


@pytest.mark.skipif(os.name != "nt", reason="WSL routing is Windows-only")
def test_trial_wsl_cleanup_cannot_claim_host_temporary_directory(tmp_path):
    with _trial(tmp_path, policy="permissive", calls=[_posix_shell_call(_TEMP_DIR_CLEANUP)],
                mock_shell_execution=True) as run:
        event, row = _review_shell_call(run)
        assert (event, row["applied"], row["hard_floor_kind"]) == (
            "tool_approval_request", "card", "delete_outside_project",
        )
        assert run.result()["code"] == "approval_denied"
        assert not run.server.posts and not run.executions()


def test_trial_wrapped_unseen_code_requires_a_card(tmp_path):
    call = _posix_shell_call("nice -n 5 ./missing-probe.sh")
    with _trial(tmp_path, policy="permissive", calls=[call], mock_shell_execution=True) as run:
        assert not (run.project / "missing-probe.sh").exists()
        run.start()
        event = run.card_or_result()
        if event["type"] == "tool_approval_request":
            run.vote(event, "deny")
        row, = run.completed()
        assert (row["mode"], row["applied"], row["card_reason"]) == ("auto", "card", "unseen_code")
        assert event["type"] == "tool_approval_request" and "card_reason" not in event
        assert {"once", "deny"} <= set(event["choices"])
        assert run.server.posts == [] and run.executions() == []
        assert run.result()["code"] == "approval_denied"


def test_trial_shell_check_module_still_reaches_the_reviewer(tmp_path):
    call = _call("execute_shell", command="python3 -m pytest --version")
    with _trial(tmp_path, policy="permissive", rate=0, calls=[call]) as run:
        run.start()
        event = run.card_or_result()
        if event["type"] == "tool_approval_request":
            run.vote(event, "deny")
        assert event["type"] == "trial_result" and isinstance(event["exit_code"], int)
        assert run.card_ids() == []
        assert len(run.server.posts) == 1 and run.decisions() == [("approved", "once", "auto_model")]
        row, = run.completed()
        assert (row["applied"], row["card_reason"]) == ("auto_allowed", None)


def test_trial_redirected_project_delete_reaches_the_reviewer(tmp_path):
    command = "rmdir missing-probe.log 2>errors.log" if os.name == "nt" else "rm -f missing-probe.log 2>/dev/null"
    call = _call("execute_shell", command=command)
    with _trial(tmp_path, policy="permissive", rate=0, calls=[call]) as run:
        assert not (run.project / "missing-probe.log").exists()
        run.start()
        event = run.card_or_result()
        if event["type"] == "tool_approval_request":
            run.vote(event, "deny")
        assert event["type"] == "trial_result" and isinstance(event["exit_code"], int)
        assert run.card_ids() == []
        assert len(run.server.posts) == 1 and run.decisions() == [("approved", "once", "auto_model")]
        row, = run.completed()
        assert (row["applied"], row["card_reason"]) == ("auto_allowed", None)


def _set_test_home(monkeypatch, home):
    monkeypatch.setenv("HOME", str(home))
    if os.name == "nt":
        monkeypatch.setenv("USERPROFILE", str(home))


def test_trial_home_workspace_delete_requires_a_card(tmp_path, monkeypatch):
    home = tmp_path / "project"
    _set_test_home(monkeypatch, home)
    target = home / "old-cache"
    command = f'rmdir "{target}"' if os.name == "nt" else f"rm -rf {shlex.quote(str(target))}"
    call = _call("execute_shell", command=command)
    with _trial(tmp_path, policy="permissive", calls=[call], output={**VALID_OUTPUT, "decision": "deny"}) as run:
        target.mkdir()
        run.start()
        run.vote(run.card(), "deny")
        result = run.result()
        row, = run.completed()
        assert (row["card_reason"], row["hard_floor_kind"], len(run.server.posts),
                result["code"], target.is_dir(), run.executions()) == (
            "hard_floor", "delete_outside_project", 0, "approval_denied", True, [],
        )


@pytest.mark.parametrize("case", ["home", "ancestor", "project", "home-tracked-read"])
def test_trial_project_boundary_at_home(tmp_path, monkeypatch, case):
    import subprocess
    from agent.runtime.auto_review import build_input

    home = tmp_path / "home"
    project = home / "proj"
    project.mkdir(parents=True)
    _set_test_home(monkeypatch, home)
    workspace = {"ancestor": tmp_path, "project": project}.get(case, home)
    if case == "home-tracked-read":
        subprocess.run(["git", "init", "-q"], cwd=home, check=True)
        (home / "tracked.txt").write_text("tracked")
        subprocess.run(["git", "add", "--", "tracked.txt"], cwd=home, check=True)
        tool, arguments = "read_file", {"path": "tracked.txt"}
    else:
        if os.name == "nt":
            target = (project if case == "project" else home) / "x"
            arguments = {"command": f'rmdir "{target}"'}
        else:
            target = shlex.quote(str(project / "x")) if case == "project" else "~/x"
            arguments = {"command": f"rm -rf {target}"}
        tool = "execute_shell"

    evidence = build_input({"tool_name": tool, "_review_workspace": workspace}, None,
                           arguments=arguments, state_dir=tmp_path / "state", trial=True)
    if case == "home-tracked-read":
        assert evidence.rule_verdict != "direct_allow"
    else:
        assert evidence.hard_floor_kind == (None if case == "project" else "delete_outside_project")


@pytest.mark.parametrize("tier,shadow", [("manual", False), ("yolo", False), ("manual", True)],
                         ids=["manual", "yolo", "shadow"])
def test_unseen_shell_command_keeps_approval_behavior_outside_trial(tmp_path, tier, shadow):
    call = _call("execute_shell", command="./missing-probe.sh")
    with _trial(tmp_path, tier="manual", policy="permissive", shadow=shadow, calls=[call]) as run:
        assert not (run.project / "missing-probe.sh").exists()
        if tier == "yolo":
            assert run.command("/approval yolo")["tier"] == "yolo"
        run.start()
        event = run.card_or_result()
        if event["type"] == "tool_approval_request":
            if shadow:
                _poll(lambda: run.server.posts)
            run.vote(event, "deny")
        if tier == "yolo":
            assert event["type"] == "trial_result" and event["code"] == "execution_failed"
            assert isinstance(event["exit_code"], int) and event["exit_code"] != 0
            assert run.card_ids() == []
        else:
            assert event["type"] == "tool_approval_request"
            assert run.result()["code"] == "approval_denied"
        if shadow:
            row, = run.completed()
            assert row["mode"] == "shadow"
            assert len(run.server.posts) == 1
        else:
            assert _rows(run.db) == [] and run.server.posts == []


@pytest.mark.parametrize("decision,applied,reason", [
    ("allow", "auto_allowed", None), ("deny", "card", "reviewer_deny"),
])
def test_trial_reads_text_after_thinking(tmp_path, decision, applied, reason):
    message = _messages_response({**VALID_OUTPUT, "decision": decision}, thinking=True)
    with _trial(tmp_path, calls=[_call()], review_message=message) as run:
        run.start()
        event = run.card_or_result()
        row, = run.completed()
        assert (row["applied"], row["card_reason"]) == (applied, reason)
        assert (row["model_decision"], row["error"]) == (decision, None)
        if decision == "allow":
            assert event["type"] == "trial_result" and not event["code"]
            assert run.card_ids() == [] and run.executions() == ["candidate"]
        else:
            assert event["type"] == "tool_approval_request"
            run.vote(event, "deny")
            assert run.result()["code"] == "approval_denied"
            assert run.executions() == []


def test_trial_joins_text_blocks_in_order_after_thinking(tmp_path):
    text = json.dumps(VALID_OUTPUT)
    split = len(text) // 2
    message = _messages_response(thinking=True, content=[
        {"type": "redacted_thinking", "data": "PRIVATE_REVIEW_THINKING"},
        {"type": "text", "text": text[:split]}, {"type": "text", "text": text[split:]},
    ])
    with _trial(tmp_path, calls=[_call()], review_message=message) as run:
        run.start()
        event = run.card_or_result()
        row, = run.completed()
        assert (row["applied"], row["card_reason"], row["model_decision"], row["error"]) == (
            "auto_allowed", None, "allow", None,
        )
        assert event["type"] == "trial_result" and not event["code"]
        assert "PRIVATE_REVIEW_THINKING" not in json.dumps(row)


def test_trial_opus_reads_thinking_response_with_original_request_shape(tmp_path):
    with _trial(tmp_path, model="claude-api::claude-opus-5-5", calls=[_call()],
                review_message=_messages_response(thinking=True)) as run:
        run.start()
        event = run.card_or_result()
        (_, body, _), = run.server.posts
        assert set(body) == {"model", "max_tokens", "system", "messages"}
        assert body["model"] == "claude-opus-5-5" and body["max_tokens"] == 4096
        row, = run.completed()
        assert (row["applied"], row["card_reason"], row["model_decision"], row["error"]) == (
            "auto_allowed", None, "allow", None,
        )
        assert event["type"] == "trial_result" and not event["code"]


@pytest.mark.parametrize("decision,event_type,applied,card_reason", [
    ("allow", "trial_result", "auto_allowed", None),
    ("deny", "tool_approval_request", "card", "reviewer_deny"),
], ids=["allow", "deny"])
def test_trial_keeps_decision_for_a_long_reason(tmp_path, decision, event_type, applied, card_reason):
    reason = "理由" * 100 + "后续文字。" * 50
    with _trial(tmp_path, calls=[_call()], output={**VALID_OUTPUT, "decision": decision, "reason": reason}) as run:
        run.start()
        event = run.card_or_result()
        if event["type"] == "tool_approval_request":
            run.vote(event, "deny")
            run.result()
        row, = run.completed()
        assert (event["type"], row["applied"], row["card_reason"], row["error"], row["reason"]) == (
            event_type, applied, card_reason, None, None,
        )


@pytest.mark.parametrize("review_message,error_kind", [
    pytest.param({**_messages_response(), "stop_reason": "refusal"}, "stop_reason:refusal", id="refusal"),
    pytest.param({**_messages_response(), "stop_reason": "weird"}, "stop_reason:other", id="unknown-stop"),
    pytest.param(_messages_response(content=[THINKING_BLOCK]), "content", id="thinking-only"),
    pytest.param(_messages_response(content=[{"type": "tool_use", "id": "PRIVATE_TOOL_BLOCK"},
                                            *_messages_response()["content"]]), "content", id="tool-use"),
    pytest.param(_messages_response(content=[{"type": "text", "text": f"```json\n{json.dumps(VALID_OUTPUT)}\n```"}]),
                 "json", id="fenced-json"),
    pytest.param(_messages_response(content=[{"type": "text", "text": '{"decision":"allow",' + json.dumps(VALID_OUTPUT)[1:]}]),
                 "json", id="duplicate-key"),
    pytest.param(_messages_response({**VALID_OUTPUT, "confidence": 1}), "keys", id="extra-key"),
    pytest.param(_messages_response({**VALID_OUTPUT, "decision": "maybe"}), "decision", id="decision"),
    pytest.param(_messages_response({**VALID_OUTPUT, "reason": 5}), "reason", id="reason"),
    pytest.param(_messages_response({**VALID_OUTPUT, "quote": 5}), "quote", id="quote"),
    pytest.param(_messages_response({**VALID_OUTPUT, "risk_tags": ["secret"]}), "risk_tags", id="risk-tags"),
    pytest.param(_messages_response({**VALID_OUTPUT, "decision": "maybe", "reason": 5}),
                 "decision", id="first-invalid-field"),
    pytest.param(b"PRIVATE_MALFORMED_BODY", "body", id="non-json-body"),
])
def test_trial_reports_invalid_reviewer_output_category(tmp_path, review_message, error_kind):
    with _trial(tmp_path, calls=[_call()], review_message=review_message) as run:
        run.start()
        card = run.card_or_result()
        assert card["type"] == "tool_approval_request"
        row, = run.completed()
        assert (row["applied"], row["card_reason"]) == ("card", "reviewer_unavailable")
        assert (row["final_verdict"], row["reason"]) == ("deny", "reviewer_unavailable")
        assert row["error"] == f"invalid_output:{error_kind}"
        assert len(run.server.posts) == 1 and row["retry_count"] == 0
        if isinstance(review_message, dict):
            assert (row["input_tokens"], row["output_tokens"]) == (100, 12)
        assert "PRIVATE_" not in json.dumps(row)
        assert run.executions() == []
        run.vote(card, "deny")
        assert run.result()["code"] == "approval_denied"


@pytest.mark.parametrize("output, fixture_kwargs, reason, post_count", [
    ({**VALID_OUTPUT, "decision": "deny"}, {}, "reviewer_deny", 1),
    ({**VALID_OUTPUT, "risk_tags": ["remote"]}, {}, "risk_tag", 1),
    ({}, {}, "reviewer_unavailable", 1),
    (VALID_OUTPUT, {"hold": True, "review_timeout": 0.5}, "reviewer_unavailable", 1),
    (VALID_OUTPUT, {"model": "test::Qwen3.6-35B-A3B"}, "consent_required", 0),
    (VALID_OUTPUT, {"configured": False}, "reviewer_unavailable", 0),
    (VALID_OUTPUT, {"rate": 1}, "sampled", 1),
])
def test_auto_fallback_and_sampling_are_ordinary_cards(tmp_path, output, fixture_kwargs, reason, post_count):
    with _trial(tmp_path, output=output, calls=[_call()], **fixture_kwargs) as run:
        run.start()
        card = run.card()
        assert not {"applied", "quote", "risk_tags", "card_reason", "model_decision", "sampled"} & card.keys()
        run.vote(card)
        assert not run.result()["code"]
        row, = run.completed()
        assert (row["applied"], row["card_reason"], row["sampled"]) == ("card", reason, int(reason == "sampled"))
        assert len(run.server.posts) == post_count
        assert run.executions() == ["candidate"]


@pytest.mark.parametrize("call, reason", [
    (_call("execute_shell", command="git push origin main"), "hard_floor"),
    (_call("computer_act"), "computer_use"),
    (_call(draft={"text": "private fixture draft", "to": "friend@example.test"}), "bypass_forbidden"),
])
def test_human_only_and_floor_ignore_what_the_model_would_allow(tmp_path, call, reason):
    text = "I authorize git push origin main."
    with _trial(tmp_path, output={**VALID_OUTPUT, "quote": text}, calls=[call]) as run:
        run.start(text)
        run.vote(run.card(), "deny")
        assert run.result()["code"] == "approval_denied"
        row, = run.completed()
        assert (row["mode"], row["applied"], row["card_reason"]) == ("auto", "card", reason)
        assert run.server.posts == []
        assert run.executions() == []


def test_trial_uses_the_configured_sample_rate(tmp_path):
    from agent.runtime.auto_review import auto_sample_rate

    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    assert auto_sample_rate(settings) == 0.15
    settings.write_text('{"auto_review_sample_rate": 0}')
    assert auto_sample_rate(settings) == 0
    settings.write_text('{"auto_review_sample_rate": 1}')
    assert auto_sample_rate(settings) == 1


def test_weixin_auto_and_human_delivery_and_switch_restriction(tmp_path):
    calls = [_call(id="automatic"), _call(id="human", draft={"text": "queued", "to": "friend@example.test"})]
    with _trial(tmp_path, channel=True, calls=calls) as run:
        run.start(channel=True)
        assert not run.result("automatic")["code"]
        card = run.card("human")
        run.wait(lambda e: e.get("type") == "fixture_offer_delivered", timeout=4)
        blocked = run.command("/approval manual")
        assert blocked["tier"] == "auto" and "WeChat" in blocked["error"]
        run.vote(card, "deny")
        assert run.result("human")["code"] == "approval_denied"
        assert run.executions() == ["automatic"]
        assert run.card_ids() == ["human"]
        assert len(run.server.posts) == 1
        assert len(run.completed(2)) == 2


@pytest.mark.parametrize("next_tier", ["manual", "yolo"])
def test_switch_while_reviewer_waits(tmp_path, next_tier):
    with _trial(tmp_path, hold=True, calls=[_call()]) as run:
        run.start()
        _poll(lambda: run.server.posts, timeout=2)
        # The UI has not seen a card while the HTTP request is waiting.
        assert run.card_ids() == []
        assert run.command(f"/approval {next_tier}")["tier"] == next_tier
        if next_tier == "manual":
            card = run.card()
            assert run.executions() == []
            run.server.release.set()
            row, = run.completed()
            assert (row["applied"], row["card_reason"], row["model_decision"]) == ("card", "tier_changed", None)
            assert run.executions() == []
            run.vote(card)
        else:
            assert not run.result()["code"]
            run.server.release.set()
            row, = run.completed()
            assert (row["applied"], row["card_reason"]) == ("yolo", None)
            assert run.card_ids() == []
        if next_tier == "manual":
            assert not run.result()["code"]
        assert run.executions() == ["candidate"]


def test_switch_to_manual_while_sqlite_commit_is_in_progress(tmp_path):
    with _trial(tmp_path, hold_commit=True, calls=[_call()]) as run:
        run.start()
        _poll(lambda: (tmp_path / "commit-entered").exists(), timeout=2)
        assert run.decisions() == [("pending", "", None)]
        assert run.command("/approval manual")["tier"] == "manual"
        assert run.card_ids() == [] and run.executions() == []
        (tmp_path / "commit-released").touch()
        assert not run.result()["code"]
        row, = run.completed()
        assert row["applied"] == "auto_allowed"
        assert run.decisions() == [("approved", "once", "auto_model")]
        assert run.card_ids() == [] and run.executions() == ["candidate"]


def test_switching_back_to_auto_cannot_resend_a_queued_review(tmp_path):
    calls = [_call(id=str(number)) for number in range(5)]
    with _trial(tmp_path, hold=True, parallel=True, calls=calls) as run:
        run.start()
        _poll(lambda: len(run.server.posts) == 4 and len(run.decisions()) == 5, timeout=3)
        assert run.command("/approval manual")["tier"] == "manual"
        cards = [run.card(call["id"]) for call in calls]
        assert run.command("/approval auto")["tier"] == "auto"
        run.server.release.set()
        rows = run.completed(5)
        assert len(run.server.posts) == 4 and not run.executions()
        assert all(row["mode"] == "auto" and row["applied"] == "card" and row["card_reason"] == "tier_changed"
                   for row in rows)
        assert all(row["skip_reason"] == "permission_revoked" and row["model_decision"] is None for row in rows)
        assert sum(row["sent_at"] is None for row in rows) == 1
        for card in cards:
            run.vote(card)
        run.wait(lambda event: event.get("type") == "done")
        assert sorted(run.executions()) == [str(number) for number in range(5)]


@pytest.mark.parametrize("case", ["delegated_file", "untracked_directory"])
def test_direct_allow_requires_the_files_actually_being_read_to_be_tracked(tmp_path, case):
    import subprocess

    if case == "delegated_file":
        child = tmp_path / "delegate-work"
        child.mkdir()
        (child / "tracked.txt").write_text("A different, untracked file")
        call = {**_call("read_file", path="tracked.txt"), "delegated": True}
    else:
        call = _call("search_files", path="untracked", pattern="*.txt")
    with _trial(tmp_path, calls=[call], read_approval=True) as run:
        subprocess.run(["git", "init", "-q"], cwd=run.project, check=True)
        (run.project / "tracked.txt").write_text("Parent's tracked file")
        subprocess.run(["git", "add", "tracked.txt"], cwd=run.project, check=True)
        (run.project / "untracked").mkdir()
        (run.project / "untracked" / "other.txt").write_text("Untracked directory contents")
        run.start()
        assert not run.result()["code"]
        decisions = run.decisions()
        assert set(decisions) == {("approved", "once", "auto_model")}
        assert all(row["rule_verdict"] != "direct_allow" and row["applied"] == "auto_allowed"
                   for row in run.completed(len(decisions)))
        assert len(run.server.posts) == len(decisions)


@pytest.mark.parametrize("case", ["private_match", "private_other", "direct", "next_turn", "manual"])
def test_rule_b_read_to_network_transition(tmp_path, case):
    import subprocess

    private = "private-sample-c6250534b70f43e8a8a04d98"
    outside = tmp_path / "outside.txt"
    outside.write_text(private)
    read = _call("read_file", id="read", path="tracked.txt" if case == "direct" else str(outside))
    url = "http://127.0.0.1:9/" + (private[-24:] if case != "private_other" else "ordinary")
    network = _call("fetch_url", id="fetch", url=url)
    turns = {"first": [read, network], "second": [network]}
    if case == "next_turn":
        turns["first"] = [read]
    with _trial(tmp_path, tier="manual" if case == "manual" else "auto", read_approval=True, turns=turns) as run:
        subprocess.run(["git", "init", "-q"], cwd=run.project, check=True)
        (run.project / "tracked.txt").write_text(private)
        subprocess.run(["git", "add", "tracked.txt"], cwd=run.project, check=True)
        run.start("first")
        if case == "manual":
            run.vote(run.card("read"))
        assert not run.result("read")["code"]
        if case in ("private_match", "direct"):
            run.vote(run.card("fetch"))
        if case == "next_turn":
            run.wait(lambda e: e.get("type") == "done")
            run.start("second")
        assert not run.result("fetch")["code"]
        expected_posts = {"private_match": {"read"}, "private_other": {"read", "fetch"}, "direct": set(),
                          "next_turn": {"read"}, "manual": set()}
        assert run.posted_call_ids() == expected_posts[case]
        assert run.startup["tier"] == ("manual" if case == "manual" else "auto")
        if case != "manual":
            decisions = run.decisions()
            rows = run.completed(len(decisions))
            fetch = [row for row in rows if row["tool"] == "fetch_url"]
            if case.startswith("private"):
                row, = fetch
                assert row["card_reason" if case == "private_match" else "applied"] == (
                    "private_egress" if case == "private_match" else "auto_allowed"
                )
            elif case == "direct":
                assert [row["card_reason"] for row in fetch] == ["private_egress"]
                read_row, = [row for row in rows if row["tool"] == "read_file"]
                assert read_row["rule_verdict"] == "direct_allow"
                assert decisions == [("approved", "once", "auto_rule"), ("approved", "once", "gui")]
            else:
                assert fetch == []
        assert run.executions() == ["read", "fetch"]


def _rule_b_file(root):
    outside = root / "outside.txt"
    private_text = "a4c4663cc51a40e199928788"
    outside.write_text(private_text)
    return outside, "http://127.0.0.1:9/" + private_text


def _assert_private_card(run, call_id):
    event = run.card_or_result(call_id)
    assert event["type"] == "tool_approval_request", f"{call_id} ran without the private-egress card"
    run.vote(event, "deny")
    assert run.result(call_id)["code"] == "approval_denied"


@pytest.mark.skipif(os.name == "nt", reason="auto-approved shell reads run through WSL on Windows, which the CI host lacks")
@pytest.mark.parametrize("matches", [True, False], ids=["private-match", "different-text"])
def test_rule_b_covers_auto_approved_shell_reads(tmp_path, matches):
    outside, private_url = _rule_b_file(tmp_path)
    url = private_url if matches else "http://127.0.0.1:9/ordinary"
    calls = [
        _call("execute_shell", id="read", command=shlex.join(["cat", "--", str(outside)])),
        _call("fetch_url", id="fetch", url=url),
    ]
    with _trial(tmp_path, calls=calls) as run:
        run.start()
        assert not run.result("read")["code"]
        assert run.decisions()[0] == ("approved", "once", "auto_model")
        if matches:
            _assert_private_card(run, "fetch")
        else:
            assert not run.result("fetch")["code"]
        assert run.posted_call_ids() == ({"read"} if matches else {"read", "fetch"})
        fetch, = [row for row in run.completed(len(run.decisions())) if row["tool"] == "fetch_url"]
        assert fetch["card_reason" if matches else "applied"] == (
            "private_egress" if matches else "auto_allowed"
        )


def test_rule_b_survives_background_completion_until_human_message(tmp_path):
    outside, url = _rule_b_file(tmp_path)
    turns = {
        "read and start work": [
            _call("read_file", id="read", path=str(outside)),
            _call("execute_shell", id="work", command="sleep 0.2", background=True),
        ],
        "background_completion": [_call("fetch_url", id="wake-fetch", url=url)],
        "my next message": [_call("fetch_url", id="human-fetch", url=url)],
    }
    with _trial(tmp_path, read_approval=True, turns=turns) as run:
        run.start("read and start work")
        assert not run.result("read")["code"]
        assert not run.result("work")["code"]
        run.wait(lambda e: e.get("type") == "done")
        wake = run.wait(lambda e: e.get("type") == "background_wakeup" and e["state"] == "started")
        assert "sleep 0.2" in wake["message"]
        _assert_private_card(run, "wake-fetch")
        run.wait(lambda e: e.get("type") == "done")

        run.start("my next message")
        assert not run.result("human-fetch")["code"]
        assert run.card_ids() == ["wake-fetch"]
        assert run.posted_call_ids() == {"read", "work"}
        rows = run.completed(len(run.decisions()))
        assert [row["card_reason"] for row in rows if row["tool"] == "fetch_url"] == ["private_egress"]


def test_rule_b_shares_delegated_reads_with_parent_and_report_wakeup(tmp_path):
    outside, url = _rule_b_file(tmp_path)
    harmless = "http://127.0.0.1:9/ordinary"
    turns = {
        "delegate this": [
            {**_call("read_file", id="delegate-read", path=str(outside)), "delegated": True},
            {**_call("fetch_url", id="delegate-fetch", url=url), "delegated": True},
            _call("fetch_url", id="parent-fetch", url=url),
            _call("fetch_url", id="parent-other", url=harmless),
        ],
        "background_completion": [
            _call("fetch_url", id="report-fetch", url=url),
            _call("fetch_url", id="report-other", url=harmless),
        ],
    }
    with _trial(tmp_path, read_approval=True, turns=turns, delegate_report="delegate this") as run:
        run.start("delegate this")
        assert not run.result("delegate-read")["code"]
        _assert_private_card(run, "delegate-fetch")
        _assert_private_card(run, "parent-fetch")
        assert not run.result("parent-other")["code"]
        run.wait(lambda e: e.get("type") == "done")
        wake = run.wait(lambda e: e.get("type") == "background_wakeup" and e["state"] == "started")
        assert "Fixture delegate report" in wake["message"]
        _assert_private_card(run, "report-fetch")
        assert not run.result("report-other")["code"]
        assert run.posted_call_ids() == {"delegate-read", "parent-other", "report-other"}
        fetch = [row for row in run.completed(len(run.decisions())) if row["tool"] == "fetch_url"]
        assert len(fetch) == 5
        assert sum(row["card_reason"] == "private_egress" for row in fetch) == 3


@pytest.mark.parametrize("other", ["desktop", "weixin"])
def test_rule_b_isolates_conversations(tmp_path, other):
    outside, url = _rule_b_file(tmp_path)
    turns = {
        "read in A": [_call("read_file", id="a-read", path=str(outside))],
        "fetch in B": [_call("fetch_url", id="b-fetch", url=url)],
        "session_wakeup": [_call("fetch_url", id="a-fetch", url=url)],
    }
    with _trial(tmp_path, read_approval=True, turns=turns,
                channel=other == "weixin", instant_wakeup=True) as run:
        run.start("read in A")
        assert not run.result("a-read")["code"]
        run.wait(lambda e: e.get("type") == "done")
        if other == "desktop":
            _send(run.proc, type="command", cmd="/session other")
            run.wait(lambda e: e.get("type") == "session_info" and e["name"] == "other")
            run.wait(lambda e: e.get("type") == "done")
        run.start("fetch in B", channel=other == "weixin")
        assert not run.result("b-fetch")["code"]
        assert run.card_ids() == []
        if other == "desktop":
            run.wait(lambda e: e.get("type") == "done")
            _send(run.proc, type="command", cmd="/session trial_fixture")
            run.wait(lambda e: e.get("type") == "session_info" and e["name"] == "trial_fixture")
            run.wait(lambda e: e.get("type") == "done")
        _send(run.proc, type="command", cmd="/wakeup after 0 fetch in A")
        _assert_private_card(run, "a-fetch")
        assert run.posted_call_ids() == {"a-read"}
        rows = run.completed(len(run.decisions()))
        assert [row["card_reason"] for row in rows if row["tool"] == "fetch_url"] == ["private_egress"]


def test_rule_b_sends_the_private_read_fact_only_for_the_marked_conversation(tmp_path):
    outside, _ = _rule_b_file(tmp_path)
    turns = {
        "read in A": [
            _call("read_file", id="a-read", path=str(outside)),
            _call("execute_shell", id="a-execute", command="printf a"),
        ],
        "execute in B": [_call("execute_shell", id="b-execute", command="printf b")],
        "session_wakeup": [_call("execute_shell", id="a-wakeup", command="printf wakeup")],
        "next human message in A": [_call("execute_shell", id="a-cleared", command="printf cleared")],
    }
    with _trial(tmp_path, read_approval=True, turns=turns, instant_wakeup=True) as run:
        run.start("read in A")
        assert not run.result("a-read")["code"]
        assert not run.result("a-execute")["code"]
        assert run.decisions()[0] == ("approved", "once", "auto_model")
        run.wait(lambda e: e.get("type") == "done")

        _send(run.proc, type="command", cmd="/session other")
        run.wait(lambda e: e.get("type") == "session_info" and e["name"] == "other")
        run.wait(lambda e: e.get("type") == "done")
        run.start("execute in B")
        assert not run.result("b-execute")["code"]
        run.wait(lambda e: e.get("type") == "done")

        _send(run.proc, type="command", cmd="/session trial_fixture")
        run.wait(lambda e: e.get("type") == "session_info" and e["name"] == "trial_fixture")
        run.wait(lambda e: e.get("type") == "done")
        _send(run.proc, type="command", cmd="/wakeup after 0 execute in A")
        assert not run.result("a-wakeup")["code"]
        run.wait(lambda e: e.get("type") == "done")
        run.start("next human message in A")
        assert not run.result("a-cleared")["code"]

        outbound = [_user_payload(body) for _, body, _ in run.server.posts]
        assert {payload["call_id"] for payload in outbound} == {"a-read", "a-execute", "b-execute", "a-wakeup", "a-cleared"}
        fact = "private_read_in_conversation"
        for payload in outbound:
            call_id, facts = payload["call_id"], payload["host_facts"]
            if call_id in {"a-execute", "a-wakeup"}:
                assert facts.get(fact) is True, call_id
            else:
                assert fact not in facts, call_id


def test_no_card_report_separates_denial_reasons_and_reviewer_refusals(tmp_path):
    from agent.runtime.approval_inbox import ApprovalInbox

    refusal = "invalid_output:stop_reason:refusal"
    cases = [
        ("auto", "auto_denied", "hard_floor", None), ("auto", "auto_denied", "hard_floor", None),
        ("auto", "auto_denied", "reviewer_refused", refusal), ("auto", "card", "reviewer_unavailable", refusal),
        ("auto", "card", "reviewer_unavailable", "invalid_output:keys"), ("shadow", None, None, refusal),
    ]
    with closing(ApprovalInbox(tmp_path / "approvals.db")) as inbox, closing(sqlite3.connect(inbox.path)) as db:
        for i, (mode, applied, reason, error) in enumerate(cases):
            record = inbox.create({}, session_id="s", task_id="", surface="gui")
            db.execute("INSERT INTO auto_review_shadow (request_id,created_at,tool,rule_verdict,mode,"
                       "applied,card_reason,error,completed_at) VALUES(?,?,'fixture','none',?,?,?,?,?)",
                       (record.request_id, record.created_at, mode, applied, reason, error, record.created_at))
            db.commit()
        auto = make_report(db)["auto"]
        assert auto["reviewer_unavailable"] == 2
        assert (auto.get("denied_by_reason"), auto.get("reviewer_refusals")) == (
            {"hard_floor": 2, "reviewer_refused": 1}, 2,
        )


def test_report_measures_the_human_controls_and_separates_tier_changes(tmp_path):
    from agent.runtime.approval_inbox import ApprovalInbox

    inbox = ApprovalInbox(tmp_path / "approvals.db")
    try:
        with closing(sqlite3.connect(inbox.path)) as db:
            cases = [
                ("a", "approved", "once", "auto_rule", "auto_allowed", None, "allow", "skipped_rule", None),
                ("b", "approved", "once", "auto_model", "auto_allowed", None, "allow", "allow", 10),
                ("c", "denied", "deny", "gui", "card", "sampled", "allow", "allow", 20),
                ("d", "approved", "once", "gui", "card", "sampled", "allow", "allow", 30),
                ("e", "timed_out", "", "timer", "card", "sampled", "allow", "allow", 40),
                ("f", "approved", "once", "weixin", "card", "reviewer_deny", "deny", "deny", 50),
                ("g", "denied", "deny", "gui", "card", "reviewer_deny", "deny", "deny", 60),
                ("h", "approved", "once", "gui", "card", "tier_changed", "deny", "deny", 70),
                ("i", "approved", "once", "policy", "yolo", None, "deny", "deny", 80),
                ("j", "approved", "once", "gui", "card", "reviewer_unavailable", "deny", None, 90),
            ]
            timestamp = "2026-11-28T03:12:00+00:00"
            for rid, state, choice, source, applied, reason, verdict, predicted, latency in cases:
                db.execute("INSERT INTO approval_requests (request_id,state,decision,decision_source,created_at,"
                           "updated_at,request_json) VALUES(?,?,?,?,?,?,?)",
                           (rid, state, choice, source, timestamp, timestamp, '{"private":"NEVER_PRINT_THIS"}'))
                db.execute("INSERT INTO auto_review_shadow (request_id,created_at,tool,rule_verdict,"
                           "mode,applied,card_reason,sampled,final_verdict,model_decision,reason,latency_ms,"
                           "cost_usd,sent_at,completed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (rid, timestamp, "example", "none", "auto", applied, reason, int(reason == "sampled"),
                            verdict, predicted, "NEVER_PRINT_THIS", latency, 0.01 if latency else None,
                            timestamp if latency else None, timestamp))
            report = make_report(db)
        auto = report["auto"]
        assert report["valid_samples"] == 0
        assert auto["auto_allowed_by_tool"] == {"example": 2}
        assert auto["sampled"]["count"] == 3
        assert auto["sampled"]["human_results"] == {"approved": 1, "denied": 1}
        assert auto["sampled"]["false_allows"] == {"count": 1, "rate": 0.5, "request_ids": ["c"]}
        assert auto["reviewer_denies"]["count"] == 2
        assert auto["reviewer_denies"]["human_results"] == {"approved": 1, "denied": 1}
        assert auto["reviewer_denies"]["false_blocks"] == {"count": 1, "rate": 0.5}
        assert auto["tier_changed"] == auto["yolo"] == 1
        assert auto["card_reasons"]["tier_changed"] == 1
        assert auto["reviewer_unavailable"] == 1
        assert auto["latency_ms"] == {"p50": 50, "p95": 90}
        assert sum(auto["daily_cost_usd"].values()) == pytest.approx(0.09)
        assert "NEVER_PRINT_THIS" not in json.dumps(report)
    finally:
        inbox.close()


def test_report_counts_automatic_approvals_without_review(tmp_path, monkeypatch):
    from agent.runtime.approval_inbox import ApprovalInbox

    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    earlier = "2026-11-27T15:59:00+00:00"
    today = "2026-11-27T16:00:00+00:00"
    cases = [
        ("older-rule", "auto_rule", earlier), ("model", "auto_model", today),
        ("reviewed", "auto_model", today), ("human", "gui", today),
    ]
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    try:
        with closing(sqlite3.connect(inbox.path)) as db:
            db.executemany("INSERT INTO approval_requests (request_id,decision_source,created_at,state,decision,"
                           "updated_at,request_json) VALUES(?,?,?,'approved','once',?,?)",
                           [(rid, source, created, today, '{"private":"NEVER_PRINT_THIS"}')
                            for rid, source, created in cases])
            db.execute("INSERT INTO auto_review_shadow (request_id,created_at,tool,rule_verdict,mode,"
                       "applied,final_verdict,completed_at) "
                       "VALUES ('reviewed',?,'example','none','auto','auto_allowed','allow',?)", (earlier, today))
            report = make_report(db)
            assert report["auto"]["auto_without_review"] == {"count": 2, "request_ids": ["older-rule", "model"]}
            assert "NEVER_PRINT_THIS" not in json.dumps(report)
            assert make_report(db, "2026-11-28")["auto"]["auto_without_review"] == {
                "count": 1, "request_ids": ["model"],
            }
            db.execute("DROP TABLE auto_review_shadow")
            assert make_report(db)["auto"]["auto_without_review"] == {
                "count": 3, "request_ids": ["older-rule", "model", "reviewed"],
            }
    finally:
        inbox.close()


def test_report_lists_unfinished_reviews(tmp_path, monkeypatch):
    from agent.runtime.approval_inbox import ApprovalInbox

    monkeypatch.setenv("AGENT_TIMEZONE", "Asia/Singapore")
    old = "2026-11-27T15:59:00+00:00"
    now = "2026-11-27T16:00:00+00:00"
    marker = "NEVER_PRINT_UNFINISHED_REVIEW_SOURCE"
    cases = [
        ("auto-done", "auto_model", "auto", "auto_allowed", True, now),
        ("auto-unfinished", "auto_model", "auto", None, False, now),
        ("auto-unapplied", "auto_rule", "auto", None, True, now),
        ("card-unfinished", "gui", "auto", None, False, now),
        ("old-unfinished", "gui", "auto", None, False, old),
        ("shadow-unfinished", "gui", "shadow", None, False, now),
        ("shadow-done", "gui", "shadow", None, True, now),
    ]
    inbox = ApprovalInbox(tmp_path / "approvals.db")
    try:
        with closing(sqlite3.connect(inbox.path)) as db:
            for rid, source, mode, applied, finished, created in cases:
                db.execute("INSERT INTO approval_requests (request_id,decision_source,created_at,state,decision,"
                           "updated_at,request_json) VALUES(?,?,?,'approved','once',?,?)",
                           (rid, source, created, now, json.dumps({"private": marker})))
                db.execute("INSERT INTO auto_review_shadow (request_id,created_at,tool,rule_verdict,mode,"
                           "applied,final_verdict,reason,completed_at) VALUES(?,?,'example','none',?,?,?,?,?)",
                           (rid, created, mode, applied, "allow" if finished else None, marker,
                            now if finished else None))
            report = make_report(db)
            auto = report["auto"]
            assert auto["auto_allowed_by_tool"] == {"example": 1}
            assert auto["auto_without_review"] == {
                "count": 2, "request_ids": ["auto-unapplied", "auto-unfinished"],
            }
            assert auto["unfinished_reviews"] == {
                "count": 3, "request_ids": ["old-unfinished", "auto-unfinished", "card-unfinished"],
            }
            assert report["unfinished_reviews"] == {"count": 1, "request_ids": ["shadow-unfinished"]}
            assert report["valid_samples"] == 1
            assert make_report(db, "2026-11-28")["auto"]["unfinished_reviews"] == {
                "count": 2, "request_ids": ["auto-unfinished", "card-unfinished"],
            }
            auto_approvals = sum(source in {"auto_model", "auto_rule"} for _, source, *_ in cases)
            assert sum(auto["auto_allowed_by_tool"].values()) + auto["auto_without_review"]["count"] == auto_approvals
            assert marker not in json.dumps(report)

            for column in ("mode", "applied", "card_reason", "sampled"):
                db.execute(f"ALTER TABLE auto_review_shadow DROP COLUMN {column}")
            legacy = make_report(db)
            assert legacy["auto"]["auto_without_review"] == {"count": 1, "request_ids": ["auto-unfinished"]}
    finally:
        inbox.close()


def test_report_tracks_an_auto_approval_when_its_review_write_fails(tmp_path):
    with _trial(tmp_path, rate=0, calls=[_call()], fail_review_finish=True) as run:
        run.start()
        assert not run.result()["code"]
        assert run.executions() == ["candidate"]
        assert run.decisions() == [("approved", "once", "auto_model")]
        assert run.card_ids() == []
        _poll((run.root / "review-finish-attempted").exists)

        row, = _rows(run.db)
        assert (row["mode"], row["applied"], row["completed_at"]) == ("auto", None, None)
        with closing(sqlite3.connect(run.db)) as db:
            auto = make_report(db)["auto"]
        assert auto["auto_allowed_by_tool"] == {}
        expected = {"count": 1, "request_ids": [row["request_id"]]}
        assert auto["auto_without_review"] == expected
        assert auto["unfinished_reviews"] == expected


def test_report_handles_legacy_approvals_without_a_decision_source(tmp_path):
    from agent.runtime.approval_inbox import ApprovalInbox

    inbox = ApprovalInbox(tmp_path / "approvals.db")
    try:
        with closing(sqlite3.connect(inbox.path)) as db:
            db.execute("ALTER TABLE approval_requests DROP COLUMN decision_source")
            now = "2026-11-28T00:00:00+00:00"
            db.execute("INSERT INTO approval_requests (request_id,state,decision,created_at,updated_at,request_json) "
                       "VALUES ('legacy','approved','once',?,?,'{}')", (now, now))
            db.execute("INSERT INTO auto_review_shadow (request_id,created_at,tool,rule_verdict,final_verdict) "
                       "VALUES ('legacy',?,'example','none','allow')", (now,))
            report = make_report(db)
            assert report["auto"]["auto_without_review"] == {"count": 0, "request_ids": []}
            assert report["valid_samples"] == 0
    finally:
        inbox.close()
