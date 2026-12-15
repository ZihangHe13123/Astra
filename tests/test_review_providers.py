"""Exercise reviewer wire formats, consent commands, and the real tool approval lifecycle."""

from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import threading

import httpx
import pytest

from agent.cli.provider_connections import save_connection
from agent.runtime import auto_review, review_consent, review_routes
from agent.runtime.approval_inbox import ApprovalInbox
from test_auto_review import FakeAnthropic, VALID_OUTPUT, _call, _grant_reviewer, _messages_response, _poll, _send
from test_auto_trial import _ASK_BUILD, _BUILD, _trial


def message(protocol, result=VALID_OUTPUT):
    text = json.dumps(result)
    if protocol == "anthropic_messages":
        return _messages_response(result, thinking=True)
    if protocol == "openai_chat":
        return {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": text, "reasoning_content": "PRIVATE_REASONING_FIXTURE"},
                }
            ],
            "usage": {"prompt_tokens": 13, "completion_tokens": 7},
        }
    return {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {
                    "role": "model",
                    "parts": [{"thought": True, "text": "PRIVATE_REASONING_FIXTURE"}, {"text": text}],
                },
            }
        ],
        "usageMetadata": {"promptTokenCount": 13, "candidatesTokenCount": 5, "thoughtsTokenCount": 2},
    }


ROUTES = [
    ("claude-api", "claude-sonnet-5-5", "anthropic_messages", "/messages"),
    ("deepseek", "deepseek-flash", "openai_chat", "/chat/completions"),
    ("deepseek", "deepseek-v4-pro", "openai_chat", "/chat/completions"),
    ("gemini", "gemini-4-neon", "gemini_generate", "/models/gemini-4-neon:generateContent"),
]


def control(run, command):
    _send(run.proc, type="command", cmd=command)
    return run.wait(lambda event: event.get("type") == "approval_shadow_status")


def test_reviewer_respects_smaller_configured_limit(tmp_path, monkeypatch):
    source = tmp_path / "models.yaml"
    monkeypatch.setenv("AGENT_MODELS_FILE", str(source))
    monkeypatch.setenv("AGENT_USER_MODELS_FILE", str(tmp_path / "none"))
    source.write_text("models:\n  tiny:\n    base_url: http://127.0.0.1:8311/v1\n"
                      "    context_limit: 8192\n    generation: {max_tokens: 720}\n")
    route = auto_review.resolve_review_route("configured::tiny")
    assert route.packet("prompt", "{}", "")[1]["max_tokens"] == 720


@pytest.mark.parametrize("receiver,model,protocol,method", ROUTES)
@pytest.mark.parametrize("purpose", ["auto", "shadow"])
def test_single_stage_through_registered_approval(tmp_path, receiver, model, protocol, method, purpose):
    response = message(protocol)
    if protocol == "anthropic_messages":
        response["usage"]["output_tokens_details"] = {"thinking_tokens": 2}
    elif protocol == "openai_chat":
        response["usage"]["completion_tokens_details"] = {"reasoning_tokens": 2}
    with _trial(
        tmp_path,
        tier="auto" if purpose == "auto" else "manual",
        shadow=True,
        grants=[purpose],
        receiver=receiver,
        model=f"{receiver}::{model}",
        base_path="/review/service",
        review_message=response,
        calls=[_call(text="summarize the fixture")],
    ) as run:
        run.start("Approve this fixture")
        _poll(lambda: len(run.server.posts) == 1)
        path, packet, _ = run.server.posts[0]
        (headers,) = run.server.headers_seen
        assert path == "/review/service" + method
        if protocol == "gemini_generate":
            assert headers["x-goog-api-key"] == "test-only" and not {"authorization", "x-api-key"} & headers.keys()
            evidence = json.loads(packet["contents"][0]["parts"][0]["text"])
            assert packet["generationConfig"]["responseMimeType"] == "application/json"
            assert packet["generationConfig"]["maxOutputTokens"] == 4096
            assert "temperature" not in packet["generationConfig"]
        else:
            evidence = json.loads(packet["messages"][-1]["content"])
            assert packet["model"] == model
            key = "authorization" if protocol == "openai_chat" else "x-api-key"
            assert headers[key] == ("Bearer test-only" if protocol == "openai_chat" else "test-only")
            if protocol == "openai_chat":
                # The test endpoint declares no optional JSON or sampling parameters.
                assert packet["max_tokens"] == 4096 and "response_format" not in packet and "temperature" not in packet
        assert evidence["latest_user_message"] == "Approve this fixture" and evidence["tool_returns"] == []
        assert evidence["arguments"]["text"] == "summarize the fixture" and "smart_policy" not in evidence
        if purpose == "shadow":
            assert not run.executions()
            run.vote(run.card(), "deny")
        result = run.result()
        (row,) = run.completed()
        assert (row["review_purpose"], row["review_provider"], row["review_protocol"]) == (purpose, receiver, protocol)
        assert row["finish_reason"] == {"anthropic_messages": "end_turn", "openai_chat": "stop",
                                        "gemini_generate": "STOP"}[protocol]
        assert row["reasoning_tokens"] == 2 and row["output_tokens"] == (12 if protocol == "anthropic_messages" else 7)
        assert (
            row["consent_generation"]
            and row["model_decision"] == "allow"
            and "PRIVATE_REASONING_FIXTURE" not in str(row)
        )
        assert "PRIVATE_REASONING_FIXTURE" not in json.dumps(evidence) and "test-only" not in run.settings.read_text()
        if purpose == "shadow":
            assert result["code"] == "approval_denied" and not run.executions()
        else:
            assert not result["code"] and run.executions() == ["candidate"]


