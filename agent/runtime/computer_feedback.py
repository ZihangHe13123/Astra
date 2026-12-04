"""Bounded execution facts and observation guidance, independent of model/provider."""

import re
from collections.abc import Mapping

from .computer_protocol import is_ax_error_raw


NEXT_STEPS = {
    "report_presentation": "Report input and presentation separately. The action receipt still applies; do not replay the input or reacquire the foreground to show it.",
    "continue_from_fresh_observation": "Requested choice states are verified. Use the returned fresh refs for remaining work, or report completion briefly. No extra read is needed for these choices; server saving is a separate result.",
    "observe_result": "Inspect the returned fresh observation first. If it proves the requested result, report it briefly. Otherwise call computer_snapshot(settle_ms=300). An acknowledgement is not a failed click: do not click the same button again because the observation looked unchanged. After two inconclusive reads, report unconfirmed.",
    "observe_saved_document": "Save was acknowledged. Check the same approved document with computer_snapshot(settle_ms=300). If the file update is still unverified, report it as pending. Do not repeat the edit or Save.",
    "report_unverified_save": "Report that Save was acknowledged and the on-disk changes could not be verified. Do not repeat the edit or Save.",
    "review_saved_document": "Check the saved_document evidence in this result. If its on-disk path and body match the requested changes and all tasks are done, give the final answer now. Otherwise address only the missing requirement.",
    "observe_window_transition": "All input in this batch was delivered. Observe the returned window with computer_get_app_state through normal observation approval. Do not replay the batch. Its effect remains unverified.",
    "follow_recovery": "The acknowledged actions were delivered and none after them were sent, but no fresh observation was returned, so the effect is unverified. Do not replay. Follow this result's Recovery field; if that cannot be done safely, hand this step to the user.",
    "refresh_snapshot": "This call did not dispatch input. Capture a fresh snapshot and decide whether the action is still needed; this does not authorize replaying an earlier uncertain action.",
    "handoff": "Input outcome is uncertain. Observe if possible, then report what remains unconfirmed. Do not replay the action.",
    "inspect_error": "This call did not dispatch input. Follow its error code and recovery hint; do not guess another API or target.",
}


def safe_action_receipt(value):
    """Fixed diagnostics only; never persist page content, input, paths or refs."""
    if not isinstance(value, Mapping):
        return {}
    result = {}
    enums = {
        "channel": {"native"},
        "mode": {"background", "foreground_takeover"},
        "dispatch_state": {"not_dispatched", "attempted", "acknowledged", "partial", "unknown"},
        "verification_state": {"verified", "unverified"},
        "next_step": NEXT_STEPS.keys(),
        "presentation_status": {"presented", "not_presented", "withdrawn", "unconfirmed"},
        "navigation_verification": {"verified", "unverified"},
        "replay": {"forbidden"},
    }
    for key, options in enums.items():
        if isinstance(value.get(key), str) and value[key] in options:
            result[key] = value[key]
    if "presentation_status" in result and type(value.get("snapshot_verified")) is bool:
        result["snapshot_verified"] = value["snapshot_verified"]
    for key in ("action_count", "acknowledged", "verified_count", "goal_count", "goal_verified_count"):
        if type(value.get(key)) is int and 0 <= value[key] <= 64:
            result[key] = value[key]
    if is_ax_error_raw(value.get("ax_error_raw")):
        result["ax_error_raw"] = value["ax_error_raw"]
    return result


_PRE_INPUT_REFUSALS = frozenset({
    "save_destination_unverified", "save_destination_mismatch", "save_destination_exists", "save_extension_unverified",
    "input_focus_required", "stale_snapshot", "target_not_frontmost", "target_gone", "secure_target", "out_of_bounds",
    "secure_input_active", "keyboard_focus_unverified", "control_disabled",
    "accessibility_action_refused", "text_match_not_found", "text_match_ambiguous", "text_selection_required", "text_range_unsupported", "text_input_source_unverified", "text_composition_active",
})


