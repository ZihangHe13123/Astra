"""Risk explanations attached to the policy decision for a native action batch."""

import pytest

from agent.runtime.computer_policy import ComputerRisk, classify_computer_batch


def classify(actions, **metadata):
    context = {
        "metadata_trusted": True, "session_id": "session", "bundle_id": "com.kingsoft.wpsoffice.mac",
        "application": "Editor", "window_ref": "document", "window_title": "Notes",
        "window_role": "AXWindow", "elements": {"field": {"role": "AXTextField", "label": "Name"}},
        "focused_element_ref": "field",
    }
    return classify_computer_batch({**context, **metadata}, actions)


TYPE = {"type": "type", "element_ref": "field", "text": "value"}
CLICK = {"type": "click", "element_ref": "field"}
ENTER = {"type": "keypress", "key": "return"}
SCROLL = {"type": "scroll"}


@pytest.mark.parametrize(("reason", "action", "metadata", "risk"), [
    ("prohibited", CLICK, {"elements": {"field": {"role": "AXTextField", "label": "Password"}}}, "prohibited"),
    ("prohibited", CLICK, {"elements": {"field": {"role": "AXTextField", "subrole": "AXSecureTextField"}}}, "prohibited"),
    ("protected_window_title", CLICK, {"window_title": "Password"}, "high_impact"),
    ("untrusted_metadata", SCROLL, {"metadata_trusted": False}, "high_impact"),
    ("save_new_copy_to", {**ENTER, "save_new_copy_to": "/fixture/report.docx"}, {}, "high_impact"),
    ("missing_bundle", SCROLL, {"bundle_id": ""}, "high_impact"),
    ("unprofiled_bundle", SCROLL, {"bundle_id": "com.example.unprofiled"}, "high_impact"),
    ("element_identity_incomplete", CLICK, {"elements": {"field": {"label": "Name"}}}, "high_impact"),
    ("target_metadata_incomplete", CLICK, {"window_role": ""}, "high_impact"),
    ("system_bundle", SCROLL, {"bundle_id": "com.apple.systemsettings"}, "high_impact"),
    ("keyword_window_title", TYPE, {"window_title": "Save As"}, "high_impact"),
    ("keyword_element", TYPE, {"application": "Export utility"}, "high_impact"),
    ("terminal_text", TYPE, {"bundle_id": "com.apple.Terminal"}, "high_impact"),
    ("unreferenced_enter", ENTER, {}, "high_impact"),
    ("command_side_effect", {"type": "keypress", "key": "s", "modifiers": ["command"]}, {}, "high_impact"),
    ("finder_text_or_drag", TYPE, {"bundle_id": "com.apple.finder"}, "high_impact"),
    ("unreferenced_pointer", {"type": "click", "x": 12, "y": 16}, {"bundle_id": "com.apple.finder"}, "high_impact"),
    ("unknown_action", {"type": "unknown"}, {}, "high_impact"),
    ("risk_hint", {**CLICK, "risk_hint": "high"}, {}, "high_impact"),
])
def test_reports_each_risk_reason(reason, action, metadata, risk):
    decision = classify([action], **metadata)
    assert decision.risk.value == risk
    assert reason in decision.reasons


@pytest.mark.parametrize(("bundle", "title"), [
    ("com.kingsoft.wpsoffice.mac", "银行业务说明.docx"),
    ("com.kingsoft.wpsoffice.mac", "Payment card login notes.pdf"),
    ("com.apple.finder", "支付宝账单"),
])
def test_a_file_or_folder_name_says_nothing_about_the_control(bundle, title):
    window = {"role": "AXWindow", "title": title, "bounds": {"x": 0, "y": 0, "width": 100, "height": 100}}
    bold = {"role": "AXButton", "label": "加粗", "bounds": {"x": 10, "y": 10, "width": 20, "height": 20}}
    click = {"type": "click", "x": 15, "y": 15, "target_element_ref": "bold"}
    metadata = {"bundle_id": bundle, "window_title": title, "elements": {"window": window, "bold": bold}}
    assert classify([click], **metadata).risk is ComputerRisk.ORDINARY
    # A protected control in the same window is still for the person alone.
    bold["label"] = "密码"
    assert classify([click], **metadata).risk is ComputerRisk.PROHIBITED


@pytest.mark.parametrize("bundle", ["com.tencent.xinWeChat", "com.microsoft.edgemac"])
def test_a_protected_word_in_another_app_title_asks_each_time(bundle):
    decision = classify([CLICK], bundle_id=bundle, window_title="银行客户群")
    assert decision.risk is ComputerRisk.HIGH_IMPACT
    assert decision.choices == ("once", "deny")


def test_a_protected_dialog_title_still_asks_in_an_editor():
    decision = classify([CLICK], window_title="登录", elements={"field": {"role": "AXButton", "label": "继续"}})
    assert decision.risk is ComputerRisk.HIGH_IMPACT
    assert set(decision.reasons) == {"protected_window_title"}


def test_collects_all_batch_reasons_even_after_prohibited_and_high_matches():
    decision = classify(
        [{**TYPE, "risk_hint": "high"}, {**ENTER, "save_new_copy_to": "/fixture/report.docx"}, ENTER],
        window_title="Save", elements={"field": {"label": "Password", "role": "AXTextField"}},
    )
    assert decision.risk is ComputerRisk.PROHIBITED
    assert set(decision.reasons) == {
        "prohibited", "keyword_window_title", "risk_hint", "unreferenced_enter", "save_new_copy_to",
    }


@pytest.mark.parametrize("field", ["label", "help", "actions"])
def test_non_title_keyword_excludes_title_only_reason(field):
    element = {"role": "AXTextField", field: ["submit"] if field == "actions" else "Submit"}
    decision = classify([TYPE], window_title="Save", elements={"field": element})
    assert set(decision.reasons) == {"keyword_element"}


def test_disjoint_title_and_element_matches_both_survive_batch():
    decision = classify([TYPE, {**CLICK, "element_ref": "confirm"}], window_title="Save", elements={
        "field": {"role": "AXTextField", "label": "Name"},
        "confirm": {"role": "AXButton", "label": "Overwrite"},
    })
    assert set(decision.reasons) == {"keyword_element", "keyword_window_title"}


def test_api_does_not_accept_model_authored_reasons_or_typed_content_as_evidence():
    decision = classify([{**TYPE, "text": "Save", "reasons": ["prohibited"]}])
    assert decision.risk is ComputerRisk.ORDINARY
    assert not decision.reasons
    assert not classify([{"type": "wait"}], metadata_trusted=False).reasons


def test_wait_can_raise_its_own_risk_without_inheriting_target_semantics():
    decision = classify([{"type": "wait", "risk_hint": "high_impact"}], window_title="Password")
    assert decision.risk is ComputerRisk.HIGH_IMPACT
    assert set(decision.reasons) == {"risk_hint"}
