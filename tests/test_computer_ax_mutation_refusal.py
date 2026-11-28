import pytest

from agent.runtime.computer_protocol import ComputerActResult, ComputerError, ComputerErrorCode
from tests import test_computer_background_write_lease as lease
from tests import test_computer_tools as cu

backend, manager, registry = cu.backend, cu.manager, cu.registry


@pytest.mark.parametrize("code", [ComputerErrorCode.UNKNOWN_OUTCOME, ComputerErrorCode.ACCESSIBILITY_ACTION_REFUSED])
def test_ax_refusal_raw_error_round_trips(code):
    failure = ComputerError(code, "")
    result = {
        "outcomes": [{"index": 0, "ok": False, "error_code": code.value, "ax_error_raw": -25205}],
        "last_acknowledged_action": -1,
    }
    parsed = ComputerActResult.from_mapping(result, action_count=1, response_ok=False, response_error=failure)
    assert parsed.to_mapping() == result


@pytest.mark.parametrize(
    ("code", "dispatch", "next_step", "expected_cards"),
    [
        (ComputerErrorCode.UNKNOWN_OUTCOME, "unknown", "handoff", 2),
        (ComputerErrorCode.ACCESSIBILITY_ACTION_REFUSED, "not_dispatched", "inspect_error", 1),
    ],
)
def test_ax_refusal_keeps_diagnostics_in_the_durable_receipt_and_uses_existing_lease_rules(
    registry, manager, backend, code, dispatch, next_step, expected_cards,
):
    cards = []

    async def approve(card):
        cards.append(card)
        return "session"

    cu.register(registry, manager)
    registry.set_approval_handler(approve)
    cu.focus(registry)
    state = lease.snapshot(cu.run(registry.execute("computer_snapshot", {})))
    state = lease.snapshot(lease.click(registry, state))
    assert len(cards) == 1
    good_result = backend.act_result
    backend.act_result = cu.ComputerActionResult(
        result={
            "outcomes": [{"index": 0, "ok": False, "error_code": code.value, "ax_error_raw": -25205}],
            "last_acknowledged_action": -1,
        },
        error=ComputerError(code, ""),
    )
    start = len(backend.calls)
    result = lease.click(registry, state)
    receipt = result["computer_receipt"]
    assert result["code"] == code.value
    assert receipt["dispatch_state"] == dispatch and receipt["next_step"] == next_step
    assert receipt["replay"] == "forbidden"
    assert sum(op == "act" for op, _args in backend.calls[start:]) == 1

    backend.act_result = good_result
    state = lease.snapshot(cu.run(registry.execute("computer_get_app_state", {
        "app_ref": "app-1", "window_ref": "window-1",
    })))
    assert not lease.click(registry, state)["error"]
    assert len(cards) == expected_cards

    assert result["details"]["outcomes"][0]["ax_error_raw"] == -25205
    assert receipt["ax_error_raw"] == -25205
    persistent = registry.persistence_safe_result(registry.get("computer_act"), result)
    assert persistent["computer_receipt"]["ax_error_raw"] == -25205
