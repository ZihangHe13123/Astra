import asyncio
import json
import uuid
from unittest.mock import Mock

import pytest

from agent.cli.desktop_permissions import DesktopPermissions, EditorRowError, SettingsConflict
from agent.runtime import review_routes
from agent.runtime.event_stream import RuntimeEventStream
from agent.runtime.event_writer import OrderedEventWriter
from agent.sandbox.docker import DockerSandbox
from agent.sandbox.local import LocalSandbox
from agent.sandbox.router import SandboxRouter


@pytest.fixture(autouse=True)
def isolated_installation(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_HOME", str(tmp_path / "installation"))


def private_call(run, action, *, scope="", **values):
    from test_auto_review import _send
    request_id = uuid.uuid4().hex
    _send(run.proc, type="desktop_permissions", request_id=request_id,
          request={"action": action, "scope": scope, **values})
    reply = run.wait(lambda e: e.get("request_id") == request_id and e["type"] == "desktop_permissions_result")
    assert "cursor" not in reply
    return reply["result"]


@pytest.mark.parametrize("purpose", ["auto", "shadow"])
@pytest.mark.parametrize("consent", [False, True])
def test_desktop_receipt_controls_actual_posts(tmp_path, purpose, consent):
    from test_auto_review import _call
    from test_auto_trial import _trial
    from test_review_providers import receiver_server
    with receiver_server() as second, _trial(tmp_path, tier="manual" if purpose == "shadow" else "auto",
                                             grants=[], calls=[_call()]) as run:
        opened = private_call(run, "overview")
        scope = opened["scope"]
        def call(action, **values):
            return private_call(run, action, scope=scope, **values)
        assert call("models")["models"]
        if purpose == "shadow":
            row = opened["review"]["purposes"]["shadow"]
            assert "error" not in call("shadow", value=True, version=row["version"])
        old = call("preview", purpose=purpose)["preview"]
        connection = run.root / "connections" / "claude-api.json"
        record = json.loads(connection.read_bytes())
        endpoint = f"http://127.0.0.1:{second.server_port}/v1"
        record["connection"]["base_url"] = endpoint
        connection.write_text(json.dumps(record))
        assert call("models")["models"] and second.accepts == 0
        assert call("allow", purpose=purpose, value=old["ticket"])["error"]
        preview = call("preview", purpose=purpose)["preview"]
        assert endpoint + "/messages" in preview["notice"] and preview["ticket"] != old["ticket"]
        if consent:
            assert "error" not in call("allow", purpose=purpose, value=preview["ticket"])
        state = call("overview")["review"]["purposes"]
        assert state[purpose]["consented"] is consent
        assert not state["auto" if purpose == "shadow" else "shadow"]["consented"]
        assert not run.server.posts and second.accepts == 0
        run.start()
        if purpose == "shadow":
            # An immediate human decision legitimately cancels a queued prediction.
            card = run.card()
            run.completed()
            run.vote(card, "deny")
        elif not consent:
            run.vote(run.card(), "deny")
        run.result()
        run.completed()
        assert len(second.posts) == int(consent) and not run.server.posts


def test_desktop_revoke_drops_queued_shadow_before_post(tmp_path):
    from test_auto_review import _call, _poll
    from test_auto_trial import _trial
    calls = [_call(id=str(i)) for i in range(6)]
    with _trial(tmp_path, tier="manual", shadow=True, grants=[], parallel=True, hold=True, calls=calls) as run:
        scope = private_call(run, "overview")["scope"]
        ticket = private_call(run, "preview", scope=scope, purpose="shadow")["preview"]["ticket"]
        assert "error" not in private_call(run, "allow", scope=scope, purpose="shadow", value=ticket)
        run.start()
        _poll(lambda: len(run.server.posts) == 4 and len(run.decisions()) == len(calls))
        row = private_call(run, "overview")["review"]["purposes"]["shadow"]
        assert "error" not in private_call(run, "revoke", scope=scope, purpose="shadow", version=row["version"])
        run.server.release.set()
        entries = run.completed(len(calls))
        assert len(run.server.posts) == 4 and sum(e["sent_at"] is None for e in entries) == 2
        assert all(e["model_decision"] is None for e in entries)
        for call in calls:
            run.vote(run.card(call["id"]), "deny")
        assert not run.executions()


def panel_at(tmp_path):
    settings = tmp_path / "settings.json"
    router = SandboxRouter(None, local_factory=lambda: LocalSandbox(workdir=str(tmp_path)),
                           docker_factory=lambda: DockerSandbox(workdir=str(tmp_path), workspace_read_only=True),
                           timeout=2, workdir=str(tmp_path))
    return DesktopPermissions(router, settings, sandbox_path=settings)


def test_desktop_review_models_share_one_catalog_and_endpoint_list(tmp_path, monkeypatch):
    model_file = tmp_path / "models.yaml"
    deepseek = {
        "provider": "openai-compatible",
        "base_url": "https://api.deepseek.com",
        "catalog_provider": "deepseek",
    }
    model_file.write_text(json.dumps({"models": {
        "deepseek-flash": deepseek,
        "deepseek-v4-pro": deepseek,
        "invalid-route": {**deepseek, "base_url": "https://example.invalid/v1?query=1", "catalog_provider": "fixture"},
    }}), encoding="utf-8")
    monkeypatch.setenv("AGENT_MODELS_FILE", str(model_file))
    monkeypatch.setenv("AGENT_USER_MODELS_FILE", str(tmp_path / "missing.yaml"))
    profiles = Mock(wraps=review_routes.model_profiles)
    catalog = Mock(wraps=review_routes.configured_model_catalog)
    endpoints = Mock(wraps=review_routes.provider_endpoints)
    monkeypatch.setattr(review_routes, "model_profiles", profiles)
    monkeypatch.setattr(review_routes, "configured_model_catalog", catalog)
    monkeypatch.setattr(review_routes, "provider_endpoints", endpoints)

    panel = panel_at(tmp_path)
    result = panel.handle({"action": "models", "scope": "current"}, scope="current", sandbox_allowed=True)
    assert {model["key"]: model["available"] for model in result["models"]} == {
        "deepseek::deepseek-flash": True,
        "deepseek::deepseek-v4-pro": True,
        "fixture::invalid-route": False,
    }
    profiles.assert_called_once_with()
    catalog.assert_called_once()
    endpoints.assert_called_once()
    assert catalog.call_args.kwargs["profiles"] is endpoints.call_args.kwargs["profiles"]


def test_save_review_model_replies_with_current_review_status(tmp_path):
    panel = panel_at(tmp_path)

    def resolve(key):
        connection, model = key.split("::", 1)
        protocol = "anthropic_messages" if connection == "claude-api" else "openai_chat"
        return review_routes.ReviewRoute(model, "https://example.invalid/v1", "fixture-key",
                                        connection=connection, protocol=protocol)

    panel.resolve = resolve

    def call(action, **values):
        return panel.handle({"action": action, "scope": "current", **values}, scope="current", sandbox_allowed=True)

    preview = call("preview", purpose="auto")["preview"]
    call("allow", purpose="auto", value=preview["ticket"])
    before = call("overview")["review"]
    assert before["purposes"]["auto"]["consented"]
    selected = "deepseek::deepseek-flash"
    saved = call("model", value=selected, version=before["version"])["review"]
    assert saved == call("overview")["review"]
    assert saved["model"] == selected
    assert saved["version"] != before["version"]
    assert not saved["purposes"]["auto"]["consented"]


def test_sandbox_read_is_passive_and_switch_checks_both_selections(tmp_path):
    panel = panel_at(tmp_path)
    def call(action, **kw):
        return panel.handle({"action": action, "scope": "current", **kw}, scope="current", sandbox_allowed=True)
    first = call("overview")["sandbox"]
    assert first["active"] == "auto" and first["saved"] is None
    assert not panel.settings.exists()
    switched = call("sandbox", value="docker", version=first["version"])["sandbox"]
    assert switched["active"] == switched["saved"] == "docker"
    assert any("只读" in line for line in switched["detail"])
    with pytest.raises(SettingsConflict):
        call("sandbox", value="local", version=first["version"])
    panel.settings.write_text('{"sandbox_mode":"native", "keep":true}')
    with pytest.raises(SettingsConflict):
        call("sandbox", value="local", version=switched["version"])
    assert panel.router.mode == "docker"
    assert json.loads(panel.settings.read_text()) == {"sandbox_mode": "native", "keep": True}


def test_unavailable_native_keeps_saved_and_running_choices(tmp_path):
    from agent.sandbox.native import NativeSandbox
    class Unavailable(NativeSandbox):
        def ensure_available(self):
            raise ValueError("Native unavailable")
    local = LocalSandbox(workdir=str(tmp_path))
    router = SandboxRouter(local, local_factory=lambda: local, docker_factory=lambda: DockerSandbox(workdir=str(tmp_path)),
                           native_factory=lambda: Unavailable(workdir=tmp_path))
    settings = tmp_path / "settings.json"
    settings.write_text('{"sandbox_mode":"local","other":true}')
    panel = DesktopPermissions(router, settings, sandbox_path=settings)
    before = settings.read_bytes()
    version = panel.sandbox_status(json.loads(before))["version"]
    with pytest.raises(ValueError, match="Native unavailable"):
        panel.switch_sandbox("native", version)
    assert router.current is local and settings.read_bytes() == before


def test_sandbox_failed_persistence_reports_live_backend(tmp_path, monkeypatch):
    panel = panel_at(tmp_path)
    from agent.runtime import json_preferences
    def refuse(*args):
        raise OSError("write failed")
    monkeypatch.setattr(json_preferences.os, "replace", refuse)
    ver = panel.sandbox_status({})["version"]
    result = panel.switch_sandbox("local", ver)
    assert result["warning"] and result["sandbox"]["active"] == "local"
    assert result["sandbox"]["saved"] is None and not panel.settings.exists()


def test_editors_validate_and_compare_inside_the_settings_transaction(tmp_path):
    a, b = panel_at(tmp_path), panel_at(tmp_path)
    def ask(panel, action, section, **extra):
        return panel.handle(dict(action=action, section=section, scope="window", **extra),
                            scope="window", sandbox_allowed=True)
    old_rules = ask(a, "edit", "rules")["editor"]
    old_policy = ask(b, "edit", "policy")["editor"]
    rows = [{"id": str(i), "kind": kind, "pattern": pattern, "reason": "fixture"} for i, (kind, pattern)
            in enumerate([("tool", "read_file"), ("command_program", "git"), ("command_prefix", "git status"),
                          ("path_prefix", str(tmp_path)), ("domain", "example.test")])]
    ask(a, "save", "rules", value=rows, version=old_rules["version"])
    with pytest.raises(SettingsConflict):
        ask(b, "save", "rules", value=[], version=old_rules["version"])
    policy = {"environment":"示例🟢", "allow_guidance":[{"id":"allow-1", "text":"看测试日志"}], "deny_guidance":[]}
    ask(b, "save", "policy", value=policy, version=old_policy["version"])
    assert ask(a, "edit", "rules")["editor"]["value"] == rows
    fresh_policy = ask(a, "edit", "policy")["editor"]
    assert fresh_policy["value"] == policy
    measured = ask(a, "measure", "policy", value=policy)["characters"]
    assert measured == len(json.dumps({"allow_guidance":policy["allow_guidance"], "environment":policy["environment"]},
                                      ensure_ascii=False, separators=(",", ":")))
    old_bytes = a.settings.read_bytes()
    with pytest.raises(EditorRowError) as exc:
        ask(b, "save", "policy", version=fresh_policy["version"],
            value={**policy, "deny_guidance":[{"id":"allow-1", "text":"duplicate"}]})
    assert exc.value.field == {"group":"allow_guidance", "row":0}
    with pytest.raises(ValueError, match="2000"):
        ask(b, "save", "policy", version=fresh_policy["version"], value={**policy, "environment":"字" * 2000})
    fresh_rules = ask(a, "edit", "rules")["editor"]
    with pytest.raises(EditorRowError) as exc:
        ask(b, "save", "rules", version=fresh_rules["version"], value=[*rows, {"id":"bad","kind":"path_prefix","pattern":"relative"}])
    assert exc.value.field == {"group":"rules", "row":5}
    assert a.settings.read_bytes() == old_bytes
    for broken in ('{"approval_deny_rules":', '{"approval_deny_rules":[],"approval_deny_rules":[]}'):
        a.settings.write_text(broken)
        with pytest.raises((ValueError, OSError)):
            ask(a, "edit", "rules")
        with pytest.raises((ValueError, OSError)):
            ask(b, "save", "policy", version=fresh_policy["version"], value=policy)
        assert a.settings.read_text() == broken


def test_a_missing_previously_enforced_file_cannot_be_recreated_by_panel(tmp_path):
    panel = panel_at(tmp_path)
    def call(action, **fields):
        return panel.handle(dict(action=action, scope="desktop", **fields), scope="desktop", sandbox_allowed=True)
    initial = call("edit", section="rules")["editor"]
    call("save", section="rules", version=initial["version"],
         value=[{"id":"keep", "kind":"tool", "pattern":"example"}])
    panel.settings.unlink()
    with pytest.raises(ValueError):
        call("overview")
    with pytest.raises(OSError):
        panel.switch_sandbox("local", panel.sandbox_status({})["version"])
    assert not panel.settings.exists() and panel.router.mode == "auto"


def test_desktop_rule_saved_while_card_waits_stops_dispatch(tmp_path):
    from test_auto_review import _call
    from test_auto_trial import _trial
    with _trial(tmp_path, tier="manual", grants=[], calls=[_call()]) as run:
        run.start()
        card = run.card()
        scope = private_call(run, "overview")["scope"]
        editor = private_call(run, "edit", section="rules", scope=scope)["editor"]
        result = private_call(run, "save", section="rules", scope=scope, version=editor["version"],
                              value=[{"id":"desktop-deny", "kind":"tool", "pattern":"shadow_fixture"}])
        assert "error" not in result
        run.vote(card)
        assert run.result()["code"] == "policy_denied" and not run.executions() and not run.server.posts


def test_private_reply_uses_ordered_output_without_journaling(tmp_path):
    async def run():
        stream = RuntimeEventStream(tmp_path / "events.db")
        output = []
        writer = OrderedEventWriter(stream, output.append)
        writer.send({"type": "done"})
        private = {"type": "desktop_permissions_result", "result": {"original": "LOCAL-ONLY-MARKER" + chr(0xD800)}}
        await writer.send_async(private, private=True)
        writer.send({"type": "done"})
        await writer.close()
        assert output[1] == private
        assert [row["type"] for row in stream.replay(0)] == ["done", "done"]
        assert output[2]["sequence"] == output[0]["sequence"] + 1
    asyncio.run(run())


def test_no_card_change_applies_to_next_review_only(tmp_path):
    from test_auto_review import _call, _poll
    from test_auto_trial import VALID_OUTPUT, _trial
    turns = {"sample": [_call()], "sample again": [_call(id="next", text="second")]}
    with _trial(tmp_path, no_card=True, hold=True, turns=turns,
                output={**VALID_OUTPUT, "risk_tags": ["public"], "quote": "sample"}) as run:
        opened = private_call(run, "overview")
        run.start("sample")
        _poll(lambda: run.server.posts)
        assert "error" not in private_call(run, "no_card", scope=opened["scope"], value=False,
                                           version=opened["noCard"]["version"])
        run.server.release.set()
        assert not run.result()["error"] and run.card_ids() == []
        [row] = run.completed()
        assert (row["applied"], row["quote_status"]) == ("auto_allowed", "verified")
        run.wait(lambda event: event.get("type") == "done")
        run.start("sample again")
        run.vote(run.card("next"), "deny")
        assert run.result("next")["code"] == "approval_denied"
        assert run.executions() == ["candidate"]


def test_no_card_switch_decides_whether_a_refused_call_waits_for_the_person(tmp_path):
    from test_auto_review import _call
    from test_auto_trial import VALID_OUTPUT, _no_card_outcome, _trial
    turns = {name: [_call(id=name)] for name in ("carded", "refused")}
    with _trial(tmp_path, output={**VALID_OUTPUT, "decision": "deny"}, turns=turns) as run:
        opened = private_call(run, "overview")
        scope, before = opened["scope"], opened["noCard"]
        assert before["enabled"] is False
        run.start("carded")
        run.vote(run.card("carded"), "deny")
        run.result("carded")
        run.wait(lambda e: e.get("type") == "done")

        assert "error" not in private_call(run, "no_card", scope=scope, value=True, version=before["version"])
        assert private_call(run, "overview")["noCard"]["enabled"] is True
        # A second window that still shows the old state cannot switch over this choice.
        assert private_call(run, "no_card", scope=scope, value=False, version=before["version"])["conflict"]
        assert private_call(run, "no_card", scope=scope, value="false", version=private_call(run, "overview")["noCard"]["version"])["error"]
        run.start("refused")
        outcome = _no_card_outcome(run, "refused")
        assert (outcome["applied"], outcome["card_reason"]) == ("auto_denied", "reviewer_deny")
        assert run.card_ids() == ["carded"] and not run.executions()
