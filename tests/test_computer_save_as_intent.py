"""Save As workflow approvals exercised through the Computer Use tool registry."""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import pytest

from agent.runtime import approval_time, computer_policy
from tests import test_computer_tools as cu
from tests.test_computer_wps_replace import body

backend, manager, registry = cu.backend, cu.manager, cu.registry
pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS local destination proof")


def snapshot(result):
    assert not result["error"], result
    return json.loads(result["fresh_output"])["snapshot_id"]


@pytest.fixture
def workflow(registry, manager, backend, monkeypatch, tmp_path):
    source = tmp_path.resolve() / "original.docx"
    target = source.with_name("copy.docx")
    source.touch()
    clock = [1000.0]
    monkeypatch.setattr(approval_time, "continuous_now", lambda: clock[0])
    backend.catalog_bundle_id = "com.kingsoft.wpsoffice.mac"
    backend.catalog_app_version = "12.1.26026"
    backend.catalog_window_title = source.name
    backend.catalog_window_identity_ref = "source"
    backend.focus_loan = True
    backend.plan_pid_action_classes = ()
    backend.snapshot_ax_tree_override = {
        "role": "AXWindow", "subrole": "AXStandardWindow", "title": source.name,
        "document_path": str(source),
        "observation_capabilities": ["focus_consent_v1", "focus_loan_v3"],
        "children": [{"role": "AXMenuItem", "title": "另存为", "element_ref": "snapshot-1:open"}],
    }
    cards = []

    async def approve(card):
        cards.append(card)
        return "once"

    cu.register(registry, manager)
    registry.set_approval_handler(approve)
    cu.focus(registry)
    initial = snapshot(cu.run(registry.execute("computer_snapshot", {})))

    def act(state, action, **args):
        return cu.run(registry.execute("computer_act", {"snapshot_id": state, "actions": [action], **args}))

    def open_panel(path=target, *, opens_dialog=True, shortcut=False):
        action = ({"type": "keypress", "key": "s", "modifiers": ["command", "shift"]}
                  if shortcut else {"type": "click", "element_ref": "snapshot-1:open"})
        return act(initial, action, opens_dialog=opens_dialog, save_as_intent=str(path),
                   **({"interaction_mode": "foreground_takeover"} if shortcut else {}))

    old_apps = backend.apps

    def bind_panel(*, other=False, directory=None, title="另存为", with_evidence=True, children=(),
                   observation_scope="window", observe=True, native_sheet_parent=None):
        panel = cu._wps_new_copy_panel(directory or target.parent)
        panel["title"] = title
        if native_sheet_parent is not None:
            panel.update(role="AXSheet", subrole="AXDialog")
            panel["observation_capabilities"] += ["standard_save_panel_background_v1", "save_row_path_v1", "replace_text_v1"]
            panel["children"][2]["actions"] = ["AXPress"]
        panel["observation_scope"] = "window"
        panel["element_ref"] = "panel-root"
        panel["bounds"] = {"x": 0, "y": 0, "width": 300, "height": 200}
        panel["observation_capabilities"] += ["focus_consent_v1", "focus_loan_v3", "subtree_v1"]
        panel["children"].append({"role": "AXButton", "label": "Export PDF", "element_ref": "snapshot-1:export"})
        panel["children"].extend(children)
        if not with_evidence:
            panel.pop("standard_save_panel")
        backend.snapshot_ax_tree_override = panel if not other else {
            "role": "AXWindow", "title": "Other window", "observation_scope": observation_scope,
            "observation_capabilities": panel["observation_capabilities"],
            "children": [{"role": "AXTextField", "element_ref": "snapshot-1:name"}, *children],
        }
        backend.catalog_window_title = title
        backend.catalog_window_identity_ref = "panel"

        async def apps():
            catalog = await old_apps()
            current = dict(catalog.apps[0])
            panel_window = current["windows"][0]
            if native_sheet_parent is not None:
                panel_window = {**panel_window, "role": "AXSheet", "parent_window_identity_ref": native_sheet_parent}
            current["windows"] = [panel_window, {
                **panel_window, "title": source.name, "window_ref": "source-ref",
                "window_identity_ref": "source", "document_path": str(source),
            }]
            if observe:
                current["windows"].append({
                    **panel_window, "title": "Other window", "window_ref": "other-ref",
                    "window_identity_ref": "other",
                })
            return cu.ComputerAppCatalog(catalog.generation, (current,))

        monkeypatch.setattr(backend, "apps", apps)
        if not observe:
            return None
        cu.run(registry.execute("computer_apps", {}))
        return snapshot(cu.run(registry.execute("computer_get_app_state", {
            "app_ref": "app-1", "window_ref": "other-ref" if other else "window-1",
        })))

    return source, target, clock, cards, act, open_panel, bind_panel


def test_save_as_shortcut_acknowledges_new_window_and_covers_filename(workflow, backend, registry, monkeypatch):
    _, target, _, cards, act, open_panel, bind_panel = workflow
    native_act = backend.act

    async def press_shortcut(target, snapshot_id, actions, **kwargs):
        result = await native_act(target, snapshot_id, actions, **kwargs)
        if actions[0].key != "s":
            return result
        bind_panel(observe=False)
        return cu.ComputerActionResult(result={"last_acknowledged_action": 0, "outcomes": [{
            "index": 0, "ok": True, "effect_verification": "unverified", "observation_required": True,
            "key_transition": "new_window",
        }]})

    monkeypatch.setattr(backend, "act", press_shortcut)
    opened = open_panel(shortcut=True)
    assert len(cards) == 1
    assert opened["code"] == "post_action_observation_pending", opened
    assert opened.get("committed_no_replay") is True, opened["details"]
    assert opened["computer_receipt"]["dispatch_state"] == "acknowledged"
    assert opened["details"]["action_result"]["outcomes"][0]["key_transition"] == "new_window"
    transition = opened["details"]["window_transition"]
    assert transition["status"] == "new_window_observed"
    observe = transition["next_observation"]
    panel = snapshot(cu.run(registry.execute(observe["tool"], observe["arguments"])))
    edited = act(panel, {"type": "type", "element_ref": "snapshot-1:name", "text": target.name})
    assert not edited["error"], edited
    assert len(cards) == 1


def observe_save_as_menu(backend, registry):
    tree = backend.snapshot_ax_tree_override
    tree["observation_capabilities"].append("wps_panel_ax_value_v1")
    tree["children"][0]["actions"] = ["AXPress"]
    return snapshot(cu.run(registry.execute("computer_snapshot", {})))


@pytest.mark.parametrize(("label", "key_mode", "opener"), [
    ("保存为…", "click", True), ("存储为...", "click", True),
    ("保存为…", "matches", True), ("保存为…", "different", False),
    ("保存为…", "absent", False), ("保存为…", "ambiguous", False),
])
def test_observed_non_wps_save_as_menu_shortcut(workflow, backend, registry, label, key_mode, opener):
    _, target, _, cards, act, _, _ = workflow
    backend.catalog_bundle_id = "com.apple.TextEdit"
    cu.focus(registry)
    tree = backend.snapshot_ax_tree_override
    tree["observation_capabilities"].append("menu_key_equivalent_v1")
    item = tree["children"][0]
    item.update(title=label, enabled=key_mode == "click")
    if key_mode != "absent":
        item["key_equivalent"] = {"key": "s", "modifiers": ["command", "option", "shift"]}
    if key_mode == "ambiguous":
        tree["children"].append({**item, "element_ref": "second-save-as"})
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    action = ({"type": "click", "element_ref": item["element_ref"]} if key_mode == "click" else
              {"type": "keypress", "key": "s", "modifiers": ["command", "shift"] + ([] if key_mode == "different" else ["option"])})

    async def deny(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(deny)
    result = act(state, action, opens_dialog=True, save_as_intent=str(target))
    if opener:
        assert result["code"] == "approval_denied" and len(cards) == 1
        assert cards[0]["arguments"]["save_as_intent"]["filename"] == target.name
    else:
        assert result["code"] == "invalid_arguments" and not cards


@pytest.mark.parametrize(
    ("bundle", "version", "save_as_menu", "opener"),
    [
        ("com.kingsoft.wpsoffice.mac", "12.1.26026", "unobserved", True),
        ("com.kingsoft.wpsoffice.mac", "12.1.26026", "matching_shortcut", True),
        ("com.kingsoft.wpsoffice.mac", "12.1.26026", "no_shortcut", False),
        ("com.apple.TextEdit", "1.21", "unobserved", False),
        ("com.kingsoft.wpsoffice.mac", "12.1.26027", "unobserved", False),
    ],
)
def test_wps_save_as_shortcut_falls_back_only_when_the_menu_is_unobserved(
    workflow, backend, registry, bundle, version, save_as_menu, opener,
):
    _, destination, _, cards, act, _, _ = workflow
    backend.catalog_bundle_id = bundle
    backend.catalog_app_version = version
    cu.focus(registry)
    tree = backend.snapshot_ax_tree_override
    tree["observation_capabilities"].append("menu_key_equivalent_v1")
    if save_as_menu == "unobserved":
        tree["children"] = [{"role": "AXMenuItem", "title": "Save", "element_ref": "other-menu-command"}]
    elif save_as_menu == "matching_shortcut":
        tree["children"][0]["key_equivalent"] = {"key": "s", "modifiers": ["command", "shift"]}
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))

    async def deny(card):
        cards.append(card)
        return "deny"

    registry.set_approval_handler(deny)
    result = act(state, {"type": "keypress", "key": "s", "modifiers": ["command", "shift"]},
                 opens_dialog=True, save_as_intent=str(destination), interaction_mode="foreground_takeover")
    if opener:
        assert result["code"] == "approval_denied", result
        assert len(cards) == 1 and cards[0]["arguments"]["save_as_intent"]["filename"] == destination.name
    else:
        assert result["code"] == "invalid_arguments" and cards == []


