@testable import AstraMacComputerHelperCore
import Foundation
import ApplicationServices
import Testing

private func directSaveBrowserItem(_ url: URL) -> SaveBrowserItem {
    SaveBrowserItem(original: url, resolved: url)
}

@Test func standardSavePanelFirstStartupFolderAndLocalizedBrowserRow() {
    let users = URL(fileURLWithPath: "/Users", isDirectory: true)
    let parent = users.appendingPathComponent("fixture", isDirectory: true)
    let desktop = parent.appendingPathComponent("Desktop", isDirectory: true)
    func item(_ url: URL, _ label: String) -> SaveBrowserSelection {
        .directory(SaveBrowserItem(original: url, resolved: url, rowDisplayName: label))
    }
    func prove(_ branch: [SaveBrowserSelection], _ popup: String) -> String? {
        provenSaveBrowserDirectory(branch + [.empty], popupLabel: popup, displayName: { $0.lastPathComponent })
    }
    #expect(prove([item(users, "用户")], "Users") == users.path)
    #expect(prove([item(users, "用户")], "用户") == users.path)
    #expect(prove([item(parent, "fixture"), item(desktop, "桌面")], "桌面") == desktop.path)
    #expect(prove([item(parent, "fixture"), item(desktop, "桌面")], "下载") == nil)
    let other = URL(fileURLWithPath: "/Volumes/Other/First", isDirectory: true)
    #expect(prove([item(other, "First")], "First") == nil)
}

@Test func standardSavePanelNamesExactFieldsAndTreatsFolderLabelsAsUnverified() {
    let fname = StandardSavePanelField(identifier: "saveAsNameTextField", role: "AXTextField", reference: "filename",
        value: "local-note.docx", directoryPath: nil)
    let location = StandardSavePanelField(identifier: "where popup", role: "AXPopUpButton", reference: "where",
        value: "reports", directoryPath: nil)
    let unrelated = StandardSavePanelField(identifier: "other", role: "AXTextField", reference: "other",
        value: "/other/reports", directoryPath: nil)
    guard case let .object(result) = standardSavePanelFields([fname,location,unrelated], complete: true) else {
        Issue.record("missing evidence"); return
    }
    #expect(result["filename"] == .string("local-note.docx"))
    #expect(result["filename_element_ref"] == .string("filename"))
    #expect(result["directory_status"] == .string("display_name_only"))
    #expect(result["directory_display_name"] == .string("reports"))
    #expect(result["directory"] == nil)
}

@Test func standardSavePanelRequiresUniqueUntruncatedControlsAndPlainNames() {
    let fname = StandardSavePanelField(identifier: "saveAsNameTextField", role: "AXTextField", reference: "field",
        value: "new.docx", directoryPath: nil)
    let fake = StandardSavePanelField(identifier: "saveAsNameTextField", role: "AXTextArea", reference: "wrong",
        value: "other.docx", directoryPath: nil)
    for (fields,complete) in [([fname,fname],true),([fake],true),([fname],false)] {
        guard case let .object(result) = standardSavePanelFields(fields, complete: complete) else {
            Issue.record("missing evidence"); return
        }
        #expect(result["filename_status"] == .string("unverified") && result["filename"] == nil)
    }
    #expect(savePanelLeafName("../another.docx") == nil)
    #expect(savePanelLeafName("unsafe\u{0000}file") == nil)
}

@Test func standardSavePanelFolderEvidenceRequiresExplicitFileURLForLocalDirectory() throws {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: dir) }
    let file = dir.appendingPathComponent("data.txt")
    try Data().write(to: file)
    let resolved = try #require(realpath(dir.path, nil))
    defer { free(resolved) }
    let actual = String(cString: resolved)
    #expect(savePanelLocalDirectory(dir as NSURL) == actual)
    #expect(savePanelLocalDirectory(dir.absoluteString as NSString) == actual)
    #expect(savePanelLocalDirectory(file as NSURL) == nil)
    #expect(savePanelLocalDirectory(dir.lastPathComponent as NSString) == nil)
    #expect(savePanelLocalDirectory("file://other-host/Directory" as NSString) == nil)
}