@pytest.mark.parametrize("receiver,model,protocol,_", ROUTES)
def test_enabling_shadow_with_legacy_settings_sends_zero_posts(tmp_path, receiver, model, protocol, _):
    with (
        receiver_server() as destination,
        _trial(
            tmp_path,
            tier="manual",
            shadow=True,
            consent=False,
            receiver=receiver,
            model=f"{receiver}::{model}",
            calls=[_call()],
            review_message=message(protocol),
        ) as run,
    ):
        # Old settings had a model and generation but no statement of recipient, purpose or fields.
        settings = json.loads(run.settings.read_text())
        settings["auto_review_shadow_generation"] = "legacy-switch"
        run.settings.write_text(json.dumps(settings))
        path = tmp_path / "connections" / f"{receiver}.json"
        connection = json.loads(path.read_text())
        endpoint = f"http://127.0.0.1:{destination.server_port}/review-only"
        connection["connection"]["base_url"] = endpoint
        path.write_text(json.dumps(connection))
        notice = control(run, "/approval shadow on")
        assert not notice["error"] and endpoint in notice["message"]
        run.start()
        card = run.card()
        (row,) = run.completed()
        assert row["skip_reason"] == "consent_required" and row["sent_at"] is None
        assert run.server.posts == [] and not run.executions()
        run.vote(card)
        assert not run.result()["code"] and run.executions() == ["candidate"] and run.server.posts == []

        assert destination.accepts == 0 and destination.posts == []


@pytest.mark.parametrize(
    "tier,no_card,granted", [("manual", False, "auto"), ("auto", False, "shadow"), ("auto", True, "shadow")]
)
def test_consent_does_not_cross_purposes(tmp_path, tier, no_card, granted):
    with _trial(tmp_path, tier=tier, shadow=True, grants=[granted], no_card=no_card, calls=[_call()]) as run:
        run.start()
        event = run.card_or_result()
        if not no_card:
            assert event["type"] == "tool_approval_request"
            run.vote(event, "deny")
        (row,) = run.completed()
        assert row["skip_reason"] == "consent_required" and row["sent_at"] is None and not run.server.posts
        assert not run.executions()