@pytest.mark.parametrize(("mode", "yolo"), [("auto", False), ("background", False), ("auto", True)])
def test_wps_save_as_menu_is_background_and_approval_covers_its_panel(workflow, backend, registry, monkeypatch, mode, yolo):
    source, target, _, cards, act, _, bind_panel = workflow
    state = observe_save_as_menu(backend, registry)
    native_act = backend.act

    async def open_dialog(*args, **kwargs):
        result = await native_act(*args, **kwargs)
        if args[2][0].element_ref == "snapshot-1:open":
            bind_panel(observe=False)
        return result

    monkeypatch.setattr(backend, "act", open_dialog)
    registry.yolo = yolo
    opened = act(state, {"type": "click", "element_ref": "snapshot-1:open"},
                 opens_dialog=True, save_as_intent=str(target), interaction_mode=mode)
    assert opened["computer_receipt"]["mode"] == "background", opened
    assert opened.get("committed_no_replay") is True, opened
    assert not any(operation == "takeover_begin" for operation, _ in backend.calls)
    if not yolo:
        assert len(cards) == 1
        assert cards[0]["kind"] == "computer_write"
        assert cards[0]["choices"] == ["once", "deny"]
        assert cards[0]["arguments"]["save_as_intent"] == {
            "source": str(source), "directory": str(target.parent), "filename": target.name,
        }
        assert "this exact path" in cards[0]["approval_boundary"]
    transition = opened["details"]["window_transition"]
    assert transition["status"] == "new_window_observed"
    observe = transition["next_observation"]
    panel = snapshot(cu.run(registry.execute(observe["tool"], observe["arguments"])))
    # Turn YOLO off for the second call so it cannot hide a missing Save As grant.
    registry.yolo = False
    assert not act(panel, {"type": "type", "element_ref": "snapshot-1:name", "text": target.name})["error"]
    assert len(cards) == (0 if yolo else 1)


def test_wps_background_save_as_requires_observing_the_new_window(workflow, backend, registry):
    _, target, _, cards, act, _, bind_panel = workflow
    state = observe_save_as_menu(backend, registry)
    acted = act(state, {"type": "click", "element_ref": "snapshot-1:open"},
                opens_dialog=True, save_as_intent=str(target))
    assert acted["computer_receipt"]["dispatch_state"] == "acknowledged"
    assert not acted.get("committed_no_replay")
    panel = bind_panel()
    assert not act(panel, {"type": "type", "text": target.name, "element_ref": "snapshot-1:name"})["error"]
    assert len(cards) == 2


@pytest.mark.parametrize("case", ["button", "coordinates", "non_wps", "missing_press", "explicit_foreground"])
def test_open_dialog_without_wps_background_menu_opener_still_plans_foreground(workflow, backend, registry, case):
    _, _, _, _, act, _, _ = workflow
    menu = backend.snapshot_ax_tree_override["children"][0]
    if case == "button":
        menu["role"] = "AXButton"
    if case == "non_wps":
        backend.catalog_bundle_id = "com.apple.TextEdit"
        cu.focus(registry)
    state = observe_save_as_menu(backend, registry)
    if case == "missing_press":
        menu.pop("actions")
        state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    action = ({"type": "click", "x": 20, "y": 20} if case == "coordinates"
              else {"type": "click", "element_ref": "snapshot-1:open"})
    acted = act(state, action, opens_dialog=True,
                interaction_mode="foreground_takeover" if case == "explicit_foreground" else "auto")
    assert not acted["error"], acted
    assert acted["computer_receipt"]["mode"] == "foreground_takeover"


@pytest.fixture
def observe_native_subtree(backend, registry, monkeypatch):
    def observe(previous, subtree):
        native_snapshot = backend.snapshot
        full = backend.snapshot_ax_tree_override

        async def capture(*args, subtree=None, **kwargs):
            assert subtree == (previous, ref)
            backend.snapshot_ax_tree_override = partial_tree
            try:
                return await native_snapshot(*args, **kwargs)
            finally:
                backend.snapshot_ax_tree_override = full

        ref = subtree["element_ref"]
        partial_tree = {
            **subtree, "observation_scope": "native_subtree",
            "observation_capabilities": full["observation_capabilities"],
        }
        with monkeypatch.context() as patch:
            patch.setattr(backend, "snapshot", capture)
            return snapshot(cu.run(registry.execute("computer_snapshot", {"subtree_ref": ref})))

    return observe


@pytest.mark.parametrize("case", ["known_sidebar", "unproven_sidebar", "filename"])
def test_save_as_native_subtree_requires_prior_full_panel_evidence(workflow, observe_native_subtree, registry, case):
    _, target, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    sidebar = {"role": "AXOutline", "element_ref": "sidebar", "children": [
        {"role": "AXDisclosureTriangle", "element_ref": "locations"},
    ]}
    panel = bind_panel(with_evidence=case != "unproven_sidebar", children=(sidebar,))
    edit = {"type": "type", "element_ref": "snapshot-1:name", "text": target.name}
    if case == "filename":
        name = {"role": "AXTextField", "element_ref": "snapshot-1:name", "value": "copy.docx"}
        state = observe_native_subtree(panel, name)
        assert not act(state, edit)["error"]
        assert len(cards) == 2
        full = snapshot(cu.run(registry.execute("computer_snapshot", {})))
        assert not act(full, edit)["error"]
        assert len(cards) == 2
    else:
        state = observe_native_subtree(panel, sidebar)
        assert not act(state, {"type": "click", "element_ref": "locations"})["error"]
        assert len(cards) == (1 if case == "known_sidebar" else 2)


@pytest.mark.parametrize("case", [
    "outside_action", "nonwindow_root", "menu", "other_window", "other_window_without_full",
    "missing_title", "different_catalog_role",
])
def test_save_as_native_subtree_roles_do_not_expand_approval(
    workflow, observe_native_subtree, backend, registry, monkeypatch, case,
):
    from agent.runtime.tools import computer as computer_tools

    _, _, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    region = {"role": "AXMenu" if case == "menu" else "AXOutline", "element_ref": "region", "children": [
        {"role": "AXDisclosureTriangle", "element_ref": "locations"},
        {"role": "AXButton", "title": "新建文件夹", "element_ref": "new-folder"},
    ]}
    panel = bind_panel(children=(region,))
    if case == "nonwindow_root":
        backend.snapshot_ax_tree_override["role"] = "AXGroup"
        panel = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    elif case in {"other_window", "other_window_without_full", "missing_title", "different_catalog_role"}:
        if case == "different_catalog_role":
            backend.catalog_window_role = "AXDialog"
        panel = bind_panel(other=case.startswith("other_window"),
                           title="" if case == "missing_title" else "另存为", children=(region,),
                           observation_scope="" if case == "other_window_without_full" else "window")
    state = observe_native_subtree(panel, region)
    classify = computer_tools.classify_computer_batch
    decisions = []

    def record(*args, **kwargs):
        decision = classify(*args, **kwargs)
        decisions.append(decision)
        return decision

    monkeypatch.setattr(computer_tools, "classify_computer_batch", record)
    reference = "new-folder" if case == "outside_action" else "locations"
    assert not act(state, {"type": "click", "element_ref": reference})["error"]
    if case == "other_window":
        assert len(cards) == 2 and cards[-1]["choices"] == ["once", "session", "deny"]
        assert decisions[0].risk.value == "ordinary" and not decisions[0].reasons
        return
    assert len(cards) == 2 and cards[-1]["choices"] == ["once", "deny"]
    assert decisions[0].risk.value == "high_impact"
    if case == "outside_action":
        assert decisions[0].reasons == {"keyword_window_title"}
    else:
        assert "target_metadata_incomplete" in decisions[0].reasons


