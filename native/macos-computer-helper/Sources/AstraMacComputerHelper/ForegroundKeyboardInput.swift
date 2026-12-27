import Carbon
import CoreGraphics
import Foundation

struct KeyboardFocusAuthority: Equatable {
    let identityToken: String
    let bounds: CGRect
    let role: String
    let subrole: String?

    var isSecure: Bool {
        role.localizedCaseInsensitiveContains("secure") ||
            (subrole?.localizedCaseInsensitiveContains("secure") ?? false)
    }
}

enum KeyboardFocusObservation: Equatable {
    case authority(KeyboardFocusAuthority)
    case ownedEdgeEditor(KeyboardFocusAuthority, CGRect)
    case secureOrIndeterminate
    // Explicit AX secure evidence must never enter missing-focus delegation.
    case secure
    case stale

    var authority: KeyboardFocusAuthority? {
        switch self {
        case let .authority(value), let .ownedEdgeEditor(value, _): return value
        default: return nil
        }
    }

    // Ownership comes from this observation only. ActionGuard retains the field identity
    // without carrying this proof into another observation or another root.
    func confirmsTextGeometry(in window: CGRect) -> Bool {
        guard let field = authority else { return false }
        return keyboardFocusIdentityAndGeometryAreTrusted(identityToken: field.identityToken, bounds: field.bounds,
            containerBounds: window, ownsFieldAtEdge: {
                guard case let .ownedEdgeEditor(_, container) = self else { return false }
                return field.role == kAXTextAreaRole as String && container == window
            })
    }
}

func makeKeyboardFocusAuthority(
    identityToken: String,
    bounds: CGRect,
    role: BoundedAXStringResult,
    subrole: BoundedAXStringResult,
    enabled: Bool?,
    containerBounds: CGRect
) -> KeyboardFocusAuthority? {
    guard keyboardFocusIdentityAndGeometryAreTrusted(
        identityToken: identityToken,
        bounds: bounds,
        containerBounds: containerBounds
    ),
          role.status == .complete,
          let roleValue = role.value,
          !roleValue.isEmpty,
          roleValue.unicodeScalars.count <= maximumAXStringCharacters,
          subrole.status == .complete,
          (subrole.value?.unicodeScalars.count ?? 0) <= maximumAXStringCharacters,
          enabled == true
    else { return nil }
    return KeyboardFocusAuthority(
        identityToken: identityToken,
        bounds: bounds,
        role: roleValue,
        subrole: subrole.value
    )
}

/// 接管态计划所需的键盘焦点权威。
///
/// `captureSnapshot` 只在 target 处于 foregroundTakeover 时才填 guard 的 keyboardFocus，因此
/// 一份后台观察里的该字段**按设计必为 nil**。计划期若把它原样抄进 modeGuard，就会自相锁死：
/// 派发闸以 "foregroundKeyboard requires keyboardFocus" 拒绝，执行期复验同样拿不到权威。
/// 这里在**已经请求接管**的模式下当场活读，既更新也符合"投递前焦点必须真实存在"的原意；
/// 后台态一律沿用来源 guard，绝不为了通过闸门去偷偷读焦点。活读回报 secure/stale 时返回 nil，
/// 让闸诚实拒绝，而不是伪造一份权威。
func planKeyboardFocusAuthority(
    source: KeyboardFocusAuthority?,
    interactionMode: InteractionMode,
    liveFocus: () -> KeyboardFocusObservation
) -> KeyboardFocusAuthority? {
    guard interactionMode == .foregroundTakeover else { return source }
    return liveFocus().authority
}

/// 投递前的键盘焦点权威。
///
/// macOS 只在 app 处于前台时才报 `kAXFocusedUIElement`（实测后台为 kAXErrorNoValue/-25212），
/// 而前台是接管的结果 ⇒ 唯一读得到权威的时机是**接管激活之后、按键投递之前**。begin_takeover
/// 原样继承了计划期那份（可能是 nil），沿用到底就会让投递前复验直接 stale_snapshot。
/// 纪律与计划期一致：已有权威不再白读，后台态一律不读，活读回报 secure/stale 就保持 nil
/// 让复验诚实拒绝。
func deliveryKeyboardFocusGuard(
    base: ActionGuard,
    liveFocus: () -> KeyboardFocusObservation
) -> ActionGuard {
    guard base.interactionMode == .foregroundTakeover, base.keyboardFocus == nil else { return base }
    return base.replacingKeyboardFocus(liveFocus().authority)
}

func keyboardFocusIsExplicitlySecure(role: String?, subrole: String?) -> Bool {
    (role?.localizedCaseInsensitiveContains("secure") ?? false) ||
        (subrole?.localizedCaseInsensitiveContains("secure") ?? false)
}