def build_action_receipt(payload, *, mode, action_count, dispatch_attempted, error_code=""):
    payload = payload if isinstance(payload, Mapping) else {}
    native = payload.get("action_result")
    native = native if isinstance(native, Mapping) else {}
    outcomes = native.get("outcomes")
    outcomes = outcomes if isinstance(outcomes, list) else []
    # Count only the unique acknowledged prefix, not arbitrary success markers.
    acknowledgement = native.get("last_acknowledged_action")
    acknowledged = 0
    if type(acknowledgement) is int and -1 <= acknowledgement < action_count:
        for i, outcome in enumerate(outcomes[:acknowledgement + 1]):
            if not isinstance(outcome, Mapping) or type(outcome.get("index")) is not int or outcome["index"] != i or outcome.get("ok") is not True:
                break
            acknowledged += 1
    choice = payload.get("choice_verification")
    choice = choice if isinstance(choice, Mapping) else {}
    goals = choice.get("results")
    goals = goals if isinstance(goals, list) else []
    goal_verified = sum(isinstance(g, Mapping) and g.get("status") == "verified" for g in goals)
    verified = sum(isinstance(o, Mapping) and o.get("effect_verification") == "verified" for o in outcomes[:acknowledged])
    all_verified = (
        not error_code and action_count > 0 and acknowledged == action_count and len(goals) == action_count
        and goal_verified == action_count and choice.get("status") == "verified"
    )
    dispatch = ("acknowledged" if acknowledged == action_count and action_count else
                "partial" if acknowledged else "unknown" if dispatch_attempted else "not_dispatched")
    # A validated pre-input refusal has no acknowledged prefix and either an empty
    # batch (before the action loop) or one matching failed outcome. Unknown outcomes
    # never satisfy this rule, so an action that may have started remains uncertain.
    if (dispatch == "unknown" and action_count > 0
            and error_code in _PRE_INPUT_REFUSALS | {"background_action_unsupported"}
            and type(acknowledgement) is int and acknowledgement == -1
            and isinstance(native.get("outcomes"), list)
            and (not outcomes or (len(outcomes) == 1 and isinstance(outcomes[0], Mapping)
                                  and outcomes[0].get("index") == 0 and outcomes[0].get("ok") is False
                                  and outcomes[0].get("error_code") == error_code))):
        dispatch = "not_dispatched"
    # No fresh observation came back and its recovery may already have revoked the
    # target, so the result's own Recovery decides how to observe next.
    observation_pending = error_code == "post_action_observation_pending" and acknowledged > 0
    next_step = ("continue_from_fresh_observation" if all_verified else
                 "follow_recovery" if observation_pending else
                 "observe_result" if dispatch == "acknowledged" or error_code == "effect_pending" else
                 "handoff" if dispatch in {"partial", "unknown"} else
                 "refresh_snapshot" if error_code == "stale_snapshot" else "inspect_error")
    last_outcome = outcomes[-1] if outcomes else None
    ax_error_raw = (
        last_outcome.get("ax_error_raw")
        if isinstance(last_outcome, Mapping) and last_outcome.get("ok") is False else None
    )
    return safe_action_receipt({
        "channel": "native", "mode": mode, "action_count": action_count,
        "acknowledged": acknowledged, "verified_count": verified,
        "goal_count": len(goals), "goal_verified_count": goal_verified,
        "dispatch_state": dispatch, "verification_state": "verified" if all_verified else "unverified",
        "next_step": next_step, "replay": "forbidden",
        "ax_error_raw": ax_error_raw,
    })


def receipt_instruction(receipt, *, fresh_result=True):
    step = safe_action_receipt(receipt).get("next_step", "")
    if step == "review_saved_document" and not fresh_result:
        return "The saved-document details were request-local. This receipt alone cannot establish a path or body. If verification is still needed, use an authorized read-only check."
    return NEXT_STEPS.get(step, "")


def _field(action, name):
    return action.get(name) if isinstance(action, Mapping) else getattr(action, name, None)


def _target(tree, action):
    ref = _field(action, "element_ref") or _field(action, "target_element_ref")
    index = _field(action, "element_index")
    pending, matches, visited = [tree], [], 0
    while pending and visited < 4000:
        node = pending.pop()
        visited += 1
        if not isinstance(node, Mapping):
            continue
        if (ref and node.get("element_ref") == ref) or (index is not None and node.get("index") == index):
            matches.append(node)
        children = node.get("children")
        if isinstance(children, list):
            pending.extend(children[:max(0, 4000 - visited - len(pending))])
    return matches[0] if len(matches) == 1 else None


_COMMIT_BUTTON = re.compile(r"\b(submit|send|save|delete|upload|export|publish|confirm)\b|提交|发送|保存|删除|上传|导出|发布|确认", re.I)


class PendingClickGuard:
    """Read correlation can reject a duplicate, never authorize an input target.

    Keep only the last acknowledged commit button in memory. A different action
    starts another step (e.g. editing then saving again, or a new confirmation
    dialog). Pure observation or ref churn does not make a pending submit safe.
    """

    def __init__(self):
        self.pending = None

    @staticmethod
    def binding_key(binding):
        # A same-window read may renew its authority generation. That does not
        # make another submit meaningful; this key grants no input authority.
        if all(hasattr(binding, key) for key in ("session_id", "app_ref", "window_ref")):
            return (binding.session_id, binding.app_ref, binding.window_ref)
        return binding

    @staticmethod
    def identity(tree, action):
        if _field(action, "type") != "click" or _field(action, "checked") is not None:
            return None
        node = _target(tree, action)
        if not node or node.get("role") != "AXButton":
            return None
        identity = node.get("observation_identity")
        label = str(node.get("label") or node.get("title") or "")
        if not isinstance(identity, str) or not identity or not _COMMIT_BUTTON.search(label):
            return None
        return (identity, node.get("role"), node.get("label"), node.get("title"))

    def blocks(self, binding, tree, actions):
        return self.pending is not None and any(
            (self.binding_key(binding), self.identity(tree, action)) == self.pending for action in actions
        )

    def remember(self, binding, tree, actions, result):
        if not isinstance(result, Mapping):
            return
        outcomes = result.get("outcomes")
        if not isinstance(outcomes, list):
            return
        for i, outcome in enumerate(outcomes):
            if i >= len(actions) or not isinstance(outcome, Mapping) or outcome.get("index") != i or outcome.get("ok") is not True:
                break
            if _field(actions[i], "type") == "wait":
                continue
            checked = _field(actions[i], "checked")
            if checked is not None:
                target = _target(tree, actions[i])
                if target is not None and target.get("checked") is checked:
                    continue
            identity = self.identity(tree, actions[i])
            self.pending = (self.binding_key(binding), identity) if identity and outcome.get("effect_verification") != "verified" else None