@pytest.mark.parametrize(("case", "expected_role"), [
    ("same_window", "AXWindow"), ("no_full_observation", ""), ("nonwindow_root", ""),
    ("menu", ""), ("missing_title", ""), ("catalog_role", "AXDialog"),
])
def test_wps_document_subtree_uses_only_its_own_observed_window_role(
    observe_native_subtree, registry, manager, backend, monkeypatch, case, expected_role,
):
    from agent.runtime.tools import computer as computer_tools

    backend.catalog_bundle_id = "com.kingsoft.wpsoffice.mac"
    backend.catalog_app_version = "12.1.26026"
    backend.catalog_window_title = "" if case == "missing_title" else "Document.docx"
    backend.catalog_window_role = "AXDialog" if case == "catalog_role" else ""
    region = {"role": "AXMenu" if case == "menu" else "AXToolbar", "element_ref": "ribbon",
              "children": [{"role": "AXButton", "title": "Bold", "element_ref": "bold"}]}
    backend.snapshot_ax_tree_override = {
        "role": "AXWindow", "subrole": "AXStandardWindow", "title": "Document.docx",
        "observation_capabilities": ["subtree_v1"], "children": [region],
        **({"observation_scope": "window"} if case != "no_full_observation" else {}),
    }
    cu.register(registry, manager)
    cu.focus(registry)
    whole = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    if case == "nonwindow_root":
        backend.snapshot_ax_tree_override = {**backend.snapshot_ax_tree_override, "role": "AXGroup"}
        whole = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    subtree = observe_native_subtree(whole, region)
    real_classify = computer_tools.classify_computer_batch
    classified = []

    def classify(context, *args, **kwargs):
        decision = real_classify(context, *args, **kwargs)
        classified.append((context["window_role"], decision.reasons))
        return decision

    monkeypatch.setattr(computer_tools, "classify_computer_batch", classify)
    registry.set_approval_handler(lambda _card: asyncio.sleep(0, result="deny"))
    result = cu.run(registry.execute("computer_act", {
        "snapshot_id": subtree, "actions": [{"type": "click", "element_ref": "bold"}],
    }))
    assert result["code"] == "approval_denied"
    reasons = frozenset() if expected_role == "AXWindow" else frozenset({"target_metadata_incomplete"})
    assert classified and all(observed == (expected_role, reasons) for observed in classified)


def folder_row(reference, name, *, enabled=True):
    bounds = {"x": 40, "y": 40, "width": 80, "height": 24}
    return {"role": "AXRow", "element_ref": reference, "enabled": enabled, "bounds": bounds,
            "children": [{"role": "AXTextField", "element_ref": f"{reference}:name", "value": name, "bounds": bounds}]}


@pytest.mark.parametrize("action", [
    {"type": "click", "element_ref": "sidebar-row"},
    {"type": "click", "element_ref": "folder"},
    {"type": "scroll", "element_ref": "browser", "delta_x": 2},
    {"type": "double_click", "element_ref": "folder"},
    {"type": "double_click", "x": 50, "y": 50, "target_element_ref": "folder"},
], ids=["sidebar", "browser", "scroll", "double_ref", "double_point"])
def test_save_as_covers_panel_navigation(workflow, action):
    _, destination, _, cards, act, open_panel, bind_panel = workflow
    (destination.parent / "copies").mkdir()
    assert not open_panel()["error"]
    sidebar = {"role": "AXOutline", "element_ref": "sidebar", "children": [folder_row("sidebar-row", "Local")]}
    browser = {"role": "AXBrowser", "element_ref": "browser", "children": [folder_row("folder", "copies")]}
    panel = bind_panel(children=(sidebar, browser))
    assert not act(panel, action, interaction_mode="background")["error"]
    assert len(cards) == 1


@pytest.mark.parametrize(("observation", "verification"), [
    ("entered", "verified"), ("unchanged", "unverified"), ("display_name_only", "unverified"),
])
def test_covered_background_folder_open_checks_observed_directory(
    workflow, backend, monkeypatch, observation, verification,
):
    _, destination, _, cards, act, open_panel, bind_panel = workflow
    folder = destination.parent / "copies"
    folder.mkdir()
    assert not open_panel()["error"]
    browser = {"role": "AXBrowser", "children": [{
        "role": "AXGroup", "element_ref": "directory-row", "enabled": True, "actions": ["AXOpen"],
        "children": [{"role": "AXTextField", "value": folder.name}],
    }]}
    panel = bind_panel(children=(browser,))
    native_act = backend.act

    async def open_folder(*args, **kwargs):
        await native_act(*args, **kwargs)
        save_panel = backend.snapshot_ax_tree_override["standard_save_panel"]
        if observation != "unchanged":
            save_panel["directory"] = str(folder)
        if observation == "display_name_only":
            save_panel["directory_status"] = "display_name_only"
        return cu.ComputerActionResult(result={"outcomes": [{
            "index": 0, "ok": True, "effect_verification": "unverified", "observation_required": True,
        }], "last_acknowledged_action": 0})

    monkeypatch.setattr(backend, "act", open_folder)
    backend.plan_action_classes = ("open",)
    opened = act(panel, {"type": "double_click", "element_ref": "directory-row"})
    assert not opened["error"], opened
    assert len(cards) == 1
    assert opened["computer_receipt"]["mode"] == "background"
    assert opened["computer_receipt"]["navigation_verification"] == verification
    assert opened["computer_receipt"]["replay"] == "forbidden"


@pytest.mark.parametrize("mode", ["background", "foreground_takeover"])
@pytest.mark.parametrize(("case", "covered"), [
    ("sidebar", True), ("browser", True), ("folder", True), ("scroll_item", True),
    ("file", False), ("missing", False), ("new_folder", False), ("blank", False),
    ("tied_control", False), ("scroll_container", False),
])
def test_save_as_coordinates_require_every_smallest_hit_to_be_navigation(workflow, mode, case, covered):
    _, destination, _, cards, act, open_panel, bind_panel = workflow
    (destination.parent / "folders").mkdir()
    (destination.parent / "file.docx").touch()
    assert not open_panel()["error"]
    name = {"file": "file.docx", "missing": "absent"}.get(case, "folders")
    row = folder_row("directory-row", name)
    container = {
        "role": "AXOutline" if case == "sidebar" else "AXBrowser", "element_ref": "navigator",
        "bounds": {"x": 30, "y": 30, "width": 120, "height": 100}, "children": [row],
    }
    control = {
        "role": "AXButton", "element_ref": "new-folder", "title": "新建文件夹",
        "bounds": row["bounds"] if case == "tied_control" else {"x": 170, "y": 30, "width": 110, "height": 30},
    }
    state = bind_panel(children=(container, control))
    x, y = {"new_folder": (190, 45), "blank": (290, 150), "scroll_container": (140, 100)}.get(case, (50, 50))
    action = {"type": "click", "x": x, "y": y}
    if case in {"folder", "file", "missing"}:
        action["type"] = "double_click"
    if case in {"scroll_item", "scroll_container"}:
        action.update(type="scroll", delta_y=2)
    result = act(state, action, interaction_mode=mode)
    assert not result["error"], result
    if covered and mode == "background":
        assert len(cards) == 1
    else:
        assert len(cards) == 2
        assert cards[-1]["choices"] == (["once", "session", "deny"] if covered else ["once", "deny"])


@pytest.mark.parametrize("mixed", [False, True], ids=["coordinate_only", "mixed_batch"])
def test_save_as_unreferenced_pointer_reason_is_covered_only_for_coordinate_batches(
    workflow, registry, monkeypatch, mixed,
):
    _, _, _, cards, _, open_panel, bind_panel = workflow
    # Exercise the additional reason that the classifier emits for bundles
    # outside the local-editing set, using the same standard panel fixture.
    monkeypatch.setattr(computer_policy, "_LOCAL_EDITING_BUNDLES",
                        computer_policy._LOCAL_EDITING_BUNDLES - {"com.kingsoft.wpsoffice.mac"})
    assert not open_panel()["error"]
    state = bind_panel(children=({"role": "AXOutline", "children": [folder_row("folder", "Home")]},))
    actions = [{"type": "click", "x": 50, "y": 50}]
    if mixed:
        actions.append({"type": "wait", "duration_ms": 100})
    result = cu.run(registry.execute("computer_act", {
        "snapshot_id": state, "actions": actions, "interaction_mode": "background",
    }))
    assert not result["error"], result
    assert len(cards) == (2 if mixed else 1)
    if mixed:
        assert cards[-1]["choices"] == ["once", "deny"]