func makeKeyboardFocusObservation(
    expectedPID: pid_t,
    actualPID: pid_t,
    identityToken: String,
    bounds: CGRect,
    role: BoundedAXStringResult,
    subrole: BoundedAXStringResult,
    enabled: Bool?,
    containerBounds: CGRect,
    ownsEdgeAlignedEditor: () -> Bool = { false }
) -> KeyboardFocusObservation {
    if expectedPID > 0, actualPID == expectedPID,
       keyboardFocusIsExplicitlySecure(role: role.value, subrole: subrole.value) {
        return .secure
    }
    var edgeOwner = false
    guard expectedPID > 0, actualPID == expectedPID,
          keyboardFocusIdentityAndGeometryAreTrusted(
              identityToken: identityToken,
              bounds: bounds,
              containerBounds: containerBounds,
              ownsFieldAtEdge: {
                  edgeOwner = role.status == .complete && role.value == kAXTextAreaRole as String && ownsEdgeAlignedEditor()
                  return edgeOwner
              }
          )
    else { return .stale }
    guard role.status == .complete,
          let roleValue = role.value,
          !roleValue.isEmpty,
          roleValue.unicodeScalars.count <= maximumAXStringCharacters,
          subrole.status == .complete,
          (subrole.value?.unicodeScalars.count ?? 0) <= maximumAXStringCharacters,
          enabled == true
    else { return .secureOrIndeterminate }
    let authority = KeyboardFocusAuthority(
        identityToken: identityToken,
        bounds: bounds,
        role: roleValue,
        subrole: subrole.value
    )
    return edgeOwner ? .ownedEdgeEditor(authority, containerBounds) : .authority(authority)
}

protocol SecureInputDetecting {
    func isSecureInputEnabled() -> Bool
}

struct SystemSecureInputDetector: SecureInputDetecting {
    func isSecureInputEnabled() -> Bool { IsSecureEventInputEnabled() }
}

enum ForegroundKeyboardFailure: Error, Equatable {
    case compatibilityDisabled
}

struct ForegroundKeyboardPreparedPlan {
    fileprivate let actions: [Int: ForegroundKeyboardExecutor.PreparedAction]
    fileprivate let application: PIDTargetApplication
    fileprivate let deadline: TimeInterval
}

final class ForegroundKeyboardExecutor {
    typealias FocusLookup = () throws -> KeyboardFocusObservation
    typealias ContinuingTextFocusLookup = (ActionGuard, KeyboardFocusAuthority) throws -> KeyboardTextContinuationObservation
    /// After a delivered key: the live window/root checks, tolerating an app-owned contained
    /// popup the key may have opened. No field proof; the key has already reached the app.
    typealias KeyTransitionFocusLookup = (ActionGuard) throws -> KeyboardTextContinuationObservation

    fileprivate enum PreparedPayload {
        case key(down: SyntheticInputEvent, up: SyntheticInputEvent)
        case text([[UInt16]])
    }

    fileprivate struct PreparedAction {
        let entry: PlannedDispatchEntry
        let intent: SyntheticInputIntent
        let payload: PreparedPayload
        let targetKeyboardFocus: KeyboardFocusAuthority?
    }

    private let poster: any PIDTargetedInputPosting
    private let compatibility: PIDInputCompatibilityRegistry
    private let genericForegroundEnabled: Bool
    private let activity: any UserActivityMonitoring
    private let validator: any PIDActionGuardValidating
    private let secureInput: any SecureInputDetecting
    private let heldInputs: HeldInputRegistry
    private let focus: FocusLookup
    private let continuingTextFocus: ContinuingTextFocusLookup?
    private let keyTransitionFocus: KeyTransitionFocusLookup?
    private let captureSheetDismissal: (() -> (() -> Bool)?)?
    private let captureSheetOpening: (() -> (() -> Bool)?)?
    private let captureWindowOpening: (() -> (() -> Bool)?)?
    private let now: () -> TimeInterval
    private let actionTimeout: TimeInterval
    private let experimentalUnicodeChunkGraphemes: Int
    private let keyboardLayout: KeyboardLayout.Reader

    init(
        poster: any PIDTargetedInputPosting = CGPIDTargetedInputPoster(),
        compatibility: PIDInputCompatibilityRegistry = PIDInputCompatibilityRegistry(),
        genericForegroundEnabled: Bool = false,
        activity: any UserActivityMonitoring,
        validator: any PIDActionGuardValidating,
        secureInput: any SecureInputDetecting = SystemSecureInputDetector(),
        heldInputs: HeldInputRegistry = .shared,
        focus: @escaping FocusLookup,
        continuingTextFocus: ContinuingTextFocusLookup? = nil,
        keyTransitionFocus: KeyTransitionFocusLookup? = nil,
        captureSheetDismissal: (() -> (() -> Bool)?)? = nil,
        captureSheetOpening: (() -> (() -> Bool)?)? = nil,
        captureWindowOpening: (() -> (() -> Bool)?)? = nil,
        now: @escaping () -> TimeInterval = ForegroundLoanClock.now,
        actionTimeout: TimeInterval = 10,
        experimentalUnicodeChunkGraphemes: Int = 8,
        keyboardLayout: @escaping KeyboardLayout.Reader = KeyboardLayout.current
    ) {
        self.keyboardLayout = keyboardLayout
        self.poster = poster
        self.compatibility = compatibility
        self.genericForegroundEnabled = genericForegroundEnabled
        self.activity = activity
        self.validator = validator
        self.secureInput = secureInput
        self.heldInputs = heldInputs
        self.focus = focus
        self.continuingTextFocus = continuingTextFocus
        self.keyTransitionFocus = keyTransitionFocus
        self.captureSheetDismissal = captureSheetDismissal
        self.captureSheetOpening = captureSheetOpening
        self.captureWindowOpening = captureWindowOpening
        self.now = now
        self.actionTimeout = actionTimeout
        self.experimentalUnicodeChunkGraphemes = min(8, max(1, experimentalUnicodeChunkGraphemes))
    }

