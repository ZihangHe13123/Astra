import ApplicationServices
import Foundation

func exactSeparateSheetSurface(_ element: AXUIElement, parent: AXUIElement, pid: pid_t) -> Bool {
    guard observedAXPID(element) == pid, observedAXPID(parent) == pid,
          observedAXParent(element).map({ CFEqual($0, parent) }) == true,
          AXNodeReader.stringAttribute(element, kAXRoleAttribute).value == kAXSheetRole,
          let sheetID = observedAXBackingWindowID(element), let parentID = observedAXBackingWindowID(parent),
          sheetID != parentID, let frame = AXNodeReader.frameAttribute(element),
          let rows = CGWindowListCopyWindowInfo(.optionIncludingWindow, sheetID) as? [[String: Any]],
          let windows = completeAXElementArray(AXUIElementCreateApplication(pid), attribute: kAXWindowsAttribute,
                                               maximum: maximumObservedWindows) else { return false }
    let surfaces = rows.filter {
        ($0[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == pid &&
        ($0[kCGWindowNumber as String] as? NSNumber)?.uint32Value == sheetID
    }
    guard surfaces.count == 1, let bounds = surfaces[0][kCGWindowBounds as String] as? NSDictionary,
          CGRect(dictionaryRepresentation: bounds as CFDictionary) == frame else { return false }
    var candidates = Set<AXUIElement>()
    // AXSheets can be empty even when AXChildren contains the attached sheet.
    // Count exact distinct elements, never use title or proximity as identity.
    for owner in Set(windows + [parent]) {
        let children = completeAXElementArray(owner, attribute: kAXChildrenAttribute, maximum: 192) ?? []
        let sheets = completeAXElementArray(owner, attribute: "AXSheets", maximum: maximumObservedWindows) ?? []
        for child in [owner] + sheets + children
            where observedAXBackingWindowID(child) == sheetID && observedAXPID(child) == pid {
            if AXNodeReader.stringAttribute(child, kAXRoleAttribute).value == kAXSheetRole { candidates.insert(child) }
        }
    }
    return candidates.count == 1 && candidates.contains(element)
}