@pytest.mark.parametrize("fault", [
    "missing", "regular_file", "slash", "disabled", "unproven_directory", "point_outside",
    "new_folder", "view", "cloud",
])
def test_save_as_uncovered_navigation_still_needs_approval(workflow, backend, fault):
    _, destination, _, cards, act, open_panel, bind_panel = workflow
    base = destination.parent
    (base / "copies").mkdir()
    (base / "regular.docx").touch()
    assert not open_panel()["error"]
    name = {"missing": "absent", "regular_file": "regular.docx", "slash": "copies/.."}.get(fault, "copies")
    browser = {"role": "AXBrowser", "element_ref": "browser", "children": [
        folder_row("folder", name, enabled=fault != "disabled"),
    ]}
    control = {"role": "AXButton", "element_ref": "button", "title": {
        "new_folder": "新建文件夹", "view": "列表视图", "cloud": "保存至云文档",
    }.get(fault, "Other")}
    state = bind_panel(children=(browser, control))
    if fault == "unproven_directory":
        backend.snapshot_ax_tree_override["standard_save_panel"]["directory_status"] = "unverified"
    action = {"type": "double_click", "element_ref": "folder"}
    if fault == "point_outside":
        action = {"type": "double_click", "x": 1, "y": 1, "target_element_ref": "folder"}
    elif fault in {"new_folder", "view", "cloud"}:
        action = {"type": "click", "element_ref": "button"}
    assert not act(state, action, interaction_mode="foreground_takeover")["error"]
    assert len(cards) == 2
    assert cards[-1]["choices"] == ["once", "deny"]


@pytest.mark.parametrize("use_subtree", [False, True], ids=["full", "native_subtree"])
def test_wps_november_25_pointer_save_as_takes_two_cards(workflow, observe_native_subtree, backend, registry, monkeypatch,
                                                       use_subtree):
    source, initial, _, cards, act, open_panel, bind_panel = workflow
    paragraphs = ["WPS Save As pointer replay"]
    body(source, paragraphs)
    original = source.read_bytes()
    destination = initial.parent / "handover" / "reports" / "copies" / initial.name
    destination.parent.mkdir(parents=True)

    async def answer(card):
        cards.append(card)
        return "session" if len(cards) == 2 and "session" in card["choices"] else "once"

    registry.set_approval_handler(answer)
    assert not open_panel(destination)["error"]
    sidebar = {"role": "AXOutline", "element_ref": "sidebar", "children": [folder_row("home", "Local")]}
    state = bind_panel(children=(sidebar,))
    if use_subtree:
        state = observe_native_subtree(state, sidebar)
    assert not act(state, {"type": "click", "element_ref": "home"}, interaction_mode="foreground_takeover")["error"]
    assert cards[-1]["choices"] == ["once", "session", "deny"]
    for directory, name in [(initial.parent, "handover"), (initial.parent / "handover", "reports")]:
        browser = {"role": "AXBrowser", "element_ref": "browser", "children": [folder_row("folder", name)]}
        state = bind_panel(directory=directory, children=(browser,))
        assert not act(state, {"type": "click", "element_ref": "folder"}, interaction_mode="background")["error"]
    browser = {"role": "AXBrowser", "element_ref": "browser", "children": [folder_row("copies", "copies")]}
    state = bind_panel(directory=destination.parent.parent, children=(browser,))
    scrolled = act(state, {"type": "scroll", "element_ref": "browser", "delta_x": 2}, interaction_mode="foreground_takeover")
    double_click = {"type": "double_click", "x": 50, "y": 50, "target_element_ref": "copies"}
    assert not act(snapshot(scrolled), double_click, interaction_mode="foreground_takeover")["error"]
    state = bind_panel(directory=destination.parent)
    edited = act(state, {"type": "type", "element_ref": "snapshot-1:name", "text": destination.name})
    native_act = backend.act

    async def commit(*args, **kwargs):
        receipt = await native_act(*args, **kwargs)
        body(destination, paragraphs)
        return receipt

    monkeypatch.setattr(backend, "act", commit)
    saved = act(snapshot(edited), {"type": "click", "element_ref": "snapshot-1:save", "save_new_copy_to": str(destination)})
    assert not saved["error"], saved
    assert [card["kind"] for card in cards] == ["computer_foreground_takeover"] * 2
    assert [card["choices"] for card in cards] == [["once", "deny"], ["once", "session", "deny"]]
    with ZipFile(destination) as copy, ZipFile(source) as source_file:
        assert copy.testzip() is None
        assert copy.read("word/document.xml") == source_file.read("word/document.xml")
    assert source.read_bytes() == original


@pytest.mark.parametrize(("fields", "covered"), [
    ({"label": "保存"}, True), ({"label": "Save"}, True), ({"label": "保存", "title": "Save"}, True),
    ({"label": "保存至云文档"}, False), ({"label": "Save and upload"}, False),
    ({"label": "保存", "help": "替换"}, False), ({"label": "Save", "title": "运行"}, False),
    ({"label": "保存", "help": "Export"}, False), ({"label": "保存并替换"}, False),
])
def test_save_as_covers_only_the_exact_new_copy_commit(workflow, backend, registry, fields, covered):
    _, target, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    bind_panel()
    panel = backend.snapshot_ax_tree_override
    button = next(c for c in panel["children"]
                  if c.get("element_ref") == panel["standard_save_panel"]["commit_element_ref"])
    button.update(fields)
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    result = act(state, {"type": "click", "element_ref": button["element_ref"], "save_new_copy_to": str(target)})
    assert not result["error"], result
    assert len(cards) == (1 if covered else 2)
    assert all(card["choices"] == ["once", "deny"] for card in cards)


def test_approved_save_as_covers_bound_fields_and_guarded_commit(workflow, backend, registry, monkeypatch):
    source, target, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    assert len(cards) == 1 and cards[0]["choices"] == ["once", "deny"]
    assert cards[0]["kind"] == "computer_foreground_takeover"
    assert cards[0]["arguments"]["save_as_intent"] == {
        "source": str(source), "directory": str(target.parent), "filename": target.name,
    }
    state = bind_panel()
    edited = act(state, {"type": "type", "element_ref": "snapshot-1:name", "text": target.name})
    state = snapshot(edited)
    saved = act(state, {"type": "click", "element_ref": "snapshot-1:save", "save_new_copy_to": str(target)})
    assert not saved["error"]
    assert len(cards) == 1
    assert sum(name == "act" for name, _ in backend.calls) == 3
    # The normal reservation blocks another Save while this one settles.
    duplicate = act(snapshot(saved), {"type": "click", "element_ref": "snapshot-1:save", "save_new_copy_to": str(target)})
    assert duplicate["code"] == "effect_pending"

    body(target, ["The new document"])
    backend.catalog_window_title = target.name
    backend.catalog_window_identity_ref = "source"
    backend.snapshot_ax_tree_override = {
        "role": "AXWindow", "subrole": "AXStandardWindow", "title": target.name,
        "document_path": str(target), "children": [],
    }
    native_write = backend.act

    async def document_write(*args, **kwargs):
        result = await native_write(*args, **kwargs)
        body(target, ["The new document", "Saved edit"])
        return result

    monkeypatch.setattr(backend, "act", document_write)
    cu.focus(registry)
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    result = act(state, {"type": "keypress", "key": "s", "modifiers": ["command"]})
    assert not result["error"], result
    evidence = json.loads(result["fresh_output"])["saved_document"]
    assert evidence["status"] == "read_back"
    assert evidence["paragraphs"] == ["The new document", "Saved edit"]