    func preflight(
        expected: ActionGuard,
        application: PIDTargetApplication,
        marker: UInt64,
        entries: [PlannedDispatchEntry]
    ) throws -> ForegroundKeyboardPreparedPlan {
        guard expected.interactionMode == .foregroundTakeover else {
            throw ForegroundKeyboardFailure.compatibilityDisabled
        }
        guard !application.bundleIdentifier.isEmpty, !application.version.isEmpty else {
            throw ForegroundKeyboardFailure.compatibilityDisabled
        }
        guard entries.count <= maximumNativeActions else { throw ActionExecutionError.invalidAction }
        let keyboardEntries = entries.filter {
            $0.backend == .foregroundKeyboard || $0.backend == .pidKeyboard
        }
        guard Set(keyboardEntries.map(\.sourceIndex)).count == keyboardEntries.count else {
            throw ActionExecutionError.invalidAction
        }
        var prepared: [Int: PreparedAction] = [:]
        for entry in keyboardEntries {
            prepared[entry.sourceIndex] = try prepare(entry, application: application)
        }
        if !keyboardEntries.isEmpty {
            guard poster.preflight(targetPID: expected.pid, marker: marker) else {
                throw ActionExecutionError.permissionDenied
            }
            _ = try validateEnvironment(expected: expected, application: application, actions: Array(prepared.values))
        }
        return ForegroundKeyboardPreparedPlan(
            actions: prepared,
            application: application,
            deadline: now() + maximumForegroundExecutionSeconds
        )
    }

    /// Read-only: may this entry, bound by element_ref to one text field, start now although an
    /// earlier entry of the same batch required observation? It runs exactly the validation of
    /// the entry's own first event after batch input started, and posts nothing.
    func boundTextFieldEntryMayStart(
        sourceIndex: Int,
        from plan: ForegroundKeyboardPreparedPlan,
        expected: ActionGuard
    ) -> Bool {
        guard let action = plan.actions[sourceIndex], boundTextField(action) != nil else { return false }
        do {
            _ = try validateEnvironment(expected: expected, application: plan.application,
                                        actions: [action], proveBoundField: true)
            return true
        } catch {
            logActionRejected("BOUND-FIELD-CONTINUE-REJECT index=\(sourceIndex) error=\(error)")
            return false
        }
    }

    /// A keyboard action bound by element_ref to one non-secure text field.
    private func boundTextField(_ action: PreparedAction) -> KeyboardFocusAuthority? {
        guard let target = action.targetKeyboardFocus, !target.isSecure,
              ["AXTextField", "AXTextArea"].contains(target.role) else { return nil }
        return target
    }