@Test func savePanelBrowserSelectionUsesTheActualSelectedFolderAndItsContentsColumn() {
    let base = URL(fileURLWithPath: "/fixture"), parent = base.appendingPathComponent("A"), folder = parent.appendingPathComponent("reports")
    let selected = [SaveBrowserSelection.selectedVirtualItem, .directory(directSaveBrowserItem(parent)), .directory(directSaveBrowserItem(folder))]
    #expect(provenSaveBrowserDirectory(selected + [.empty], popupLabel: "reports") == folder.path)
    #expect(provenSaveBrowserDirectory(selected + [.file(directSaveBrowserItem(folder.appendingPathComponent("existing.docx")))], popupLabel: "reports") == folder.path)
    #expect(provenSaveBrowserDirectory([.directory(directSaveBrowserItem(base.appendingPathComponent("B"))),.directory(directSaveBrowserItem(folder)),.empty], popupLabel: "reports") == nil)
    #expect(provenSaveBrowserDirectory(selected + [.empty], popupLabel: "other") == nil)
    #expect(provenSaveBrowserDirectory([.file(directSaveBrowserItem(folder.appendingPathComponent("existing.docx"))),.empty], popupLabel: "reports") == nil)
    #expect(provenSaveBrowserDirectory(selected + [.selectedVirtualItem], popupLabel: "reports") == nil)
}

@Test(arguments: ["alias", "canonical", "disconnected", "alias_label_and_selected_file"])
func saveBrowserProvesTheObservedPathBeforeReturningTheResolvedDirectory(scenario: String) {
    let root = URL(fileURLWithPath: "/")
    let temporary = URL(fileURLWithPath: "/private/tmp")
    let child = URL(fileURLWithPath: "/private/tmp/x")
    let alias = SaveBrowserItem(original: URL(fileURLWithPath: "/tmp"), resolved: temporary)
    switch scenario {
    case "alias":
        #expect(provenSaveBrowserDirectory([.directory(directSaveBrowserItem(root)), .directory(alias), .empty],
                                           popupLabel: "tmp") == "/private/tmp")
    case "canonical":
        #expect(provenSaveBrowserDirectory([.directory(directSaveBrowserItem(temporary)),
                                           .directory(directSaveBrowserItem(child)), .empty],
                                           popupLabel: "x") == "/private/tmp/x")
    case "disconnected":
        let disconnected = SaveBrowserItem(original: URL(fileURLWithPath: "/elsewhere/x"), resolved: child)
        #expect(provenSaveBrowserDirectory([.directory(directSaveBrowserItem(temporary)),
                                           .directory(disconnected), .empty], popupLabel: "x") == nil)
    default:
        let chosen = SaveBrowserItem(original: URL(fileURLWithPath: "/chosen"), resolved: temporary)
        let file = SaveBrowserItem(original: URL(fileURLWithPath: "/chosen/copy.docx"),
                                   resolved: URL(fileURLWithPath: "/private/tmp/copy.docx"))
        #expect(provenSaveBrowserDirectory([.directory(directSaveBrowserItem(root)), .directory(chosen), .file(file)],
                                           popupLabel: "chosen") == "/private/tmp")
    }
}