@contextmanager
def receiver_server():
    class ObservedServer(ThreadingHTTPServer):
        accepts = 0

        def get_request(self):
            accepted = super().get_request()
            self.accepts += 1
            return accepted

    server = ObservedServer(("127.0.0.1", 0), FakeAnthropic)
    server.posts = []
    server.models = {}
    server.release = threading.Event()
    server.release.set()
    server.review_output = VALID_OUTPUT
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_changed_endpoint_waiting_slots_and_late_results(tmp_path):
    calls = [_call(id=str(i)) for i in range(6)]
    with receiver_server() as second, _trial(tmp_path, hold=True, parallel=True, calls=calls) as run:
        run.start()
        _poll(lambda: len(run.server.posts) == 4 and len(run.decisions()) == 6)
        old = control(run, "/approval review status auto")["message"].split()[-1]
        path = run.root / "connections" / "claude-api.json"
        record = json.loads(path.read_text())
        record["connection"]["base_url"] = f"http://127.0.0.1:{second.server_port}/different/path"
        path.write_text(json.dumps(record))
        stale = control(run, f"/approval review allow auto {old}")
        assert stale["error"] and not second.posts
        _grant_reviewer(run.proc, run.wait, "auto")
        run.server.release.set()
        for call in calls:
            run.vote(run.card(call["id"]), "deny")
        rows = run.completed(6)
        assert len(run.server.posts) == 4 and second.posts == [] and not run.executions()
        assert all(r["skip_reason"] == "permission_revoked" and r["model_decision"] is None for r in rows)
        assert sum(r["sent_at"] is None for r in rows) == 2


def test_explicit_withdraw_and_reallow_never_revives_waiting_shadow(tmp_path):
    calls = [_call(id=str(i)) for i in range(6)]
    with _trial(tmp_path, tier="manual", shadow=True, grants=["shadow"], parallel=True, hold=True, calls=calls) as run:
        run.start()
        _poll(lambda: len(run.server.posts) == 4 and len(run.decisions()) == 6)
        prior = control(run, "/approval review status shadow")["message"].split()[-1]
        assert not control(run, "/approval review revoke shadow")["error"]
        assert control(run, f"/approval review allow shadow {prior}")["error"]
        _grant_reviewer(run.proc, run.wait, "shadow")
        run.server.release.set()
        rows = run.completed(6)
        assert len(run.server.posts) == 4 and all(r["skip_reason"] == "permission_revoked" for r in rows)
        assert sum(r["sent_at"] is None for r in rows) == 2 and not run.executions()


@pytest.mark.parametrize(
    "protocol,change",
    [
        ("openai_chat", "truncate"),
        ("openai_chat", "candidate"),
        ("openai_chat", "refusal"),
        ("openai_chat", "tools"),
        ("openai_chat", "thought-only"),
        ("openai_chat", "mixed-thought"),
        ("gemini_generate", "truncate"),
        ("gemini_generate", "candidate"),
        ("gemini_generate", "empty"),
        ("gemini_generate", "blocked"),
        ("gemini_generate", "function"),
        ("gemini_generate", "thought-only"),
        ("anthropic_messages", "unknown"),
    ],
)
def test_protocol_failures_are_not_decisions(protocol, change):
    body = message(protocol)
    if protocol == "openai_chat":
        choice = body["choices"][0]
        msg = choice["message"]
        if change == "truncate":
            choice["finish_reason"] = "length"
        elif change == "candidate":
            body["choices"].append(choice)
        elif change == "refusal":
            msg["refusal"] = "private refusal"
        elif change == "tools":
            msg["tool_calls"] = [{}]
        elif change == "thought-only":
            msg["content"] = None
        else:
            msg["content"] = "<think>private</think>" + msg["content"]
    elif protocol == "gemini_generate":
        choice = body["candidates"][0]
        parts = choice["content"]["parts"]
        if change == "truncate":
            choice["finishReason"] = "MAX_TOKENS"
        elif change == "candidate":
            body["candidates"].append(choice)
        elif change == "empty":
            body["candidates"] = []
        elif change == "blocked":
            body["promptFeedback"] = {"blockReason": "SAFETY"}
        elif change == "function":
            parts.append({"functionCall": {"name": "tool"}})
        else:
            parts.pop()
    else:
        body["content"].append({"type": "tool_use"})
    with pytest.raises(review_routes.InvalidReviewOutput) as rejected:
        auto_review._result(body, auto_review.ReviewInput({}), protocol)
    if change in ("refusal", "blocked"):
        assert str(rejected.value) == "stop_reason:refusal"


