import ApplicationServices
import CoreGraphics
import Foundation

struct AXMutationSignature {
    struct Window: Equatable {
        let role: String
        let subrole: String?
        let frame: CGRect
        let sheets: [Window]
    }

    let windows: [Window]?
    let onScreenWindowIDs: Set<CGWindowID>?
    let value: AXEffectValue?

    func differs(from before: Self) -> Bool {
        // A failed read cannot turn an existing surface into an observed
        // disappearance. AX and WindowServer are independent witnesses.
        func changed<T: Equatable>(_ earlier: T?, _ later: T?) -> Bool {
            guard let earlier, let later else { return false }
            return earlier != later
        }
        return changed(before.windows, windows) || changed(before.onScreenWindowIDs, onScreenWindowIDs)
            || changed(before.value, value)
    }
}

struct AXMutationObserver {
    private static let readBudget: TimeInterval = 0.05
    // Ten TextEdit confirmations arrived within 96 ms. Twice the longest
    // observation is below the 600 ms minimum window for a refusal.
    private static let pollCount = 6
    private static let pollsPerSecond = 10.0

    let read: (AXUIElement?, TimeInterval) -> AXMutationSignature
    let clock: () -> TimeInterval
    let sleep: (TimeInterval) -> Void

    static func live(pid: pid_t) -> Self {
        let app = AXUIElementCreateApplication(pid)
        let valueReader = SystemAXEffectReader()
        return Self(read: { valueTarget, budget in
            let deadline = ProcessInfo.processInfo.systemUptime + budget
            let windows = onScreenWindows(pid: pid)
            let remaining = deadline - ProcessInfo.processInfo.systemUptime
            guard remaining > 0 else {
                return AXMutationSignature(windows: nil, onScreenWindowIDs: windows, value: nil)
            }
            let ax = AXObservationBudget(duration: remaining)
            let restoreBudget = ax.install()
            let restoreCache = AXObservationAttributeCache().install()
            defer { restoreCache(); restoreBudget() }
            let signatures: [AXMutationSignature.Window]? = elementList(app, kAXWindowsAttribute).flatMap { roots in
                var result: [AXMutationSignature.Window] = []
                for root in roots {
                    guard let window = windowSignature(root, depth: 0) else { return nil }
                    result.append(window)
                }
                return ax.available ? result : nil
            }
            let value = valueTarget.flatMap {
                valueReader.read($0, remainingBudget: deadline - ProcessInfo.processInfo.systemUptime)?.value
            }
            return AXMutationSignature(windows: signatures, onScreenWindowIDs: windows, value: value)
        }, clock: { ProcessInfo.processInfo.systemUptime }, sleep: Thread.sleep(forTimeInterval:))
    }

    func before(valueTarget: AXUIElement?) -> AXMutationSignature {
        read(valueTarget, Self.readBudget)
    }

    func observedChange(after before: AXMutationSignature, valueTarget: AXUIElement?) -> Bool {
        let start = clock()
        let deadline = start + Double(Self.pollCount) / Self.pollsPerSecond
        for tick in 1...Self.pollCount {
            let scheduled = start + Double(tick) / Self.pollsPerSecond
            let delay = scheduled - clock()
            if delay > 0 { sleep(delay) }
            let remaining = deadline - clock()
            guard remaining >= 0 else { break }
            if read(valueTarget, min(Self.readBudget, remaining)).differs(from: before) { return true }
        }
        return false
    }

    private static func onScreenWindows(pid: pid_t) -> Set<CGWindowID>? {
        guard let windows = CGWindowListCopyWindowInfo(.optionOnScreenOnly, kCGNullWindowID)
                as? [[String: Any]] else { return nil }
        return Set(windows.compactMap { window -> CGWindowID? in
            guard (window[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == pid else { return nil }
            return (window[kCGWindowNumber as String] as? NSNumber)?.uint32Value
        })
    }

    private static func elementList(_ element: AXUIElement, _ key: String,
                                    unsupportedMeansEmpty: Bool = false) -> [AXUIElement]? {
        let (status, value) = observationAXAttribute(element, key)
        if unsupportedMeansEmpty && (status == .attributeUnsupported || status == .noValue) { return [] }
        guard status == .success, let items = value as? [AXUIElement], items.count <= 128 else { return nil }
        return items
    }

    private static func windowSignature(_ element: AXUIElement, depth: Int,
                                        includeSheets: Bool = true) -> AXMutationSignature.Window? {
        let role = AXNodeReader.stringAttribute(element, kAXRoleAttribute)
        let subrole = AXNodeReader.stringAttribute(element, kAXSubroleAttribute)
        guard role.status == .complete, let name = role.value, subrole.status == .complete,
              let frame = AXNodeReader.frameAttribute(element),
              [frame.origin.x, frame.origin.y, frame.width, frame.height].allSatisfy(\.isFinite)
        else { return nil }
        var sheets: [AXMutationSignature.Window] = []
        if includeSheets {
            var seen = Set<AXUIElement>()
            if depth < 2 {
                guard let attached = elementList(element, "AXSheets", unsupportedMeansEmpty: true)
                else { return nil }
                for sheet in attached where seen.insert(sheet).inserted {
                    guard let signature = windowSignature(sheet, depth: depth + 1) else { return nil }
                    sheets.append(signature)
                }
            }
            if isStandardSavePanelRoot(element) {
                guard let children = elementList(element, kAXChildrenAttribute) else { return nil }
                for child in children where !seen.contains(child) {
                    let childRole = AXNodeReader.stringAttribute(child, kAXRoleAttribute)
                    guard childRole.status == .complete else { return nil }
                    guard childRole.value == kAXSheetRole as String else { continue }
                    guard let signature = windowSignature(child, depth: depth + 1, includeSheets: false)
                    else { return nil }
                    sheets.append(signature)
                }
            }
        }
        return AXMutationSignature.Window(
            role: name, subrole: subrole.value,
            frame: CGRect(x: frame.origin.x.rounded(), y: frame.origin.y.rounded(),
                          width: frame.width.rounded(), height: frame.height.rounded()),
            sheets: sheets
        )
    }
}