@Test func newSavePanelCopyChecksTheRealDirectoryNameAndFilesystemImmediatelyBeforeSave() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let a = root.appendingPathComponent("A/reports"), b = root.appendingPathComponent("B/reports")
    try FileManager.default.createDirectory(at: a, withIntermediateDirectories: true)
    try FileManager.default.createDirectory(at: b, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    let copy = b.appendingPathComponent("Handover-B-verified.docx"), name = copy.lastPathComponent
    try proveNewSavePanelDestination(requested: copy.path, filename: name, directory: b.path)
    #expect(throws: ActionExecutionError.saveDestinationMismatch) { try proveNewSavePanelDestination(requested: copy.path, filename: name, directory: a.path) }
    #expect(throws: ActionExecutionError.saveDestinationMismatch) { try proveNewSavePanelDestination(requested: copy.path, filename: "source.docx", directory: b.path) }
    #expect(throws: ActionExecutionError.saveDestinationUnverified) { try proveNewSavePanelDestination(requested: copy.path, filename: name, directory: nil) }
    try Data("concurrent file".utf8).write(to: copy)
    #expect(throws: ActionExecutionError.saveDestinationExists) { try proveNewSavePanelDestination(requested: copy.path, filename: name, directory: b.path) }
    #expect(try Data(contentsOf: copy) == Data("concurrent file".utf8))
    try FileManager.default.removeItem(at: copy)
    try FileManager.default.createSymbolicLink(at: copy, withDestinationURL: root.appendingPathComponent("absent"))
    #expect(throws: ActionExecutionError.saveDestinationExists) { try proveNewSavePanelDestination(requested: copy.path, filename: name, directory: b.path) }
}

@Test func standardSavePanelProvesDarwinTemporaryDirectoryAliasesWithoutFollowingTheLeaf() throws {
    let folder = "/private/tmp/" + UUID().uuidString
    let alias = String(folder.dropFirst("/private".count))
    let folderURL = URL(fileURLWithPath: folder, isDirectory: true)
    try FileManager.default.createDirectory(at: folderURL, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: folderURL) }
    let parent = URL(fileURLWithPath: "/private/tmp", isDirectory: true)
    let columns: [SaveBrowserSelection] = [.directory(directSaveBrowserItem(parent)), .directory(directSaveBrowserItem(folderURL))]
    #expect(provenSaveBrowserDirectory(columns + [.empty], popupLabel: folderURL.lastPathComponent) == folder)
    #expect(provenSaveBrowserDirectory(columns + [.file(directSaveBrowserItem(folderURL.appendingPathComponent("existing.docx")))],
                                      popupLabel: folderURL.lastPathComponent) == folder)
    let name = "copy.docx"
    #expect(savePanelLocalDirectory(URL(fileURLWithPath: alias) as NSURL) == folder)
    try proveNewSavePanelDestination(requested: alias + "/" + name, filename: name, directory: folder)
    try proveNewSavePanelDestination(requested: folder + "/" + name, filename: name, directory: alias)
    try FileManager.default.createSymbolicLink(at: folderURL.appendingPathComponent(name),
        withDestinationURL: folderURL.appendingPathComponent("missing.docx"))
    #expect(throws: ActionExecutionError.saveDestinationExists) {
        try proveNewSavePanelDestination(requested: alias + "/" + name, filename: name, directory: folder)
    }
}

@Test func newSavePanelCopyWireAndPlanDigestBindTheRequestedDestination() throws {
    func click(_ path: String) throws -> NativeAction {
        try NativeAction.parse(.object(["type": .string("click"), "element_ref": .string("ok"), "save_new_copy_to": .string(path)]))
    }
    let first = try click("/test/A.docx"), second = try click("/test/B.docx")
    #expect(first.saveNewCopyTo == "/test/A.docx" && InputDispatcher.digest([first]) != InputDispatcher.digest([second]))
    #expect(InputDispatcher.digest([first]) != InputDispatcher.digest([.click(elementRef:"ok")]))
    #expect(throws: ActionExecutionError.invalidAction) { try click("relative.docx") }
    #expect(throws: ActionExecutionError.invalidAction) { try click("/test/../replace.docx") }
    #expect(throws: ActionExecutionError.invalidAction) {
        try NativeAction.parse(.object(["type":.string("keypress"),"key":.string("a"),"save_new_copy_to":.string("/test/a.docx")]))
    }
    #expect(throws: ActionExecutionError.invalidAction) {
        try NativeAction.parse(.object(["type":.string("click"),"x":.number(40),"y":.number(1),"save_new_copy_to":.string("/test/a.docx")]))
    }
    let keyboard = try NativeAction.parse(.object(["type":.string("keypress"),"key":.string("return"),"save_new_copy_to":.string("/test/a.docx")]))
    #expect(keyboard.saveNewCopyTo == "/test/a.docx")
}