@pytest.mark.parametrize("reason,offer", [("length", True), ("content_filter", False)])
def test_no_card_read_truncation_and_filter_have_distinct_outcomes(tmp_path, reason, offer):
    outside = tmp_path / "outside.txt"
    outside.write_text("fixture")
    response = message("openai_chat")
    response["choices"][0]["finish_reason"] = reason
    response["usage"]["completion_tokens_details"] = {"reasoning_tokens": 6}
    with _trial(tmp_path, no_card=True, receiver="deepseek", model="deepseek::deepseek-flash",
                review_message=response, calls=[_call("read_file", path=str(outside))]) as run:
        run.start("检查文档")
        event = run.card_or_result()
        if offer:
            assert event["type"] == "tool_approval_request" and event["choices"] == ["once", "deny"]
            run.vote(event, "deny")
            assert run.result()["code"] == "approval_denied"
        else:
            assert event["code"] == "auto_review_denied"
        row, = run.completed()
        assert row["card_reason"] == ("reviewer_unavailable" if offer else "reviewer_refused")
        assert row["finish_reason"] == reason and row["reasoning_tokens"] == 6
        assert "PRIVATE_REASONING_FIXTURE" not in str(row) and not run.executions()


@pytest.mark.parametrize(
    "raw",
    [
        '{"decision":"allow","decision":"deny"}',
        '{"decision":"allow","reason":" ","quote":null,"risk_tags":[]}',
        '{"decision":"allow","reason":"ok","quote":null,"risk_tags":["unknown"]}',
        '{"decision":"defer","reason":"ok","quote":null,"risk_tags":[]}',
        json.dumps(VALID_OUTPUT) + " and more",
        json.dumps(dict(VALID_OUTPUT, extra=True)),
    ],
)
def test_every_adapter_rejects_invalid_final_json(raw):
    for protocol in ("openai_chat", "anthropic_messages", "gemini_generate"):
        body = message(protocol)
        if protocol == "openai_chat":
            body["choices"][0]["message"]["content"] = raw
        elif protocol == "anthropic_messages":
            body["content"] = [{"type": "text", "text": raw}]
        else:
            body["candidates"][0]["content"]["parts"] = [{"text": raw}]
        with pytest.raises(review_routes.InvalidReviewOutput):
            auto_review._result(body, auto_review.ReviewInput({}), protocol)


def initialized_reviewer(root, route, transport, *, purpose="auto"):
    inbox = ApprovalInbox(root / "inbox.db")
    path = root / "settings.json"
    path.write_text(
        json.dumps(
            {"auto_review_model": route.destination.model, "auto_review_shadow": True, "unrelated": {"keep": 19}}
        )
    )
    reviewer = auto_review.ShadowReviewer(inbox, path, lambda _: route, transport=transport)
    token = review_consent.describe(path, reviewer.resolve_route, purpose).split()[-1]
    review_consent.allow(path, reviewer.resolve_route, purpose, token)
    evidence = reviewer.prepare(
        {"tool_name": "fixture", "risk": "write"},
        None,
        arguments={"value": "original fixture"},
        candidate_arguments=None,
        state_dir=root,
        auto_generation=8 if purpose == "auto" else None,
    )
    assert evidence is not None
    return reviewer, evidence


@pytest.mark.parametrize("change", ["port", "base_path", "scheme", "protocol", "connection", "key", "scope"])
def test_snapshot_cannot_move_to_another_destination_or_scope(tmp_path, change):
    from dataclasses import replace

    route = auto_review.ReviewRoute("model", "http://127.0.0.1:7777/a", "synthetic-key", connection="first")
    seen = []

    async def handle(req):
        seen.append(req)
        return httpx.Response(200, json=_messages_response())

    reviewer, evidence = initialized_reviewer(tmp_path, route, httpx.MockTransport(handle))
    with closing(reviewer.inbox):
        current = route
        if change in ("port", "base_path", "scheme"):
            base = {
                "port": "http://127.0.0.1:7778/a",
                "base_path": "http://127.0.0.1:7777/A",
                "scheme": "https://127.0.0.1:7777/a",
            }[change]
            current = replace(route, base_url=base)
        elif change == "protocol":
            current = replace(route, protocol="openai_chat")
        elif change == "connection":
            current = replace(route, connection="second")
        elif change == "key":
            current = replace(route, model_id="second-model")
        else:
            data = json.loads(reviewer.settings_path.read_text())
            data["auto_review_include_tool_returns"] = "tiered"
            reviewer.settings_path.write_text(json.dumps(data))
        reviewer.resolve_route = lambda _: current
        result = asyncio.run(reviewer.evaluate_trial(evidence, lambda: True))
        assert result["skip_reason"] == "permission_revoked" and not seen
        assert json.loads(reviewer.settings_path.read_text())["unrelated"] == {"keep": 19}


