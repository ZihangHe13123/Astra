"""A native overwrite confirmation must retain its risk at the public CU entry point."""

import sys

import pytest

from agent.runtime.tools import computer
from tests import test_computer_save_as_intent as save_as
from tests import test_computer_tools as cu

macos_destination = pytest.mark.skipif(sys.platform != "darwin", reason="macOS local destination proof")

registry, manager, backend = cu.registry, cu.manager, cu.backend
workflow = save_as.workflow


@pytest.mark.parametrize(
    ("label", "action", "is_default", "capability", "marked"),
    [
        ("替换", {"type": "click", "element_ref": "replace"}, False, True, True),
        ("Replace", {"type": "click", "element_ref": "replace"}, False, True, True),
        ("替换", {"type": "click", "x": 15, "y": 15}, False, True, True),
        ("替换", {"type": "keypress", "key": "return"}, True, True, True),
        ("替换", {"type": "keypress", "key": "enter"}, True, True, True),
        ("替换", {"type": "keypress", "key": "return"}, False, True, True),
        ("替换", {"type": "click", "element_ref": "replace"}, False, False, False),
        ("替换", {"type": "click", "element_ref": "cancel"}, True, True, False),
        ("替换", {"type": "keypress", "key": "keypad_enter"}, True, True, False),
        ("替换", {"type": "keypress", "key": "enter"}, False, True, True),
        ("替换", {"type": "keypress", "key": "space"}, False, True, True),
        ("替换", {"type": "double_click", "element_ref": "replace"}, False, True, True),
        ("替换", {"type": "type", "text": "x"}, False, True, True),
    ],
)
def test_native_overwrite_reason(
    registry, manager, backend, monkeypatch, label, action, is_default, capability, marked
):
    backend.snapshot_ax_tree_override = {
        "role": "AXWindow",
        "title": "Fixture",
        "observation_scope": "window",
        "observation_capabilities": ["save_panel_overwrite_v1"] if capability else [],
        "save_panel_overwrite": {"replace_ref": "replace", "default_is_replace": is_default},
        "children": [
            {
                "role": "AXButton",
                "title": label,
                "element_ref": "replace",
                "actions": ["AXPress"],
                "enabled": True,
                "bounds": {"x": 10, "y": 10, "width": 12, "height": 12},
            },
            {"role": "AXButton", "title": "取消", "element_ref": "cancel", "actions": ["AXPress"], "enabled": True},
        ],
    }
    decisions, cards = [], []
    classify = computer.classify_computer_batch

    def capture(*args, **kwargs):
        decision = classify(*args, **kwargs)
        decisions.append(decision)
        return decision

    async def deny(card):
        cards.append(card)
        return "deny"

    cu.register(registry, manager)
    registry.set_approval_handler(deny)
    cu.focus(registry)
    state = save_as.snapshot(cu.run(registry.execute("computer_snapshot", {})))
    monkeypatch.setattr(computer, "classify_computer_batch", capture)
    start = len(backend.calls)
    result = cu.run(registry.execute("computer_act", {"snapshot_id": state, "actions": [action]}))
    assert not any(op == "act" for op, _ in backend.calls[start:])
    if action.get("key") == "keypad_enter":
        assert result["code"] == "invalid_arguments" and cards == [] and decisions == []
        return
    assert result["code"] == "approval_denied" and len(cards) == 1
    assert ("save_panel_overwrite" in decisions[-1].reasons) is marked
    if marked:
        assert decisions[-1].risk.value == "high_impact" and cards[0]["choices"] == ["once", "deny"]


