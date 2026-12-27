"""Input execution evidence remains bounded and distinct from app effects."""

import pytest

from agent.runtime.computer_protocol import (
    ComputerAction, ComputerActionOutcome, ComputerErrorCode, KeyboardFailureDiagnostics,
)
from agent.runtime.tools.computer import _model_action_metadata


DIAGNOSTICS = {
    "stage": "before_key_up", "cause": "stale_snapshot",
    "input_may_have_started": True, "cleanup_failed": False,
}


DISPATCH_SAMPLE = "🙂👨‍👩‍👧‍👦e\u0301\r\n\ta" + "\u0301" * 25 + "z"
# Source-scalar boundaries verified by the Swift executor's posted chunks.
CHUNK_BOUNDARIES = (0, 10, 12, 13, 39, 40)


def dispatch_diagnostics(stage, started, dispatched, uncertain):
    return {**DIAGNOSTICS, "stage": stage, "input_may_have_started": started,
            "dispatched_characters": dispatched, "uncertain_characters": uncertain}


@pytest.mark.parametrize(("stage", "started", "dispatched", "uncertain"), [
    ("before_key_down", False, 0, 0), ("before_key_down", True, 10, 0),
    ("key_down", False, 0, 0), ("key_down", True, 10, 0), ("key_down", True, 12, 1),
    ("before_key_up", True, 10, 2), ("before_key_up", True, 10, 0),
    ("key_up", True, 0, 20_000), ("key_up", True, 12, 0), ("after_key_up", True, 20_000, 0),
])
def test_text_dispatch_counts_round_trip(stage, started, dispatched, uncertain):
    raw = dispatch_diagnostics(stage, started, dispatched, uncertain)
    assert KeyboardFailureDiagnostics.from_mapping(raw).to_mapping() == raw


@pytest.mark.parametrize("fields", [
    {"dispatched_characters": 0}, {"uncertain_characters": 0},
    {"dispatched_characters": -1, "uncertain_characters": 1},
    {"dispatched_characters": 0, "uncertain_characters": -1},
    {"dispatched_characters": True, "uncertain_characters": 0},
    {"dispatched_characters": 0, "uncertain_characters": False},
    {"dispatched_characters": 1.0, "uncertain_characters": 0},
    {"dispatched_characters": 0, "uncertain_characters": None},
    {"dispatched_characters": 20_001, "uncertain_characters": 0},
    {"dispatched_characters": 0, "uncertain_characters": 20_001},
    {"dispatched_characters": 19_999, "uncertain_characters": 2},
    dispatch_diagnostics("key_down", False, 1, 0),
    dispatch_diagnostics("key_down", False, 0, 1),
    dispatch_diagnostics("before_key_down", True, 1, 1),
    dispatch_diagnostics("after_key_up", True, 1, 1),
])
def test_text_dispatch_rejects_invalid_counts(fields):
    with pytest.raises(ValueError):
        KeyboardFailureDiagnostics.from_mapping({**DIAGNOSTICS, **fields})


@pytest.mark.parametrize("cause", ["helper_failed", "protocol_mismatch"])
def test_text_dispatch_first_key_down_never_started_decodes_on_the_wire(cause):
    diagnostics = {**dispatch_diagnostics("key_down", False, 0, 0), "cause": cause}
    wire = {"index": 0, "ok": False, "error_code": cause, "input_diagnostics": diagnostics}
    assert ComputerActionOutcome.from_mapping(wire, expected_index=0).to_mapping() == wire


def test_text_dispatch_counts_remain_forbidden_on_success():
    wire = {"index": 0, "ok": True, "effect_verification": "unverified", "observation_required": True,
            "input_diagnostics": dispatch_diagnostics("after_key_up", True, 40, 0)}
    with pytest.raises(ValueError, match="successful action outcome"):
        ComputerActionOutcome.from_mapping(wire, expected_index=0)


def projected_outcome(action, dispatched, uncertain):
    outcome = {"index": 0, "ok": False, "error_code": "unknown_outcome",
               "input_diagnostics": dispatch_diagnostics("key_down", True, dispatched, uncertain)}
    return _model_action_metadata({"outcomes": [outcome]}, actions=[action])["outcomes"][0]