@pytest.fixture
def bind_directory_sheet(backend, registry, monkeypatch):
    def bind(*, parent="panel", role="AXSheet", another_sheet=False, another_field=False, with_press=True, help_text="",
             observe=True, overwrite_prompt=False, extra_button="", suggestion_path=None):
        panel_catalog = backend.apps

        async def apps():
            catalog = await panel_catalog()
            app = dict(catalog.apps[0])
            panel = app["windows"][0]
            sheet = {**panel, "window_ref": "sheet-ref", "window_identity_ref": "sheet",
                     "role": role, "title": "", "parent_window_identity_ref": parent}
            app["windows"] = [*app["windows"], sheet]
            if another_sheet:
                app["windows"].append({**sheet, "window_ref": "other-sheet-ref", "window_identity_ref": "other-sheet"})
            return cu.ComputerAppCatalog(catalog.generation, (app,))

        field = {"role": "AXTextField", "element_ref": "directory", "focused": True, "enabled": True}
        backend.snapshot_ax_tree_override = {
            "role": "AXSheet",
            "observation_capabilities": ["focus_consent_v1", "focus_loan_v3", "focus_loan_sheet_v1", "replace_text_v1"],
            "children": [
                field,
                *([{**field, "element_ref": "extra-field", "focused": False}] if another_field else []),
                {"role": "AXButton", "element_ref": "go", "title": "前往", "actions": ["AXPress"] if with_press else [],
                 "help": help_text, "enabled": True},
                {"role": "AXButton", "element_ref": "cancel", "title": "Cancel", "actions": ["AXPress"], "enabled": True},
                *([{"role": "AXButton", "element_ref": "other", "title": extra_button,
                   "actions": ["AXPress"], "enabled": True}] if extra_button else []),
            ],
        }
        if overwrite_prompt:
            backend.snapshot_ax_tree_override["children"] = [
                {"role": "AXButton", "element_ref": "replace", "title": "替换", "actions": ["AXPress"]},
                {"role": "AXButton", "element_ref": "cancel", "title": "取消", "actions": ["AXPress"]},
            ]
        if suggestion_path is not None:
            backend.snapshot_ax_tree_override["children"] = [
                {"role": "AXButton", "label": "关闭", "actions": ["AXPress"], "element_ref": "close"},
                {**field, "value": suggestion_path, "actions": ["AXShowMenu", "AXConfirm"]},
                {"role": "AXScrollArea", "children": [{"role": "AXTable", "children": [
                    {"role": "AXRow", "children": [{"role": "AXCell", "children": [
                        {"role": "AXStaticText", "value": "前往："},
                    ]}]},
                    {"role": "AXRow", "children": [{"role": "AXCell", "children": [
                        {"role": "AXList", "label": "路径", "children": [
                            {"role": "AXStaticText", "value": "Directory Fixture", "actions": ["AXOpen", "AXShowMenu"]},
                        ]},
                    ]}]},
                ]}]},
            ]
        monkeypatch.setattr(backend, "apps", apps)
        if not observe:
            return None
        cu.run(registry.execute("computer_apps", {}))
        return snapshot(cu.run(registry.execute("computer_get_app_state", {
            "app_ref": "app-1", "window_ref": "sheet-ref",
        })))
    return bind


@pytest.mark.parametrize("operation", ["whole_value", "select_and_type", "return", "go", "cancel", "wait", "foreground"])
def test_save_as_sheet_actions_keep_the_exact_destination_approval(workflow, bind_directory_sheet, registry, operation):
    _, target, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    bind_panel()
    state = bind_directory_sheet()
    typed = {"type": "type", "text": str(target.parent), "element_ref": "directory"}
    actions = {
        "whole_value": [dict(typed, replace=True)],
        "select_and_type": [
            {"type": "keypress", "key": "a", "modifiers": ["command"], "element_ref": "directory"}, typed,
        ],
        "return": [{"type": "keypress", "key": "enter"}],
        "go": [{"type": "click", "element_ref": "go"}],
        "cancel": [{"type": "click", "element_ref": "cancel"}],
        "wait": [{"type": "wait", "duration_ms": 10}],
        "foreground": [dict(typed, replace=True)],
    }[operation]
    result = cu.run(registry.execute("computer_act", {
        "snapshot_id": state, "actions": actions,
        "interaction_mode": "foreground_takeover" if operation == "foreground" else "background",
    }))
    assert not result["error"], result
    expected = 2 if operation == "foreground" else 1
    assert len(cards) == expected
    if operation == "foreground":
        assert cards[-1]["choices"] == ["once", "session", "deny"]
    edited = act(bind_panel(), {"type": "type", "element_ref": "snapshot-1:name", "text": target.name})
    saved = act(snapshot(edited), {"type": "click", "element_ref": "snapshot-1:save", "save_new_copy_to": str(target)})
    assert not saved["error"], saved
    assert len(cards) == expected


@pytest.mark.parametrize("fault", [
    "other_directory", "other_parent", "wrong_role", "two_sheets", "two_fields",
    "select_only", "append", "modified_return", "no_axpress", "other_button", "element_keyword",
])
def test_save_as_sheet_refusals_return_to_ordinary_approval(workflow, bind_directory_sheet, fault):
    _, target, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    bind_panel()
    state = bind_directory_sheet(
        parent="source" if fault == "other_parent" else "panel",
        role="AXWindow" if fault == "wrong_role" else "AXSheet",
        another_sheet=fault == "two_sheets", another_field=fault == "two_fields",
        with_press=fault != "no_axpress", help_text="Export PDF" if fault == "element_keyword" else "",
        extra_button="Options" if fault == "other_button" else "",
    )
    text = {"type": "type", "replace": True, "element_ref": "directory",
            "text": str(target.parent.parent if fault == "other_directory" else target.parent)}
    action = {
        "select_only": {"type": "keypress", "key": "a", "modifiers": ["command"], "element_ref": "directory"},
        "append": {key: value for key, value in text.items() if key != "replace"},
        "modified_return": {"type": "keypress", "key": "return", "modifiers": ["shift"]},
        "no_axpress": {"type": "click", "element_ref": "go"},
        "other_button": {"type": "click", "element_ref": "other"},
        "element_keyword": {"type": "click", "element_ref": "go"},
    }.get(fault, text)
    result = act(state, action, interaction_mode="foreground_takeover")
    assert not result["error"], result
    assert len(cards) == 2 and cards[-1]["choices"] == ["once", "deny"]
    assert not act(bind_panel(), {"type": "type", "element_ref": "snapshot-1:name", "text": target.name})["error"]
    assert len(cards) == (3 if fault == "two_sheets" else 2)


def test_save_as_sheet_with_inline_suggestions_covers_return(workflow, bind_directory_sheet):
    _, target, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    bind_panel()
    state = bind_directory_sheet(suggestion_path=str(target.parent))
    result = act(state, {"type": "keypress", "key": "return"}, interaction_mode="background")
    assert not result["error"], result
    assert len(cards) == 1


def test_save_as_sheet_with_unexpected_button_does_not_cover_return(workflow, bind_directory_sheet):
    _, _, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    bind_panel()
    state = bind_directory_sheet(extra_button="创建")
    result = act(state, {"type": "keypress", "key": "return"}, interaction_mode="foreground_takeover")
    assert not result["error"], result
    assert len(cards) == 2 and cards[-1]["choices"] == ["once", "deny"]


def test_save_as_sheet_overwrite_return_needs_its_own_card(workflow, bind_directory_sheet):
    _, target, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    bind_panel()
    state = bind_directory_sheet(overwrite_prompt=True)
    assert not act(state, {"type": "keypress", "key": "return"}, interaction_mode="foreground_takeover")["error"]
    assert len(cards) == 2 and cards[-1]["choices"] == ["once", "deny"]
    assert not act(bind_panel(), {"type": "type", "element_ref": "snapshot-1:name", "text": target.name})["error"]
    assert len(cards) == 2


