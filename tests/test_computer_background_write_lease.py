"""Use real registry/approval/session entry points and a noninteractive native fixture."""

import json

import pytest

from agent.runtime import approval_time
from agent.runtime.computer_wps_panel import search_finished_button
from agent.runtime.tools.grants import grant_space
from tests import test_computer_tools as cu

backend, manager, registry = cu.backend, cu.manager, cu.registry
BOUNDARY = (
    "Allow once, or allow ordinary background edits in this window for up to 2 minutes. "
    "Ends when the window changes, someone takes over, a high-impact action is requested, or a failed action may have sent input."
)


def snapshot(result):
    assert not result["error"], result
    return json.loads(result["fresh_output"])["snapshot_id"]


def click(reg, snapshot_id):
    return cu.run(
        reg.execute(
            "computer_act",
            {
                "snapshot_id": snapshot_id,
                "interaction_mode": "background",
                "actions": [{"type": "click", "element_ref": f"{snapshot_id}:1"}],
            },
        )
    )


@pytest.mark.parametrize("label", ["保存", "替换", "移除", "运行", "执行", "Save", "Replace", "Remove", "Run", "Execute"])
def test_localized_effects_end_a_live_edit_grant_before_dispatch(registry, manager, backend, label):
    cards = []

    async def answer(card):
        cards.append(card["choices"])
        return "session" if "session" in card["choices"] else "deny"

    cu.register(registry, manager)
    registry.set_approval_handler(answer)
    cu.focus(registry)
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    state = snapshot(click(registry, state))
    snapshot(click(registry, state))
    assert cards == [["once", "session", "deny"]]
    backend.snapshot_ax_tree_override = {
        "role": "AXWindow", "children": [{"role": "AXButton", "title": label, "element_ref": "control"}],
    }
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    count = sum(name == "act" for name, _ in backend.calls)
    denied = cu.run(registry.execute("computer_act", {
        "snapshot_id": state, "interaction_mode": "background",
        "actions": [{"type": "click", "element_ref": "control"}],
    }))
    assert denied["code"] == "approval_denied" and cards[-1] == ["once", "deny"]
    assert sum(name == "act" for name, _ in backend.calls) == count
    backend.snapshot_ax_tree_override = None
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    snapshot(click(registry, state))
    assert cards == [["once", "session", "deny"], ["once", "deny"], ["once", "session", "deny"]]


@pytest.mark.parametrize(
    "scenario",
    [
        "observe",
        "refresh_catalog",
        "expired",
        "switch_window",
        "high_impact",
        "handoff",
        "failed_act",
        "other_conversation",
        "lost_stable_identity",
        "expired_without_observing",
    ],
)
def test_background_session_is_a_bounded_write_lease(registry, manager, backend, monkeypatch, scenario):
    requests = []
    clock = [1000.0]
    monkeypatch.setattr(approval_time, "continuous_now", lambda: clock[0])

    async def answer(card):
        if card.get("kind") != "computer_write":
            return "once"
        requests.append(card)
        return "session" if "session" in card["choices"] else "deny"

    cu.register(registry, manager)
    registry.set_approval_handler(answer)
    if scenario == "lost_stable_identity":
        backend.catalog_window_identity_ref = ""
    cu.focus(registry)
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    first = click(registry, state)
    if scenario == "lost_stable_identity":
        assert requests[0]["choices"] == ["once", "deny"]
        assert first["code"] == "approval_denied"
        return
    state = snapshot(first)
    assert len(requests) == 1
    if scenario in {"observe", "refresh_catalog", "expired"}:
        clock[0] += 119.999
        if scenario == "refresh_catalog":
            assert not cu.run(registry.execute("computer_apps", {}))["error"]
        state = snapshot(
            cu.run(registry.execute("computer_get_app_state", {"app_ref": "app-1", "window_ref": "window-1"}))
        )
        state = snapshot(click(registry, state))
        assert len(requests) == 1
        if scenario == "expired":
            clock[0] += 0.002
            assert not click(registry, state)["error"]
            assert len(requests) == 2
    elif scenario == "expired_without_observing":
        clock[0] += 120.01
        assert not click(registry, state)["error"] and len(requests) == 2
    elif scenario == "high_impact":
        high = cu.run(
            registry.execute(
                "computer_act",
                {"snapshot_id": state, "actions": [{"type": "keypress", "key": "s", "modifiers": ["command"]}]},
            )
        )
        assert high["code"] == "approval_denied" and requests[-1]["choices"] == ["once", "deny"]
        state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
        assert not click(registry, state)["error"] and len(requests) == 3
    elif scenario == "switch_window":
        for window in ("window-2", "window-1"):
            assert not cu.run(registry.execute("computer_focus", {"app_ref": "app-1", "window_ref": window}))["error"]
        state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
        assert not click(registry, state)["error"] and len(requests) == 2
    elif scenario == "handoff":
        assert not cu.run(registry.execute("computer_handoff", {}))["error"]
        cu.run(registry.execute("computer_apps", {}))
        assert not cu.run(registry.execute("computer_resume", {"app_ref": "app-1", "window_ref": "window-1"}))["error"]
        state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
        assert not click(registry, state)["error"] and len(requests) == 2
    elif scenario == "failed_act":
        failed = click(registry, "stale-but-well-formed")
        assert failed["error"] and failed["computer_receipt"]["dispatch_state"] == "not_dispatched"
        state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
        assert not click(registry, state)["error"] and len(requests) == 1
    elif scenario == "other_conversation":
        with grant_space("channel:other"):
            assert not click(registry, state)["error"]
        assert len(requests) == 2
    assert requests[0]["approval_boundary"] == BOUNDARY