def test_text_dispatch_previews_follow_swift_chunk_boundaries():
    text = DISPATCH_SAMPLE
    action = ComputerAction(type="type", text=text)
    for i, d in enumerate(CHUNK_BOUNDARIES):
        for end in CHUNK_BOUNDARIES[i:i + 2]:  # no uncertain chunk, or exactly the next chunk
            u = end - d
            preview = projected_outcome(action, d, u)["text_dispatch"]
            assert preview == {"consistent": True, "dispatched_characters": d, "uncertain_characters": u,
                               "dispatched_tail": text[max(0, d - 24):d], "uncertain_text": text[d:end],
                               "undispatched_head": text[end:end + 24]}
            assert preview["dispatched_tail"] + preview["uncertain_text"] + preview["undispatched_head"] == (
                text[max(0, d - 24):end + 24]
            )


@pytest.mark.parametrize(("action", "d", "u"), [
    (ComputerAction(type="type", text="private text"), 11, 2),
    (ComputerAction(type="keypress", key="return"), 1, 0),
])
def test_text_dispatch_inconsistent_counts_omit_text_and_warn(action, d, u, caplog):
    preview = projected_outcome(action, d, u)["text_dispatch"]
    assert preview == {"consistent": False, "dispatched_characters": d, "uncertain_characters": u}
    [warning] = [record for record in caplog.records if record.levelname == "WARNING"]
    assert warning.args == (0, d, u)
    assert "private text" not in warning.getMessage()


@pytest.mark.parametrize("code", list(ComputerErrorCode))
def test_keyboard_diagnostic_causes_use_the_protocol_error_vocabulary(code):
    raw = {**DIAGNOSTICS, "cause": code.value}
    assert KeyboardFailureDiagnostics.from_mapping(raw).to_mapping() == raw


def test_keyboard_failure_diagnostics_round_trip_without_claiming_effect():
    raw = {"index": 0, "ok": False, "error_code": "unknown_outcome", "input_diagnostics": DIAGNOSTICS}
    parsed = ComputerActionOutcome.from_mapping(raw, expected_index=0)
    assert parsed.to_mapping() == raw
    public = _model_action_metadata({"outcomes": [parsed.to_mapping()], "last_acknowledged_action": -1})
    assert public["outcomes"] == [raw]
    assert public.get("effect_verification") != "verified"
    assert public.get("status") != "action_acknowledged"


@pytest.mark.parametrize("payload", [
    None, [], {}, {**DIAGNOSTICS, "stage": "arbitrary text"},
    {**DIAGNOSTICS, "cause": "AX secret exception"},
    {**DIAGNOSTICS, "cause": []}, {**DIAGNOSTICS, "stage": []},
    {**DIAGNOSTICS, "input_may_have_started": 1},
    {**DIAGNOSTICS, "cleanup_failed": "false"},
    {**DIAGNOSTICS, "focus_text": "secret"},
    {**DIAGNOSTICS, "input_may_have_started": False},
    {**DIAGNOSTICS, "stage": "before_key_down", "input_may_have_started": False, "cleanup_failed": True},
])
def test_keyboard_failure_diagnostics_reject_and_do_not_expose_malformed_data(payload):
    with pytest.raises(ValueError):
        KeyboardFailureDiagnostics.from_mapping(payload)
    public = _model_action_metadata({"outcomes": [
        {"index": 0, "ok": False, "error_code": "unknown_outcome", "input_diagnostics": payload},
    ]})
    assert "input_diagnostics" not in public["outcomes"][0]
    failure = {"index": 0, "ok": False, "error_code": "text_composition_active"}
    parsed = ComputerActionOutcome.from_mapping({**failure, "input_diagnostics": payload}, expected_index=0)
    assert parsed.to_mapping() == failure


def test_keyboard_failure_diagnostics_are_not_allowed_on_success():
    with pytest.raises(ValueError):
        ComputerActionOutcome.from_mapping({
            "index": 0, "ok": True, "input_diagnostics": DIAGNOSTICS,
        }, expected_index=0)


@pytest.mark.parametrize(("key", "canonical"), [
    ("ArrowLeft", "left"), ("ArrowRight", "right"), ("ArrowUp", "up"),
    ("ArrowDown", "down"), ("Esc", "escape"), ("Enter", "return"),
    ("Backspace", "delete"),
])
def test_common_key_aliases_use_native_names_without_changing_target_or_modifiers(key, canonical):
    request = {"type": "keypress", "key": key, "element_ref": "ax_field", "modifiers": ["shift"]}
    action = ComputerAction.from_mapping(request)
    assert action.to_mapping() == {**request, "key": canonical}


@pytest.mark.parametrize("key", ["ArrowDiagonal", "Right+Enter", "Control+K", "F100"])
def test_unknown_key_names_are_argument_errors_before_dispatch(key):
    with pytest.raises(ValueError, match="unsupported key name"):
        ComputerAction.from_mapping({"type": "keypress", "key": key})
