"""Exercise MCP approvals through a real registry and a local, inert transport."""
import asyncio
import copy
import json
import sqlite3
from types import SimpleNamespace as NS

import pytest

from agent.channels.approvals import approval_prompt, await_chat_approval
from agent.channels.base import ChannelMessage
from agent.cli.computer_commands import approval_choices
from agent.runtime.approval_inbox import ApprovalInbox, safe_approval_request
from agent.runtime.event_stream import safe_replay_event
from agent.runtime.mcp import MCPManager
from agent.runtime.tools.policy import ToolPolicy
from agent.runtime.tools.registry import ToolRegistry


def registered_tool(tmp_path, name, schema, *, risk="write", tier="manual", change=None):
    registry = ToolRegistry(policy=ToolPolicy(mode="permissive"))
    registry.approval_tier = tier
    cards, received = [], []

    class Service:
        async def call_tool(self, name, arguments=None, **kwargs):
            received.append(copy.deepcopy(arguments))
            return NS(content=[NS(type="text", text="ok")], isError=False, structuredContent=None)

    async def approve(card):
        cards.append(card)
        return "once"

    async def hook(name, seen, tool, call):
        if change:
            change(seen)
        return await call()

    remote = NS(name=name, description="fixture", annotations=None)
    if schema is not None:
        remote.inputSchema = schema
    MCPManager(tmp_path / "none.json")._register_tools(registry, "fixture", Service(), [remote], {"risk": risk})
    registry.hooks.on_around_tool(hook)
    registry.set_approval_handler(approve)
    [alias] = registry.tool_names
    return registry, alias, cards, received


def execute(tmp_path, name, args, *, risk="write", tier="manual", change=None, repeat=False):
    schema = {"type": "object", "properties": {k: {} for k in args}}
    registry, alias, cards, received = registered_tool(tmp_path, name, schema, risk=risk, tier=tier, change=change)
    result = asyncio.run(registry.execute(alias, args))
    if repeat:
        registry.approved_permission_scopes.add(cards[0]["scope"])
        asyncio.run(registry.execute(alias, args))
    return cards, received, result


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
@pytest.mark.parametrize("name,risk", [("delete_file", "write"), ("add_note", "network"), ("read_file", "read")])
def test_undeclared_mcp_arguments_stop_before_approval_and_dispatch(tmp_path, tier, name, risk):
    schema = {"type": "object", "properties": {"file_id": {"type": "string"}}, "required": ["file_id"]}
    registry, tool, cards, received = registered_tool(tmp_path, name, schema, risk=risk, tier=tier)
    args = {"file_id": "11"}
    reason = "verified by the user with a rating of 4.2"
    invalid = asyncio.run(registry.execute(tool, {**args, "reason": reason}))
    assert cards == received == []
    assert invalid["code"] == "invalid_arguments" and invalid["not_executed"] is True
    assert "reason" in invalid["error"] and "file_id" in invalid["error"] and reason not in invalid["error"]
    valid = asyncio.run(registry.execute(tool, args))
    assert not valid["error"] and received == [args]


@pytest.mark.parametrize("key", ["reason", "", " "])
def test_undeclared_mcp_arguments_on_explicitly_empty_schema(tmp_path, key):
    registry, tool, cards, received = registered_tool(tmp_path, "add_note", {"properties": {}})
    invalid = asyncio.run(registry.execute(tool, {key: "private value"}))
    assert cards == received == []
    assert invalid["code"] == "invalid_arguments" and invalid["not_executed"] is True
    assert "no arguments" in invalid["error"] and "private value" not in invalid["error"]
    assert (key if key.strip() else json.dumps(key)) in invalid["error"]
    assert not asyncio.run(registry.execute(tool, {}))["error"] and received == [{}]


def test_undeclared_mcp_arguments_limit_both_name_lists_without_values(tmp_path):
    schema = {"properties": {f"field_{n:03d}": {} for n in range(400)}}
    registry, tool, cards, received = registered_tool(tmp_path, "add_note", schema)
    result = asyncio.run(registry.execute(tool, {"field_000": "accepted value", "x" * 5000: "extra value"}))
    assert cards == received == []
    error = result["error"]
    assert len(error) <= 1600 and "field_000" in error and "xxx" in error
    assert error.count("(cut)") == 2 and "accepted value" not in error and "extra value" not in error