@Test func savePanelGuardRefusesStaleCommitIdentityOrAChildSheetBeforeAnyMutation() throws {
    let yes = AXUIElementCreateApplication(10), name = AXUIElementCreateApplication(11), other = AXUIElementCreateApplication(12)
    let parent = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: parent, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: parent) }
    let fields = [
        StandardSavePanelField(identifier: "saveAsNameTextField", role: "AXTextField", reference: "name", value: "new.docx", directoryPath: nil),
        StandardSavePanelField(identifier: "where popup", role: "AXPopUpButton", reference: "where", value: nil, directoryPath: parent.path),
        StandardSavePanelField(identifier: "OKButton", role: "AXButton", reference: "ok", value: nil, directoryPath: nil),
    ]
    let panel = LiveSavePanel(fields: fields, commitButton: yes, defaultButton: yes, filenameField: name)
    let path = parent.appendingPathComponent("new.docx").path
    let click = try NativeAction.parse(.object(["type":.string("click"),"element_ref":.string("ok"),"save_new_copy_to":.string(path)]))
    let enter = try NativeAction.parse(.object(["type":.string("keypress"),"key":.string("return"),"save_new_copy_to":.string(path)]))
    try checkStandardSaveCommit(panel, action: click, clicked: yes, exactFocusedPanel: true, focusedControl: nil, enabled: { _ in true }, readFilename: { _ in "new.docx" })
    try checkStandardSaveCommit(panel, action: enter, clicked: nil, exactFocusedPanel: true, focusedControl: name, enabled: { _ in true }, readFilename: { _ in "new.docx" })
    #expect(throws: ActionExecutionError.saveDestinationMismatch) {
        try checkStandardSaveCommit(panel, action: click, clicked: yes, exactFocusedPanel: true, focusedControl: nil,
                                    enabled: { _ in true }, readFilename: { _ in "changed.docx" })
    }
    for (action,clicked,focused,panelFocused) in [(click,other,nil as AXUIElement?,true),(click,yes,nil,false),(enter,nil,other,true)] {
        #expect(throws: ActionExecutionError.saveDestinationUnverified) {
            try checkStandardSaveCommit(panel, action: action, clicked: clicked, exactFocusedPanel: panelFocused,
                                        focusedControl: focused, enabled: { _ in true })
        }
    }
    #expect(!FileManager.default.fileExists(atPath:path))
}

@Test func savePanelNewCopyChecksAgainImmediatelyBeforeAXPress() throws {
    let button = AXUIElementCreateApplication(11)
    let element = ActionElement(element: button, identityToken: "test-button",
        bounds: CGRect(x: 1, y: 1, width: 20, height: 10), roleResult: .init(value:"AXButton",status:.complete),
        subroleResult: .init(value:nil,status:.complete), enabled: true, actionNames: .complete(["AXPress"]))
    let source = try NativeAction.parse(.object(["type":.string("click"),"element_ref":.string("button"),
        "save_new_copy_to":.string("/local/output.docx")]))
    var checks = 0, presses = 0
    let performer = SystemActionPerformer(state: {
        ActionTargetState(pid:11, windowID:20, bounds:CGRect(x:0,y:0,width:100,height:100), axIdentity:33)
    }, lookup: { _, _ in element }, savePanelGuard: { _ in
        checks += 1
        if checks > 1 { throw ActionExecutionError.saveDestinationMismatch }
    }, performAXAction: { _,_ in presses += 1; return .success })
    try performer.validateSaveDestination(source)
    let resolved = ResolvedAction(source: source, method:.accessibilityPress, screenPoint:nil,
        endScreenPoint:nil, element: button, verifiedElement: element)
    do {
        _ = try performer.perform(resolved)
        Issue.record("the destination changed after approval")
    } catch let failure as ActionPerformFailure {
        #expect(failure.error == .saveDestinationMismatch && !failure.inputStarted)
    }
    #expect(checks == 2 && presses == 0)
}