    func executePrepared(
        sourceIndex: Int,
        from plan: ForegroundKeyboardPreparedPlan,
        expected: ActionGuard,
        lease: UserActivitySessionLease,
        batchDeadline: TimeInterval? = nil,
        batchInputStarted: Bool = false,
        rangeWitness: AXKeyboardRangeWitness? = nil,
        validateComposition: (() throws -> Void)? = nil,
        validateSave: (() throws -> Void)? = nil
    ) -> PIDTargetedActionResult {
        let deadline = min(now() + max(0, actionTimeout), batchDeadline ?? plan.deadline)
        guard let action = plan.actions[sourceIndex] else { return stopped(error: .invalidAction) }
        guard (action.entry.source.saveNewCopyTo != nil) == (validateSave != nil),
              (action.entry.source.textMatch != nil) == (rangeWitness != nil) else { return stopped(error: .invalidAction) }
        do {
            var observationRequired = false
            var effect: ActionEffectVerification?
            var keyTransition: KeyTransition?
            var dispatched = 0
            switch action.payload {
            case let .key(down, up):
                let foreground = expected.interactionMode == .foregroundTakeover
                let plainDismissalKey = foreground && action.entry.source.modifiers.isEmpty
                    && (action.entry.source.key == "return" || action.entry.source.key == "escape")
                let performance = try postBalanced(
                    down: down,
                    up: up,
                    action: action,
                    application: plan.application,
                    expected: expected,
                    deadline: deadline,
                    lease: lease,
                    proveBoundField: batchInputStarted,
                    beforeKeyDown: {
                        // Reading TIS services pending notifications. Check the mapping
                        // before the live focus, lease, and secure-input validation.
                        guard case let .virtualKeyDown(code, _) = down,
                              self.keyCode(for: action.entry.source) == code else {
                            throw ActionExecutionError.staleSnapshot
                        }
                        try validateSave?()
                    },
                    captureSheetDismissal: plainDismissalKey ? captureSheetDismissal : nil,
                    captureSheetOpening: foreground ? captureSheetOpening : nil,
                    captureWindowOpening: foreground ? captureWindowOpening : nil
                )
                observationRequired = performance.observationRequired
                effect = performance.effectVerification
                keyTransition = performance.keyTransition
            case let .text(characters):
                var inputStarted = false
                for units in characters {
                    let scalarCount = String(decoding: units, as: UTF16.self).unicodeScalars.count
                    do {
                        // Chromium editors ignore a standalone Unicode LF.
                        // Shift-Return inserts a line break without selecting
                        // the ordinary Return/default-button action.
                        let lineBreak = units == [10] || units == [13] || units == [13, 10]
                        let performance = try postBalanced(
                            down: lineBreak ? .virtualKeyDown(36, .maskShift) : .unicodeKeyDown(units),
                            up: lineBreak ? .virtualKeyUp(36, .maskShift) : .unicodeKeyUp(units),
                            action: action,
                            application: plan.application,
                            expected: expected,
                            deadline: deadline,
                            lease: lease,
                            textInputStarted: inputStarted,
                            proveBoundField: batchInputStarted,
                            beforeKeyDown: rangeWitness?.beforeInput,
                            validateComposition: validateComposition
                        )
                        observationRequired = observationRequired || performance.observationRequired
                        inputStarted = true
                        dispatched += scalarCount
                    } catch let failure as KeyboardPerformFailure {
                        throw KeyboardPerformFailure(
                            error: failure.error,
                            inputStarted: inputStarted || failure.inputStarted,
                            cleanupFailed: failure.cleanupFailed,
                            stage: failure.stage,
                            textDispatch: textDispatchCounts(completed: dispatched, chunk: scalarCount,
                                stage: failure.stage, chunkStarted: failure.inputStarted)
                        )
                    } catch let pause as KeyboardPauseFailure {
                        throw KeyboardPauseFailure(
                            inputStarted: inputStarted || pause.inputStarted,
                            cleanupFailed: pause.cleanupFailed,
                            stage: pause.stage,
                            textDispatch: textDispatchCounts(completed: dispatched, chunk: scalarCount,
                                stage: pause.stage, chunkStarted: pause.inputStarted)
                        )
                    }
                }
            }
            if let rangeWitness {
                // Input was already posted. An unreadable or unexpected result requires a new
                // observation and must never cause the text event to be replayed.
                let verified: Bool
                do {
                    try activity.assertNotPaused(lease: lease)
                    let matches = (try? rangeWitness.afterInput()) == true
                    try activity.assertNotPaused(lease: lease)
                    verified = matches && now() <= deadline
                } catch {
                    throw KeyboardPauseFailure(inputStarted: true, cleanupFailed: false, stage: .afterKeyUp,
                        textDispatch: (dispatched, 0))
                }
                effect = verified ? .verified : .unverified
                observationRequired = observationRequired || !verified
            }
            return PIDTargetedActionResult(
                outcomes: [ActionOutcome(index: sourceIndex, ok: true, error: nil,
                    effectVerification: effect, observationRequired: observationRequired, keyTransition: keyTransition)],
                lastAcknowledgedAction: sourceIndex,
                error: nil,
                cooperativeError: nil
            )
        } catch let pause as KeyboardPauseFailure {
            let error = pause.inputStarted ? ActionExecutionError.unknownOutcome : nil
            return PIDTargetedActionResult(
                outcomes: [ActionOutcome(index: sourceIndex, ok: false, error: error,
                    inputDiagnostics: KeyboardFailureDiagnostics(
                        stage: pause.stage, cause: nil, userActivityPaused: true,
                        inputMayHaveStarted: pause.inputStarted, cleanupFailed: pause.cleanupFailed,
                        dispatchedCharacters: pause.textDispatch?.dispatched, uncertainCharacters: pause.textDispatch?.uncertain
                    ))],
                lastAcknowledgedAction: -1,
                error: error,
                cooperativeError: .userActivityPaused,
                cleanupFailed: pause.cleanupFailed
            )
        } catch is UserActivityMonitoringError {
            return stopped(cooperativeError: .userActivityPaused)
        } catch let failure as KeyboardPerformFailure {
            let reported = failure.inputStarted ? ActionExecutionError.unknownOutcome : failure.error
            return PIDTargetedActionResult(
                outcomes: [ActionOutcome(index: sourceIndex, ok: false, error: reported,
                    inputDiagnostics: KeyboardFailureDiagnostics(
                        stage: failure.stage, cause: failure.error, userActivityPaused: false,
                        inputMayHaveStarted: failure.inputStarted, cleanupFailed: failure.cleanupFailed,
                        dispatchedCharacters: failure.textDispatch?.dispatched, uncertainCharacters: failure.textDispatch?.uncertain
                    ))],
                lastAcknowledgedAction: -1,
                error: reported,
                cooperativeError: nil,
                cleanupFailed: failure.cleanupFailed
            )
        } catch let error as ActionExecutionError {
            return PIDTargetedActionResult(
                outcomes: [ActionOutcome(index: sourceIndex, ok: false, error: error)],
                lastAcknowledgedAction: -1,
                error: error,
                cooperativeError: nil
            )
        } catch {
            return stopped(error: .helperFailed)
        }
    }

    private func keyCode(for action: NativeAction) -> CGKeyCode? {
        guard let key = action.key else { return nil }
        return KeyboardLayout.shortcut(key, command: action.modifiers.contains("command"),
                                       shift: action.modifiers.contains("shift"), read: keyboardLayout)
    }