@pytest.mark.parametrize(("path_syntax", "deferred_read", "early_sheet"), [
    ("absolute", None, False), ("home_alias", None, False), ("tmp_alias", None, False),
    ("absolute", "sheet_parent", False), ("absolute", None, True),
    ("tmp_alias", "attached_sheet", True), ("absolute", "sheet_parent", True),
])
def test_save_as_panel_loan_keeps_two_cards_across_its_attached_sheet(
    workflow, bind_directory_sheet, registry, backend, monkeypatch, path_syntax, deferred_read, early_sheet,
):
    source, _, clock, cards, act, open_panel, bind_panel = workflow
    expected_body = ["Shift handover", "Outbound clearance is pending."]
    body(source, expected_body)
    original = source.read_bytes()
    root = Path.home() if path_syntax == "home_alias" else Path("/private/tmp")
    begins = []
    native_begin = backend.begin_takeover

    async def record_begin(*args, **kwargs):
        begins.append(dict(kwargs))
        kwargs.pop("continued_loan_to_sheet", None)
        return await native_begin(*args, **kwargs)

    monkeypatch.setattr(backend, "begin_takeover", record_begin)

    async def answer(card):
        cards.append(card)
        return "session" if len(cards) == 2 and "session" in card["choices"] else "once"

    registry.set_approval_handler(answer)

    def transitioned_snapshot(result, reason):
        assert result["computer_receipt"]["dispatch_state"] == "acknowledged"
        if deferred_read == reason:
            assert result["code"] == "post_action_observation_pending", result
            assert result["committed_no_replay"] is True
            transition = result["details"]["window_transition"]
            assert transition["observation_reason"] == reason
            observe = transition["next_observation"]
            return snapshot(cu.run(registry.execute(observe["tool"], observe["arguments"])))
        assert not result["error"], result
        assert json.loads(result["fresh_output"])["window_transition"]["observation_reason"] == reason
        return snapshot(result)

    with TemporaryDirectory(prefix="astra-save-as-intent-", dir=root) as temporary:
        directory = Path(temporary).resolve(strict=True)
        destination = directory / "copy.docx"
        typed = {
            "absolute": str(directory),
            "home_alias": f"~/{directory.name}",
            "tmp_alias": f"/tmp/{directory.name}",
        }[path_syntax]
        assert not open_panel(destination)["error"]
        panel = bind_panel(directory=directory)
        panel_catalog = backend.apps
        panel_tree = backend.snapshot_ax_tree_override
        native_act = backend.act
        native_snapshot = backend.snapshot
        sheet_opened = False
        sheet_closed = False
        pending_read = deferred_read

        def acknowledged_transition():
            return cu.ComputerActionResult(result={"last_acknowledged_action": 0, "outcomes": [{
                "index": 0, "ok": True, "effect_verification": "unverified", "observation_required": True,
            }]})

        async def simulate_sheet_and_save(target, snapshot_id, actions, **kwargs):
            nonlocal sheet_opened, sheet_closed
            receipt = await native_act(target, snapshot_id, actions, **kwargs)
            if early_sheet and target.window_ref == "window-1" and actions[0].key == "g":
                sheet_opened = True
                bind_directory_sheet(observe=False)
                return acknowledged_transition()
            if target.window_ref == "sheet-ref" and actions[0].key == "return":
                sheet_closed = True
                backend.snapshot_ax_tree_override = panel_tree
                monkeypatch.setattr(backend, "apps", panel_catalog)
                return acknowledged_transition()
            if actions[0].save_new_copy_to:
                assert target.window_ref == "window-1" and sheet_closed
                body(destination, expected_body)
            return receipt

        async def capture(target, *args, **kwargs):
            nonlocal pending_read
            if sheet_opened and not sheet_closed and target.window_ref == "window-1":
                raise cu.ComputerSessionError("target_not_frontmost")
            if sheet_closed and target.window_ref == "sheet-ref":
                raise cu.ComputerSessionError("target_not_frontmost")
            if ((pending_read == "sheet_parent" and sheet_closed and target.window_ref == "window-1")
                    or (pending_read == "attached_sheet" and sheet_opened and target.window_ref == "sheet-ref")):
                pending_read = None
                raise cu.ComputerSessionError("snapshot_failed")
            return await native_snapshot(target, *args, **kwargs)

        monkeypatch.setattr(backend, "act", simulate_sheet_and_save)
        monkeypatch.setattr(backend, "snapshot", capture)
        opening = act(panel, {"type": "keypress", "key": "g", "modifiers": ["command", "shift"]},
                      opens_dialog=True, interaction_mode="foreground_takeover")
        assert len(cards) == 2 and cards[1]["choices"] == ["once", "session", "deny"]
        if early_sheet:
            sheet = transitioned_snapshot(opening, "attached_sheet")
        else:
            assert not opening["error"], opening
            sheet = bind_directory_sheet()
        clock[0] += 1
        filled = act(sheet, {"type": "type", "text": typed, "replace": True, "element_ref": "directory"},
                     interaction_mode="foreground_takeover")
        assert not filled["error"], filled
        assert len(cards) == 2
        clock[0] += 1
        accepted = act(snapshot(filled), {"type": "keypress", "key": "return"}, interaction_mode="foreground_takeover")
        panel_state = transitioned_snapshot(accepted, "sheet_parent")
        edited = act(panel_state, {"type": "type", "element_ref": "snapshot-1:name", "text": destination.name})
        assert not edited["error"], edited
        saved = act(snapshot(edited), {"type": "click", "element_ref": "snapshot-1:save", "save_new_copy_to": str(destination)})
        assert not saved["error"], saved
        with ZipFile(destination) as saved_docx:
            assert saved_docx.testzip() is None
            with ZipFile(source) as source_docx:
                assert saved_docx.read("word/document.xml") == source_docx.read("word/document.xml")
        assert source.read_bytes() == original
        assert len(cards) == 2
        assert len(begins) == 4
        assert [b.get("continued_loan") for b in begins] == [None, False, True, True]
        assert [b.get("continued_loan_to_sheet") for b in begins] == [None, None, True, True]
        assert begins[1]["loan_deadline_continuous_ms"] == begins[2]["loan_deadline_continuous_ms"] == begins[3]["loan_deadline_continuous_ms"]


def test_an_ordinary_panel_loan_does_not_cover_an_attached_sheet_without_intent(
    workflow, bind_directory_sheet, registry,
):
    _, target, _, cards, act, _, bind_panel = workflow

    async def answer(card):
        cards.append(card)
        return "session" if "session" in card["choices"] else "once"

    registry.set_approval_handler(answer)
    opened = act(bind_panel(title="Folder Picker"), {"type": "keypress", "key": "g", "modifiers": ["command", "shift"]},
                 interaction_mode="foreground_takeover")
    assert not opened["error"], opened
    assert cards[0]["choices"] == ["once", "session", "deny"]
    result = act(bind_directory_sheet(), {"type": "type", "text": str(target.parent), "replace": True, "element_ref": "directory"},
                 interaction_mode="foreground_takeover")
    assert not result["error"], result
    assert len(cards) == 2 and cards[1]["choices"] == ["once", "deny"]