@Test func hiddenSaveExtensionRequiresVisibleFullNameAndNeverGuessesFormat() throws {
    let parent = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: parent, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: parent) }
    let path = parent.appendingPathComponent("draft.v2.docx").path
    for shown in ["draft.v2", "draft.v2.docx"] {
        #expect(throws: ActionExecutionError.saveExtensionUnverified) {
            try proveNewSavePanelDestination(requested: path, filename: shown, directory: parent.path, extensionVisibility: "hidden")
        }
    }
    #expect(throws: ActionExecutionError.saveExtensionUnverified) {
        try proveNewSavePanelDestination(requested: path, filename: "draft.v2", directory: parent.path)
    }
    try proveNewSavePanelDestination(requested: path, filename: "draft.v2.docx", directory: parent.path, extensionVisibility: "shown")
    let option = StandardSavePanelField(identifier: "hideExtension", role: "AXCheckBox", reference: "toggle",
                                        value: "hidden", directoryPath: nil)
    guard case let .object(panel) = standardSavePanelFields([option], complete: true) else {
        Issue.record("missing standard-panel evidence"); return
    }
    #expect(panel["filename_extension_visibility"] == .string("hidden"))
    #expect(panel["hide_extension_element_ref"] == .string("toggle"))
}

@Test func guardedSaveEnterIsCanonicalBeforeNativeShapeAndDigestChecks() throws {
    func key(_ name: String) throws -> NativeAction {
        try NativeAction.parse(.object(["type": .string("keypress"), "key": .string(name),
                                       "save_new_copy_to": .string("/tmp/Copy.docx")]))
    }
    let enter = try key("enter"), canonical = try key("return")
    #expect(enter.key == "return")
    #expect(InputDispatcher.digest([enter]) == InputDispatcher.digest([canonical]))
}

@Test func attachedSavePanelAcceptsOnlyItsOwnFocusedControl() {
    let panel = AXUIElementCreateApplication(10), document = AXUIElementCreateApplication(11)
    let filename = AXUIElementCreateApplication(12), other = AXUIElementCreateApplication(13)
    func focused(_ window: AXUIElement, _ field: AXUIElement?) -> Bool {
        standardSavePanelHasFocus(panel, focusedWindow: window, focusedControl: field, pid: 10,
            sheetRoot: { _,_ in document }, nearestWindowMatches: { f, p, _ in CFEqual(f, filename) && CFEqual(p, panel) })
    }
    #expect(focused(panel, filename))
    #expect(focused(document, filename))
    #expect(!focused(document, nil))
    #expect(!focused(document, other))
    #expect(!focused(other, filename))
}
@Test func standardSavePanelOverwriteObservationCapabilityIsNegotiated() throws {
    let tree = AXSerializer.serialize(AXNode(role: "AXSheet", bounds: .zero), snapshotID: "overwrite")
    guard case let .object(result) = snapshotAXTreeJSON(tree, subtree: false),
          case let .array(features)? = result["observation_capabilities"] else {
        Issue.record("Missing AX observation capabilities")
        return
    }
    #expect(features.contains(.string("save_panel_overwrite_v1")))
    #expect(result["save_panel_overwrite"] == nil)
}