    private func prepare(
        _ entry: PlannedDispatchEntry,
        application: PIDTargetApplication
    ) throws -> PreparedAction {
        guard entry.resolved == nil,
              entry.actionClass == .text || entry.actionClass == .press
        else {
            throw ActionExecutionError.invalidAction
        }
        guard entry.source.elementRef == nil || entry.targetKeyboardFocus != nil else {
            throw ActionExecutionError.inputFocusRequired
        }
        switch entry.source.kind {
        case .keypress:
            guard let chord = ApprovedKeyChord(action: entry.source),
                  (genericForegroundEnabled || compatibility.allows(application: application, backend: .foregroundKeyboard, action: .text)),
                  (genericForegroundEnabled || compatibility.allows(application: application, keyChord: chord)),
                  let keyCode = keyCode(for: entry.source)
            else { throw ForegroundKeyboardFailure.compatibilityDisabled }
            let flags = foregroundKeyboardFlags(entry.source.modifiers)
            return PreparedAction(
                entry: entry,
                intent: .keyChord(chord),
                payload: .key(
                    down: .virtualKeyDown(keyCode, flags),
                    up: .virtualKeyUp(keyCode, flags)
                ),
                targetKeyboardFocus: entry.targetKeyboardFocus
            )
        case .type:
            guard let text = entry.source.text,
                  entry.source.textMatch == nil || entry.source.supportsSelectedUnicodeEvent,
                  text.unicodeScalars.count <= maximumNativeTextCharacters,
                  (genericForegroundEnabled || compatibility.allows(application: application, backend: .foregroundKeyboard, action: .text)),
                  (genericForegroundEnabled || compatibility.allowsTextEntry(application: application))
            else { throw ForegroundKeyboardFailure.compatibilityDisabled }
            return PreparedAction(
                entry: entry,
                intent: .textEntry,
                payload: .text(entry.source.textMatch == nil ? unicodeChunks(text) : [Array(text.utf16)]),
                targetKeyboardFocus: entry.targetKeyboardFocus
            )
        case .click, .rightClick, .doubleClick, .scroll, .drag, .wait:
            throw ActionExecutionError.invalidAction
        }
    }

    private func unicodeChunks(_ text: String) -> [[UInt16]] {
        var chunks: [[UInt16]] = []
        var current: [UInt16] = []
        var count = 0
        for character in text {
            let units = Array(String(character).utf16)
            // Editors interpret line breaks as editing commands. Combining
            // them with printable text in one CGEvent can drop that text or
            // duplicate breaks; retain the single-grapheme delivery boundary.
            if character == "\n" || character == "\r" || character == "\r\n" || character == "\t" {
                if !current.isEmpty { chunks.append(current) }
                chunks.append(units)
                current = []
                count = 0
                continue
            }
            // Keep CGEvent payloads small without splitting a grapheme (emoji,
            // combining marks). Revalidate focus and user activity per chunk.
            if !current.isEmpty && current.count + units.count > 20 {
                chunks.append(current)
                current = []
                count = 0
            }
            current.append(contentsOf: units)
            count += 1
            if count == experimentalUnicodeChunkGraphemes {
                chunks.append(current)
                current = []
                count = 0
            }
        }
        if !current.isEmpty { chunks.append(current) }
        return chunks
    }

