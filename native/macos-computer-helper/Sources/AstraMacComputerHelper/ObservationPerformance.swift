import ApplicationServices
import Foundation

/// Owned by exactly one observation; never stores action authority between requests.
final class ObservationPIDInventory<Value> {
    private var values: [pid_t: Value] = [:]
    func value(for pid: pid_t, load: () -> Value) -> Value {
        if let value = values[pid] { return value }
        let value = load()
        values[pid] = value
        return value
    }
}

let maximumOrdinaryAXDuration: TimeInterval = 5
let maximumObservationAXCallDuration: TimeInterval = 0.25
let maximumContentAXDuration: TimeInterval = 3
let finalObservationValidationReserve: TimeInterval = 1

final class AXObservationBudget {
    static var current: AXObservationBudget? { Thread.current.threadDictionary["astra.observationBudget"] as? AXObservationBudget }
    func install() -> () -> Void {
        let previous = Thread.current.threadDictionary["astra.observationBudget"]
        Thread.current.threadDictionary["astra.observationBudget"] = self
        return { Thread.current.threadDictionary["astra.observationBudget"] = previous }
    }
    func phaseTimeout(maximum: TimeInterval) throws -> TimeInterval {
        guard available else { throw WindowObservationError.observationTimedOut }
        return min(maximum, remainingDuration)
    }
    func check() throws { guard available else { throw WindowObservationError.observationTimedOut } }
    private let clock: () -> TimeInterval
    private let deadline: TimeInterval
    private var externalRemainingBudget: (() -> TimeInterval)?
    private weak var failureParent: AXObservationBudget?
    private var remainingDuration: TimeInterval { externalRemainingBudget?() ?? (deadline - clock()) }
    private let setTimeout: (AXUIElement, Float) -> AXError
    private(set) var calls = 0
    private(set) var failed = false
    var expired: Bool { let remaining = remainingDuration; return !remaining.isFinite || remaining <= 0 }
    var available: Bool { !failed && !expired }
    init(duration: TimeInterval = maximumOrdinaryAXDuration,
         clock: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
         setTimeout: @escaping (AXUIElement, Float) -> AXError = { AXUIElementSetMessagingTimeout($0, $1) }) {
        self.clock = clock
        let start = clock()
        self.deadline = start.isFinite && duration.isFinite && duration > 0 ? start + duration : -.infinity
        self.setTimeout = setTimeout
    }
    /// Share an existing transaction deadline and cancellation signal without restarting its clock.
    convenience init(remainingBudget: @escaping () -> TimeInterval,
                     setTimeout: @escaping (AXUIElement, Float) -> AXError = { AXUIElementSetMessagingTimeout($0, $1) }) {
        self.init(setTimeout: setTimeout)
        self.externalRemainingBudget = remainingBudget
    }
    /// Optional content must leave time for final exact-window validation.
    /// Child expiry is partial content; a timeout-setup failure still poisons
    /// the hard transaction rather than silently weakening its safety reads.
    func contentProjectionBudget(
        maximumDuration: TimeInterval = maximumContentAXDuration,
        reservingDuration: TimeInterval = finalObservationValidationReserve
    ) -> AXObservationBudget {
        let now = clock()
        guard maximumDuration.isFinite, maximumDuration > 0,
              reservingDuration.isFinite, reservingDuration >= 0,
              now.isFinite, (now + maximumDuration).isFinite
        else { return AXObservationBudget(duration: 0, clock: clock, setTimeout: setTimeout) }
        let contentDeadline = now + maximumDuration
        let child = AXObservationBudget(duration: maximumDuration, clock: clock, setTimeout: setTimeout)
        child.failureParent = self
        child.externalRemainingBudget = { [self] in
            guard available else { return 0 }
            return min(contentDeadline - clock(), remainingDuration - reservingDuration)
        }
        return child
    }
    private func fail() {
        failed = true
        failureParent?.fail()
    }
    func call<Value>(element: AXUIElement, _ body: () -> Value) -> Value? {
        guard available else { return nil }
        let remaining = min(remainingDuration, maximumObservationAXCallDuration)
        guard remaining.isFinite, remaining > 0 else { return nil }
        var timeout = Float(remaining)
        if Double(timeout) > remaining { timeout = timeout.nextDown }
        guard timeout > 0, setTimeout(element, timeout) == .success else { fail(); return nil }
        guard available else { _ = setTimeout(element, 0); return nil }
        calls += 1
        let value = body()
        guard setTimeout(element, 0) == .success else { fail(); return nil }
        return available ? value : nil
    }
}