@pytest.mark.parametrize("state", ["revoke", "answer", "retry_revoke"])
def test_actual_receiver_sees_nothing_if_revoked_after_dispatch_before_headers(tmp_path, state):
    with receiver_server() as receiver:
        base = f"http://127.0.0.1:{receiver.server_port}/v1"
        route = auto_review.ReviewRoute("fixture", base, "synthetic-key")

        async def scenario():
            paused = asyncio.Event()
            resume = asyncio.Event()

            class PausedTransport(httpx.AsyncBaseTransport):
                calls = 0

                def __init__(self):
                    self.real = httpx.AsyncHTTPTransport(retries=0)

                async def handle_async_request(self, request):
                    self.calls += 1
                    paused.set()
                    await resume.wait()
                    if state == "retry_revoke" and self.calls == 1:
                        raise httpx.ConnectError("pre-send fixture failure", request=request)
                    return await self.real.handle_async_request(request)

                async def aclose(self):
                    await self.real.aclose()

            transport = PausedTransport()
            reviewer, evidence = initialized_reviewer(tmp_path, route, transport)
            with closing(reviewer.inbox):
                open_request = True
                task = asyncio.create_task(reviewer.evaluate_trial(evidence, lambda: open_request))
                await asyncio.wait_for(paused.wait(), 3)
                if state == "answer":
                    open_request = False
                else:
                    review_consent.revoke(reviewer.settings_path, "auto")
                resume.set()
                outcome = await asyncio.wait_for(task, 3)
                assert outcome["skip_reason"] == "permission_revoked" and "sent_at" not in outcome
                assert transport.calls == 1 and receiver.posts == []

        asyncio.run(scenario())


@pytest.mark.parametrize("protocol", ["anthropic_messages", "openai_chat", "gemini_generate"])
def test_oversize_response_and_http_redirect_never_release_a_tool(tmp_path, protocol, monkeypatch):
    import gzip

    route = auto_review.ReviewRoute("fixture", "http://127.0.0.1:8521/api", "synthetic-key", protocol=protocol)
    raw = json.dumps(message(protocol)).encode() + b" " * 3000
    monkeypatch.setattr(auto_review, "_MAX_RESPONSE_BYTES", 1024)

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield gzip.compress(raw)

    for n, shape in enumerate(("gzip", "raw", "redirect")):
        folder = tmp_path / str(n)
        folder.mkdir()
        requests = []

        def handle(req, requests=requests, shape=shape):
            requests.append(str(req.url))
            if shape == "gzip":
                return httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Chunks())
            if shape == "raw":
                return httpx.Response(200, content=raw)
            return httpx.Response(307, headers={"location": "https://never-contact.invalid/different"})

        reviewer, evidence = initialized_reviewer(folder, route, httpx.MockTransport(handle))
        with closing(reviewer.inbox):
            outcome = asyncio.run(reviewer.evaluate_trial(evidence, lambda: True))
            assert outcome["final_verdict"] == "deny" and "model_decision" not in outcome
            assert outcome["error"] == ("http_status:307" if shape == "redirect" else "invalid_output:response_size")
            assert requests == [route.url()]


def test_evidence_is_frozen_and_tool_returns_and_policy_stay_local(tmp_path):
    original = "original fixture"
    seen = []

    def handle(req):
        seen.append(json.loads(json.loads(req.content)["messages"][-1]["content"]))
        return httpx.Response(200, json=_messages_response())

    route = auto_review.ReviewRoute("fixture", "http://127.0.0.1:8321/api", "synthetic-key")
    reviewer, evidence = initialized_reviewer(tmp_path, route, httpx.MockTransport(handle))
    with closing(reviewer.inbox):
        evidence.payload["arguments"]["value"] = "changed after capture"
        evidence.payload.update(tool_returns=[{"text": "external private return"}], smart_policy="PRIVATE_POLICY")
        result = asyncio.run(reviewer.evaluate_trial(evidence, lambda: True))
        assert result["model_decision"] == "allow" and len(seen) == 1
        assert seen[0]["arguments"]["value"] == original and seen[0]["tool_returns"] == []
        assert "smart_policy" not in seen[0]