def test_local_runtime_forwards_a_sheet_loan_to_the_session_manager(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from agent.runtime.tools.computer import LocalComputerRuntime

    runtime = LocalComputerRuntime(helper_path=None, cache_root=tmp_path / "cache")
    begin = AsyncMock(return_value="takeover")
    monkeypatch.setattr(runtime, "_ensure_manager", AsyncMock(return_value=type("Manager", (), {"begin_takeover": begin})()))

    def deadline():
        return 1000

    assert cu.run(runtime.begin_takeover("snapshot", "plan", loan_deadline=deadline, continued_loan=True,
                                        continued_loan_to_sheet=True)) == "takeover"
    begin.assert_awaited_once_with("snapshot", "plan", loan_deadline=deadline, continued_loan=True,
                                   continued_loan_to_sheet=True, focus_consent=None)


@pytest.mark.parametrize("scenario", ["expired", "different_window", "keyword_element", "different_path", "foreground"])
def test_save_as_intent_scope_boundaries(workflow, backend, scenario):
    _, target, clock, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    if scenario == "expired":
        clock[0] += 300
    state = bind_panel(other=scenario == "different_window")
    action = {"type": "type", "element_ref": "snapshot-1:name", "text": target.name}
    mode = "foreground_takeover" if scenario == "foreground" else "background"
    if scenario == "keyword_element":
        action = {"type": "click", "element_ref": "snapshot-1:export"}
    if scenario == "different_path":
        action = {"type": "click", "element_ref": "snapshot-1:save",
                  "save_new_copy_to": str(target.with_name("different.docx"))}
    result = act(state, action, interaction_mode=mode)
    if scenario == "different_path":
        assert result["code"] == "save_destination_mismatch"
        assert len(cards) == 1
    else:
        assert not result["error"], result
        assert len(cards) == 2
        assert cards[-1]["choices"] == (
            ["once", "session", "deny"] if scenario in {"foreground", "different_window"} else ["once", "deny"]
        )
    if scenario not in {"foreground", "different_window"}:
        state = bind_panel()
        assert not act(state, {"type": "type", "element_ref": "snapshot-1:name", "text": target.name})["error"]
        assert len(cards) == (2 if scenario in {"different_path", "keyword_element"} else 3)
    if scenario == "different_window":
        state = bind_panel()
        assert not act(state, {"type": "type", "element_ref": "snapshot-1:name", "text": target.name})["error"]
        assert len(cards) == 2


@pytest.mark.parametrize("decision", ["deny", "grant_failed"])
def test_ungranted_save_as_panel_approval_revokes_the_intent(workflow, registry, decision):
    _, target, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    panel = bind_panel()

    async def answer(card):
        cards.append(card)
        if len(cards) == 2:
            if decision == "deny":
                return "deny"
            # An observation can consume the prepared call while consent is pending.
            assert not (await registry.execute("computer_apps", {}))["error"]
        return "once"

    registry.set_approval_handler(answer)
    result = act(panel, {"type": "click", "element_ref": "snapshot-1:export"})
    assert result["error"], result
    assert len(cards) == 2
    assert not act(bind_panel(), {"type": "type", "element_ref": "snapshot-1:name", "text": target.name})["error"]
    assert len(cards) == 3


@pytest.mark.parametrize("scenario,code", [
    ("relative", "invalid_arguments"), ("no_extension", "invalid_arguments"),
    ("no_opener", "invalid_arguments"), ("missing_directory", "save_destination_unverified"),
    ("not_directory", "save_destination_unverified"),
    ("format_mismatch", "save_destination_unverified"), ("exists", "save_destination_exists"),
])
def test_invalid_save_as_intent_stops_before_approval(workflow, backend, registry, scenario, code):
    source, target, _, cards, _, open_panel, _ = workflow
    path = {
        "relative": "copy.docx", "no_extension": target.with_suffix(""),
        "missing_directory": target.parent / "missing" / target.name,
        "not_directory": source / target.name, "format_mismatch": target.with_suffix(".pdf"),
    }.get(scenario, target)
    if scenario == "exists":
        target.touch()
    result = open_panel(path, opens_dialog=scenario != "no_opener")
    assert result["code"] == code
    assert not cards
    assert not any(name in {"act", "takeover_begin", "plan_actions"} for name, _ in backend.calls)


@pytest.mark.parametrize("scenario", [
    "document", "file_menu", "no_extension", "different_extension", "other_app", "other_version",
    "no_stable_identity", "not_a_document",
])
def test_save_as_source_can_be_the_bound_wps_document_title(workflow, backend, registry, scenario):
    from agent.runtime.approval_inbox import safe_approval_request

    source, target, _, cards, act, _, bind_panel = workflow
    document = backend.snapshot_ax_tree_override
    document.pop("document_path")
    if scenario == "no_extension":
        backend.catalog_window_title = document["title"] = source.stem
    if scenario == "different_extension":
        target = target.with_suffix(".pdf")
    if scenario == "other_app":
        backend.catalog_bundle_id = "com.apple.TextEdit"
    if scenario == "other_version":
        backend.catalog_app_version = "12.1.26027"
    if scenario == "no_stable_identity":
        backend.catalog_window_identity_ref = ""
    if scenario == "not_a_document":
        document["subrole"] = "AXDialog"
    cu.focus(registry)
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    if scenario == "file_menu":
        backend.snapshot_ax_tree_override = {
            "role": "AXMenuBarItem", "title": "文件",
            "observation_capabilities": document["observation_capabilities"],
            "children": document["children"],
        }
        state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    result = act(state, {"type": "click", "element_ref": "snapshot-1:open"}, opens_dialog=True, save_as_intent=str(target))
    if scenario not in {"document", "file_menu"}:
        assert result["code"] == "save_destination_unverified"
        assert not cards and not any(name == "act" for name, _ in backend.calls)
        return

    assert not result["error"], result
    assert len(cards) == 1 and cards[0]["choices"] == ["once", "deny"]
    disclosure = {
        "source": source.name + "（窗口标题，无文件路径）",
        "directory": str(target.parent), "filename": target.name,
    }
    assert cards[0]["arguments"]["save_as_intent"] == disclosure
    assert safe_approval_request(cards[0])["arguments"]["save_as_intent"] == disclosure
    state = bind_panel()
    edited = act(state, {"type": "type", "element_ref": "snapshot-1:name", "text": target.name})
    saved = act(snapshot(edited), {"type": "click", "element_ref": "snapshot-1:save", "save_new_copy_to": str(target)})
    assert not saved["error"], saved
    assert len(cards) == 1


def test_save_as_card_persistence_keeps_only_complete_visible_paths(workflow):
    from agent.runtime.approval_inbox import safe_approval_request

    _, _, _, cards, _, open_panel, _ = workflow
    assert not open_panel()["error"]
    card = cards[0]
    clean = safe_approval_request(card)
    assert clean["arguments"]["save_as_intent"] == card["arguments"]["save_as_intent"]
    assert clean["approval_boundary"] == card["approval_boundary"]
    assert clean["choices"] == ["once", "deny"]
    card["arguments"]["save_as_intent"] = {"source": "/some/file"}
    scrubbed = safe_approval_request(card)
    assert scrubbed["arguments"]["save_as_intent"] == {}
    assert scrubbed["choices"] == ["deny"]


def test_save_as_intent_does_not_wrap_an_unrelated_command(workflow, registry):
    _, target, _, cards, _, _, _ = workflow
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    result = cu.run(registry.execute("computer_act", {
        "snapshot_id": state, "opens_dialog": True, "save_as_intent": str(target),
        "actions": [{"type": "wait", "duration_ms": 20}],
    }))
    assert result["code"] == "invalid_arguments"
    assert cards == []


@pytest.mark.parametrize("cutoff", ["focus_switch", "second_panel", "close_panel", "handoff"])
def test_save_as_intent_does_not_survive_panel_identity_changes(workflow, backend, registry, monkeypatch, cutoff):
    _, target, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    bind_panel()
    if cutoff == "focus_switch":
        result = cu.run(registry.execute("computer_focus", {"app_ref": "app-1", "window_ref": "other-ref"}))
        assert not result["error"]
    elif cutoff == "second_panel":
        with monkeypatch.context() as another:
            app_list = backend.apps

            async def two_panels():
                catalog = await app_list()
                app = dict(catalog.apps[0])
                app["windows"] = [*app["windows"], {
                    **app["windows"][0], "window_ref": "another", "window_identity_ref": "another-panel",
                }]
                return cu.ComputerAppCatalog(catalog.generation, (app,))

            another.setattr(backend, "apps", two_panels)
            assert not cu.run(registry.execute("computer_apps", {}))["error"]
    elif cutoff == "close_panel":
        with monkeypatch.context() as another:
            app_list = backend.apps

            async def panel_gone():
                catalog = await app_list()
                app = dict(catalog.apps[0])
                app["windows"] = app["windows"][1:]
                return cu.ComputerAppCatalog(catalog.generation, (app,), ("panel",))

            another.setattr(backend, "apps", panel_gone)
            assert not cu.run(registry.execute("computer_apps", {}))["error"]
    else:
        assert not cu.run(registry.execute("computer_handoff", {}))["error"]
        assert not cu.run(registry.execute("computer_resume", {"app_ref": "app-1", "window_ref": "window-1"}))["error"]
    state = bind_panel()
    assert not act(state, {"type": "type", "element_ref": "snapshot-1:name", "text": target.name})["error"]
    assert len(cards) == (1 if cutoff == "focus_switch" else 2)


def test_save_as_intent_does_not_authorize_cloud_save(workflow, backend, registry):
    _, _, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    bind_panel()
    backend.snapshot_ax_tree_override["children"].append({
        "role": "AXButton", "label": "保存至云文档", "element_ref": "snapshot-1:cloud",
    })
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    assert not act(state, {"type": "click", "element_ref": "snapshot-1:cloud"})["error"]
    assert len(cards) == 2 and cards[-1]["choices"] == ["once", "deny"]


def test_save_as_intent_rejects_nonlocal_directory_before_approval(workflow, monkeypatch):
    from agent.runtime import computer_save_as_intent

    _, _, _, cards, _, open_panel, _ = workflow
    monkeypatch.setattr(computer_save_as_intent, "_local_directory", lambda _: False)
    assert open_panel()["code"] == "save_destination_unverified"
    assert cards == []


@pytest.mark.parametrize("fault", ["native_failure", "unguarded_return", "unguarded_click", "covered_commit"])
def test_save_as_stops_after_failure_or_unverified_submit(workflow, backend, monkeypatch, fault):
    _, target, _, cards, act, open_panel, bind_panel = workflow
    assert not open_panel()["error"]
    state = bind_panel()
    edit = {"type": "type", "element_ref": "snapshot-1:name", "text": target.name}
    if fault in {"native_failure", "covered_commit"}:
        native_act = backend.act

        async def fail_action(*args, **kwargs):
            if fault == "covered_commit":
                await native_act(*args, **kwargs)
                raise cu.ComputerSessionError("unknown_outcome")
            raise cu.ComputerSessionError("stale_snapshot")

        with monkeypatch.context() as boundary:
            boundary.setattr(backend, "act", fail_action)
            if fault == "covered_commit":
                result = act(state, {"type": "click", "element_ref": "snapshot-1:save", "save_new_copy_to": str(target)})
            else:
                result = act(state, edit)
        assert result["code"] == ("unknown_outcome" if fault == "covered_commit" else "stale_snapshot")
    else:
        action = (
            {"type": "keypress", "key": "return"} if fault == "unguarded_return"
            else {"type": "click", "element_ref": "snapshot-1:save"}
        )
        result = act(state, action)
        assert result["code"] == "save_destination_unverified"
    assert len(cards) == 1
    state = bind_panel()
    assert not act(state, edit)["error"]
    assert len(cards) == (1 if fault == "native_failure" else 2)


@pytest.mark.parametrize(("case", "covered"), [
    ("subtree", True), ("localized", True), ("ancestor", True), ("sibling", True),
    ("file", False), ("missing", False), ("no_evidence", False), ("legacy_subtree", False),
    ("unchanged", True),
])
def test_bound_save_row_uses_its_own_local_url(
    workflow, registry, backend, observe_native_subtree, monkeypatch, case, covered,
):
    _, destination, _, cards, act, open_panel, bind_panel = workflow
    parent = destination.parent
    current = parent / "current"
    current.mkdir()
    folder = parent if case == "ancestor" else parent / "neighbor"
    if folder != parent and case != "missing":
        if case == "file":
            folder.touch()
        else:
            folder.mkdir()
    # A same-named folder in the current directory must not mask a file or stale row URL.
    label = "用户" if case == "localized" else "row label"
    (current / label).mkdir()
    assert not open_panel()["error"]
    row = {"role": "AXGroup", "element_ref": "row", "enabled": True, "actions": ["AXOpen"],
           "children": [{"role": "AXTextField", "value": label}]}
    if case != "no_evidence":
        row.update(local_path=str(folder), local_kind="file" if case == "file" else "directory")
    browser = {"role": "AXBrowser", "element_ref": "browser", "children": [
        {"role": "AXList", "element_ref": "left-column", "children": [row]},
        {"role": "AXList", "element_ref": "right-column", "children": []},
    ]}
    state = bind_panel(directory=current, children=(browser,))
    tree = backend.snapshot_ax_tree_override
    if case != "legacy_subtree":
        tree["observation_capabilities"].append("save_row_path_v1")
    state = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    if case in {"subtree", "ancestor", "sibling", "no_evidence", "legacy_subtree", "unchanged"}:
        state = observe_native_subtree(state, browser)

    native_act = backend.act
    async def acknowledge(*args, **kwargs):
        await native_act(*args, **kwargs)
        if case != "unchanged":
            tree["standard_save_panel"]["directory"] = str(folder)
        return cu.ComputerActionResult(result={"outcomes": [{
            "index": 0, "ok": True, "effect_verification": "unverified", "observation_required": True,
        }], "last_acknowledged_action": 0})

    backend.plan_action_classes = ("open",)
    monkeypatch.setattr(backend, "act", acknowledge)
    outcome = act(state, {"type": "double_click", "element_ref": "row"}, interaction_mode="background")
    assert not outcome["error"], outcome
    receipt = outcome["computer_receipt"]
    assert receipt["mode"] == "background"
    assert len(cards) == (1 if covered else 2)
    if covered:
        assert receipt["navigation_verification"] == ("unverified" if case == "unchanged" else "verified")
    else:
        assert cards[-1]["choices"] == ["once", "deny"]


@pytest.mark.parametrize(("operation", "covered"), [
    ("folder", True), ("filename", True), ("save", True), ("cancel", True),
    ("keyword_element", False), ("foreign_parent", False), ("missing_title", False),
    ("foreground", False), ("synthetic", False), ("unreferenced_return", False),
])
def test_native_save_sheet_approval_only_covers_its_owned_background_controls(
    workflow, backend, registry, operation, covered,
):
    _, target, _, cards, act, _, bind_panel = workflow
    backend.catalog_bundle_id = "com.apple.TextEdit"
    cu.focus(registry)
    before = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    opening = act(before, {"type": "click", "element_ref": "snapshot-1:open"},
                  opens_dialog=True, save_as_intent=str(target))
    assert not opening["error"], opening
    assert len(cards) == 1 and cards[0]["kind"] == "computer_foreground_takeover"
    folder = target.parent / "child"
    folder.mkdir()
    row = {"role": "AXGroup", "element_ref": "folder", "enabled": True, "actions": ["AXOpen"],
           "local_kind": "directory", "local_path": str(folder), "children": [
               {"role": "AXTextField", "value": folder.name},
           ]}
    browser = {"role": "AXBrowser", "children": [{"role": "AXList", "children": [row]}]}
    cancel = {"role": "AXButton", "title": "取消", "element_ref": "cancel", "actions": ["AXPress"]}
    panel = bind_panel(title="" if operation == "missing_title" else "保存",
                       native_sheet_parent="other" if operation == "foreign_parent" else "source",
                       children=(browser, cancel))
    tree = backend.snapshot_ax_tree_override
    action = {"type": "type", "text": target.name, "element_ref": "snapshot-1:name", "replace": True}
    backend.plan_action_classes = ("text",)
    if operation == "folder":
        action = {"type": "double_click", "element_ref": "folder"}
        backend.plan_action_classes = ("open",)
    elif operation in {"save", "cancel", "unreferenced_return"}:
        action = ({"type": "click", "element_ref": "snapshot-1:save", "save_new_copy_to": str(target)}
                  if operation == "save" else {"type": "click", "element_ref": "cancel"})
        if operation == "unreferenced_return":
            action = {"type": "keypress", "key": "return", "save_new_copy_to": str(target)}
        backend.plan_action_classes = ("press",)
    elif operation == "keyword_element":
        tree["children"][0]["help"] = "Export"
        panel = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    elif operation == "synthetic":
        backend.plan_pid_action_classes = ("text",)
    result = act(panel, action, interaction_mode="foreground_takeover" if operation == "foreground" else "background")
    assert not result["error"], result
    assert len(cards) == (1 if covered else 2), (operation, cards)
    if not covered:
        assert cards[-1]["choices"] == ["once", "deny"]


@pytest.mark.parametrize(("window_ref", "title", "role", "matches"), [
    ("sheet-ref", "保存", "AXSheet", True), ("", "保存", "AXSheet", False),
    (" ", "保存", "AXSheet", False), ("sheet-ref", "", "AXSheet", False),
    ("sheet-ref", "保存", "AXDialog", False),
])
def test_only_the_bound_native_sheet_role_can_explain_incomplete_metadata(window_ref, title, role, matches):
    from agent.runtime.tools import computer

    context = {"window_ref": window_ref, "window_title": title, "window_role": role,
               "parent_window_identity_ref": "source"}
    assert computer._attached_save_panel_identity(context, "source") is matches


def test_observed_save_as_shortcut_commits_only_the_new_sheet_attached_to_its_document(
    workflow, backend, registry, monkeypatch,
):
    _, target, _, cards, act, _, bind_panel = workflow
    backend.catalog_bundle_id = "com.apple.TextEdit"
    cu.focus(registry)
    tree = backend.snapshot_ax_tree_override
    tree["observation_capabilities"].append("menu_key_equivalent_v1")
    tree["children"][0].update(title="保存为…", enabled=False,
                               key_equivalent={"key": "s", "modifiers": ["command", "shift", "option"]})
    doc = snapshot(cu.run(registry.execute("computer_snapshot", {})))
    native = backend.act

    async def deliver(window, snapshot_id, actions, **kwargs):
        result = await native(window, snapshot_id, actions, **kwargs)
        if actions[0].key != "s":
            return result
        bind_panel(observe=False, title="保存", native_sheet_parent="source")
        return cu.ComputerActionResult(result={"last_acknowledged_action": 0, "outcomes": [{
            "index": 0, "ok": True, "effect_verification": "unverified", "observation_required": True,
            "key_transition": "attached_sheet",
        }]})

    monkeypatch.setattr(backend, "act", deliver)
    opened = act(doc, {"type": "keypress", "key": "s", "modifiers": ["option", "shift", "command"]},
                 opens_dialog=True, save_as_intent=str(target))
    assert opened.get("committed_no_replay") is True, opened
    assert opened["computer_receipt"]["dispatch_state"] == "acknowledged"
    transition = opened["details"]["window_transition"]
    assert transition["status"] == "new_window_observed" and transition["observation_reason"] == "attached_sheet"
    view = transition["next_observation"]
    sheet = snapshot(cu.run(registry.execute(view["tool"], view["arguments"])))
    backend.plan_action_classes = ("text",)
    edited = act(sheet, {"type": "type", "element_ref": "snapshot-1:name", "text": target.name, "replace": True})
    assert not edited["error"], edited
    assert len(cards) == 1