/// Only fixed-size non-text values are shared between ordinary and detail views.
/// Security metadata and text are always reread: a cached role must never authorize
/// a later fresh value after a control changes to a secure field.
final class AXObservationAttributeCache {
    static var current: AXObservationAttributeCache? { Thread.current.threadDictionary["astra.observationAttributeCache"] as? AXObservationAttributeCache }
    func install() -> () -> Void {
        let previous = Thread.current.threadDictionary["astra.observationAttributeCache"]
        Thread.current.threadDictionary["astra.observationAttributeCache"] = self
        return { Thread.current.threadDictionary["astra.observationAttributeCache"] = previous }
    }
    private struct Entry {
        let element: AXUIElement
        var attributes: [String: (AXError, CFTypeRef?)]
    }
    private var entries: [CFHashCode: [Entry]] = [:]
    private(set) var hits = 0
    private let reusable: Set<String> = [kAXPositionAttribute, kAXSizeAttribute, kAXEnabledAttribute, kAXFocusedAttribute]
    func read(element: AXUIElement, attribute: String, load: () -> (AXError, CFTypeRef?)) -> (AXError, CFTypeRef?) {
        guard reusable.contains(attribute) else { return load() }
        let hash = CFHash(element)
        if let entry = entries[hash]?.first(where: { CFEqual($0.element, element) }),
           let value = entry.attributes[attribute] { hits += 1; return value }
        let value = load()
        // Do not retain attacker-sized CF objects in a supposedly fixed-size cache.
        guard value.0 == .success, let object = value.1,
              CFGetTypeID(object) == AXValueGetTypeID() || CFGetTypeID(object) == CFBooleanGetTypeID()
        else { return value }
        var bucket = entries[hash] ?? []
        if let index = bucket.firstIndex(where: { CFEqual($0.element, element) }) {
            bucket[index].attributes[attribute] = value
        } else { bucket.append(Entry(element: element, attributes: [attribute: value])) }
        entries[hash] = bucket
        return value
    }
}

func helperBuildIdentity(data: Data?) -> JSONValue {
    let raw = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? [:]
    func hex(_ key: String, count: Int) -> String {
        guard let value = raw[key] as? String, value.utf8.count == count,
              value.allSatisfy({ "0123456789abcdef".contains($0) }) else { return "unknown" }
        return value
    }
    let buildID = (raw["build_id"] as? String).flatMap(UUID.init(uuidString:))?.uuidString.lowercased() ?? "unknown"
    return .object([
        "helper_git_revision": .string(hex("helper_git_revision", count: 40)),
        "compatibility_registry_sha256": .string(hex("compatibility_registry_sha256", count: 64)),
        "build_id": .string(buildID),
        "helper_source_dirty": .bool(raw["helper_source_dirty"] as? Bool ?? true),
    ])
}

func bundledHelperBuildIdentity() -> JSONValue {
    helperBuildIdentity(data: Bundle.main.url(forResource: "build-info", withExtension: "json").flatMap { try? Data(contentsOf: $0) })
}

final class ObservationStageMetrics {
    enum Stage: String { case inventory, image, png, ax, detail, finalValidation = "final_validation" }
    private let start = ProcessInfo.processInfo.systemUptime
    private var milliseconds: [String: Double] = [:]
    private var contentAXCalls = 0
    private var contentAXBudgetExpired = false
    func recordContentBudget(_ budget: AXObservationBudget) {
        contentAXCalls += budget.calls
        contentAXBudgetExpired = contentAXBudgetExpired || budget.expired
    }
    func measure<Value>(_ stage: Stage, _ body: () throws -> Value) rethrows -> Value {
        let before = ProcessInfo.processInfo.systemUptime
        defer { milliseconds[stage.rawValue, default: 0] += (ProcessInfo.processInfo.systemUptime - before) * 1_000 }
        return try body()
    }
    func record(_ stage: Stage, startedAt: TimeInterval) {
        milliseconds[stage.rawValue, default: 0] += (ProcessInfo.processInfo.systemUptime - startedAt) * 1_000
    }
    func emit(budget: AXObservationBudget?, cache: AXObservationAttributeCache?) {
        let payload: [String: Any] = [
            "type": "observation_metrics", "stages_ms": milliseconds,
            "total_ms": (ProcessInfo.processInfo.systemUptime - start) * 1_000,
            "ax_calls": budget?.calls ?? 0, "ax_cache_hits": cache?.hits ?? 0,
            "ax_budget_expired": budget?.expired ?? false, "ax_timeout_setup_failed": budget?.failed ?? false,
            "content_ax_calls": contentAXCalls, "content_ax_budget_expired": contentAXBudgetExpired,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]) {
            FileHandle.standardError.write(data + Data("\n".utf8))
        }
    }
}