    private func postBalanced(
        down: SyntheticInputEvent,
        up: SyntheticInputEvent,
        action: PreparedAction,
        application: PIDTargetApplication,
        expected: ActionGuard,
        deadline: TimeInterval,
        lease: UserActivitySessionLease,
        textInputStarted: Bool = false,
        proveBoundField: Bool = false,
        beforeKeyDown: (() throws -> Void)? = nil,
        validateComposition: (() throws -> Void)? = nil,
        captureSheetDismissal: (() -> (() -> Bool)?)? = nil,
        captureSheetOpening: (() -> (() -> Bool)?)? = nil,
        captureWindowOpening: (() -> (() -> Bool)?)? = nil
    ) throws -> ActionPerformance {
        let token = UUID()
        let scope: HeldInputScope
        do {
            scope = try activity.heldInputScope(lease: lease)
        } catch is UserActivityMonitoringError {
            throw KeyboardPauseFailure(inputStarted: false, cleanupFailed: false)
        }
        var inputStarted = false
        var focusChanged = false
        var keyTransition: KeyTransition?
        var confirmsSheetDismissal: (() -> Bool)?
        var confirmsSheetOpening: (() -> Bool)?
        var confirmsWindowOpening: (() -> Bool)?
        var stage: KeyboardFailureStage = .beforeKeyDown
        do {
            try activity.performPIDEvent(
                lease: lease,
                validate: {
                    // A range witness checks the exact field before reading its document and
                    // selection. Those AX reads may block. Revalidate the current delivery
                    // target and Secure Event Input after the witness, just before posting.
                    try beforeKeyDown?()
                    confirmsSheetDismissal = captureSheetDismissal?()
                    confirmsSheetOpening = captureSheetOpening?()
                    confirmsWindowOpening = captureWindowOpening?()
                    focusChanged = try self.validateEvent(
                        action: action,
                        application: application,
                        expected: expected,
                        deadline: deadline,
                        allowTextGeometryTransition: textInputStarted,
                        proveBoundField: proveBoundField
                    )
                    if let validateComposition {
                        try validateComposition()
                        guard !self.secureInput.isSecureInputEnabled() else { throw ActionExecutionError.secureInputActive }
                    }
                    guard self.now() <= deadline else { throw ActionExecutionError.actionTimeout }
                },
                mutation: {
                    stage = .keyDown
                    try self.heldInputs.begin(
                        token: token,
                        scope: scope,
                        postDown: { try self.poster.post(down, to: expected.pid, marker: lease.marker, deadline: deadline) },
                        release: { try self.poster.post(up, to: expected.pid, marker: lease.marker) },
                        cleanupRelease: { try self.poster.post(up, to: expected.pid, marker: lease.marker) }
                    )
                }
            )
            inputStarted = true
            stage = .beforeKeyUp
            // A matching release completes existing input. It is authorized by
            // the held token and activity generation, not by the old AX focus.
            try activity.performPIDCleanup(lease: lease) {
                stage = .keyUp
                try self.heldInputs.finish(token: token)
            }
            stage = .afterKeyUp
            try activity.performPIDEvent(
                lease: lease,
                validate: {
                    guard self.now() <= deadline else { throw ActionExecutionError.actionTimeout }
                    do {
                        let afterReleaseChanged = try self.validateEnvironment(
                            expected: expected, application: application, actions: [action],
                            allowOrdinaryKeyFocusTransition: true,
                            allowTextGeometryTransition: true
                        )
                        focusChanged = focusChanged || afterReleaseChanged
                    } catch let error as ActionExecutionError
                        where error == .targetNotFrontmost || error == .targetGone || error == .staleSnapshot {
                        if confirmsSheetDismissal?() == true {
                            keyTransition = .sheetParent
                        } else if confirmsSheetOpening?() == true {
                            keyTransition = .attachedSheet
                        } else if confirmsWindowOpening?() == true {
                            keyTransition = .newWindow
                        } else {
                            throw error
                        }
                        guard !self.secureInput.isSecureInputEnabled() else { throw ActionExecutionError.secureInputActive }
                        focusChanged = true
                    }
                    guard self.now() <= deadline else { throw ActionExecutionError.actionTimeout }
                },
                mutation: {}
            )
            return ActionPerformance(inputStarted: true, effectVerification: keyTransition == nil ? nil : .unverified,
                observationRequired: focusChanged, keyTransition: keyTransition)
        } catch is UserActivityMonitoringError {
            throw KeyboardPauseFailure(
                inputStarted: inputStarted,
                cleanupFailed: cleanupHeld(token: token, scope: scope, lease: lease, inputStarted: inputStarted),
                stage: stage
            )
        } catch let failure as SyntheticInputFailure {
            let started = inputStarted || failure.inputStarted
            let cleanupFailed = cleanupHeld(token: token, scope: scope, lease: lease, inputStarted: started)
            if failure.userActivityPaused {
                throw KeyboardPauseFailure(inputStarted: started, cleanupFailed: cleanupFailed, stage: stage)
            }
            throw KeyboardPerformFailure(
                error: failure.error,
                inputStarted: started,
                cleanupFailed: cleanupFailed,
                stage: stage
            )
        } catch let error as ActionExecutionError {
            throw KeyboardPerformFailure(
                error: error,
                inputStarted: inputStarted,
                cleanupFailed: cleanupHeld(token: token, scope: scope, lease: lease, inputStarted: inputStarted),
                stage: stage
            )
        } catch {
            throw KeyboardPerformFailure(
                error: .helperFailed,
                inputStarted: inputStarted,
                cleanupFailed: cleanupHeld(token: token, scope: scope, lease: lease, inputStarted: inputStarted),
                stage: stage
            )
        }
    }

    private func validateEvent(
        action: PreparedAction,
        application: PIDTargetApplication,
        expected: ActionGuard,
        deadline: TimeInterval,
        allowTextGeometryTransition: Bool = false,
        proveBoundField: Bool = false
    ) throws -> Bool {
        guard now() <= deadline else { throw ActionExecutionError.actionTimeout }
        let changed = try validateEnvironment(expected: expected, application: application, actions: [action],
                                              allowTextGeometryTransition: allowTextGeometryTransition,
                                              proveBoundField: proveBoundField)
        guard now() <= deadline else { throw ActionExecutionError.actionTimeout }
        return changed
    }