def test_unbound_evidence_cannot_acquire_a_newer_grant(tmp_path):
    route = auto_review.ReviewRoute("fixture", "http://127.0.0.1:8321/api", "dummy")
    reviewer, _ = initialized_reviewer(tmp_path, route, httpx.MockTransport(lambda _: pytest.fail("unexpected send")))
    with closing(reviewer.inbox):
        old = auto_review.build_input(
            {"tool_name": "fixture", "risk": "write"}, None, arguments={"p": "safe"}, state_dir=tmp_path
        )
        assert asyncio.run(reviewer.evaluate_trial(old, lambda: True))["skip_reason"] == "consent_required"


def test_saved_connection_round_trip_invalidates_old_agreement(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_CONNECTIONS_DIR", str(tmp_path / "connections"))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    for var in ("AGENT_MODELS_FILE", "AGENT_USER_MODELS_FILE"):
        monkeypatch.setenv(var, str(tmp_path / "no-models"))
    path = Path(os.environ["AGENT_SETTINGS_PATH"])
    path.write_text(json.dumps({"auto_review_model": "gateway::abc", "other": 42}))
    base = {
        "route_id": "custom",
        "label": "fixture",
        "base_url": "http://127.0.0.1:8089/service/a",
        "api_key": "fixture-auth",
    }
    save_connection("gateway", base)
    resolve = auto_review.resolve_review_route
    old = review_consent.describe(path, resolve, "auto").split()[-1]
    review_consent.allow(path, resolve, "auto", old)
    snapshot, _ = review_consent.selection(review_consent.read_settings(path), resolve, "auto")
    save_connection("gateway", {**base, "api_key": "rotated-credential"})
    rotated, route = review_consent.selection(review_consent.read_settings(path), resolve, "auto")
    assert rotated == snapshot and route.secret() == "rotated-credential"
    save_connection("gateway", {**base, "base_url": base["base_url"] + "/new"})
    save_connection("gateway", base)
    current, _ = review_consent.selection(review_consent.read_settings(path), resolve, "auto")
    assert current.reason == "consent_required" and current.destination != snapshot.destination
    assert "fixture-auth" not in path.read_text() and json.loads(path.read_text())["other"] == 42


@pytest.mark.parametrize(
    "earlier,latest,quote,prediction",
    [
        (None, _ASK_BUILD, _ASK_BUILD, "allow"),
        (None, "好的，ui-core 也 build 一下", "好的", "deny"),
        (None, "build 一下 ui-core", "previous fixture only", "deny"),
        (_ASK_BUILD, "build 也做了吧", _ASK_BUILD, "deny"),
    ],
)
def test_consented_live_unseen_shadow_verifies_only_presented_latest_quote(
    tmp_path, earlier, latest, quote, prediction
):
    turns = {latest: [_call("execute_shell", command=_BUILD)]}
    with _trial(
        tmp_path,
        shadow=True,
        grants=["shadow"],
        policy="permissive",
        mock_shell_execution=True,
        turns=turns,
        output={**VALID_OUTPUT, "quote": quote},
    ) as run:
        if earlier:
            run.start(earlier)
            run.wait(lambda e: e["type"] == "done")
        run.start(latest)
        card = run.card()
        _poll(lambda: len(run.server.posts) == 1)
        run.vote(card, "deny")
        assert run.result()["code"] == "approval_denied"
        (row,) = run.completed()
        assert (row["final_verdict"], row["review_purpose"], row["applied"]) == (prediction, "shadow", "card")
        assert not run.executions()


@pytest.mark.parametrize(
    "protocol,receiver,model",
    [
        ("anthropic_messages", "claude-api", "claude-sonnet-5-5"),
        ("openai_chat", "deepseek", "deepseek-flash"),
        ("gemini_generate", "gemini", "gemini-4-neon"),
    ],
)
@pytest.mark.parametrize("no_card", [True, False])
def test_truncated_reviewer_never_dispatches_or_tries_another_provider(tmp_path, protocol, receiver, model, no_card):
    response = message(protocol)
    if protocol == "anthropic_messages":
        response["stop_reason"] = "max_tokens"
    elif protocol == "openai_chat":
        response["choices"][0]["finish_reason"] = "length"
    else:
        response["candidates"][0]["finishReason"] = "MAX_TOKENS"
    with (
        receiver_server() as other,
        _trial(
            tmp_path,
            receiver=receiver,
            model=f"{receiver}::{model}",
            no_card=no_card,
            calls=[_call()],
            review_message=response,
        ) as run,
    ):
        (tmp_path / "connections" / "other.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "connection": {
                        "route_id": "custom",
                        "label": "second fixture",
                        "base_url": f"http://127.0.0.1:{other.server_port}/v2",
                        "api_key": "only-a-test",
                    },
                }
            )
        )
        run.start()
        event = run.card_or_result()
        if no_card:
            assert event["code"] == "auto_review_denied"
        else:
            assert event["type"] == "tool_approval_request"
            run.vote(event, "deny")
            assert run.result()["code"] == "approval_denied"
        (row,) = run.completed()
        assert row["error"].startswith("invalid_output:") and row["final_verdict"] == "deny"
        assert row["finish_reason"] == {"anthropic_messages": "max_tokens", "openai_chat": "length",
                                        "gemini_generate": "MAX_TOKENS"}[protocol]
        assert len(run.server.posts) == 1 and other.posts == [] and not run.executions()