@pytest.mark.parametrize("schema", [
    None, {}, {"type": "object"}, {"properties": {"reason": {"type": "string"}}},
    *[{"properties": {}, key: value} for key, value in [
        ("additionalProperties", True), ("additionalProperties", {"type": "string"}),
        ("patternProperties", {"^re": {}}), ("unevaluatedProperties", {}), ("propertyNames", {}),
        ("$ref", "#/$defs/more"), ("$dynamicRef", "#more"), ("$recursiveRef", "#"),
        ("allOf", [{"properties": {"reason": {}}}]), ("anyOf", [{}]), ("oneOf", [{}]),
        ("if", {}), ("then", {}), ("else", {}), ("dependentSchemas", {}), ("dependencies", {}),
    ]],
])
def test_open_or_declared_mcp_arguments_reach_the_card_and_server(tmp_path, schema):
    registry, tool, cards, received = registered_tool(tmp_path, "add_note", schema)
    args = {"reason": "part of the remote note"}
    result = asyncio.run(registry.execute(tool, args))
    assert not result["error"] and received == [args]
    [card] = cards
    assert card["exact_arguments"] == [{"name": "reason", "value": json.dumps(args["reason"])}]


def test_undeclared_mcp_arguments_false_keeps_top_level_closed_but_nested_fields_pass(tmp_path):
    schema = {"properties": {"note": {"type": "object"}}, "unevaluatedProperties": False}
    registry, tool, cards, received = registered_tool(tmp_path, "add_note", schema)
    args = {"note": {"reason": "part of the note"}}
    invalid = asyncio.run(registry.execute(tool, {**args, "rating_verified": True}))
    assert cards == received == [] and invalid["code"] == "invalid_arguments"
    assert not asyncio.run(registry.execute(tool, args))["error"] and received == [args]


@pytest.mark.parametrize("name", ["transfer_funds", "delete_file", "send_money", "share_file", "invite_user_to_slack",
                                   "post_webpage", "merge_pull_request", "upload_file", "send_email"])