    private func validateEnvironment(
        expected: ActionGuard,
        application: PIDTargetApplication,
        actions: [PreparedAction],
        allowOrdinaryKeyFocusTransition: Bool = false,
        allowTextGeometryTransition: Bool = false,
        proveBoundField: Bool = false
    ) throws -> Bool {
        var focusChanged = false
        let observedFocus: KeyboardFocusObservation?
        let single = actions.count == 1 ? actions[0] : nil
        let isText: Bool
        let isKey: Bool
        switch single?.payload {
        case .text?: (isText, isKey) = (true, false)
        case .key?: (isText, isKey) = (false, true)
        case nil: (isText, isKey) = (false, false)
        }
        let foreground = expected.interactionMode == .foregroundTakeover
        // Before the first event of an action bound to one text field, once this batch's own
        // input has started (never preflight, never the batch's first input, never blind
        // typing). An old snapshot still never authorizes the initial keystroke. The same field
        // proof as continuing text lets the action start through an app-owned suggestion popup
        // that earlier input opened, and accepts that field restyled inside the window.
        let firstEventAfterBatchInput = proveBoundField && foreground &&
            !allowOrdinaryKeyFocusTransition && !allowTextGeometryTransition
        let boundField = firstEventAfterBatchInput ? single.flatMap { boundTextField($0) } : nil
        if allowTextGeometryTransition, foreground, isText,
           let wanted = single?.targetKeyboardFocus ?? expected.keyboardFocus,
           let continuingTextFocus {
            // This observer must perform the full live window/field validation.
            let observed = try continuingTextFocus(expected, wanted)
            observedFocus = observed.focus
            focusChanged = observed.observationRequired
        } else if let boundField, let continuingTextFocus {
            let observed = try continuingTextFocus(expected, boundField)
            observedFocus = observed.focus
            focusChanged = observed.observationRequired
        } else if allowOrdinaryKeyFocusTransition, foreground, isKey, let keyTransitionFocus {
            // A popup the delivered key opened is a transition to observe, not an unknown outcome.
            let observed = try keyTransitionFocus(expected)
            observedFocus = observed.focus
            focusChanged = observed.observationRequired
        } else {
            observedFocus = try validator.revalidateAndObserveFocus(expected: expected, point: nil)
        }
        // Reuse only the live observation from this exact guard invocation.
        let currentObservation = { try observedFocus ?? self.focus() }
        // takeover 盲打委托：guard 无焦点权威 == 计划层双闸已放行的 OS 焦点委托形态
        //（WPS 等无 AX 焦点应用）。保留不可读焦点的委托，仅拒绝明确安全字段。
        // 每次投递前复核，避免 preflight 后焦点进入安全字段；不要求焦点 identity 匹配。
        if expected.keyboardFocus == nil, expected.interactionMode == .foregroundTakeover {
            guard !secureInput.isSecureInputEnabled() else {
                throw ActionExecutionError.secureInputActive
            }
            switch try currentObservation() {
            case .secure:
                throw ActionExecutionError.secureTarget
            case let .authority(value) where value.isSecure, let .ownedEdgeEditor(value, _) where value.isSecure:
                throw ActionExecutionError.secureTarget
            default:
                break
            }
            for action in actions where action.targetKeyboardFocus != nil {
                throw ActionExecutionError.inputFocusRequired
            }
        } else {
            guard let expectedFocus = expected.keyboardFocus else { throw ActionExecutionError.staleSnapshot }
            guard !expectedFocus.isSecure else { throw ActionExecutionError.secureTarget }
            guard !secureInput.isSecureInputEnabled() else { throw ActionExecutionError.secureInputActive }
            let currentFocus: KeyboardFocusAuthority
            let observation = try currentObservation()
            switch observation {
            case let .authority(value), let .ownedEdgeEditor(value, _):
                guard !value.isSecure else { throw ActionExecutionError.secureTarget }
                currentFocus = value
            case .secure:
                throw ActionExecutionError.secureTarget
            case .secureOrIndeterminate:
                throw ActionExecutionError.keyboardFocusUnverified
            case .stale:
                logActionRejected("KEY-VALIDATE focus observation stale")
                throw ActionExecutionError.staleSnapshot
            }
            for action in actions {
                // Typing may scroll/reflow the same editor. Only after this
                // action starts, or for the field a bound action names, accept
                // geometry changes for that exact AX identity and role inside
                // the still-validated window.
                let textTransition: Bool
                if allowTextGeometryTransition, case .text = action.payload { textTransition = true }
                else { textTransition = false }
                func matches(_ wanted: KeyboardFocusAuthority) -> Bool {
                    if wanted == currentFocus { return true }
                    guard textTransition || boundField != nil else { return false }
                    return wanted.identityToken == currentFocus.identityToken &&
                        wanted.role == currentFocus.role && wanted.subrole == currentFocus.subrole &&
                        observation.confirmsTextGeometry(in: expected.focusedAXBounds)
                }
                // A delivered key may move focus: Return submits or navigates, Tab advances.
                // That is a transition to observe, never permission for another action.
                func acceptDeliveredKeyTransition() throws -> Bool {
                    guard allowOrdinaryKeyFocusTransition, case .key = action.payload else { return false }
                    guard !currentFocus.role.isEmpty,
                          currentFocus.role.lowercased() != "axunknown",
                          currentFocus.subrole?.lowercased() != "axunknown"
                    else { throw ActionExecutionError.keyboardFocusUnverified }
                    focusChanged = true
                    return true
                }
                if let targetKeyboardFocus = action.targetKeyboardFocus {
                    guard try matches(targetKeyboardFocus) || acceptDeliveredKeyTransition() else {
                        logActionRejected("KEY-VALIDATE bound focus mismatch wantedRole=\(targetKeyboardFocus.role)"
                            + " wantedSubrole=\(targetKeyboardFocus.subrole ?? "nil") observedRole=\(currentFocus.role)"
                            + " observedSubrole=\(currentFocus.subrole ?? "nil") sameIdentity=\(targetKeyboardFocus.identityToken == currentFocus.identityToken)"
                            + " geometryTrusted=\(observation.confirmsTextGeometry(in: expected.focusedAXBounds)) textTransition=\(textTransition)")
                        throw ActionExecutionError.inputFocusRequired
                    }
                } else {
                    if !matches(expectedFocus), !(try acceptDeliveredKeyTransition()) {
                        logActionRejected("KEY-VALIDATE focus changed sameIdentity=\(currentFocus.identityToken == expectedFocus.identityToken) sameRole=\(currentFocus.role == expectedFocus.role) textGeometryAllowed=\(allowTextGeometryTransition)")
                        throw ActionExecutionError.staleSnapshot
                    }
                }
            }
        }
        for action in actions {
            let allowed: Bool
            switch action.intent {
            case let .keyChord(chord):
                allowed = (genericForegroundEnabled || compatibility.allows(application: application, backend: .foregroundKeyboard, action: .text)) &&
                    (genericForegroundEnabled || compatibility.allows(application: application, keyChord: chord))
            case .textEntry:
                allowed = (genericForegroundEnabled || compatibility.allows(application: application, backend: .foregroundKeyboard, action: .text)) &&
                    (genericForegroundEnabled || compatibility.allowsTextEntry(application: application))
            case .pointer:
                allowed = false
            }
            guard allowed else { throw ForegroundKeyboardFailure.compatibilityDisabled }
        }
        return focusChanged
    }