func observationAXCall<Value>(element: AXUIElement, fallback: Value, _ body: () -> Value) -> Value {
    guard let budget = AXObservationBudget.current else { return body() }
    return budget.call(element: element, body) ?? fallback
}

func observationAXAttribute(_ element: AXUIElement, _ attribute: String) -> (AXError, CFTypeRef?) {
    let load = {
        observationAXCall(element: element, fallback: (AXError.cannotComplete, nil as CFTypeRef?)) {
            var value: CFTypeRef?
            let error = AXUIElementCopyAttributeValue(element, attribute as CFString, &value)
            return (error, value)
        }
    }
    guard let cache = AXObservationAttributeCache.current else { return load() }
    return cache.read(element: element, attribute: attribute, load: load)
}

struct CatalogAXWindowRecord {
    let element: AXUIElement
    let bounds: CGRect
    let title: BoundedAXStringResult
    var windowID: CGWindowID? = nil
    var coveredSavePanel = false
    var overwriteParent: (element: AXUIElement, windowID: CGWindowID)?
}

func catalogAXWindowRecords(pid: pid_t, knownSavePanels: [AXUIElement] = []) -> [CatalogAXWindowRecord] {
    var sheet: AXUIElement?, panel: AXUIElement?
    let windows = completeObservedAXWindows(AXUIElementCreateApplication(pid), knownSavePanels: knownSavePanels) { child, parent in
        sheet = child
        panel = parent
    } ?? []
    let parentIdentity = panel.flatMap { element in observedAXBackingWindowID(element).map { (element, $0) } }
    return windows.compactMap {
        guard observedAXPID($0) == pid, let bounds = AXNodeReader.frameAttribute($0) else { return nil }
        return CatalogAXWindowRecord(element: $0, bounds: bounds, title: accessibilityWindowName($0),
            windowID: observedAXWindowID($0), coveredSavePanel: $0 == panel, overwriteParent: $0 == sheet ? parentIdentity : nil)
    }
}

func matchingCatalogAXWindow(target: WindowTarget, records: [CatalogAXWindowRecord],
                             onMismatch: (String) -> Void = { _ in }) -> AXUIElement? {
    func missing(_ reason: String) -> AXUIElement? { onMismatch(reason); return nil }
    guard target.windowID != 0 else { return missing("window_id_missing") }
    let exact = records.filter { $0.windowID == target.windowID }
    guard exact.count <= 1 else { return missing("multiple_ax_matches") }
    let candidates = exact.isEmpty ? records.filter { $0.windowID == nil } : exact
    guard !candidates.isEmpty else { return missing("no_ax_candidate") }
    let sameBounds = candidates.filter {
        screenCaptureBoundsMatchAXBounds(screenCapture: target.bounds, accessibility: $0.bounds)
    }
    guard !sameBounds.isEmpty else { return missing("window_bounds_mismatch") }
    let matches = sameBounds.filter {
        ($0.windowID != nil || ($0.title.status == .complete &&
        windowTitlesMatch(screenCaptureTitle: target.title, accessibilityTitle: $0.title.value ?? ""))) &&
        (target.axIdentity == nil || target.axIdentity == CFHash($0.element)) &&
        (target.axElement == nil || CFEqual(target.axElement!, $0.element))
    }
    guard matches.count == 1 else {
        return missing(matches.isEmpty ? "ax_identity_metadata_mismatch" : "multiple_ax_matches")
    }
    return matches[0].element
}


func requestsCatalogRelations(_ payload: JSONValue) -> Bool {
    guard case let .object(options) = payload, case .bool(true)? = options["window_catalog_relations"] else { return false }
    return true
}

func requestsFocusedDialogRelations(_ payload: JSONValue) -> Bool {
    guard requestsCatalogRelations(payload), case let .object(options) = payload else { return false }
    return options["focused_dialog_relations"] == .bool(true)
}