@macos_destination
@pytest.mark.parametrize(
    "action", [{"type": "click", "element_ref": "overwrite"}, {"type": "keypress", "key": "return"}]
)
def test_save_as_intent_does_not_cover_overwrite(workflow, registry, backend, monkeypatch, action):
    _, _, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    bind_panel()
    tree = backend.snapshot_ax_tree_override
    tree["observation_capabilities"].append("save_panel_overwrite_v1")
    tree["save_panel_overwrite"] = {"replace_ref": "overwrite", "default_is_replace": True}
    tree["children"].append({"role": "AXButton", "title": "替换", "element_ref": "overwrite"})
    state = save_as.snapshot(cu.run(registry.execute("computer_snapshot", {})))
    previous = len(cards)

    async def deny(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(deny)
    decisions = []
    original = computer.classify_computer_batch

    def trace(*args, **kwargs):
        decision = original(*args, **kwargs)
        decisions.append(decision)
        return decision

    monkeypatch.setattr(computer, "classify_computer_batch", trace)
    result = act(state, action)
    assert result["code"] == "approval_denied" and len(cards) == previous + 1
    assert cards[-1]["choices"] == ["once", "deny"]
    assert "save_panel_overwrite" in decisions[-1].reasons


@pytest.mark.parametrize("yolo", [False, True])
def test_overwrite_uses_normal_high_impact_consent_during_a_window_lease(registry, manager, backend, yolo):
    backend.snapshot_ax_tree_override = {
        "role": "AXWindow",
        "title": "Fixture",
        "observation_scope": "window",
        "observation_capabilities": ["save_panel_overwrite_v1"],
        "save_panel_overwrite": {"replace_ref": "overwrite", "default_is_replace": False},
        "children": [
            {"role": "AXButton", "title": "Next", "element_ref": "ordinary"},
            {"role": "AXButton", "title": "替换", "element_ref": "overwrite"},
        ],
    }
    cards = []

    async def approve(card):
        cards.append(card)
        return "session" if len(cards) == 1 else "deny"

    cu.register(registry, manager)
    registry.set_approval_handler(approve)
    cu.focus(registry)
    state = save_as.snapshot(cu.run(registry.execute("computer_snapshot", {})))

    def click(ref, snapshot_id):
        return cu.run(
            registry.execute(
                "computer_act",
                {
                    "snapshot_id": snapshot_id,
                    "interaction_mode": "background",
                    "actions": [{"type": "click", "element_ref": ref}],
                },
            )
        )

    state = save_as.snapshot(click("ordinary", state))
    state = save_as.snapshot(click("ordinary", state))
    assert len(cards) == 1
    registry.yolo = yolo
    result = click("overwrite", state)
    if yolo:
        assert not result["error"] and len(cards) == 1
    else:
        assert result["code"] == "approval_denied" and len(cards) == 2
        assert cards[-1]["choices"] == ["once", "deny"]


@pytest.mark.parametrize(("key", "expected"), [("cancel", "ordinary"), ("replace", "high_impact"), ("other", "high_impact")])
def test_nested_file_overwrite_owns_only_its_cancel_button(key, expected):
    from agent.runtime.computer_policy import classify_computer_batch

    context = {"channel": "native", "metadata_trusted": True, "bundle_id": "com.apple.TextEdit",
               "window_ref": "nested", "window_role": "AXSheet", "window_title": "",
               "nested_overwrite_panel": True, "save_panel_overwrite": {"replace_ref": "replace", "default_is_replace": False},
               "elements": {ref: {"role": "AXButton", "title": name, "actions": ["AXPress"]}
                            for ref, name in (("replace", "替换"), ("cancel", "取消"), ("other", "打印"))}}
    action = {"type": "click", "element_ref": key}
    decision = classify_computer_batch(context, [action])
    assert decision.risk.value == expected
    assert ("save_panel_overwrite" in decision.reasons) is (key == "replace")
    context["nested_overwrite_panel"] = False
    assert classify_computer_batch(context, [action]).risk.value == "high_impact"


def test_nested_overwrite_coordinate_cancel_keeps_its_pointer_risk():
    from agent.runtime.computer_policy import classify_computer_batch

    context = {
        "channel": "native", "metadata_trusted": True, "bundle_id": "com.apple.TextEdit",
        "window_ref": "nested", "window_role": "AXSheet", "window_title": "",
        "nested_overwrite_panel": True, "save_panel_overwrite": {"replace_ref": "replace", "default_is_replace": False},
        "elements": {
            "replace": {"role": "AXButton", "title": "替换", "actions": ["AXPress"]},
            "cancel": {"role": "AXButton", "title": "取消", "actions": ["AXPress"],
                       "bounds": {"x": 10, "y": 10, "width": 12, "height": 12}},
        },
    }
    decision = classify_computer_batch(context, [{"type": "click", "x": 15, "y": 15}])
    assert "unreferenced_pointer" in decision.reasons
    assert decision.risk.value == "high_impact"


@macos_destination
def test_return_when_default_is_unknown_is_not_a_save_as_intent_commit(workflow, registry, backend):
    _, _, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    bind_panel()
    tree = backend.snapshot_ax_tree_override
    tree["observation_capabilities"].append("save_panel_overwrite_v1")
    tree["save_panel_overwrite"] = {"replace_ref": "overwrite", "default_is_replace": False}
    tree["children"].append({"role": "AXButton", "title": "替换", "element_ref": "overwrite"})
    state = save_as.snapshot(cu.run(registry.execute("computer_snapshot", {})))
    previous = len(cards)

    async def deny(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(deny)
    start = len(backend.calls)
    result = act(state, {"type": "keypress", "key": "return"})
    assert result["code"] == "approval_denied", result
    assert len(cards) == previous + 1 and cards[-1]["choices"] == ["once", "deny"]
    assert not any(op == "act" for op, _ in backend.calls[start:])