def test_raw_scope_without_window_lease_cannot_authorize_an_edit(registry, manager, backend):
    requests = []

    async def deny(card):
        requests.append(card)
        return "deny"

    cu.register(registry, manager)
    registry.set_approval_handler(deny)
    cu.focus(registry)
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    scope = f"computer-write:{manager.session_id}:{backend.catalog_bundle_id}"
    registry.approved_permission_scopes.add(scope)
    result = click(registry, state)
    assert result.get("code") == "approval_denied"
    assert len(requests) == 1 and scope not in registry.approved_permission_scopes
    assert not any(name == "act" for name, _ in backend.calls)


def test_audited_background_decision_cannot_restart_expired_lease(registry, manager, backend, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(approval_time, "continuous_now", lambda: now[0])
    cu.register(registry, manager)
    cu.focus(registry)
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))

    async def approve(_card):
        answer = approval_time.TimedApprovalDecision("session")
        now[0] += 121
        return answer

    registry.set_approval_handler(approve)
    assert click(registry, state).get("code") == "approval_required"
    assert not any(n == "act" for n, _ in backend.calls)


def test_reused_write_lease_expiring_before_native_dispatch_generates_no_input(registry, manager, backend, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(approval_time, "continuous_now", lambda: now[0])

    async def approve(_card):
        return "session"

    cu.register(registry, manager)
    registry.set_approval_handler(approve)
    cu.focus(registry)
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    state = snapshot(click(registry, state))
    before = sum(n == "act" for n, _ in backend.calls)
    original = manager.act

    async def late(*args, **kwargs):
        now[0] += 121
        return await original(*args, **kwargs)

    monkeypatch.setattr(manager, "act", late)
    assert click(registry, state).get("code") == "approval_required"
    assert sum(n == "act" for n, _ in backend.calls) == before


@pytest.mark.parametrize("blocker", ["foreground_save", "prohibited"])
def test_requesting_higher_authority_releases_existing_background_lease(registry, manager, backend, blocker):
    prompts = []

    async def choose(card):
        prompts.append(card)
        return "session" if len(prompts) == 1 else "deny"

    cu.register(registry, manager)
    registry.set_approval_handler(choose)
    cu.focus(registry)
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    state = snapshot(click(registry, state))
    if blocker == "foreground_save":
        backend.force_takeover = True
        backend.plan_pid_action_classes = ()
        args = {
            "interaction_mode": "foreground_takeover",
            "actions": [{"type": "keypress", "key": "s", "modifiers": ["command"]}],
        }
        error = "approval_denied"
    else:
        args = {"actions": [{"type": "click", "x": 20, "y": 510}]}
        error = "computer_handoff_required"
    grants_at_handler_entry = []
    result = cu.run(registry.execute(
        "computer_act", {"snapshot_id": state, **args},
        on_start=lambda: grants_at_handler_entry.append(set(registry.approved_permission_scopes)),
    ))
    assert result.get("code") == error
    if blocker == "prohibited":
        assert len(grants_at_handler_entry) == 1
        assert not any(scope.startswith("computer-write:") for scope in grants_at_handler_entry[0])
    backend.force_takeover = False
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    assert click(registry, state).get("code") == "approval_denied"
    assert sum(x["kind"] == "computer_write" for x in prompts) == 2
    assert sum(name == "act" for name, _ in backend.calls) == 1


@pytest.mark.parametrize("dispatch", ["acknowledged", "partial", "unknown"])
def test_failure_after_possible_dispatch_still_ends_write_lease(registry, manager, backend, monkeypatch, dispatch):
    cards = []

    async def answer(card):
        cards.append(card)
        return "session"

    cu.register(registry, manager)
    registry.set_approval_handler(answer)
    cu.focus(registry)
    state = snapshot(click(registry, snapshot(cu.run(registry.execute("computer_snapshot", {})))))
    native = backend.act_result

    async def unavailable(*_args, **_kwargs):
        raise cu.ComputerSessionError("snapshot_failed")

    count = 2 if dispatch == "partial" else 1
    backend.act_result = cu.ComputerActionResult(
        result={
            "outcomes": [] if dispatch == "unknown" else [{"index": 0, "ok": True}],
            "last_acknowledged_action": -1 if dispatch == "unknown" else 0,
        }
    )
    with monkeypatch.context() as patch:
        patch.setattr(backend, "snapshot", unavailable)
        failed = cu.run(
            registry.execute(
                "computer_act",
                {
                    "snapshot_id": state,
                    "interaction_mode": "background",
                    "actions": [{"type": "click", "element_ref": f"{state}:1"}] * count,
                },
            )
        )
    assert failed["error"] and failed["computer_receipt"]["dispatch_state"] == dispatch
    backend.act_result = native
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    assert not click(registry, state)["error"] and len(cards) == 2


def search_dialog():
    return {
        "role": "AXWindow",
        "subrole": "AXDialog",
        "title": "查找和替换",
        "observation_scope": "window",
        "observation_capabilities": ["wps_panel_ax_value_v1"],
        "children": [
            {"role": "AXButton", "title": "下一处", "enabled": True, "actions": ["AXPress"], "element_ref": "next"},
        ],
    }


def search_notice():
    return {
        "role": "AXWindow",
        "subrole": "AXDialog",
        "observation_scope": "window",
        "observation_capabilities": ["wps_panel_ax_value_v1"],
        "children": [
            {"role": "AXStaticText", "value": "已完成对文档的搜索。"},
            {"role": "AXButton", "title": "确定", "enabled": True, "actions": ["AXPress"], "element_ref": "notice-ok"},
        ],
    }


def native_search_notice(message):
    """WPS 12.1.26026 search alerts, in their observed AX child order."""
    tree = search_notice()
    ok = tree["children"][1]
    tree["children"] = [
        {"role": "AXImage"},
        {"role": "AXStaticText", "value": message},
        {"role": "AXGroup", "children": [ok]},
        {"role": "AXButton", "subrole": "AXCloseButton", "enabled": True, "actions": ["AXPress"]},
        {"role": "AXButton", "subrole": "AXZoomButton", "enabled": False, "actions": ["AXPress", "AXShowMenu"],
         "children": [{"role": "AXGroup"}]},
        {"role": "AXButton", "subrole": "AXMinimizeButton", "enabled": False, "actions": ["AXPress"]},
        {"role": "AXStaticText", "value": ""},
    ]
    return tree


@pytest.mark.parametrize("message", ["已完成对文档的搜索。", "无法找到您所查找的内容。", "无法找到您所查找的内容"])
def test_native_search_notice_requires_a_complete_tree_and_only_unlabelled_window_buttons(message):
    context = {"metadata_trusted": True, "bundle_id": "com.kingsoft.wpsoffice.mac", "app_version": "12.1.26026"}
    assert search_finished_button(context, native_search_notice(message)) == "notice-ok"
    for invalid in ({"subrole": ""}, {"value": "1"}, {"label": "操作"}):
        tree = native_search_notice(message)
        tree["children"][3].update(invalid)
        assert not search_finished_button(context, tree)
    for extra_role in ("AXTextField", "AXCheckBox"):
        tree = native_search_notice(message)
        tree["children"].append({"role": extra_role})
        assert not search_finished_button(context, tree)
    for scope in ("native_subtree", ""):
        tree = native_search_notice(message)
        tree["observation_scope"] = scope
        assert not search_finished_button(context, tree)


def click_ref(registry, state, reference):
    return cu.run(
        registry.execute(
            "computer_act",
            {
                "snapshot_id": state,
                "interaction_mode": "background",
                "actions": [{"type": "click", "element_ref": reference}],
            },
        )
    )


@pytest.mark.parametrize(
    "scenario, message, lease, owner_key",
    [
        ("exact", "", True, ""),
        ("other_message", "", True, ""),
        ("second_new_window", "", True, ""),
        *[(scenario, message, lease, "focused_dialog_document_identity_ref")
          for message in ("已完成对文档的搜索。", "无法找到您所查找的内容。")
          for scenario, lease in (("exact", True), ("exact", False))],
        ("exact", "已完成对文档的搜索。", True, "parent_window_identity_ref"),
        *[(scenario, "已完成对文档的搜索。", True, "focused_dialog_document_identity_ref")
          for scenario in ("bad_subrole", "second_title", "extra_message", "unknown_owner", "second_new_window", "outside_find")],
    ],
)
def test_unique_search_notice_round_trip_uses_original_lease_and_deadline(
    registry, manager, backend, monkeypatch, scenario, message, lease, owner_key
):
    clock = [1000.0]
    monkeypatch.setattr(approval_time, "continuous_now", lambda: clock[0])
    backend.catalog_bundle_id = "com.kingsoft.wpsoffice.mac"
    backend.catalog_app_version = "12.1.26026"
    origin = search_dialog()
    if scenario == "outside_find":
        origin["title"] = "另一个窗口"
    backend.catalog_window_title = origin["title"]
    backend.snapshot_ax_tree_override = origin
    native_apps, native_act, native_snapshot = backend.apps, backend.act, backend.snapshot
    stage = "initial"
    cards = []

    async def answer(card):
        cards.append(card)
        return "session" if lease and "session" in card["choices"] else "once"

    async def apps():
        catalog = await native_apps()
        windows = catalog.apps[0]["windows"]
        windows[1]["window_identity_ref"] = "unchanged-second-fixture"
        windows[1]["bindable"] = True
        if stage == "notice":
            windows.append({**windows[0], "window_ref": "notice-ref", "window_identity_ref": "notice-id", "title": ""})
            if owner_key:
                windows[-1][owner_key] = "missing-owner" if scenario == "unknown_owner" else "unchanged-second-fixture"
            if scenario == "second_new_window":
                windows.append(
                    {**windows[0], "window_ref": "another-ref", "window_identity_ref": "another-id", "title": ""}
                )
        return cu.ComputerAppCatalog(
            catalog.generation,
            catalog.apps,
            confirmed_absent_window_identity_refs=("notice-id",) if stage == "closed" else (),
        )

    async def capture(target, *args, **kwargs):
        if stage == "notice" and target.window_ref != "notice-ref":
            raise cu.ComputerSessionError("overlay_blocked")
        if stage == "closed" and target.window_ref == "notice-ref":
            raise cu.ComputerSessionError("ax_window_unmatched" if message else "target_gone")
        tree = (native_search_notice(message) if message else search_notice()) if target.window_ref == "notice-ref" else origin
        if target.window_ref == "notice-ref" and scenario == "other_message":
            tree["children"][0]["value"] = "是否覆盖？"
        if target.window_ref == "notice-ref" and scenario == "bad_subrole":
            tree["children"][3]["subrole"] = "AXUnknown"
        if target.window_ref == "notice-ref" and scenario == "second_title":
            tree["children"][3]["title"] = "取消"
        if target.window_ref == "notice-ref" and scenario == "extra_message":
            tree["children"][-1]["value"] = "另一段文字"
        backend.snapshot_ax_tree_override = tree
        return await native_snapshot(target, *args, **kwargs)

    async def perform(*args, **kwargs):
        nonlocal stage
        result = await native_act(*args, **kwargs)
        if stage == "armed":
            stage = "notice"
        elif stage == "notice" and args[2][0].element_ref == "notice-ok":
            stage = "closed"
        return result

    monkeypatch.setattr(backend, "apps", apps)
    monkeypatch.setattr(backend, "snapshot", capture)
    monkeypatch.setattr(backend, "act", perform)
    cu.register(registry, manager)
    registry.set_approval_handler(answer)
    cu.focus(registry)
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    state = snapshot(click_ref(registry, state, "next"))
    if scenario != "outside_find":
        assert "search-finished notice" in cards[0]["approval_boundary"]
    stage = "armed"
    clock[0] += 110
    arrived = click_ref(registry, state, "next")
    if scenario != "exact":
        assert arrived["error"] and arrived["computer_receipt"]["dispatch_state"] == "acknowledged"
        if message and scenario != "second_new_window":
            transition = arrived["details"]["window_transition"]
            assert transition["observation_reason"] == "sheet_belongs_to_other_window"
            assert "next_observation" not in transition
        assert manager.target is None
        stage = "closed"
        state = snapshot(
            cu.run(registry.execute("computer_get_app_state", {"app_ref": "app-1", "window_ref": "window-1"}))
        )
        assert not click_ref(registry, state, "next")["error"] and len(cards) == 2
        return
    state = snapshot(arrived)
    assert json.loads(arrived["fresh_output"])["window_transition"]["status"] == "new_window_observed"
    assert arrived["computer_receipt"]["dispatch_state"] == "acknowledged"
    cards_before_ok = len(cards)
    state = snapshot(click_ref(registry, state, "notice-ok"))
    assert len(cards) == cards_before_ok + (0 if lease else 1)
    if not lease:
        assert cards[-1]["choices"] == ["once", "session", "deny"]
    assert manager.target.window_ref == "window-1"
    state = snapshot(click_ref(registry, state, "next"))
    assert len(cards) == (1 if lease else 4)
    clock[0] += 11
    assert not click_ref(registry, state, "next")["error"] and len(cards) == (2 if lease else 5)


@pytest.mark.parametrize(
    ("variant", "ordinary"),
    [
        ("notice", True),
        ("two_messages", False),
        ("two_buttons", False),
        ("different_text", False),
        ("different_role", False),
        ("different_version", False),
        ("truncated", False),
        ("two_actions", False),
    ],
)
def test_only_exact_search_notice_button_is_ordinary(registry, manager, backend, variant, ordinary):
    backend.catalog_bundle_id = "com.kingsoft.wpsoffice.mac"
    backend.catalog_app_version = "12.1.26026" if variant != "different_version" else "12.1.0"
    backend.catalog_window_title = ""
    tree = search_notice()
    if variant == "two_messages":
        tree["children"].append({"role": "AXStaticText", "value": "另一项操作"})
    if variant == "two_buttons":
        tree["children"].append({"role": "AXButton", "title": "取消", "element_ref": "cancel"})
    if variant == "different_text":
        tree["children"][0]["value"] = "是否继续？"
    if variant == "different_role":
        tree["subrole"] = "AXStandardWindow"
    if variant == "truncated":
        tree["children_truncated"] = True
    backend.snapshot_ax_tree_override = tree
    cu.register(registry, manager)
    cards = []

    async def deny(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(deny)
    cu.focus(registry)
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    action = {"type": "click", "element_ref": "notice-ok"}
    result = cu.run(
        registry.execute(
            "computer_act",
            {
                "snapshot_id": state,
                "interaction_mode": "background",
                "actions": [action] * (2 if variant == "two_actions" else 1),
            },
        )
    )
    assert result["code"] == "approval_denied" and len(cards) == 1
    assert cards[0]["choices"] == (["once", "session", "deny"] if ordinary else ["once", "deny"])
