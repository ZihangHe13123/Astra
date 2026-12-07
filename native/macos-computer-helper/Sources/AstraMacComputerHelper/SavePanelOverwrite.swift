import ApplicationServices
import Foundation

/// Bind the destructive choice to its current snapshot reference. Labels in a
/// document, a menu, or an unrelated dialog do not establish a file overwrite.
func savePanelOverwriteObservation(
    tree: SerializedAXTree, pid: pid_t, budget: AXObservationBudget,
    read: (AXUIElement, String) -> (AXError, CFTypeRef?) = observationAXAttribute
) -> JSONValue? {
    func isReplace(_ title: String?) -> Bool { title == "替换" || title == "Replace" }
    var nodes = [tree.root], buttons: [SerializedAXNode] = []
    while let node = nodes.popLast() {
        if node.role == "AXMenuBar" { continue }
        if node.role == "AXButton", isReplace(node.title), node.sourceElement != nil { buttons.append(node) }
        nodes.append(contentsOf: node.children)
    }
    guard !buttons.isEmpty, budget.available else { return nil }
    let restore = budget.install()
    defer { restore() }

    func array(_ node: AXUIElement, _ attribute: String) -> [AXUIElement]? {
        overwriteElementArray(node, attribute, read: read)
    }
    func containingConfirmation(_ button: AXUIElement) -> AXUIElement? {
        var current = button, confirmation: AXUIElement?
        for _ in 0..<16 {
            guard budget.available else { return nil }
            let role = read(current, "AXRole").1 as? String
            if role == "AXWindow" || role == "AXSheet" {
                if isStandardSavePanelRoot(current, read: read) { return confirmation }
                if confirmation == nil { confirmation = current }
            }
            if role == "AXApplication" { break }
            guard let parent = decodeAXElement(read(current, "AXParent").1), !CFEqual(current, parent) else { break }
            current = parent
        }
        // Some apps expose attachment via AXSheets without putting the panel
        // in the sheet's AXParent chain. Only an exact element match is proof.
        guard let confirmation, let windows = array(AXUIElementCreateApplication(pid), "AXWindows") else { return nil }
        for window in windows {
            for panel in [window] + (array(window, "AXSheets") ?? []) {
                guard budget.available else { return nil }
                if isStandardSavePanelRoot(panel, read: read),
                   array(panel, "AXSheets")?.contains(where: { CFEqual($0, confirmation) }) == true {
                    return confirmation
                }
            }
        }
        return nil
    }
    var evidence: JSONValue?
    for node in buttons {
        guard let button = node.sourceElement, let confirmation = containingConfirmation(button),
              let unique = uniqueNativeOverwriteButton(in: confirmation, read: read), CFEqual(unique, button) else { continue }
        guard evidence == nil else { return nil }
        let (status, raw) = read(confirmation, "AXDefaultButton")
        let isDefault = status == .success && decodeAXElement(raw).map { CFEqual($0, button) } == true
        evidence = .object(["replace_ref": .string(node.elementRef.wireValue), "default_is_replace": .bool(isDefault)])
    }
    return evidence
}

private func overwriteElementArray(_ node: AXUIElement, _ key: String,
                                   read: (AXUIElement, String) -> (AXError, CFTypeRef?)) -> [AXUIElement]? {
    let (status, raw) = read(node, key)
    if status == .noValue || status == .attributeUnsupported { return [] }
    guard status == .success, let values = raw as? NSArray, values.count <= 192 else { return nil }
    let elements = values.compactMap { decodeAXElement($0 as CFTypeRef) }
    return elements.count == values.count ? elements : nil
}

func uniqueNativeOverwriteButton(in confirmation: AXUIElement,
                                 read: (AXUIElement, String) -> (AXError, CFTypeRef?) = observationAXAttribute) -> AXUIElement? {
    var pending = [confirmation], seen = Set<AXUIElement>(), result: AXUIElement?
    while let current = pending.popLast() {
        guard AXObservationBudget.current?.available != false, seen.count < 192, seen.insert(current).inserted,
              let role = read(current, kAXRoleAttribute).1 as? String,
              let children = overwriteElementArray(current, kAXChildrenAttribute, read: read) else { return nil }
        if role == kAXButtonRole, let title = read(current, kAXTitleAttribute).1 as? String,
           title == "替换" || title == "Replace" {
            guard result == nil else { return nil }
            result = current
        }
        pending.append(contentsOf: children)
    }
    return result
}

/// Only an exact native file-overwrite sheet may make its covered Save As sheet
/// addressable by identity while the latter cannot receive input.
func nestedOverwritePanel(
    for child: AXUIElement, pid: pid_t, documents: [AXUIElement],
    read: (AXUIElement, String) -> (AXError, CFTypeRef?) = observationAXAttribute,
    owner: (AXUIElement) -> pid_t? = observedAXPID,
    exactSurface: (AXUIElement, AXUIElement, pid_t) -> Bool = { exactSeparateSheetSurface($0, parent: $1, pid: $2) }
) -> AXUIElement? {
    guard owner(child) == pid, read(child, kAXRoleAttribute).1 as? String == kAXSheetRole,
          let panel = decodeAXElement(read(child, kAXParentAttribute).1), owner(panel) == pid,
          read(panel, kAXRoleAttribute).1 as? String == kAXSheetRole, isStandardSavePanelRoot(panel, read: read),
          let doc = decodeAXElement(read(panel, kAXParentAttribute).1), owner(doc) == pid,
          read(doc, kAXRoleAttribute).1 as? String == kAXWindowRole,
          documents.filter({ CFEqual($0, doc) }).count == 1,
          exactSurface(panel, doc, pid), exactSurface(child, panel, pid),
          uniqueNativeOverwriteButton(in: child, read: read) != nil else { return nil }
    return panel
}