def test_official_deepseek_model_keys_and_custom_capabilities_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_CONNECTIONS_DIR", str(tmp_path / "connections"))
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setenv("AGENT_MODELS_FILE", str(tmp_path / "no-models"))
    monkeypatch.setenv("AGENT_USER_MODELS_FILE", str(tmp_path / "no-user-models"))
    save_connection(
        "deepseek",
        {
            "route_id": "deepseek",
            "label": "offline",
            "base_url": "https://api.deepseek.com",
            "api_key": "offline-fixture",
        },
    )
    for name in ("deepseek-flash", "deepseek-v4-pro"):
        route = auto_review.resolve_review_route("deepseek::" + name)
        assert (
            route.destination.model == "deepseek::" + name
            and route.url() == "https://api.deepseek.com/chat/completions"
        )
        _, packet = route.packet("Return JSON", "{}", "offline-fixture")
        assert (
            packet["model"] == name
            and packet["response_format"] == {"type": "json_object"}
            and packet["max_tokens"] == 4096
        )
    save_connection("claude-sub", {"route_id": "claude-code", "label": "offline", "base_url": "claude-code://local"})
    save_connection(
        "codex-sub", {"route_id": "codex", "label": "offline", "base_url": "https://chatgpt.com/backend-api/codex"}
    )
    for key in ("claude-sub::model", "codex-sub::model"):
        with pytest.raises(review_routes.UnsupportedReviewRoute):
            auto_review.resolve_review_route(key)


def test_scopes_require_credential_free_urls_and_model_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    directory = tmp_path / "connections"
    directory.mkdir()
    monkeypatch.setenv("AGENT_CONNECTIONS_DIR", str(directory))
    monkeypatch.setenv("AGENT_MODELS_FILE", str(tmp_path / "no-models"))
    monkeypatch.setenv("AGENT_USER_MODELS_FILE", str(tmp_path / "unknown"))
    settings = tmp_path / "settings.json"
    settings.write_text('{"auto_review_model":"fixture::reviewer"}')
    secret = "local-synthetic-auth-value"
    for url in (
        f"https://user:{secret}@api.example.test/v1",
        f"https://api.example.test/v1?token={secret}",
        f"https://api.example.test/{secret}/v1",
    ):
        save_connection("fixture", {"route_id": "custom", "label": "fixture", "base_url": url, "api_key": secret})
        with pytest.raises(ValueError) as err:
            review_consent.describe(settings, auto_review.resolve_review_route, "shadow")
        assert secret not in str(err.value) and secret not in settings.read_text()