    private func cleanupHeld(
        token: UUID,
        scope: HeldInputScope,
        lease: UserActivitySessionLease,
        inputStarted: Bool
    ) -> Bool {
        var result: HeldInputCleanupResult?
        do {
            try activity.performPIDCleanup(lease: lease) {
                result = heldInputs.cleanup(token: token, scope: scope)
            }
            return (result?.failed ?? 0) > 0
        } catch {
            return inputStarted
        }
    }

    private func stopped(
        error: ActionExecutionError? = nil,
        cooperativeError: CooperativeErrorCode? = nil
    ) -> PIDTargetedActionResult {
        PIDTargetedActionResult(
            outcomes: [],
            lastAcknowledgedAction: -1,
            error: error,
            cooperativeError: cooperativeError
        )
    }
}

private typealias TextDispatchCounts = (dispatched: Int, uncertain: Int)

private func textDispatchCounts(completed: Int, chunk: Int, stage: KeyboardFailureStage,
                                chunkStarted: Bool) -> TextDispatchCounts {
    if stage == .afterKeyUp { return (completed + chunk, 0) }
    return (completed, chunkStarted ? chunk : 0)
}

private struct KeyboardPauseFailure: Error {
    let inputStarted: Bool
    let cleanupFailed: Bool
    var stage: KeyboardFailureStage = .beforeKeyDown
    var textDispatch: TextDispatchCounts? = nil
}

private struct KeyboardPerformFailure: Error {
    let error: ActionExecutionError
    let inputStarted: Bool
    let cleanupFailed: Bool
    var stage: KeyboardFailureStage = .beforeKeyDown
    var textDispatch: TextDispatchCounts? = nil
}

private func keyboardFiniteRect(_ rect: CGRect) -> Bool {
    rect.origin.x.isFinite && rect.origin.y.isFinite &&
        rect.width.isFinite && rect.height.isFinite &&
        rect.minX.isFinite && rect.maxX.isFinite &&
        rect.minY.isFinite && rect.maxY.isFinite &&
        rect.width > 0 && rect.height > 0
}

func keyboardFocusIdentityAndGeometryAreTrusted(
    identityToken: String,
    bounds: CGRect,
    containerBounds: CGRect,
    ownsFieldAtEdge: () -> Bool = { false }
) -> Bool {
    guard !identityToken.isEmpty,
          identityToken.unicodeScalars.count <= maximumAXStringCharacters,
          keyboardFiniteRect(bounds),
          keyboardFiniteRect(containerBounds)
    else { return false }
    if bounds.minX > containerBounds.minX && bounds.maxX < containerBounds.maxX &&
        bounds.minY > containerBounds.minY && bounds.maxY < containerBounds.maxY { return true }
    return bounds != containerBounds && containerBounds.contains(bounds) && ownsFieldAtEdge()
}

private func foregroundKeyboardFlags(_ modifiers: [String]) -> CGEventFlags {
    modifiers.reduce(CGEventFlags()) { result, name in
        switch name {
        case "command": result.union(.maskCommand)
        case "control": result.union(.maskControl)
        case "option": result.union(.maskAlternate)
        case "shift": result.union(.maskShift)
        case "function": result.union(.maskSecondaryFn)
        case "caps_lock": result.union(.maskAlphaShift)
        default: result
        }
    }
}

/// Menu observation uses these names without extending the set of dispatchable keys.
func menuNameForVirtualKey(_ raw: Int, command: Bool, shift: Bool = false,
                           read: KeyboardLayout.Reader = KeyboardLayout.current) -> String? {
    guard let code = CGKeyCode(exactly: raw) else { return nil }
    if let fixed = KeyboardLayout.controls[code] { return fixed }
    let named = [115:"home", 119:"end", 116:"pageup", 121:"pagedown", 117:"forwarddelete",
            122:"f1", 120:"f2", 99:"f3", 118:"f4", 96:"f5", 97:"f6", 98:"f7", 100:"f8", 101:"f9",
            109:"f10", 103:"f11", 111:"f12", 105:"f13", 107:"f14", 113:"f15", 106:"f16",
            64:"f17", 79:"f18", 80:"f19", 90:"f20"][raw]
    return named ?? read()?.name(for: code, command: command, shift: shift)
}