@Test func standardSavePanelOverwriteBindsOnlyTheUniqueButtonInAnAttachedConfirmation() {
    let app = AXUIElementCreateApplication(10001), panel = AXUIElementCreateApplication(10002)
    let alert = AXUIElementCreateApplication(10003), replace = AXUIElementCreateApplication(10004)
    let cancel = AXUIElementCreateApplication(10005)
    for windowRole in ["AXWindow", "AXSheet"] {
        for label in ["替换", "Replace"] {
            let tree = AXSerializer.serialize(AXNode(role: "AXButton", title: label, bounds: .zero,
                                                     sourceElement: replace), snapshotID: "overwrite")
            func observe(attached: Bool = true, duplicate: Bool = false, defaultButton: AXUIElement? = replace) -> JSONValue? {
                savePanelOverwriteObservation(tree: tree, pid: 10001, budget: AXObservationBudget(duration: 1)) { node, key in
                    switch key {
                    case "AXIdentifier": return (.success, (CFEqual(node, panel) ? "save-panel" : "") as CFString)
                    case "AXRole":
                        let role = CFEqual(node, app) ? "AXApplication" : CFEqual(node, panel) ? windowRole
                            : CFEqual(node, alert) ? "AXSheet" : "AXButton"
                        return (.success, role as CFString)
                    case "AXSubrole": return (.success, "AXDialog" as CFString)
                    case "AXParent":
                        if CFEqual(node, replace) || CFEqual(node, cancel) { return (.success, alert) }
                        if CFEqual(node, alert) { return (.success, attached ? panel : app) }
                        return (.noValue, nil)
                    case "AXChildren":
                        return (.success, (CFEqual(node, alert) ? [cancel, replace] : []) as CFArray)
                    case "AXTitle": return (.success, (CFEqual(node, replace) || duplicate ? label : "取消") as CFString)
                    case "AXDefaultButton": return defaultButton.map { (.success, $0) } ?? (.noValue, nil)
                    default: return (.attributeUnsupported, nil)
                    }
                }
            }
            let ref = JSONValue.string(tree.root.elementRef.wireValue)
            #expect(observe() == .object(["replace_ref": ref, "default_is_replace": .bool(true)]))
            #expect(observe(defaultButton: cancel) == .object(["replace_ref": ref, "default_is_replace": .bool(false)]))
            #expect(observe(defaultButton: nil) == .object(["replace_ref": ref, "default_is_replace": .bool(false)]))
            #expect(observe(attached: false) == nil)
            #expect(observe(duplicate: true) == nil)
        }
    }
}

@Test(arguments: ["exact", "wrongParent", "differentPID", "ordinarySheet", "ambiguousSurface", "duplicateButton", "unknownDocument"])
func nestedOverwriteBindingRequiresTheExactCoveredSystemPanel(_ scenario: String) {
    let doc = AXUIElementCreateApplication(101), panel = AXUIElementCreateApplication(102)
    let sheet = AXUIElementCreateApplication(103), button = AXUIElementCreateApplication(104), second = AXUIElementCreateApplication(105)
    let matched = nestedOverwritePanel(for: sheet, pid: 101, documents: scenario == "unknownDocument" ? [] : [doc], read: { n, key in
        switch key {
        case "AXRole":
            let role = n == doc ? "AXWindow" : (n == panel || n == sheet ? "AXSheet" : "AXButton")
            return (.success, role as CFString)
        case "AXParent":
            if n == sheet { return (.success, scenario == "wrongParent" ? doc : panel) }
            if n == panel { return (.success, doc) }
            return (.noValue, nil)
        case "AXIdentifier": return n == panel ? (.success, "save-panel" as CFString) : (.noValue, nil)
        case "AXChildren":
            let children = n == sheet ? (scenario == "duplicateButton" ? [button, second] : [button]) : []
            return (.success, children as CFArray)
        case "AXTitle": return (.success, (scenario == "ordinarySheet" ? "创建" : "替换") as CFString)
        default: return (.attributeUnsupported, nil)
        }
    }, owner: { $0 == sheet && scenario == "differentPID" ? 201 : 101 },
       exactSurface: { element, _, _ in scenario != "ambiguousSurface" || element != sheet })
    #expect(matched == (scenario == "exact" ? panel : nil))
}
