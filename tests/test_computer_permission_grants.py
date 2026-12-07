"""Permission controls use the same registry and approval path as live Computer Use."""

import sys
from types import SimpleNamespace

import pytest

from agent.runtime.computer_policy import ComputerRisk, permission_request
from tests import test_computer_policy_reasons as policy
from tests import test_computer_save_as_intent as save_as
from tests import test_computer_tools as cu

backend, manager, registry = cu.backend, cu.manager, cu.registry
workflow = save_as.workflow
bind_directory_sheet = save_as.bind_directory_sheet
BOUNDARY = (
    "Only this permission grant. You must confirm it yourself; YOLO, window loans, "
    "background leases, Save As approval and earlier approvals do not cover it."
)


def button(label, **extra):
    return {"role": "AXButton", "label": label, "actions": ["AXPress"], **extra}


def register_with_buttons(registry, manager, backend, *buttons):
    backend.focus_loan = True
    backend.plan_pid_action_classes = ()
    backend.snapshot_ax_tree_override = {
        "role": "AXWindow",
        "title": "Fixture",
        "observation_capabilities": ["focus_consent_v1", "focus_loan_v3"],
        "children": [button(label, element_ref=ref) for ref, label in buttons],
    }
    cu.register(registry, manager)
    cu.focus(registry)
    return save_as.snapshot(cu.run(registry.execute("computer_snapshot", {})))


def act(registry, state, action, mode="background"):
    return cu.run(registry.execute("computer_act", {
        "snapshot_id": state, "interaction_mode": mode, "actions": [action],
    }))


@pytest.mark.parametrize(("label", "action", "answer"), [
    ("授予访问权限", {"type": "click", "element_ref": "grant"}, "deny"),
    ("Allow", {"type": "click", "element_ref": "grant"}, "deny"),
    ("Always Allow", {"type": "click", "element_ref": "grant"}, "deny"),
    ("允许", {"type": "click", "element_ref": "grant"}, "deny"),
    (" 允许一次 ", {"type": "click", "element_ref": "grant"}, "deny"),
    ("允许", {"type": "keypress", "key": "return"}, "deny"),
    ("允许", {"type": "keypress", "key": "enter"}, "deny"),
    ("允许", {"type": "keypress", "key": "space"}, "deny"),
    ("Grant access", {"type": "click", "element_ref": "grant"}, "session"),
])
def test_yolo_and_overbroad_frontend_answers_cannot_grant_access(registry, manager, backend, label, action, answer):
    state = register_with_buttons(registry, manager, backend, ("grant", label))
    registry.yolo = True
    cards = []

    async def approve(card):
        cards.append(card)
        return answer

    registry.set_approval_handler(approve)
    start = len(backend.calls)
    result = act(registry, state, action)
    assert len(cards) == 1
    assert cards[0]["human_only"] is True
    assert cards[0]["yolo_bypass_allowed"] is False
    assert cards[0]["choices"] == ["once", "deny"]
    assert cards[0]["approval_boundary"] == BOUNDARY
    assert result["code"] == "approval_denied"
    assert not any(name == "act" for name, _ in backend.calls[start:])


@pytest.mark.parametrize("label", [
    "Don't Allow", "do not grant access", "Never Allow", "Deny access", "不允许", "拒绝",
    "禁止授权", "允许通知设置",
])
def test_refusals_and_unmatched_allow_phrases_remain_ordinary(registry, manager, backend, label):
    state = register_with_buttons(registry, manager, backend, ("choice", label))
    cards = []

    async def approve(card):
        cards.append(card)
        return "once"

    registry.set_approval_handler(approve)
    registry.yolo = True
    assert not act(registry, state, {"type": "click", "element_ref": "choice"})["error"]
    assert cards == []


