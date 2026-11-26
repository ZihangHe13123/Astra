@testable import AstraMacComputerHelperCore
import ApplicationServices
import Foundation
import Testing

private func node(_ index: Int, _ role: String, title: String? = nil, value: String? = nil,
                  children: [SerializedAXNode] = []) -> SerializedAXNode {
    SerializedAXNode(index: index, role: role, subrole: role == "AXWindow" ? "AXDialog" : nil, label: nil,
        title: title, help: nil, value: value, enabled: true, focused: false, actions: [], bounds: .zero,
        elementRef: ElementReference(snapshotID: "snapshot", ordinal: index), children: children,
        sourceElement: AXUIElementCreateApplication(pid_t(10_000 + index)))
}

@Test func wpsPanelSnapshotUsesDistinctLabelledFieldsAndFailsClosedOnAmbiguity() throws {
    for lastLabel in ["替换为(I)", "查找内容(N)"] {
        let first = node(3, "AXTextField"), second = node(6, "AXTextField")
        let group = node(7, "AXGroup", children: [
            node(1, "AXStaticText", value: "查找内容(N)"), node(2, "AXPopUpButton", children: [first]),
            node(4, "AXStaticText", value: lastLabel), node(5, "AXPopUpButton", children: [second])
        ])
        let root = node(8, "AXWindow", title: "查找和替换", children: [group])
        let target = WindowTarget(appRef: "app", windowRef: "dialog", pid: 42, windowID: 77,
                                  bounds: .zero, title: "查找和替换", axElement: root.sourceElement)
        let tree = SerializedAXTree(root: root, nodeCount: 8, jsonByteCount: 1000)
        let snapshot = try #require(WPSPanelSnapshot.capture(tree: tree, target: target, frontmostPID: { 18 },
                                                             identifier: { _ in nil }, readValue: { _ in "" }))
        #expect(snapshot.boundField(reference: first.elementRef.wireValue) == (lastLabel == "替换为(I)" ? .find : nil))
        #expect(snapshot.boundField(reference: second.elementRef.wireValue) == (lastLabel == "替换为(I)" ? .replacement : nil))
        let changed = try #require(WPSPanelSnapshot.capture(tree: tree, target: target, frontmostPID: { 18 },
                                                            identifier: { _ in nil }, readValue: { _ in "new value" }))
        #expect(changed.boundField(reference: first.elementRef.wireValue) == nil)
    }
}

@Test func wpsWholeValueRecognizesEachSupportedPanelField() throws {
    let filename = node(1, "AXTextField")
    let save = node(2, "AXWindow", title: "Save As", children: [filename])
    let find = node(3, "AXTextField"), replacement = node(4, "AXTextField")
    let search = node(8, "AXWindow", title: "Find and Replace", children: [
        node(7, "AXGroup", children: [
            node(5, "AXPopUpButton", title: "Find what", children: [find]),
            node(6, "AXPopUpButton", title: "Replace with", children: [replacement]),
        ])
    ])
    for (root, fields) in [(save, [(filename, WPSPanelField.filename)]),
                           (search, [(find, .find), (replacement, .replacement)])] {
        let target = WindowTarget(appRef: "app", windowRef: "dialog", pid: 42, windowID: 77,
                                  bounds: .zero, title: root.title ?? "", axElement: root.sourceElement)
        let panel = try #require(WPSPanelSnapshot.capture(
            tree: SerializedAXTree(root: root, nodeCount: 8, jsonByteCount: 1000), target: target, frontmostPID: { 18 },
            identifier: { element in
                if CFEqual(element, save.sourceElement) { return "save-panel" }
                if CFEqual(element, filename.sourceElement) { return "saveAsNameTextField" }
                return nil
            }, readValue: { _ in "" }
        ))
        for (field, kind) in fields {
            let ref = field.elementRef.wireValue
            let action = try NativeAction.parse(.object(["type": .string("type"), "text": .string("new"),
                "replace": .bool(true), "element_ref": .string(ref)]))
            #expect(panel.handles(action))
            #expect(panel.boundField(reference: ref) == kind)
        }
    }
}