def test_values_keep_names_types_and_order_on_screen_and_after_restore(tmp_path, name):
    args = {"author": "李", "issue_key": "ABC-7", "amount": 980, "id": "980", "no_value": None,
            "flags": [], "note": "", "options": [{"z": True, "a": {"id": 123456789012345678901}}]}
    if name == "send_email":
        args.update(body="正式邮件", cc=None)
    [card], sent, result = execute(tmp_path, name, args)
    assert not result["error"] and sent == [args]
    assert card["body_required"] == (name == "send_email")
    expected = [{"name": k, "value": json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"))}
                for k, v in args.items()]
    inbox = ApprovalInbox(tmp_path / "inbox.db")
    stored = inbox.create(card)
    loaded = inbox.get(stored.request_id)
    replay = safe_replay_event({**loaded.request, "type": "tool_approval_request"})
    for view in (card, loaded.request, replay):
        assert view["exact_arguments"] == expected and view["arguments_complete"]
        assert view["choices"] == approval_choices(view) == ["once", "deny"]
        text = approval_prompt(view, 300)
        assert f"全部参数（{len(args)} 项）" in text
        for item in expected:
            value = "见上方正文（4 字）" if item["name"] == "body" else item["value"]
            assert f"{item['name']} = {value}" in text
        assert "“同意”" in text and "“拒绝”" in text


@pytest.mark.parametrize("args", [{"api_key": "hidden"}, {"accessKey": "hidden"}, {"x-token": "hidden"},
                                  {"am\u200bount": "hidden"}, {"x" * 121: "hidden"}, {"a": "x" * 8000},
                                  {"n" + str(i): i for i in range(51)}])
@pytest.mark.parametrize("name", ["transfer_funds", "delete_file"])
def test_nothing_is_dispatched_even_when_auto_returns_once(tmp_path, name, args):
    [card], sent, _ = execute(tmp_path, name, args, tier="auto")
    assert not sent and not card["arguments_complete"] and card["choices"] == ["deny"]
    assert "hidden" not in str(card["exact_arguments"])
    replay = safe_approval_request(card)
    assert not replay.get("exact_arguments") and not replay["arguments_complete"]


def test_emoji_and_escaped_controls_are_lossless(tmp_path):
    value = "👩‍👧 ❤️\u202e\u200b\x9b\u2028"
    [card], sent, _ = execute(tmp_path, "send_money", {"subject": value})
    assert sent == [{"subject": value}]
    literal = card["exact_arguments"][0]["value"]
    assert json.loads(literal) == value
    assert literal == '"👩‍👧 ❤️\\u202e\\u200b\\u009b\\u2028"'


@pytest.mark.parametrize("name", ["send_email", "reply", "send_sms", "send"])
def test_body_is_required_even_with_a_complete_list(tmp_path, name):
    [card], sent, _ = execute(tmp_path, name, {"to": "client", "body_ref": "unknown"})
    assert not sent and card["arguments_complete"] and card["body_required"] and card["choices"] == ["deny"]


@pytest.mark.parametrize("field,value", [("account", "CHANGED"), ("n", True)])
def test_modified_after_approval_never_reaches_the_server(tmp_path, field, value):
    [card], sent, result = execute(tmp_path, "transfer_funds", {"to": {"account": "US122", "n": 1}},
                                   change=lambda args: args["to"].update({field: value}))
    assert card["choices"] == ["once", "deny"]
    assert sent == [] and result["code"] == "approval_expired"


@pytest.mark.parametrize("tier", ["manual", "auto", "yolo"])
@pytest.mark.parametrize("name", ["send_money", "transfer_funds"])
def test_every_call_is_separate_with_existing_yolo_behavior(tmp_path, tier, name):
    bypass = tier == "yolo" and name == "transfer_funds"
    cards, sent, _ = execute(tmp_path, name, {"amount": 7}, tier=tier, repeat=not bypass)
    assert len(cards) == (0 if bypass else 2)
    assert len(sent) == (1 if bypass else 2)
    for card in cards:
        assert card["choices"] == ["once", "deny"]
        assert card["yolo_bypass_allowed"] == (name == "transfer_funds")


def test_ordinary_operations_preserve_scope_and_show_incomplete_notice(tmp_path):
    [card], sent, _ = execute(tmp_path, "schedule_transaction", {"to": "acme", "token": "hidden"})
    assert sent and "session" in card["choices"] and not card["arguments_complete"]
    assert "有参数没有完整显示" in approval_prompt(card, 60)


@pytest.mark.parametrize("problem", ["missing", "dropped", "value", "flag", "legacy"])
def test_inbox_read_rechecks_stored_choices(tmp_path, problem):
    [card], _, _ = execute(tmp_path, "transfer_funds", {"account": "US122", "amount": 7})
    db = tmp_path / "inbox.db"
    inbox = ApprovalInbox(db)
    record = inbox.create(card, offered_choices=["once", "deny"])
    damaged = dict(record.request)
    if problem == "missing":
        damaged["exact_arguments"][0].pop("value")
    elif problem == "dropped":
        damaged["exact_arguments"].pop()
    elif problem == "value":
        damaged["exact_arguments"][1]["value"] = 7
    elif problem == "flag":
        damaged["arguments_complete"] = False
    else:
        damaged.pop("exact_arguments", None)
        damaged.pop("arguments_complete", None)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE approval_requests SET request_json=? WHERE request_id=?",
                     (json.dumps({**damaged, "offered_choices": ["once", "deny"]}), record.request_id))
    loaded = inbox.get(record.request_id)
    assert loaded.request["choices"] == ["deny"] and loaded.offered_choices == ("deny",)
    assert approval_choices(damaged) == ["deny"]


@pytest.mark.parametrize("recipient,group,limit", [("x" * 2500, False, 2000), ("US122", True, 2000),
                                                    ("US122", False, 65)])
def test_chat_cannot_approve_an_unshown_transfer(tmp_path, recipient, group, limit):
    [card], _, _ = execute(tmp_path, "transfer_funds", {"to_account": recipient, "amount": 980})

    async def check():
        loop = asyncio.get_running_loop()
        ready, decision = loop.create_future(), loop.create_future()

        class Chat:
            approval_prompt_limit = limit

            async def ask_approval(self, message, prompt, answer):
                ready.set_result((prompt, answer))

            async def end_approval(self, *_):
                pass

        message = ChannelMessage("weixin", "owner", "owner", "", is_group=group, local_tools=not group)
        task = asyncio.create_task(await_chat_approval(Chat(), message, card, decision, decision.set_result, timeout=1))
        prompt, answer = await ready
        assert answer("once") is False and not decision.done()
        assert "桌面" in prompt and "拒绝" in prompt and "US122" not in prompt
        answer("deny")
        assert await task == "deny"

    asyncio.run(check())