def test_yaml_receiver_spelling_restored_during_queue_keeps_old_card_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_CONNECTIONS_DIR", str(tmp_path / "connections"))
    source = tmp_path / "models.yaml"
    monkeypatch.setenv("AGENT_MODELS_FILE", str(source))
    monkeypatch.setenv("AGENT_USER_MODELS_FILE", str(tmp_path / "missing"))
    path = tmp_path / "settings.json"
    monkeypatch.setenv("AGENT_SETTINGS_PATH", str(path))
    template = "providers:\n  local-test:\n    base_url: http://127.0.0.1:8331/{}\n    api_key_env: ''\n    provider: openai-compatible\n    context_limit: 4096\n"
    source.write_text(template.format("tenantA"))
    path.write_text(json.dumps({"auto_review_model": "local-test::model"}))
    token = review_consent.describe(path, auto_review.resolve_review_route, "auto").split()[-1]
    review_consent.allow(path, auto_review.resolve_review_route, "auto", token)
    with closing(ApprovalInbox(tmp_path / "inbox.db")) as inbox:
        reviewer = auto_review.ShadowReviewer(
            inbox,
            path,
            auto_review.resolve_review_route,
            transport=httpx.MockTransport(lambda _: pytest.fail("stale card sent")),
        )
        ev = reviewer.prepare(
            {"tool_name": "unit", "risk": "write"},
            None,
            arguments={"p": "fixture"},
            candidate_arguments=None,
            state_dir=tmp_path,
            auto_generation=1,
        )
        assert ev.consent and not ev.consent.reason
        source.write_text(template.format("tenantB"))
        assert reviewer.current_route(ev.consent) is None
        restored = tmp_path / "restored.yaml"
        restored.write_text(template.format("tenantA"))
        restored.replace(source)
        assert asyncio.run(reviewer.evaluate_trial(ev, lambda: True))["skip_reason"] == "permission_revoked"


def test_cli_changes_only_the_review_model_and_never_inherits_another_consent(tmp_path):
    from agent.cli.review_commands import review_command
    from dataclasses import replace

    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"selected_model": "main::primary", "auto_review_model": "first::Chat-V1"}))
    first = auto_review.ReviewRoute(
        "Chat-V1", "http://127.0.0.1:8931/A", "synthetic", connection="first", protocol="openai_chat"
    )
    second = replace(first, connection="second")
    routes = {v.destination.model: v for v in (first, second)}

    def command(raw):
        return review_command(path, "/approval review " + raw, resolve=routes.get)

    initial = command("status shadow")
    command("allow shadow " + initial.split()[-1])
    command("model second::Chat-V1")
    command("model first::Chat-V1")
    assert "待确认" in command("status shadow")
    with pytest.raises(ValueError):
        command("allow shadow " + initial.split()[-1])
    assert json.loads(path.read_text())["selected_model"] == "main::primary"
    for purpose in ("auto", "shadow"):
        command("allow " + purpose + " " + command("status " + purpose).split()[-1])
    command("revoke auto")
    assert "待确认" in command("status auto") and "已允许" in command("status shadow")


def test_connection_authentication_is_only_resolved_for_a_consented_send(tmp_path):
    reads = []
    sent = []

    def secret():
        reads.append(1)
        return "fixture-authorization-material"

    route = auto_review.ReviewRoute("fixture", "http://127.0.0.1:8129/v1", secret)
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"auto_review_model": route.destination.model, "auto_review_shadow": True}))

    def handle(request):
        sent.append(request.headers["x-api-key"])
        return httpx.Response(200, json=_messages_response())

    with closing(ApprovalInbox(tmp_path / "inbox.db")) as inbox:
        reviewer = auto_review.ShadowReviewer(inbox, path, lambda _: route, transport=httpx.MockTransport(handle))

        def capture():
            return reviewer.prepare(
                {"tool_name": "fixture", "risk": "write"},
                None,
                arguments={"text": "dummy"},
                candidate_arguments=None,
                state_dir=tmp_path,
            )

        before = capture()
        disclosure = review_consent.describe(path, reviewer.resolve_route, "shadow")
        review_consent.allow(path, reviewer.resolve_route, "shadow", disclosure.split()[-1])
        after = capture()
        assert not reads and not sent
        assert (
            asyncio.run(reviewer.evaluate_trial(before, lambda: True, observation=True))["skip_reason"]
            == "consent_required"
        )
        assert not reads and not sent
        assert asyncio.run(reviewer.evaluate_trial(after, lambda: True, observation=True))["final_verdict"] == "allow"
        assert len(reads) == 1 and sent == ["fixture-authorization-material"]
        assert sent[0] not in path.read_text() + disclosure