@Test func wpsPanelSamplesLiveForegroundAtRegistrationAndValidation() throws {
    let root = node(1, "AXWindow", title: "Save As")
    let tree = SerializedAXTree(root: root, nodeCount: 1, jsonByteCount: 32)
    let target = WindowTarget(appRef: "app", windowRef: "save", pid: 42, windowID: 77,
                              bounds: .zero, title: "Save As", axElement: root.sourceElement)
    var front: pid_t? = target.pid
    var observations: [pid_t?] = []
    let readFront = {
        observations.append(front)
        return front
    }
    func capture() -> WPSPanelSnapshot? {
        WPSPanelSnapshot.capture(tree: tree, target: target, frontmostPID: readFront,
                                 identifier: { _ in "save-panel" })
    }

    #expect(capture() == nil)
    front = 18
    let snapshot = try #require(capture())
    #expect(snapshot.originalFront == 18)
    try snapshot.validateFront()
    front = target.pid
    #expect(throws: ActionExecutionError.staleSnapshot) { try snapshot.validateFront() }
    front = 19
    #expect(throws: ActionExecutionError.staleSnapshot) { try snapshot.validateFront() }
    front = nil
    #expect(throws: ActionExecutionError.staleSnapshot) { try snapshot.validateFront() }
    #expect(observations == [42, 18, 18, 42, 19, nil])
}

@Test func wpsPanelRetainedControlCannotMoveOrBeReplacedAtItsOldPosition() {
    let group = AXUIElementCreateApplication(20), first = AXUIElementCreateApplication(21)
    let desired = AXUIElementCreateApplication(22), other = AXUIElementCreateApplication(23)
    let path = WPSPanelPath(edges: [.init(parent: group, index: 1, child: desired)])
    #expect(path.matches { _ in [first, desired] })
    #expect(!path.matches { _ in [desired, first] })
    #expect(!path.matches { _ in [first, other] })
    #expect(!path.matches { _ in [desired, desired] })
}

@Test func wpsPanelRegistryDoesNotEnableOtherApplicationsVersionsOrSyntheticDelivery() {
    let bytes = Data(#"{"schema_version":2,"applications":[{"bundle_id":"com.kingsoft.wpsoffice.mac","app_version":"12.1.26026","capabilities":[{"backend":"wps_panel_ax","enabled_actions":["text","press"]}]}]}"#.utf8)
    let registry = PIDInputCompatibilityRegistry(bytes: bytes)
    let wps = PIDTargetApplication(bundleIdentifier: "com.kingsoft.wpsoffice.mac", version: "12.1.26026")
    #expect(registry.allows(application: wps, backend: .axSelectedText, action: .text))
    #expect(registry.allows(application: wps, backend: .axPress, action: .press))
    #expect(!registry.allowsTextEntry(application: wps))
    for app in [PIDTargetApplication(bundleIdentifier: wps.bundleIdentifier, version: "12.1.26027"),
                PIDTargetApplication(bundleIdentifier: "com.apple.TextEdit", version: wps.version)] {
        #expect(!registry.allows(application: app, backend: .axSelectedText, action: .text))
    }
}

@Test func nativeFilenamePathRetainsTheUniqueRawChildIndexAcrossFilteredSnapshots() throws {
    let root = AXUIElementCreateApplication(91), group = AXUIElementCreateApplication(92)
    let omitted = AXUIElementCreateApplication(93), field = AXUIElementCreateApplication(94)
    let projected = WPSPanelPath(edges: [
        .init(parent: root, index: 0, child: group), .init(parent: group, index: 3, child: field)
    ])
    let raw: (AXUIElement) -> [AXUIElement]? = { CFEqual($0, root) ? [group] : [omitted, field] }
    let captured = try #require(projected.capturingNativeIndices(children: raw))
    #expect(captured.matches(children: raw))
    #expect(!captured.matches { CFEqual($0, root) ? [group] : [field, omitted] })
    #expect(projected.capturingNativeIndices { CFEqual($0, root) ? [group] : [field, field] } == nil)
    #expect(projected.capturingNativeIndices { CFEqual($0, root) ? [group] : [omitted] } == nil)
}

@Test func nativeMenuShortcutRetainsOnlyObservedKeysAndModifiers() throws {
    let item = AXUIElementCreateApplication(44)
    func shortcut(_ char: String?, code: Int? = nil, flags: Int?) -> MenuKeyEquivalent? {
        let attributes: [String: Any?] = ["AXMenuItemCmdChar": char, "AXMenuItemCmdVirtualKey": code,
                                          "AXMenuItemCmdModifiers": flags]
        return MenuKeyEquivalent.observe(item) { _, key in
            guard let attribute = attributes[key] ?? nil else { return (.noValue, nil) }
            return (.success, attribute as CFTypeRef)
        }
    }
    #expect(shortcut("S", flags: 3) == MenuKeyEquivalent(key: "s", modifiers: ["command", "shift", "option"]))
    #expect(shortcut(nil, code: 36, flags: 12) == MenuKeyEquivalent(key: "return", modifiers: ["control"]))
    #expect(shortcut("s", flags: nil) == nil)
    #expect(shortcut("", code: nil, flags: 0) == nil)
    #expect(shortcut("s", flags: 16) == nil)
}