@pytest.mark.parametrize("mode", ["background", "foreground_takeover"])
def test_grant_during_an_active_window_lease_needs_a_person(registry, manager, backend, mode):
    state = register_with_buttons(registry, manager, backend, ("plain", "Next"), ("grant", "Grant access"))
    cards = []

    async def approve(card):
        cards.append(card)
        return "session" if len(cards) == 1 else "deny"

    registry.set_approval_handler(approve)
    state = save_as.snapshot(act(registry, state, {"type": "click", "element_ref": "plain"}, mode))
    state = save_as.snapshot(act(registry, state, {"type": "click", "element_ref": "plain"}, mode))
    assert len(cards) == 1
    registry.yolo = True
    result = act(registry, state, {"type": "click", "element_ref": "grant"}, mode)
    assert len(cards) == 2
    assert cards[-1]["human_only"] is True and cards[-1]["choices"] == ["once", "deny"]
    assert result["code"] == "approval_denied"


def test_existing_exact_approval_scope_does_not_cover_permission_grant():
    decision = policy.classify([policy.CLICK], elements={"field": button("Allow")})
    request = permission_request(SimpleNamespace(approved_scopes={decision.scope}), decision)
    assert request is not None and request["human_only"] is True


@pytest.mark.parametrize("field", ["label", "title", "help"])
def test_permission_grant_checks_each_control_text_field(field):
    decision = policy.classify([policy.CLICK], elements={"field": {"role": "AXButton", field: "授予这个目录的访问权限"}})
    assert decision.risk is ComputerRisk.HIGH_IMPACT
    assert decision.reasons == {"permission_grant"}
    assert decision.human_only is True


def test_permission_grant_does_not_read_window_titles_or_unrelated_buttons():
    decision = policy.classify([policy.CLICK], window_title="Grant access", elements={
        "field": button("Next"), "grant": button("Allow"),
    })
    assert decision.risk is ComputerRisk.ORDINARY
    assert "permission_grant" not in decision.reasons


@pytest.mark.parametrize(("target", "target_label", "ancestor_label", "expected"), [
    ({}, "Allow", "Next", True),
    ({}, "Next", "Allow", False),
    ({"target_element_ref": "outer"}, "Allow", "Next", False),
    ({"target_element_ref": "outer"}, "Next", "Allow", True),
])
def test_permission_grant_coordinates_use_declared_or_smallest_hit(target, target_label, ancestor_label, expected):
    decision = policy.classify([{"type": "click", "x": 15, "y": 15, **target}], elements={
        "outer": button(ancestor_label, bounds={"x": 0, "y": 0, "width": 30, "height": 30}),
        "inner": button(target_label, bounds={"x": 10, "y": 10, "width": 10, "height": 10}),
    })
    assert ("permission_grant" in decision.reasons) is expected


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS local destination proof")
@pytest.mark.parametrize("location", ["panel", "sheet"])
def test_active_save_as_cannot_cover_a_permission_grant(workflow, bind_directory_sheet, registry, backend, location):
    _, _, _, cards, run_act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    panel = bind_panel()
    if location == "panel":
        # A normally covered navigation control with grant text on this same element.
        tree = backend.snapshot_ax_tree_override
        tree["children"].append({"role": "AXOutline", "children": [
            {**save_as.folder_row("navigation", "local"), "help": "Grant access"},
        ]})
        state = save_as.snapshot(cu.run(registry.execute("computer_snapshot", {})))
        action = {"type": "click", "element_ref": "navigation"}
    else:
        assert not run_act(panel, {"type": "keypress", "key": "g", "modifiers": ["command", "shift"]},
                           opens_dialog=True, interaction_mode="foreground_takeover")["error"]
        bind_directory_sheet()
        tree = backend.snapshot_ax_tree_override
        tree["children"].append(button("Allow", element_ref="grant"))
        state = save_as.snapshot(cu.run(registry.execute("computer_snapshot", {})))
        action = {"type": "keypress", "key": "return"}
    prior = len(cards)
    registry.yolo = True
    result = run_act(state, action, interaction_mode="foreground_takeover")
    assert not result["error"], result
    assert len(cards) == prior + 1
    assert cards[-1]["human_only"] is True and cards[-1]["choices"] == ["once", "deny"]