func requestsSheetRoles(_ payload: JSONValue) -> Bool {
    guard requestsCatalogRelations(payload), case let .object(options) = payload else { return false }
    return options["sheet_roles"] == .bool(true)
}

/// AX and ScreenCaptureKit can sample opposite sides of the sheet animation.
/// Publish the exception only as one complete, exact pair in this generation.
func completeOverwriteCatalogPairs(_ windows: [JSONValue], overwriteSheets: Set<String>,
                                   removeTarget: (String) -> Void) -> [JSONValue] {
    var parents = Set<String>()
    var children: [String: [String]] = [:]
    for case let .object(row) in windows {
        if row["binding_reason"] == .string("covered_by_save_panel_overwrite"), case let .string(id)? = row["window_identity_ref"] {
            parents.insert(id)
        }
        if case let .string(ref)? = row["window_ref"], overwriteSheets.contains(ref),
           row["bindable"] == .bool(true), row["role"] == .string(kAXSheetRole),
           case let .string(parent)? = row["parent_window_identity_ref"] {
            children[parent, default: []].append(ref)
        }
    }
    return windows.map { window in
        guard case var .object(row) = window, case let .string(ref)? = row["window_ref"] else { return window }
        if row["binding_reason"] == .string("covered_by_save_panel_overwrite"), case let .string(id)? = row["window_identity_ref"] {
            if children[id]?.count == 1 { return window }
        } else if overwriteSheets.contains(ref) {
            if case let .string(parent)? = row["parent_window_identity_ref"], parents.contains(parent),
               children[parent] == [ref] { return window }
        } else { return window }
        removeTarget(ref)
        row["bindable"] = .bool(false)
        row["binding_status"] = .string("ax_window_unmatched")
        row["binding_reason"] = .string("no_ax_candidate")
        for key in ["window_identity_ref", "parent_window_identity_ref", "role"] { row.removeValue(forKey: key) }
        return .object(row)
    }
}

func requestsNestedOverwritePanels(_ payload: JSONValue) -> Bool {
    guard requestsSheetRoles(payload), case let .object(options) = payload else { return false }
    return options["nested_save_panel_overwrite"] == .bool(true)
}

/// Protocol v4 clients validate every window key, so extensions are sent only on request.
func catalogForClient(_ catalog: JSONValue, payload: JSONValue) -> JSONValue {
    let includeFocusedDialogs = requestsFocusedDialogRelations(payload)
    let includeSheetRoles = requestsSheetRoles(payload)
    let includeNested = requestsNestedOverwritePanels(payload)
    if includeFocusedDialogs && includeSheetRoles && includeNested { return catalog }
    let includeSheetRelations = requestsCatalogRelations(payload)
    guard case var .object(result) = catalog, case let .array(apps)? = result["apps"] else { return catalog }
    result["apps"] = .array(apps.map { app in
        guard case var .object(fields) = app, case let .array(windows)? = fields["windows"] else { return app }
        let covered = Set(windows.compactMap { window -> String? in
            guard case let .object(row) = window, row["binding_reason"] == .string("covered_by_save_panel_overwrite"),
                  case let .string(id)? = row["window_identity_ref"] else { return nil }
            return id
        })
        fields["windows"] = .array(windows.map { window in
            guard case var .object(values) = window else { return window }
            if !includeNested, !covered.isEmpty {
                let parent: String
                if case let .string(id)? = values["parent_window_identity_ref"] { parent = id } else { parent = "" }
                if values["binding_reason"] == .string("covered_by_save_panel_overwrite") || covered.contains(parent) {
                    for key in ["window_identity_ref", "parent_window_identity_ref", "role"] { values.removeValue(forKey: key) }
                    values["bindable"] = .bool(false)
                    values["binding_status"] = .string("ax_window_unmatched")
                    values["binding_reason"] = .string("no_ax_candidate")
                }
            }
            if !includeFocusedDialogs { values.removeValue(forKey: "focused_dialog_document_identity_ref") }
            if !includeSheetRoles { values.removeValue(forKey: "role") }
            if !includeSheetRelations {
                values.removeValue(forKey: "parent_window_identity_ref")
                values.removeValue(forKey: "binding_reason")
            }
            return .object(values)
        })
        return .object(fields)
    })
    return .object(result)
}
