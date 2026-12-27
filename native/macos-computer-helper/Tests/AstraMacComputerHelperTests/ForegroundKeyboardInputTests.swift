@testable import AstraMacComputerHelperCore
import CoreGraphics
import Foundation
import Testing

@Test func foregroundKeyboardFailureReceiptSerializesOriginalCauseAndPauseWithoutEffectClaim() {
    let diagnostics = KeyboardFailureDiagnostics(
        stage: .beforeKeyUp, cause: .staleSnapshot, userActivityPaused: false,
        inputMayHaveStarted: true, cleanupFailed: false
    )
    #expect(ActionOutcome(index: 0, ok: false, error: .unknownOutcome,
        inputDiagnostics: diagnostics).asJSON() == .object([
            "index": .number(0), "ok": .bool(false), "error_code": .string("unknown_outcome"),
            "input_diagnostics": .object([
                "stage": .string("before_key_up"), "cause": .string("stale_snapshot"),
                "input_may_have_started": .bool(true), "cleanup_failed": .bool(false),
            ]),
        ]))
    let pause = KeyboardFailureDiagnostics(
        stage: .beforeKeyDown, cause: nil, userActivityPaused: true,
        inputMayHaveStarted: false, cleanupFailed: false
    )
    #expect(ActionOutcome(index: 0, ok: false, error: nil,
        inputDiagnostics: pause).asJSON() == .object([
            "index": .number(0), "ok": .bool(false), "error_code": .string("user_activity_paused"),
            "input_diagnostics": .object([
                "stage": .string("before_key_down"), "cause": .string("user_activity_paused"),
                "input_may_have_started": .bool(false), "cleanup_failed": .bool(false),
            ]),
        ]))
}

@Test func foregroundKeyboardPreflightRequiresExactFocusNonsecureStateAndRegistry() throws {
    let fixture = KeyboardExecutorFixture()
    let entry = keyboardEntry(.keypress(key: "a", modifiers: ["command"]))

    _ = try fixture.executor.preflight(
        expected: fixture.guardValue,
        application: fixture.application,
        marker: fixture.lease.marker,
        entries: [entry]
    )

    fixture.focus = KeyboardFocusAuthority(
        identityToken: "ax:changed",
        bounds: fixture.focus.bounds,
        role: fixture.focus.role,
        subrole: fixture.focus.subrole
    )
    #expect(throws: ActionExecutionError.staleSnapshot) {
        _ = try fixture.executor.preflight(
            expected: fixture.guardValue,
            application: fixture.application,
            marker: fixture.lease.marker,
            entries: [entry]
        )
    }

    fixture.focus = fixture.expectedFocus
    fixture.secureInput.enabled = true
    #expect(throws: ActionExecutionError.secureInputActive) {
        _ = try fixture.executor.preflight(
            expected: fixture.guardValue,
            application: fixture.application,
            marker: fixture.lease.marker,
            entries: [entry]
        )
    }

    let secure = KeyboardExecutorFixture(role: "AXSecureTextField")
    #expect(throws: ActionExecutionError.secureTarget) {
        _ = try secure.executor.preflight(
            expected: secure.guardValue,
            application: secure.application,
            marker: secure.lease.marker,
            entries: [entry]
        )
    }

    let secureSubrole = KeyboardExecutorFixture(subrole: "AXSecureInputSubrole")
    #expect(throws: ActionExecutionError.secureTarget) {
        _ = try secureSubrole.executor.preflight(
            expected: secureSubrole.guardValue,
            application: secureSubrole.application,
            marker: secureSubrole.lease.marker,
            entries: [entry]
        )
    }

    let disabled = KeyboardExecutorFixture(keyChords: [])
    #expect(throws: ForegroundKeyboardFailure.compatibilityDisabled) {
        _ = try disabled.executor.preflight(
            expected: disabled.guardValue,
            application: disabled.application,
            marker: disabled.lease.marker,
            entries: [entry]
        )
    }
    #expect(fixture.poster.events.isEmpty)
}

@Test(arguments: ["type", "keypress"])
func foregroundTargetedInputFocusMismatchStopsBeforePosting(kind: String) throws {
    let fixture = KeyboardExecutorFixture()
    let entry = keyboardEntry(
        kind == "type" ? .type(text: "must-not-post", elementRef: "target")
            : .keypress(key: "a", modifiers: ["command"], elementRef: "target"),
        targetKeyboardFocus: KeyboardFocusAuthority(
            identityToken: "ax:different-target",
            bounds: fixture.expectedFocus.bounds,
            role: fixture.expectedFocus.role,
            subrole: fixture.expectedFocus.subrole
        )
    )

    #expect(throws: ActionExecutionError.inputFocusRequired) {
        _ = try fixture.executor.preflight(
            expected: fixture.guardValue,
            application: fixture.application,
            marker: fixture.lease.marker,
            entries: [entry]
        )
    }
    #expect(fixture.poster.events.isEmpty)
}

@Test func foregroundMixedTargetedTextAndWindowChordRejectsSnapshotFocusMismatchBeforePosting() throws {
    let fixture = KeyboardExecutorFixture()
    let targetFocus = KeyboardFocusAuthority(
        identityToken: "ax:target",
        bounds: fixture.expectedFocus.bounds,
        role: fixture.expectedFocus.role,
        subrole: fixture.expectedFocus.subrole
    )
    fixture.focus = targetFocus
    let entries = [
        keyboardEntry(
            .type(text: "must-not-post", elementRef: "target"),
            targetKeyboardFocus: targetFocus
        ),
        keyboardEntry(.keypress(key: "a", modifiers: ["command"]), sourceIndex: 1),
    ]

    #expect(throws: ActionExecutionError.staleSnapshot) {
        _ = try fixture.executor.preflight(
            expected: fixture.guardValue,
            application: fixture.application,
            marker: fixture.lease.marker,
            entries: entries
        )
    }
    #expect(fixture.poster.events.isEmpty)
}

@Test(arguments: ["type", "keypress"])
func foregroundNamedInputWithoutTargetAuthorityCannotBecomeWindowInput(kind: String) throws {
    let fixture = KeyboardExecutorFixture()
    let entry = keyboardEntry(
        kind == "type" ? .type(text: "must-not-post", elementRef: "target")
            : .keypress(key: "a", modifiers: ["command"], elementRef: "target")
    )

    #expect(throws: ActionExecutionError.inputFocusRequired) {
        _ = try fixture.executor.preflight(
            expected: fixture.guardValue,
            application: fixture.application,
            marker: fixture.lease.marker,
            entries: [entry]
        )
    }
    #expect(fixture.poster.events.isEmpty)
}

@Test func foregroundTargetedTextValidatorFailureStaysStaleBeforePosting() throws {
    let fixture = KeyboardExecutorFixture()
    fixture.validator.failureAt = 1
    let entry = keyboardEntry(
        .type(text: "must-not-post", elementRef: "target"),
        targetKeyboardFocus: fixture.expectedFocus
    )

    #expect(throws: ActionExecutionError.staleSnapshot) {
        _ = try fixture.executor.preflight(
            expected: fixture.guardValue,
            application: fixture.application,
            marker: fixture.lease.marker,
            entries: [entry]
        )
    }
    #expect(fixture.poster.events.isEmpty)
}

@Test func foregroundKeyboardPostsExactPIDMarkerAndBalancesKeyState() throws {
    let fixture = KeyboardExecutorFixture()
    let entry = keyboardEntry(.keypress(key: "a", modifiers: ["command"]))
    let prepared = try fixture.executor.preflight(
        expected: fixture.guardValue,
        application: fixture.application,
        marker: fixture.lease.marker,
        entries: [entry]
    )

    let result = fixture.executor.executePrepared(
        sourceIndex: 0,
        from: prepared,
        expected: fixture.guardValue,
        lease: fixture.lease
    )

    #expect(result.error == nil)
    #expect(result.cooperativeError == nil)
    #expect(result.lastAcknowledgedAction == 0)
    #expect(fixture.poster.events.map(\.event) == [
        .virtualKeyDown(0, .maskCommand),
        .virtualKeyUp(0, .maskCommand),
    ])
    #expect(fixture.poster.events.allSatisfy { $0.pid == fixture.guardValue.pid && $0.marker == fixture.lease.marker })
    #expect(fixture.heldInputs.heldCount == 0)
    #expect(fixture.validator.calls == 3)
}

@Test func foregroundKeyboardAliasesUseTheSameApprovedChordAndPhysicalKey() throws {
    for (alias, key, code) in [
        ("ArrowLeft", "left", CGKeyCode(123)), ("ArrowRight", "right", CGKeyCode(124)),
        ("ArrowDown", "down", CGKeyCode(125)), ("ArrowUp", "up", CGKeyCode(126)),
        ("Esc", "escape", CGKeyCode(53)), ("Enter", "return", CGKeyCode(36)),
    ] {
        let fixture = KeyboardExecutorFixture(keyChords: [ApprovedKeyChord(rawValue: key)!])
        let action = try NativeAction.parse(.object(["type": .string("keypress"), "key": .string(alias)]))
        #expect(ApprovedKeyChord(action: action)?.rawValue == key)
        let plan = try fixture.executor.preflight(
            expected: fixture.guardValue, application: fixture.application,
            marker: fixture.lease.marker, entries: [keyboardEntry(action)]
        )
        let result = fixture.executor.executePrepared(
            sourceIndex: 0, from: plan, expected: fixture.guardValue, lease: fixture.lease
        )
        #expect(result.error == nil)
        #expect(fixture.poster.events.map(\.event) == [.virtualKeyDown(code, []), .virtualKeyUp(code, [])])
    }
}

@Test func foregroundKeyboardOrdinaryFocusTransitionAcknowledgesPairAndRequiresObservation() throws {
    // Escape opens/closes a menu, Tab changes controls, Return opens a dialog.
    // None of these transitions requires user input or a secure target.
    for (key, code) in [("escape", CGKeyCode(53)), ("tab", CGKeyCode(48)), ("return", CGKeyCode(36))] {
        let fixture = KeyboardExecutorFixture(genericForegroundEnabled: true)
        fixture.poster.afterPost = { call in
            if call == 0 {
                fixture.focusObservation = .authority(KeyboardFocusAuthority(
                    identityToken: "ax:new-control", bounds: fixture.expectedFocus.bounds,
                    role: "AXButton", subrole: nil
                ))
            }
        }
        let prepared = try fixture.executor.preflight(
            expected: fixture.guardValue, application: fixture.application,
            marker: fixture.lease.marker, entries: [keyboardEntry(.keypress(key: key))]
        )
        let result = fixture.executor.executePrepared(
            sourceIndex: 0, from: prepared, expected: fixture.guardValue, lease: fixture.lease
        )
        #expect(result.error == nil)
        #expect(result.lastAcknowledgedAction == 0)
        #expect(result.outcomes == [ActionOutcome(index: 0, ok: true, error: nil, observationRequired: true)])
        #expect(result.outcomes.first?.asJSON() == .object([
            "index": .number(0), "ok": .bool(true), "observation_required": .bool(true),
        ]))
        #expect(fixture.poster.events.map(\.event) == [
            .virtualKeyDown(code, []), .virtualKeyUp(code, []),
        ])
        #expect(fixture.heldInputs.heldCount == 0)
    }
}

@Test func foregroundKeyboardUncertainFocusAfterDownNeverBecomesCheckpoint() throws {
    for observation: KeyboardFocusObservation in [
        .secure, .secureOrIndeterminate, .stale,
        .authority(KeyboardFocusAuthority(identityToken: "new", bounds: CGRect(x: 20, y: 30, width: 200, height: 100),
            role: "AXUnknown", subrole: nil)),
    ] {
        let fixture = KeyboardExecutorFixture()
        fixture.poster.afterPost = { if $0 == 0 { fixture.focusObservation = observation } }
        let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
            marker: fixture.lease.marker, entries: [keyboardEntry(.keypress(key: "return"))])
        let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
            expected: fixture.guardValue, lease: fixture.lease)
        #expect(result.error == .unknownOutcome)
        #expect(result.outcomes.first?.observationRequired == false)
        #expect(result.outcomes.first?.inputDiagnostics?.stage == .afterKeyUp)
        #expect(fixture.poster.events.map(\.event) == [.virtualKeyDown(36, []), .virtualKeyUp(36, [])])
        #expect(fixture.heldInputs.heldCount == 0)
    }
}

@Test func foregroundKeyboardTextFocusChangeReleasesFirstCharacterAndStopsBeforeNext() throws {
    for targeted in [false, true] {
        let fixture = KeyboardExecutorFixture()
        fixture.poster.afterPost = { call in
            if call == 0 {
                fixture.focus = KeyboardFocusAuthority(identityToken: "new", bounds: fixture.expectedFocus.bounds,
                    role: "AXTextField", subrole: nil)
            }
        }
        let entry = keyboardEntry(.type(text: "AB"), targetKeyboardFocus: targeted ? fixture.expectedFocus : nil)
        let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
            marker: fixture.lease.marker, entries: [entry])
        let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
            expected: fixture.guardValue, lease: fixture.lease)
        #expect(result.error == .unknownOutcome)
        #expect(result.outcomes.first?.inputDiagnostics?.cause == (targeted ? .inputFocusRequired : .staleSnapshot))
        #expect(result.outcomes.first?.inputDiagnostics?.stage == .afterKeyUp)
        #expect(result.outcomes.first?.observationRequired == false)
        #expect(fixture.poster.events.map(\.event) == [.unicodeKeyDown([65]), .unicodeKeyUp([65])])
        #expect(fixture.heldInputs.heldCount == 0)
    }
}

@Test func foregroundKeyboardTextReflowKeepsIdentityAfterInputStarts() throws {
    for targeted in [false, true] {
        for beforeInput in [false, true] {
            let fixture = KeyboardExecutorFixture()
            let changed = KeyboardFocusAuthority(
                identityToken: fixture.expectedFocus.identityToken,
                bounds: CGRect(x: 20, y: 25, width: 200, height: 95),
                role: fixture.expectedFocus.role, subrole: fixture.expectedFocus.subrole
            )
            let entry = keyboardEntry(.type(text: "AB"), targetKeyboardFocus: targeted ? fixture.expectedFocus : nil)
            let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
                marker: fixture.lease.marker, entries: [entry])
            if beforeInput {
                fixture.focus = changed
            } else {
                fixture.poster.afterPost = { if $0 == 0 { fixture.focus = changed } }
            }
            let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
                expected: fixture.guardValue, lease: fixture.lease)
            if beforeInput {
                // An old snapshot never authorizes the initial keystroke.
                #expect(result.error == (targeted ? .inputFocusRequired : .staleSnapshot))
                #expect(fixture.poster.events.isEmpty)
            } else {
                #expect(result.error == nil)
                #expect(result.lastAcknowledgedAction == 0)
                #expect(fixture.poster.events.map(\.event) == [
                    .unicodeKeyDown([65]), .unicodeKeyUp([65]), .unicodeKeyDown([66]), .unicodeKeyUp([66]),
                ])
            }
        }
    }
}

@Test func foregroundKeyboardChunkingKeepsEditorControlCharactersSeparate() throws {
    let fixture = KeyboardExecutorFixture(experimentalUnicodeChunkGraphemes: 8)
    let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
        marker: fixture.lease.marker, entries: [keyboardEntry(.type(text: "AB\n\n中文\tCD\r\nEF"))])
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(result.error == nil)
    #expect(fixture.poster.events.map(\.event) == [
        .unicodeKeyDown(Array("AB".utf16)), .unicodeKeyUp(Array("AB".utf16)),
        .virtualKeyDown(36, .maskShift), .virtualKeyUp(36, .maskShift),
        .virtualKeyDown(36, .maskShift), .virtualKeyUp(36, .maskShift),
        .unicodeKeyDown(Array("中文".utf16)), .unicodeKeyUp(Array("中文".utf16)),
        .unicodeKeyDown([9]), .unicodeKeyUp([9]),
        .unicodeKeyDown(Array("CD".utf16)), .unicodeKeyUp(Array("CD".utf16)),
        .virtualKeyDown(36, .maskShift), .virtualKeyUp(36, .maskShift),
        .unicodeKeyDown(Array("EF".utf16)), .unicodeKeyUp(Array("EF".utf16)),
    ])
}

@Test func foregroundKeyboardTextReflowStillRejectsChangedRoleOrUntrustedBounds() throws {
    for targeted in [false, true] {
        for invalidRole in [false, true] {
            let fixture = KeyboardExecutorFixture()
            fixture.poster.afterPost = { call in
                if call == 0 {
                    fixture.focus = KeyboardFocusAuthority(
                        identityToken: fixture.expectedFocus.identityToken,
                        bounds: invalidRole ? fixture.expectedFocus.bounds : CGRect(x: -1, y: 25, width: 200, height: 95),
                        role: invalidRole ? "AXButton" : fixture.expectedFocus.role,
                        subrole: fixture.expectedFocus.subrole
                    )
                }
            }
            let entry = keyboardEntry(.type(text: "AB"), targetKeyboardFocus: targeted ? fixture.expectedFocus : nil)
            let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
                marker: fixture.lease.marker, entries: [entry])
            let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
                expected: fixture.guardValue, lease: fixture.lease)
            #expect(result.error == .unknownOutcome)
            #expect(fixture.poster.events.count == 2)
            #expect(fixture.heldInputs.heldCount == 0)
        }
    }
}

@Test func foregroundKeyboardUserActivityAfterDownReleasesBeforeStopping() throws {
    let fixture = KeyboardExecutorFixture()
    fixture.poster.afterPost = { if $0 == 0 { fixture.activity.paused = true } }
    let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
        marker: fixture.lease.marker, entries: [keyboardEntry(.keypress(key: "return"))])
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(result.cooperativeError == .userActivityPaused)
    #expect(result.error == .unknownOutcome)
    #expect(result.outcomes.first?.inputDiagnostics?.stage == .afterKeyUp)
    #expect(fixture.poster.events.map(\.event) == [.virtualKeyDown(36, []), .virtualKeyUp(36, [])])
    #expect(fixture.heldInputs.heldCount == 0)
}

@Test func foregroundKeyboardRegistersHeldStateBeforePossiblyStartedKeyDown() throws {
    let fixture = KeyboardExecutorFixture()
    fixture.poster.startedFailingCalls = [0]
    let entry = keyboardEntry(.keypress(key: "return"))
    let prepared = try fixture.executor.preflight(
        expected: fixture.guardValue,
        application: fixture.application,
        marker: fixture.lease.marker,
        entries: [entry]
    )

    let result = fixture.executor.executePrepared(
        sourceIndex: 0,
        from: prepared,
        expected: fixture.guardValue,
        lease: fixture.lease
    )

    #expect(result.error == .unknownOutcome)
    #expect(result.outcomes.first?.inputDiagnostics?.stage == .keyDown)
    #expect(result.outcomes.first?.inputDiagnostics?.cause == .helperFailed)
    #expect(result.outcomes.first?.inputDiagnostics?.inputMayHaveStarted == true)
    #expect(fixture.poster.events.map(\.event) == [
        .virtualKeyDown(36, []),
        .virtualKeyUp(36, []),
    ])
    #expect(fixture.heldInputs.heldCount == 0)
}

@Test func foregroundKeyboardTreatsUnknownDownFailureAsPossiblyStartedAndCleansUp() throws {
    let fixture = KeyboardExecutorFixture()
    fixture.poster.unknownFailingCalls = [0]
    let entry = keyboardEntry(.keypress(key: "return"))
    let prepared = try fixture.executor.preflight(
        expected: fixture.guardValue,
        application: fixture.application,
        marker: fixture.lease.marker,
        entries: [entry]
    )

    let result = fixture.executor.executePrepared(
        sourceIndex: 0,
        from: prepared,
        expected: fixture.guardValue,
        lease: fixture.lease
    )

    #expect(result.error == .unknownOutcome)
    #expect(fixture.poster.events.map(\.event) == [
        .virtualKeyDown(36, []),
        .virtualKeyUp(36, []),
    ])
    #expect(fixture.heldInputs.heldCount == 0)
}

@Test func foregroundKeyboardSecureTransitionCannotBlockMatchingCleanupKeyUp() throws {
    let fixture = KeyboardExecutorFixture()
    fixture.poster.afterPost = { call in
        if call == 0 { fixture.secureInput.enabled = true }
    }
    let entry = keyboardEntry(.keypress(key: "return"))
    let prepared = try fixture.executor.preflight(
        expected: fixture.guardValue,
        application: fixture.application,
        marker: fixture.lease.marker,
        entries: [entry]
    )

    let result = fixture.executor.executePrepared(
        sourceIndex: 0,
        from: prepared,
        expected: fixture.guardValue,
        lease: fixture.lease
    )

    #expect(result.error == .unknownOutcome)
    #expect(fixture.poster.events.map(\.event) == [
        .virtualKeyDown(36, []),
        .virtualKeyUp(36, []),
    ])
    #expect(fixture.heldInputs.heldCount == 0)
}

@Test func foregroundKeyboardClassifiesSecureAndIndeterminateFocusBeforeAuthorityMismatch() throws {
    let transitions: [KeyboardFocusObservation] = [
        .authority(KeyboardFocusAuthority(
            identityToken: "ax:secure-role",
            bounds: CGRect(x: 20, y: 30, width: 200, height: 100),
            role: "AXSecureTextField",
            subrole: nil
        )),
        .authority(KeyboardFocusAuthority(
            identityToken: "ax:secure-subrole",
            bounds: CGRect(x: 20, y: 30, width: 200, height: 100),
            role: "AXTextField",
            subrole: "AXSecureTextField"
        )),
        .secureOrIndeterminate,
    ]

    for transition in transitions {
        let fixture = KeyboardExecutorFixture()
        let entry = keyboardEntry(
            .type(text: "must-not-post", elementRef: "target"),
            targetKeyboardFocus: fixture.expectedFocus
        )
        let prepared = try fixture.executor.preflight(
            expected: fixture.guardValue,
            application: fixture.application,
            marker: fixture.lease.marker,
            entries: [entry]
        )
        fixture.focusObservation = transition

        let result = fixture.executor.executePrepared(
            sourceIndex: 0,
            from: prepared,
            expected: fixture.guardValue,
            lease: fixture.lease
        )

        #expect(result.error == (transition == .secureOrIndeterminate ? .keyboardFocusUnverified : .secureTarget))
        #expect(result.lastAcknowledgedAction == -1)
        #expect(fixture.poster.events.isEmpty)
    }
}

@Test func foregroundTargetedTextFocusLossAfterKeyDownIsUnknownOutcome() throws {
    let fixture = KeyboardExecutorFixture()
    let entry = keyboardEntry(
        .type(text: "A", elementRef: "target"),
        targetKeyboardFocus: fixture.expectedFocus
    )
    let prepared = try fixture.executor.preflight(
        expected: fixture.guardValue,
        application: fixture.application,
        marker: fixture.lease.marker,
        entries: [entry]
    )
    fixture.poster.afterPost = { call in
        guard call == 0 else { return }
        fixture.focus = KeyboardFocusAuthority(
            identityToken: "ax:focus-lost",
            bounds: fixture.expectedFocus.bounds,
            role: fixture.expectedFocus.role,
            subrole: fixture.expectedFocus.subrole
        )
    }

    let result = fixture.executor.executePrepared(
        sourceIndex: 0,
        from: prepared,
        expected: fixture.guardValue,
        lease: fixture.lease
    )

    #expect(result.error == .unknownOutcome)
    #expect(result.lastAcknowledgedAction == -1)
    #expect(fixture.poster.events.map(\.event) == [
        .unicodeKeyDown(Array("A".utf16)),
        .unicodeKeyUp(Array("A".utf16)),
    ])
}

@Test func foregroundKeyboardRevalidatesAfterMatchingKeyUpAndKeepsTargetLossUncertain() throws {
    let fixture = KeyboardExecutorFixture()
    let entry = keyboardEntry(.keypress(key: "return"))
    let prepared = try fixture.executor.preflight(
        expected: fixture.guardValue,
        application: fixture.application,
        marker: fixture.lease.marker,
        entries: [entry]
    )
    fixture.validator.failureAt = 3

    let result = fixture.executor.executePrepared(
        sourceIndex: 0,
        from: prepared,
        expected: fixture.guardValue,
        lease: fixture.lease
    )

    #expect(result.error == .unknownOutcome)
    #expect(result.lastAcknowledgedAction == -1)
    #expect(fixture.poster.events.map(\.event) == [
        .virtualKeyDown(36, []),
        .virtualKeyUp(36, []),
    ])
    #expect(fixture.heldInputs.heldCount == 0)
}

@Test func selectedRangeUnicodeUsesOnePairWithFreshProofAndVerifiesTheResult() throws {
    let action = try NativeAction.parse(.object(["type": .string("type"), "element_ref": .string("field"),
        "target_text": .string("pending"), "text": .string("已审🙂")]))
    for scenario in ["missing", "moved", "changed", "verified"] {
        let fixture = KeyboardExecutorFixture()
        let entry = keyboardEntry(action, targetKeyboardFocus: fixture.expectedFocus)
        let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
            marker: fixture.lease.marker, entries: [entry])
        var validations = 0
        var observations = 0
        let witness = AXKeyboardRangeWitness(beforeInput: {
            validations += 1
            if scenario == "moved" { throw ActionExecutionError.textSelectionRequired }
        }, afterInput: {
            observations += 1
            return scenario == "verified"
        })
        let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan, expected: fixture.guardValue,
            lease: fixture.lease, rangeWitness: scenario == "missing" ? nil : witness)
        if scenario == "moved" || scenario == "missing" {
            #expect(result.error == (scenario == "missing" ? .invalidAction : .textSelectionRequired))
            #expect(fixture.poster.events.isEmpty && observations == 0)
        } else {
            #expect(validations == 1 && observations == 1)
            #expect(fixture.poster.events.map(\.event) == [.unicodeKeyDown(Array("已审🙂".utf16)), .unicodeKeyUp(Array("已审🙂".utf16))])
            #expect(result.outcomes.first?.effectVerification == (scenario == "verified" ? .verified : .unverified))
            #expect(result.outcomes.first?.observationRequired == (scenario == "changed"))
        }
    }
}

@Test func unicodeFallbackStopsWhenMarkedTextAppearsBeforeAKeyDown() throws {
    for firstMarkedChunk in [1, 2] {
        let fixture = KeyboardExecutorFixture()
        let entry = keyboardEntry(.type(text: String(repeating: "字", count: 25), elementRef: "field"),
                                  targetKeyboardFocus: fixture.expectedFocus)
        let prepared = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
            marker: fixture.lease.marker, entries: [entry])
        var chunk = 0
        let result = fixture.executor.executePrepared(sourceIndex: 0, from: prepared,
            expected: fixture.guardValue, lease: fixture.lease, validateComposition: {
                chunk += 1
                if chunk == firstMarkedChunk { throw ActionExecutionError.textCompositionActive }
            })
        #expect(fixture.poster.events.count == (firstMarkedChunk == 1 ? 0 : 2))
        #expect(result.error == (firstMarkedChunk == 1 ? .textCompositionActive : .unknownOutcome))
        #expect(result.outcomes.first?.inputDiagnostics?.inputMayHaveStarted == (firstMarkedChunk == 2))
    }
}

@Test func selectedRangeUnicodeRevalidatesDeliveryAfterReadingTheSelection() throws {
    let action = try NativeAction.parse(.object(["type": .string("type"), "element_ref": .string("field"),
        "target_text": .string("pending"), "text": .string("reviewed")]))
    for secureInputChanged in [false, true] {
        let fixture = KeyboardExecutorFixture()
        let entry = keyboardEntry(action, targetKeyboardFocus: fixture.expectedFocus)
        let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
            marker: fixture.lease.marker, entries: [entry])
        let witness = AXKeyboardRangeWitness(beforeInput: {
            if secureInputChanged { fixture.secureInput.enabled = true }
            else {
                fixture.focus = KeyboardFocusAuthority(identityToken: "different-field", bounds: fixture.focus.bounds,
                    role: fixture.focus.role, subrole: fixture.focus.subrole)
            }
        }, afterInput: { true })
        let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan, expected: fixture.guardValue,
            lease: fixture.lease, rangeWitness: witness)
        #expect(result.outcomes.first?.inputDiagnostics?.inputMayHaveStarted == false)
        #expect(fixture.poster.events.isEmpty)
    }
}

@Test func selectedRangeUnicodeReportsHandoffDuringEffectVerification() throws {
    let activity = KeyboardActivity()
    let fixture = KeyboardExecutorFixture(activity: activity)
    let action = try NativeAction.parse(.object(["type": .string("type"), "element_ref": .string("field"),
        "target_text": .string("old"), "text": .string("new")]))
    let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
        marker: fixture.lease.marker, entries: [keyboardEntry(action, targetKeyboardFocus: fixture.expectedFocus)])
    let witness = AXKeyboardRangeWitness(beforeInput: {}, afterInput: { activity.paused = true; return true })
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan, expected: fixture.guardValue,
        lease: fixture.lease, rangeWitness: witness)
    #expect(fixture.poster.events.count == 2)
    #expect(result.error == .unknownOutcome && result.cooperativeError == .userActivityPaused)
    #expect(result.outcomes.first?.effectVerification != .verified)
    #expect(result.outcomes.first?.inputDiagnostics?.inputMayHaveStarted == true)
}

@Test func foregroundKeyboardTextUsesBalancedUnicodePairsAndPausesBetweenCharacters() throws {
    let activity = KeyboardActivity(pauseOnEventCall: 3)
    let fixture = KeyboardExecutorFixture(activity: activity)
    let entry = keyboardEntry(.type(text: "A🙂B"))
    let prepared = try fixture.executor.preflight(
        expected: fixture.guardValue,
        application: fixture.application,
        marker: fixture.lease.marker,
        entries: [entry]
    )

    let result = fixture.executor.executePrepared(
        sourceIndex: 0,
        from: prepared,
        expected: fixture.guardValue,
        lease: fixture.lease
    )

    #expect(result.error == .unknownOutcome)
    #expect(result.cooperativeError == .userActivityPaused)
    #expect(fixture.poster.events.map(\.event) == [
        .unicodeKeyDown(Array("A".utf16)),
        .unicodeKeyUp(Array("A".utf16)),
    ])
    #expect(fixture.heldInputs.heldCount == 0)
}

@Test func foregroundKeyboardTargetLossBeforeInputIsStaleButAfterDownIsUnknown() throws {
    let before = KeyboardExecutorFixture()
    let entry = keyboardEntry(.keypress(key: "return"))
    let beforePlan = try before.executor.preflight(
        expected: before.guardValue,
        application: before.application,
        marker: before.lease.marker,
        entries: [entry]
    )
    before.validator.failureAt = 2
    let beforeResult = before.executor.executePrepared(
        sourceIndex: 0,
        from: beforePlan,
        expected: before.guardValue,
        lease: before.lease
    )
    #expect(beforeResult.error == .staleSnapshot)
    #expect(beforeResult.outcomes.first?.inputDiagnostics?.stage == .beforeKeyDown)
    #expect(beforeResult.outcomes.first?.inputDiagnostics?.inputMayHaveStarted == false)
    #expect(before.poster.events.isEmpty)

    let after = KeyboardExecutorFixture()
    let afterPlan = try after.executor.preflight(
        expected: after.guardValue,
        application: after.application,
        marker: after.lease.marker,
        entries: [entry]
    )
    after.validator.failureAt = 3
    let afterResult = after.executor.executePrepared(
        sourceIndex: 0,
        from: afterPlan,
        expected: after.guardValue,
        lease: after.lease
    )
    #expect(afterResult.error == .unknownOutcome)
    #expect(afterResult.outcomes.first?.inputDiagnostics?.stage == .afterKeyUp)
    #expect(afterResult.outcomes.first?.inputDiagnostics?.cause == .staleSnapshot)
    #expect(after.poster.events.count == 2)
}

@Test func foregroundKeyboardTimeoutAndPosterFailureRespectPossibleInputBoundary() throws {
    let timedOut = KeyboardExecutorFixture(clockValues: [0, 13])
    let entry = keyboardEntry(.keypress(key: "return"))
    let timedOutPlan = try timedOut.executor.preflight(
        expected: timedOut.guardValue,
        application: timedOut.application,
        marker: timedOut.lease.marker,
        entries: [entry]
    )
    let timedOutResult = timedOut.executor.executePrepared(
        sourceIndex: 0,
        from: timedOutPlan,
        expected: timedOut.guardValue,
        lease: timedOut.lease
    )
    #expect(timedOutResult.error == .actionTimeout)
    #expect(timedOut.poster.events.isEmpty)

    let failedUp = KeyboardExecutorFixture()
    failedUp.poster.failingCalls = [1]
    let failedPlan = try failedUp.executor.preflight(
        expected: failedUp.guardValue,
        application: failedUp.application,
        marker: failedUp.lease.marker,
        entries: [entry]
    )
    let failedResult = failedUp.executor.executePrepared(
        sourceIndex: 0,
        from: failedPlan,
        expected: failedUp.guardValue,
        lease: failedUp.lease
    )
    #expect(failedResult.error == .unknownOutcome)
    #expect(failedResult.outcomes.first?.inputDiagnostics?.stage == .keyUp)
    #expect(failedResult.outcomes.first?.inputDiagnostics?.cleanupFailed == false)
    #expect(failedUp.poster.events.map(\.event) == [
        .virtualKeyDown(36, []),
        .virtualKeyUp(36, []),
        .virtualKeyUp(36, []),
    ])
}

@Test func foregroundKeyboardRetainsExactHeldReleaseUntilTerminalCleanupCanRetry() throws {
    let fixture = KeyboardExecutorFixture()
    fixture.poster.failingCalls = [1, 2]
    let entry = keyboardEntry(.keypress(key: "return"))
    let prepared = try fixture.executor.preflight(
        expected: fixture.guardValue,
        application: fixture.application,
        marker: fixture.lease.marker,
        entries: [entry]
    )

    let result = fixture.executor.executePrepared(
        sourceIndex: 0,
        from: prepared,
        expected: fixture.guardValue,
        lease: fixture.lease
    )

    #expect(result.error == .unknownOutcome)
    #expect(result.cleanupFailed)
    #expect(result.outcomes.first?.inputDiagnostics?.cleanupFailed == true)
    #expect(result.outcomes.first?.inputDiagnostics?.stage == .keyUp)
    #expect(fixture.heldInputs.heldCount == 1)

    fixture.poster.failingCalls = []
    let cleanup = fixture.heldInputs.cleanupAll(scope: fixture.activity.scope)

    #expect(cleanup == HeldInputCleanupResult(attempted: 1, released: 1, failed: 0))
    #expect(fixture.heldInputs.heldCount == 0)
    #expect(fixture.poster.events.map(\.event) == [
        .virtualKeyDown(36, []),
        .virtualKeyUp(36, []),
        .virtualKeyUp(36, []),
        .virtualKeyUp(36, []),
    ])
    #expect(fixture.poster.events.allSatisfy {
        $0.pid == fixture.guardValue.pid && $0.marker == fixture.lease.marker
    })
}

@Test func foregroundTakeoverBlindTypeWithoutFocusAuthorityDelegatesToOSFocus() throws {
    // WPS 型场景：takeover 下应用无可读 AX 焦点（guard 无焦点权威 + 活读 .stale）。
    // 无焦点目标的盲打字委托 OS 焦点投递，不再在 preflight 撞 staleSnapshot
    //（2026-09-04 WPS helper 端到端卡点；Python 侧 imeActiveBlindTypeUnderTakeover
    // DelegatesToOSFocusWhenCompatApproved 已定语义，执行层漏跟）。
    let fixture = KeyboardExecutorFixture()
    fixture.focusObservation = .stale
    let blindGuard = fixture.guardValue.replacingKeyboardFocus(nil)
    let entry = keyboardEntry(.type(text: "hi"))
    let prepared = try fixture.executor.preflight(
        expected: blindGuard,
        application: fixture.application,
        marker: fixture.lease.marker,
        entries: [entry]
    )
    let result = fixture.executor.executePrepared(
        sourceIndex: 0,
        from: prepared,
        expected: blindGuard,
        lease: fixture.lease
    )
    #expect(result.error == nil)
    #expect(result.cooperativeError == nil)
    #expect(fixture.poster.events.map(\.event) == [
        .unicodeKeyDown(Array("h".utf16)),
        .unicodeKeyUp(Array("h".utf16)),
        .unicodeKeyDown(Array("i".utf16)),
        .unicodeKeyUp(Array("i".utf16)),
    ])
}

@Test func foregroundTakeoverBlindTypeStillRefusesSecureInputEnabled() throws {
    // 委托 OS 焦点不得绕过系统级安全输入闸：SecureEventInput 开启时照样拒绝。
    let fixture = KeyboardExecutorFixture()
    fixture.focusObservation = .stale
    fixture.secureInput.enabled = true
    let blindGuard = fixture.guardValue.replacingKeyboardFocus(nil)
    let entry = keyboardEntry(.type(text: "hi"))
    #expect(throws: ActionExecutionError.secureInputActive) {
        _ = try fixture.executor.preflight(
            expected: blindGuard,
            application: fixture.application,
            marker: fixture.lease.marker,
            entries: [entry]
        )
    }
}

@Test func takeoverRejectsObservedSecureSubroleWithoutSystemSecureInput() throws {
    let fixture = KeyboardExecutorFixture()
    let secure = makeKeyboardFocusObservation(
        expectedPID: 11, actualPID: 11, identityToken: "secure-field",
        bounds: fixture.expectedFocus.bounds,
        role: BoundedAXStringResult(value: "AXTextField", status: .complete),
        subrole: BoundedAXStringResult(value: "AXSecureTextField", status: .complete),
        enabled: true, containerBounds: fixture.guardValue.focusedAXBounds
    )
    fixture.focusObservation = secure
    let guardValue = deliveryKeyboardFocusGuard(
        base: fixture.guardValue.replacingKeyboardFocus(nil), liveFocus: { secure }
    )
    #expect(throws: ActionExecutionError.secureTarget) {
        _ = try fixture.executor.preflight(
            expected: guardValue, application: fixture.application,
            marker: fixture.lease.marker, entries: [keyboardEntry(.type(text: "no"))]
        )
    }
    #expect(fixture.poster.events.isEmpty)
}

@Test func takeoverBlindTypeStopsWhenFocusBecomesSecureAfterPreflight() throws {
    let fixture = KeyboardExecutorFixture()
    fixture.focusObservation = .stale
    let blindGuard = fixture.guardValue.replacingKeyboardFocus(nil)
    let prepared = try fixture.executor.preflight(
        expected: blindGuard, application: fixture.application,
        marker: fixture.lease.marker, entries: [keyboardEntry(.type(text: "no"))]
    )
    fixture.focusObservation = .authority(KeyboardFocusAuthority(
        identityToken: "secure-field", bounds: fixture.expectedFocus.bounds,
        role: "AXTextField", subrole: "AXSecureTextField"
    ))
    let result = fixture.executor.executePrepared(
        sourceIndex: 0, from: prepared, expected: blindGuard, lease: fixture.lease
    )
    #expect(result.error == .secureTarget)
    #expect(fixture.poster.events.isEmpty)
}

@Test func takeoverPreservesUnavailableAXFocusDelegation() throws {
    let fixture = KeyboardExecutorFixture()
    // Real WPS lookup currently returns this for missing AX focused element.
    fixture.focusObservation = .secureOrIndeterminate
    let blindGuard = fixture.guardValue.replacingKeyboardFocus(nil)
    let prepared = try fixture.executor.preflight(
        expected: blindGuard, application: fixture.application,
        marker: fixture.lease.marker, entries: [keyboardEntry(.type(text: "ok"))]
    )
    let result = fixture.executor.executePrepared(
        sourceIndex: 0, from: prepared, expected: blindGuard, lease: fixture.lease
    )
    #expect(result.error == nil)
    #expect(fixture.poster.events.count == 4)
}

@Test func KeyboardTextContinuityCompletesUnicodeAndRetainsObservationBoundary() throws {
    for changedAt in 0...5 {
        let changed = changedAt > 0
        var continuations = 0
        let fixture = KeyboardExecutorFixture(continuingTextFocus: { expected, wanted in
            #expect(expected.snapshotID == "snapshot")
            continuations += 1
            return KeyboardTextContinuationObservation(focus: .authority(wanted),
                observationRequired: continuations == changedAt)
        })
        let entry = keyboardEntry(.type(text: "A中B", elementRef: "field"), targetKeyboardFocus: fixture.expectedFocus)
        let plan = try fixture.executor.preflight(expected: fixture.guardValue,
            application: fixture.application, marker: fixture.lease.marker, entries: [entry])
        fixture.validator.failureAt = 3 // Old window-only guard cannot prove the popup transition.
        let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
            expected: fixture.guardValue, lease: fixture.lease)
        #expect(result.error == nil)
        #expect(result.lastAcknowledgedAction == 0)
        #expect(result.outcomes.first?.observationRequired == changed)
        #expect(continuations == 5)
        let units: [[UInt16]] = [[65], [0x4e2d], [66]]
        #expect(fixture.poster.events.map(\.event) == units.flatMap {
            [SyntheticInputEvent.unicodeKeyDown($0), .unicodeKeyUp($0)]
        })
        #expect(fixture.poster.events.allSatisfy { $0.pid == fixture.guardValue.pid && $0.marker == fixture.lease.marker })
        #expect(fixture.validator.calls == 2) // Preflight and first down remain strict.
        #expect(fixture.heldInputs.heldCount == 0)
    }
}

@Test func KeyboardTextContinuityCannotAuthorizeFirstDownOrKeypress() throws {
    for textAction in [false, true] {
        var continuations = 0
        let fixture = KeyboardExecutorFixture(continuingTextFocus: { _, wanted in
            continuations += 1
            return KeyboardTextContinuationObservation(focus: .authority(wanted), observationRequired: true)
        })
        let entry = keyboardEntry(textAction ? .type(text: "abc") : .keypress(key: "return"))
        let plan = try fixture.executor.preflight(expected: fixture.guardValue,
            application: fixture.application, marker: fixture.lease.marker, entries: [entry])
        fixture.validator.failureAt = textAction ? 2 : 3
        let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
            expected: fixture.guardValue, lease: fixture.lease)
        #expect(result.error == (textAction ? .staleSnapshot : .unknownOutcome))
        #expect(continuations == 0)
        #expect(fixture.poster.events.count == (textAction ? 0 : 2))
    }
}

@Test func KeyboardTextContinuityRejectsLostOrSecureFieldAfterRelease() throws {
    let other = KeyboardFocusAuthority(identityToken: "other-field",
        bounds: CGRect(x: 20, y: 30, width: 200, height: 100), role: "AXTextArea", subrole: nil)
    for focus: KeyboardFocusObservation in [.stale, .secure, .secureOrIndeterminate, .authority(other)] {
        let fixture = KeyboardExecutorFixture(continuingTextFocus: { _, _ in
            KeyboardTextContinuationObservation(focus: focus, observationRequired: true)
        })
        let entry = keyboardEntry(.type(text: "abc"))
        let plan = try fixture.executor.preflight(expected: fixture.guardValue,
            application: fixture.application, marker: fixture.lease.marker, entries: [entry])
        let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
            expected: fixture.guardValue, lease: fixture.lease)
        #expect(result.error == .unknownOutcome)
        #expect(result.lastAcknowledgedAction == -1)
        #expect(result.outcomes.first?.observationRequired == false)
        #expect(fixture.poster.events.count == 2)
        #expect(fixture.heldInputs.heldCount == 0)
    }
}

@Test func KeyboardTextContinuityCannotBorrowAnotherFieldsAncestry() throws {
    var samples = ["wanted", "other", "wanted"]
    let fixture = KeyboardExecutorFixture(continuingTextFocus: { expected, wanted in
        let proof = provenContinuingTextFocus(expectedPreference: .selectedWindow,
            observedPreference: .containedOverlay, wanted: wanted, windowBounds: expected.bounds,
            readFocused: { samples.isEmpty ? nil : samples.removeFirst() },
            observe: { _ in .authority(wanted) }, belongs: { $0 == "other" }, same: { $0 == $1 })
        return KeyboardTextContinuationObservation(focus: proof ?? .stale, observationRequired: true)
    })
    let entry = keyboardEntry(.type(text: "abc"))
    let plan = try fixture.executor.preflight(expected: fixture.guardValue,
        application: fixture.application, marker: fixture.lease.marker, entries: [entry])
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(result.error == .unknownOutcome)
    #expect(result.lastAcknowledgedAction == -1)
    #expect(fixture.poster.events.count == 2)
    #expect(fixture.heldInputs.heldCount == 0)
}

@Test func KeyboardTextContinuityCannotMaskSecureInputActivityOrReleaseFailure() throws {
    for failure in ["secure", "activity", "release"] {
        let fixture = KeyboardExecutorFixture(
            activity: KeyboardActivity(pauseOnEventCall: failure == "activity" ? 2 : nil),
            continuingTextFocus: { _, wanted in
                KeyboardTextContinuationObservation(focus: .authority(wanted), observationRequired: true)
            })
        if failure == "release" { fixture.poster.failingCalls = [1] }
        if failure == "secure" {
            fixture.poster.afterPost = { if $0 == 0 { fixture.secureInput.enabled = true } }
        }
        let entry = keyboardEntry(.type(text: "abc"))
        let plan = try fixture.executor.preflight(expected: fixture.guardValue,
            application: fixture.application, marker: fixture.lease.marker, entries: [entry])
        let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
            expected: fixture.guardValue, lease: fixture.lease)
        #expect(result.error == .unknownOutcome)
        #expect(result.lastAcknowledgedAction == -1)
        #expect(result.outcomes.first?.observationRequired == false)
        #expect((2...3).contains(fixture.poster.events.count))
    }
}

// Live Edge 152 (2026-09-23): Cmd+L opened the address bar's suggestions before the typed URL
// began. Once this batch's own input has started, the first key of a type or keypress bound to
// that exact field runs the same field proof as continuing text, instead of failing on the
// popup's root flip. The batch's first input stays strict (see the reflow test).
@Test func BoundTextFieldActionsStartThroughAProvenContainedOverlay() throws {
    for keypress in [false, true] {
        var proofs = 0
        var transitions = 0
        let field = KeyboardFocusAuthority(identityToken: "ax:focus",
            bounds: CGRect(x: 20, y: 30, width: 200, height: 100), role: "AXTextField", subrole: nil)
        let fixture = KeyboardExecutorFixture(role: "AXTextField", continuingTextFocus: { _, wanted in
            proofs += 1
            return KeyboardTextContinuationObservation(focus: .authority(wanted), observationRequired: true)
        }, keyTransitionFocus: { _ in
            transitions += 1
            return KeyboardTextContinuationObservation(focus: .authority(field), observationRequired: true)
        })
        let action: NativeAction = keypress
            ? .keypress(key: "return", elementRef: "field") : .type(text: "ab", elementRef: "field")
        let entry = keyboardEntry(action, targetKeyboardFocus: fixture.expectedFocus)
        let plan = try fixture.executor.preflight(expected: fixture.guardValue,
            application: fixture.application, marker: fixture.lease.marker, entries: [entry])
        fixture.validator.failureAt = 2 // The window-only guard cannot prove the popup state.
        let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
            expected: fixture.guardValue, lease: fixture.lease, batchInputStarted: true)
        #expect(result.error == nil)
        #expect(result.lastAcknowledgedAction == 0)
        #expect(result.outcomes.first?.observationRequired == true)
        #expect(fixture.validator.calls == 1)
        #expect(proofs == (keypress ? 1 : 4))
        #expect(transitions == (keypress ? 1 : 0))
        #expect(fixture.poster.events.count == (keypress ? 2 : 4))
    }
}

// Return in an address bar navigates and moves focus into the page. The key reached the proven
// field; the moved focus is a transition to observe, not an unknown outcome.
@Test func BoundKeypressThatMovesFocusIsAcknowledgedForObservation() throws {
    let fixture = KeyboardExecutorFixture(role: "AXTextField")
    let entry = keyboardEntry(.keypress(key: "return", elementRef: "field"),
        targetKeyboardFocus: fixture.expectedFocus)
    let plan = try fixture.executor.preflight(expected: fixture.guardValue,
        application: fixture.application, marker: fixture.lease.marker, entries: [entry])
    fixture.poster.afterPost = { call in
        if call == 1 {
            fixture.focus = KeyboardFocusAuthority(identityToken: "ax:page",
                bounds: CGRect(x: 10, y: 60, width: 400, height: 300), role: "AXWebArea", subrole: nil)
        }
    }
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(result.error == nil)
    #expect(result.lastAcknowledgedAction == 0)
    #expect(result.outcomes.first?.observationRequired == true)
    #expect(fixture.poster.events.count == 2)
}

// Cmd+L opens address suggestions right after the key. When the popup wins the race with the
// post-release check, the delivered key must stay acknowledged rather than become unknown.
@Test func KeyReleaseThatOpensAContainedOverlayIsAnObservedTransition() throws {
    var transitions = 0
    let focus = KeyboardFocusAuthority(identityToken: "ax:focus",
        bounds: CGRect(x: 20, y: 30, width: 200, height: 100), role: "AXTextArea", subrole: nil)
    let fixture = KeyboardExecutorFixture(keyTransitionFocus: { _ in
        transitions += 1
        return KeyboardTextContinuationObservation(focus: .authority(focus), observationRequired: true)
    })
    let entry = keyboardEntry(.keypress(key: "return"))
    let plan = try fixture.executor.preflight(expected: fixture.guardValue,
        application: fixture.application, marker: fixture.lease.marker, entries: [entry])
    fixture.validator.failureAt = 3 // The strict post-release guard would fail on the popup.
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(result.error == nil)
    #expect(result.lastAcknowledgedAction == 0)
    #expect(result.outcomes.first?.observationRequired == true)
    #expect(transitions == 1)
    #expect(fixture.validator.calls == 2) // Preflight and the unbound first down stay strict.
    #expect(fixture.poster.events.count == 2)
}

@Test(arguments: ["return", "enter", "escape", "otherWindow", "changedWindowID", "otherApplication",
                  "plainWindow", "modified", "liveSheet", "unreadableSheets", "secureInput", "userActivity"])
func attachedSheetKeyReleaseRequiresTheRecordedParent(scenario: String) throws {
    let key = ["enter", "escape"].contains(scenario) ? scenario : "return"
    let modifiers = scenario == "modified" ? ["command"] : []
    var frontmostPID: pid_t = 11
    var focused = "sheet"
    var parentID: CGWindowID = 55
    var sheetStillAttached = true
    let witness = {
        sheetDismissalWitness(sheet: "sheet", pid: 11,
            attachedParent: { scenario == "plainWindow" ? nil : "parent" },
            same: ==, windowID: { _ in parentID }, frontmostPID: { frontmostPID },
            sheetIsInvalid: { scenario == "escape" && !sheetStillAttached },
            currentSheets: { _ in
                if scenario == "unreadableSheets" || scenario == "escape" { return nil }
                return sheetStillAttached ? ["sheet"] : []
            }, focusedWindow: { focused })
    }
    let fixture = KeyboardExecutorFixture(
        keyChords: Set(["return", "escape", "command+return"].compactMap(ApprovedKeyChord.init(rawValue:))),
        keyTransitionFocus: { _ in throw ActionExecutionError.targetNotFrontmost },
        captureSheetDismissal: witness
    )
    fixture.poster.afterPost = { call in
        guard call == 1 else { return }
        sheetStillAttached = scenario == "liveSheet"
        focused = scenario == "otherWindow" ? "sibling" : "parent"
        if scenario == "changedWindowID" { parentID += 1 }
        if scenario == "otherApplication" { frontmostPID = 12 }
        if scenario == "secureInput" { fixture.secureInput.enabled = true }
        if scenario == "userActivity" { fixture.activity.paused = true }
    }
    let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
        marker: fixture.lease.marker, entries: [keyboardEntry(.keypress(key: key, modifiers: modifiers))])
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(fixture.poster.events.count == 2)
    if ["return", "enter", "escape"].contains(scenario) {
        #expect(result.error == nil)
        #expect(result.lastAcknowledgedAction == 0)
        #expect(result.outcomes.first?.ok == true)
        #expect(result.outcomes.first?.effectVerification == .unverified)
        #expect(result.outcomes.first?.observationRequired == true)
        #expect(encodedKeyTransition(result.outcomes.first) == .string("sheet_parent"))
    } else {
        #expect(result.error == .unknownOutcome)
        #expect(result.lastAcknowledgedAction == -1)
        #expect(result.outcomes.first?.observationRequired == false)
        #expect(result.cooperativeError == (scenario == "userActivity" ? .userActivityPaused : nil))
    }
}

@Test(arguments: ["attached", "otherWindow", "nested", "changedWindowID", "targetGone",
                  "otherApplication", "text", "late", "secureInput", "userActivity"])
func keyReleaseOpeningAnAttachedSheetRequiresTheOriginalWindow(scenario: String) throws {
    var frontmostPID: pid_t = 11
    var focused = "target"
    var targetID: CGWindowID? = 55
    let focus = KeyboardFocusAuthority(identityToken: "ax:focus",
        bounds: CGRect(x: 20, y: 30, width: 200, height: 100), role: "AXTextArea", subrole: nil)
    var captures = 0
    let fixture = KeyboardExecutorFixture(
        keyChords: [ApprovedKeyChord(rawValue: "command+shift+g")!],
        keyTransitionFocus: { _ in
            if scenario == "late" {
                return KeyboardTextContinuationObservation(focus: .authority(focus), observationRequired: false)
            }
            throw ActionExecutionError.targetNotFrontmost
        },
        captureSheetOpening: {
            captures += 1
            // Explicit element types keep this generic call within the type checker's limits on Swift 6.3.
            let attachedRoot: (String) -> String? = {
                $0 == "sheet" ? (scenario == "otherWindow" ? "sibling" : "target") : nil
            }
            let directParent: (String) -> String? = {
                $0 == "sheet" ? (scenario == "nested" ? "intermediate" : "target") : nil
            }
            return sheetOpeningWitness(target: "target" as String, pid: 11,
                same: { (lhs: String, rhs: String) in lhs == rhs }, windowID: { (_: String) in targetID },
                frontmostPID: { frontmostPID }, focusedWindow: { focused },
                attachedRoot: attachedRoot, directParent: directParent)
        }
    )
    let secureInput = fixture.secureInput
    let activity = fixture.activity
    fixture.poster.afterPost = { call in
        guard call == 1 else { return }
        if scenario != "late" { focused = "sheet" }
        if scenario == "changedWindowID" { targetID = 56 }
        if scenario == "targetGone" { targetID = nil }
        if scenario == "otherApplication" { frontmostPID = 12 }
        if scenario == "secureInput" { secureInput.enabled = true }
        if scenario == "userActivity" { activity.paused = true }
    }
    let action: NativeAction = scenario == "text" ? .type(text: "a") : .keypress(key: "g", modifiers: ["command", "shift"])
    let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
        marker: fixture.lease.marker, entries: [keyboardEntry(action)])
    if scenario == "text" { fixture.validator.failureAt = 3 }
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(fixture.poster.events.count == 2)
    if scenario == "attached" || scenario == "late" {
        #expect(result.error == nil)
        #expect(result.lastAcknowledgedAction == 0)
        #expect(result.outcomes.first?.ok == true)
        #expect(result.outcomes.first?.effectVerification == (scenario == "attached" ? .unverified : nil))
        #expect(result.outcomes.first?.observationRequired == (scenario == "attached"))
        #expect(encodedKeyTransition(result.outcomes.first) == (scenario == "attached" ? .string("attached_sheet") : nil))
    } else {
        #expect(result.error == .unknownOutcome)
        #expect(result.lastAcknowledgedAction == -1)
        #expect(result.outcomes.first?.observationRequired == false)
        #expect(result.cooperativeError == (scenario == "userActivity" ? .userActivityPaused : nil))
        if scenario == "text" { #expect(captures == 0) }
    }
}

@Test(arguments: ["newWindow", "existingWindow", "sheet", "otherOwner", "otherApplication",
                  "targetGone", "changedTargetID", "unknownInventory", "secureInput", "userActivity"])
func keyReleaseOpeningANewWindowRequiresANewOwnedWindow(scenario: String) throws {
    var frontmostPID: pid_t = 11
    var focused = "target"
    var targetID: CGWindowID? = 55
    var inventory: Set<CGWindowID>? = scenario == "unknownInventory" ? nil : [55, 56]
    let fixture = KeyboardExecutorFixture(
        keyChords: [ApprovedKeyChord(rawValue: "command+shift+s")!],
        keyTransitionFocus: { _ in throw ActionExecutionError.targetNotFrontmost },
        captureWindowOpening: {
            windowOpeningWitness(target: "target", pid: 11,
                windowID: { element in
                    if element == "target" { return targetID }
                    return element == "existing" ? 56 : 57
                },
                applicationWindowIDs: { inventory },
                frontmostPID: { frontmostPID }, focusedWindow: { focused },
                isOwnedWindow: { element in element != "sheet" && element != "unowned" })
        }
    )
    let secureInput = fixture.secureInput
    let activity = fixture.activity
    fixture.poster.afterPost = { call in
        guard call == 1 else { return }
        // The inventory is sampled before down. Reading it here would include the new window.
        inventory?.insert(57)
        focused = switch scenario {
        case "existingWindow": "existing"
        case "sheet": "sheet"
        case "otherOwner": "unowned"
        default: "new"
        }
        if scenario == "otherApplication" { frontmostPID = 12 }
        if scenario == "targetGone" { targetID = nil }
        if scenario == "changedTargetID" { targetID = 58 }
        if scenario == "secureInput" { secureInput.enabled = true }
        if scenario == "userActivity" { activity.paused = true }
    }
    let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
        marker: fixture.lease.marker, entries: [keyboardEntry(.keypress(key: "s", modifiers: ["command", "shift"]))])
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(fixture.poster.events.count == 2)
    if scenario == "newWindow" {
        #expect(result.error == nil)
        #expect(result.lastAcknowledgedAction == 0)
        #expect(result.outcomes.first?.ok == true)
        #expect(result.outcomes.first?.effectVerification == .unverified)
        #expect(result.outcomes.first?.observationRequired == true)
        #expect(encodedKeyTransition(result.outcomes.first) == .string("new_window"))
    } else {
        #expect(result.error == .unknownOutcome)
        #expect(result.lastAcknowledgedAction == -1)
        #expect(encodedKeyTransition(result.outcomes.first) == nil)
        #expect(result.cooperativeError == (scenario == "userActivity" ? .userActivityPaused : nil))
    }
}

private func encodedKeyTransition(_ outcome: ActionOutcome?) -> JSONValue? {
    guard case let .object(fields) = outcome?.asJSON() else { return nil }
    return fields["key_transition"]
}

private let dispatchSample = "🙂👨‍👩‍👧‍👦e\u{301}\r\n\ta" + String(repeating: "\u{301}", count: 25) + "z"

private func executeDispatchTest(_ fixture: KeyboardExecutorFixture, action: NativeAction,
                                 witness: AXKeyboardRangeWitness? = nil) throws -> PIDTargetedActionResult {
    let entry = keyboardEntry(action, targetKeyboardFocus: fixture.expectedFocus)
    let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
        marker: fixture.lease.marker, entries: [entry])
    return fixture.executor.executePrepared(sourceIndex: 0, from: plan, expected: fixture.guardValue,
        lease: fixture.lease, rangeWitness: witness)
}

private func checkTextDispatch(_ result: PIDTargetedActionResult, stage: KeyboardFailureStage,
                               started: Bool, dispatched: Int, uncertain: Int) throws {
    let diagnostics = try #require(result.outcomes.first?.inputDiagnostics)
    #expect(diagnostics.stage == stage)
    #expect(diagnostics.inputMayHaveStarted == started)
    guard case let .object(fields) = diagnostics.asJSON() else { Issue.record("missing diagnostics"); return }
    #expect(fields["dispatched_characters"] == .number(Double(dispatched)))
    #expect(fields["uncertain_characters"] == .number(Double(uncertain)))
}

@Test func textDispatchCountsAtFirstThirdAndFifthChunk() throws {
    let first = KeyboardExecutorFixture(experimentalUnicodeChunkGraphemes: 8)
    first.validator.failureAt = 2 // Preflight passed, first key down has not run.
    let type = NativeAction.type(text: dispatchSample)
    try checkTextDispatch(executeDispatchTest(first, action: type),
        stage: .beforeKeyDown, started: false, dispatched: 0, uncertain: 0)

    let third = KeyboardExecutorFixture(experimentalUnicodeChunkGraphemes: 8)
    third.poster.startedFailingCalls = [4] // The tab key down may have been posted.
    try checkTextDispatch(executeDispatchTest(third, action: type),
        stage: .keyDown, started: true, dispatched: 12, uncertain: 1)

    let fifth = KeyboardExecutorFixture(experimentalUnicodeChunkGraphemes: 8)
    fifth.poster.afterPost = { if $0 == 9 { fifth.secureInput.enabled = true } }
    try checkTextDispatch(executeDispatchTest(fifth, action: type),
        stage: .afterKeyUp, started: true, dispatched: 40, uncertain: 0)
}

@Test func textDispatchUsesTheFailingChunksOwnInputStartedFlag() throws {
    let first = KeyboardExecutorFixture()
    first.poster.failingCalls = [0]
    try checkTextDispatch(executeDispatchTest(first, action: .type(text: "x")),
        stage: .keyDown, started: false, dispatched: 0, uncertain: 0)

    let second = KeyboardExecutorFixture(experimentalUnicodeChunkGraphemes: 8)
    second.poster.failingCalls = [2]
    try checkTextDispatch(executeDispatchTest(second, action: .type(text: dispatchSample)),
        stage: .keyDown, started: true, dispatched: 10, uncertain: 0)
}

@Test func textDispatchAtUserPauseInSecondChunk() throws {
    let fixture = KeyboardExecutorFixture(activity: KeyboardActivity(pauseOnEventCall: 3),
        experimentalUnicodeChunkGraphemes: 8)
    let result = try executeDispatchTest(fixture, action: .type(text: dispatchSample))
    #expect(result.cooperativeError == .userActivityPaused)
    try checkTextDispatch(result, stage: .beforeKeyDown, started: true, dispatched: 10, uncertain: 0)
}

@Test func textDispatchAtReleaseFailureAndPauseAfterRelease() throws {
    let release = KeyboardExecutorFixture(experimentalUnicodeChunkGraphemes: 8)
    release.poster.failingCalls = [3] // Second chunk's key up.
    try checkTextDispatch(executeDispatchTest(release, action: .type(text: dispatchSample)),
        stage: .keyUp, started: true, dispatched: 10, uncertain: 2)

    let pause = KeyboardExecutorFixture(activity: KeyboardActivity(pauseOnEventCall: 4),
        experimentalUnicodeChunkGraphemes: 8)
    let result = try executeDispatchTest(pause, action: .type(text: dispatchSample))
    #expect(result.cooperativeError == .userActivityPaused)
    try checkTextDispatch(result, stage: .afterKeyUp, started: true, dispatched: 12, uncertain: 0)
}

@Test func textDispatchAtRangeWitnessHandoff() throws {
    let fixture = KeyboardExecutorFixture()
    let action = try NativeAction.parse(.object(["type": .string("type"), "element_ref": .string("field"),
        "target_text": .string("old"), "text": .string("e\u{301}🙂")]))
    let result = try executeDispatchTest(fixture, action: action, witness: AXKeyboardRangeWitness(
        beforeInput: {}, afterInput: { fixture.activity.paused = true; return true }))
    #expect(result.cooperativeError == .userActivityPaused && result.error == .unknownOutcome)
    try checkTextDispatch(result, stage: .afterKeyUp, started: true, dispatched: 3, uncertain: 0)
}

@Test(arguments: [false, true])
func textDispatchRangeMismatchOmitsFailureDiagnostics(witnessThrows: Bool) throws {
    let fixture = KeyboardExecutorFixture()
    let action = try NativeAction.parse(.object(["type": .string("type"), "element_ref": .string("field"),
        "target_text": .string("old"), "text": .string("new")]))
    let result = try executeDispatchTest(fixture, action: action, witness: AXKeyboardRangeWitness(
        beforeInput: {}, afterInput: { if witnessThrows { throw ActionExecutionError.staleSnapshot }; return false }))
    #expect(result.error == nil && result.lastAcknowledgedAction == 0)
    #expect(result.outcomes.first?.asJSON() == .object(["index": .number(0), "ok": .bool(true),
        "effect_verification": .string("unverified"), "observation_required": .bool(true)]))
}

@Test func textDispatchKeypressOmitsCharacterCounts() throws {
    let fixture = KeyboardExecutorFixture()
    fixture.poster.startedFailingCalls = [0]
    let result = try executeDispatchTest(fixture, action: .keypress(key: "return"))
    let diagnostics = try #require(result.outcomes.first?.inputDiagnostics)
    guard case let .object(fields) = diagnostics.asJSON() else { Issue.record("missing diagnostics"); return }
    #expect(fields["dispatched_characters"] == nil && fields["uncertain_characters"] == nil)
}

@Test func textDispatchChunksPreserveGraphemeBoundariesAndScalarPrefixes() throws {
    let fixture = KeyboardExecutorFixture(experimentalUnicodeChunkGraphemes: 8)
    let result = try executeDispatchTest(fixture, action: .type(text: dispatchSample))
    #expect(result.outcomes.first?.ok == true)
    let chunks = fixture.poster.events.compactMap { posted -> String? in
        switch posted.event {
        case let .unicodeKeyDown(units): return String(decoding: units, as: UTF16.self)
        case .virtualKeyDown(36, .maskShift): return "\r\n"
        default: return nil
        }
    }
    let lengths = chunks.map { $0.unicodeScalars.count }
    #expect(lengths == [10, 2, 1, 26, 1])
    #expect(lengths.reduce(0, +) == dispatchSample.unicodeScalars.count)
    var prefix = ""
    var characterCount = 0
    for chunk in chunks {
        prefix += chunk
        characterCount += chunk.count
        #expect(prefix.utf8.elementsEqual(dispatchSample.prefix(characterCount).utf8))
    }
}

@Test func boundFocusMismatchLogsOnlyRolesAndValidationFlags() throws {
    let logURL = URL(fileURLWithPath: "/tmp/astra-sipp-diagnostics.log")
    let start = (try? logURL.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
    var reads = 0
    let fixture = KeyboardExecutorFixture(continuingTextFocus: { _, wanted in
        reads += 1
        let option = KeyboardFocusAuthority(identityToken: "ax:other", bounds: wanted.bounds,
            role: "AXRow", subrole: "AXOutlineRow")
        return KeyboardTextContinuationObservation(focus: .authority(reads == 1 ? wanted : option),
            observationRequired: false)
    })
    let result = try executeDispatchTest(fixture, action: .type(text: "xy", elementRef: "field"))
    #expect(result.error == .unknownOutcome)
    #expect(result.outcomes.first?.inputDiagnostics?.cause == .inputFocusRequired)
    #expect(fixture.poster.events.map(\.event) == [.unicodeKeyDown([120]), .unicodeKeyUp([120])])

    let handle = try FileHandle(forReadingFrom: logURL)
    defer { try? handle.close() }
    try handle.seek(toOffset: UInt64(start))
    let appended = String(decoding: try handle.readToEnd() ?? Data(), as: UTF8.self)
    let expected = "KEY-VALIDATE bound focus mismatch wantedRole=AXTextArea wantedSubrole=nil"
        + " observedRole=AXRow observedSubrole=AXOutlineRow sameIdentity=false geometryTrusted=true textTransition=true"
    #expect(appended.split(separator: "\n").contains { $0.hasSuffix(" " + expected) })
}

private final class KeyboardExecutorFixture {
    let application = PIDTargetApplication(bundleIdentifier: "com.example.Editor", version: "1.2.3")
    let expectedFocus: KeyboardFocusAuthority
    private let focusState: KeyboardFocusState
    var focus: KeyboardFocusAuthority {
        get { focusState.value }
        set { focusState.value = newValue }
    }
    var focusObservation: KeyboardFocusObservation {
        get { focusState.observation }
        set { focusState.observation = newValue }
    }
    let guardValue: ActionGuard
    let poster = RecordingKeyboardPoster()
    let validator = RecordingKeyboardValidator()
    let secureInput = KeyboardSecureInput()
    let activity: KeyboardActivity
    let heldInputs = HeldInputRegistry()
    let executor: ForegroundKeyboardExecutor
    var lease: UserActivitySessionLease { activity.lease }

    init(
        role: String = "AXTextArea",
        genericForegroundEnabled: Bool = false,
        emptyRegistry: Bool = false,
        subrole: String? = nil,
        keyChords: Set<ApprovedKeyChord> = [ApprovedKeyChord(rawValue: "command+a")!, ApprovedKeyChord(rawValue: "return")!],
        allowTextEntry: Bool = true,
        activity: KeyboardActivity = KeyboardActivity(),
        clockValues: [TimeInterval] = [0],
        clockStep: TimeInterval = 0,
        continuingTextFocus: ForegroundKeyboardExecutor.ContinuingTextFocusLookup? = nil,
        keyTransitionFocus: ForegroundKeyboardExecutor.KeyTransitionFocusLookup? = nil,
        captureSheetDismissal: (() -> (() -> Bool)?)? = nil,
        captureSheetOpening: (() -> (() -> Bool)?)? = nil,
        captureWindowOpening: (() -> (() -> Bool)?)? = nil,
        experimentalUnicodeChunkGraphemes: Int = 1,
        keyboardLayout: @escaping KeyboardLayout.Reader = { .testUS }
    ) {
        self.activity = activity
        expectedFocus = KeyboardFocusAuthority(
            identityToken: "ax:focus",
            bounds: CGRect(x: 20, y: 30, width: 200, height: 100),
            role: role,
            subrole: subrole
        )
        let focusState = KeyboardFocusState(expectedFocus)
        self.focusState = focusState
        guardValue = ActionGuard(
            pid: 11,
            windowID: 22,
            bounds: CGRect(x: 0, y: 0, width: 500, height: 400),
            axIdentity: 33,
            focusedAXIdentity: 33,
            focusedAXBounds: CGRect(x: 0, y: 0, width: 500, height: 400),
            keyboardFocus: expectedFocus,
            snapshotID: "snapshot",
            interactionMode: .foregroundTakeover
        )
        let registry = PIDInputCompatibilityRegistry(cells: [
            PIDInputCompatibilityCell(
                bundleIdentifier: application.bundleIdentifier,
                version: application.version,
                backend: .foregroundKeyboard,
                action: .text,
                allowedKeyChords: keyChords,
                allowTextEntry: allowTextEntry
            ),
        ])
        var clock = clockValues
        var last = clockValues.last ?? 0
        executor = ForegroundKeyboardExecutor(
            poster: poster,
            compatibility: emptyRegistry ? PIDInputCompatibilityRegistry() : registry,
            genericForegroundEnabled: genericForegroundEnabled,
            activity: activity,
            validator: validator,
            secureInput: secureInput,
            heldInputs: heldInputs,
            focus: { focusState.observation },
            continuingTextFocus: continuingTextFocus,
            keyTransitionFocus: keyTransitionFocus,
            captureSheetDismissal: captureSheetDismissal,
            captureSheetOpening: captureSheetOpening,
            captureWindowOpening: captureWindowOpening,
            now: {
                if !clock.isEmpty { last = clock.removeFirst() }
                defer { last += clockStep }
                return last
            },
            experimentalUnicodeChunkGraphemes: experimentalUnicodeChunkGraphemes,
            keyboardLayout: keyboardLayout
        )
    }
}

private final class KeyboardFocusState {
    var observation: KeyboardFocusObservation
    var value: KeyboardFocusAuthority {
        get { observation.authority! }
        set { observation = .authority(newValue) }
    }
    init(_ value: KeyboardFocusAuthority) { observation = .authority(value) }
}

private func keyboardEntry(
    _ action: NativeAction,
    sourceIndex: Int = 0,
    targetKeyboardFocus: KeyboardFocusAuthority? = nil
) -> PlannedDispatchEntry {
    PlannedDispatchEntry(
        sourceIndex: sourceIndex,
        source: action,
        backend: .foregroundKeyboard,
        actionClass: .text,
        resolved: nil,
        targetKeyboardFocus: targetKeyboardFocus
    )
}

private final class KeyboardSecureInput: SecureInputDetecting {
    var enabled = false
    func isSecureInputEnabled() -> Bool { enabled }
}

private final class RecordingKeyboardPoster: PIDTargetedInputPosting {
    struct Posted {
        let event: SyntheticInputEvent
        let pid: pid_t
        let marker: UInt64
    }
    var events: [Posted] = []
    var failingCalls: Set<Int> = []
    var startedFailingCalls: Set<Int> = []
    var unknownFailingCalls: Set<Int> = []
    var afterPost: ((Int) -> Void)?
    func preflight(targetPID: pid_t, marker: UInt64) -> Bool { targetPID > 0 && marker != 0 }
    func post(_ event: SyntheticInputEvent, to targetPID: pid_t, marker: UInt64) throws {
        let call = events.count
        events.append(Posted(event: event, pid: targetPID, marker: marker))
        afterPost?(call)
        if unknownFailingCalls.contains(call) {
            throw RecordingKeyboardPosterError.failed
        }
        if startedFailingCalls.contains(call) {
            throw SyntheticInputFailure(error: .helperFailed, inputStarted: true)
        }
        if failingCalls.contains(call) {
            throw SyntheticInputFailure(error: .helperFailed, inputStarted: false)
        }
    }
}

private enum RecordingKeyboardPosterError: Error {
    case failed
}

private final class RecordingKeyboardValidator: PIDActionGuardValidating {
    var calls = 0
    var failureAt: Int?
    var observation: KeyboardFocusObservation?
    func revalidateAndObserveFocus(expected: ActionGuard, point: CGPoint?) throws -> KeyboardFocusObservation? {
        try revalidate(expected: expected, point: point)
        return observation
    }
    func revalidate(expected _: ActionGuard, point _: CGPoint?) throws {
        calls += 1
        if calls == failureAt { throw ActionExecutionError.staleSnapshot }
    }
}

private final class KeyboardActivity: UserActivityMonitoring {
    let lease = UserActivitySessionLease(marker: 0xfeed_beef)
    let scope = HeldInputScope.cooperative(marker: 0xfeed_beef, generation: UUID())
    var paused = false
    var eventCalls = 0
    let pauseOnEventCall: Int?

    init(pauseOnEventCall: Int? = nil) { self.pauseOnEventCall = pauseOnEventCall }
    func arm(marker _: UInt64, notification _: UserActivityPauseSignal) throws -> UserActivitySessionLease { lease }
    func beginFragment(lease _: UserActivitySessionLease) throws {}
    func endFragment(lease _: UserActivitySessionLease) {}
    func assertNotPaused(lease candidate: UserActivitySessionLease) throws {
        guard candidate === lease, !paused else { throw UserActivityMonitoringError.paused }
    }
    func heldInputScope(lease candidate: UserActivitySessionLease) throws -> HeldInputScope {
        try assertNotPaused(lease: candidate)
        return scope
    }
    func performPIDEvent(
        lease candidate: UserActivitySessionLease,
        validate: () throws -> Void,
        mutation: () throws -> Void
    ) throws {
        eventCalls += 1
        if eventCalls == pauseOnEventCall { paused = true }
        try assertNotPaused(lease: candidate)
        try validate()
        try assertNotPaused(lease: candidate)
        try mutation()
    }
    func performPIDCleanup(lease _: UserActivitySessionLease, _ cleanup: () throws -> Void) throws { try cleanup() }
    func cleanupHeldInputs(lease _: UserActivitySessionLease) throws -> HeldInputCleanupResult {
        HeldInputCleanupResult(attempted: 0, released: 0, failed: 0)
    }
    func disarm(lease _: UserActivitySessionLease) throws -> Bool { paused }
}

@Test func foregroundKeyboardEarlierWaitDoesNotConsumeNewActionBudget() throws {
    let fixture = KeyboardExecutorFixture(clockValues: [0, 11, 11, 11])
    let prepared = try fixture.executor.preflight(expected: fixture.guardValue,
        application: fixture.application, marker: fixture.lease.marker,
        entries: [keyboardEntry(.keypress(key: "return"))])
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: prepared,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(result.error == nil)
    #expect(fixture.poster.events.count == 2)
}

@Test func foregroundUnicodeChunksRequireExplicitInternalOptIn() throws {
    let fixture = KeyboardExecutorFixture(experimentalUnicodeChunkGraphemes: 2)
    let entry = keyboardEntry(.type(text: "a中🙂b"))
    let prepared = try fixture.executor.preflight(expected: fixture.guardValue,
        application: fixture.application, marker: fixture.lease.marker, entries: [entry])
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: prepared,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(result.error == nil)
    #expect(fixture.poster.events.map(\.event) == [
        .unicodeKeyDown(Array("a中".utf16)), .unicodeKeyUp(Array("a中".utf16)),
        .unicodeKeyDown(Array("🙂b".utf16)), .unicodeKeyUp(Array("🙂b".utf16)),
    ])
}

@Test func foregroundKeyboardReusesOnlyThisGuardFocusObservation() throws {
    let fixture = KeyboardExecutorFixture()
    fixture.validator.observation = .authority(fixture.expectedFocus)
    fixture.focusObservation = .stale // Separate lookup must not be used.
    let plan = try fixture.executor.preflight(expected: fixture.guardValue,
        application: fixture.application, marker: fixture.lease.marker,
        entries: [keyboardEntry(.type(text: "a"))])
    fixture.poster.afterPost = { _ in fixture.validator.observation = .secure }
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(result.error == .unknownOutcome)
    #expect(fixture.poster.events.count == 2) // down then cleanup up, no replay
}

@Test func foregroundKeyboardSlowGuardCannotPostAfterActionDeadline() throws {
    let fixture = KeyboardExecutorFixture(clockValues: [0, 0, 0, 11])
    let plan = try fixture.executor.preflight(expected: fixture.guardValue,
        application: fixture.application, marker: fixture.lease.marker,
        entries: [keyboardEntry(.type(text: "a"))])
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(result.error == .actionTimeout)
    #expect(fixture.poster.events.isEmpty)
}


@Test func genericForegroundKeyboardUnknownAppKeepsSecureInputGuard() throws {
    let fixture = KeyboardExecutorFixture(genericForegroundEnabled: true, emptyRegistry: true)
    let entries = [keyboardEntry(.type(text: "Astra 泛用测试"))]
    let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
        marker: fixture.lease.marker, entries: entries)
    fixture.secureInput.enabled = true
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(result.error == .secureInputActive)
    #expect(fixture.poster.events.isEmpty)
}

@Test func genericForegroundKeyboardDoesNotEnableBackgroundExecution() throws {
    let fixture = KeyboardExecutorFixture(genericForegroundEnabled: true, emptyRegistry: true)
    let foreground = fixture.guardValue
    let background = ActionGuard(pid: foreground.pid, windowID: foreground.windowID,
        bounds: foreground.bounds, axIdentity: foreground.axIdentity,
        snapshotID: foreground.snapshotID, interactionMode: .background)
    #expect(throws: ForegroundKeyboardFailure.compatibilityDisabled) {
        _ = try fixture.executor.preflight(expected: background, application: fixture.application,
            marker: fixture.lease.marker, entries: [keyboardEntry(.type(text: "Astra"))])
    }
}


@Test func foregroundChunkedLongTextFitsBudgetAndPreservesGraphemes() throws {
    let text = String(repeating: "Matrix 中文🙂e\u{301} ", count: 40)
    let fixture = KeyboardExecutorFixture(clockStep: 0.005, experimentalUnicodeChunkGraphemes: 8)
    let plan = try fixture.executor.preflight(expected: fixture.guardValue,
        application: fixture.application, marker: fixture.lease.marker,
        entries: [keyboardEntry(.type(text: text))])
    let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
        expected: fixture.guardValue, lease: fixture.lease)
    #expect(result.error == nil)
    var delivered: [UInt16] = []
    for recorded in fixture.poster.events {
        if case let .unicodeKeyDown(units) = recorded.event {
            #expect(units.count <= 20)
            delivered.append(contentsOf: units)
        }
    }
    #expect(String(decoding: delivered, as: UTF16.self) == text)
    #expect(fixture.poster.events.count < text.count)
}

@Test func textReflowToAnOwnedEdgeEditorKeepsItsLiveFocusProof() throws {
    for owner in [true, false] {
        let fixture = KeyboardExecutorFixture()
        let window = fixture.guardValue.focusedAXBounds
        let edge = CGRect(x: window.minX, y: 24, width: window.width, height: 110)
        let entry = keyboardEntry(.type(text: "AB"), targetKeyboardFocus: fixture.expectedFocus)
        let plan = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
            marker: fixture.lease.marker, entries: [entry])
        fixture.poster.afterPost = { count in
            guard count == 0 else { return }
            fixture.focusObservation = makeKeyboardFocusObservation(expectedPID: 11, actualPID: 11,
                identityToken: fixture.expectedFocus.identityToken, bounds: edge,
                role: .init(value: "AXTextArea", status: .complete), subrole: .init(value: nil, status: .complete),
                enabled: true, containerBounds: window, ownsEdgeAlignedEditor: { owner })
        }
        let result = fixture.executor.executePrepared(sourceIndex: 0, from: plan,
            expected: fixture.guardValue, lease: fixture.lease)
        #expect((result.error == nil) == owner)
        #expect(fixture.heldInputs.heldCount == 0)
    }
}

extension KeyboardLayout {
    static let testUS = KeyboardLayout(plain: [0: "a", 1: "s", 5: "g", 6: "z", 8: "c", 12: "q", 16: "y", 40: "k"])
}

@Test func layoutSpecificApprovedKeysUseTheirActualPhysicalCodes() throws {
    for (key, map, expected) in [
        ("a", KeyboardLayout(plain: [0: "q", 12: "a"]), CGKeyCode(12)),
        ("z", KeyboardLayout(plain: [6: "y", 16: "z"]), CGKeyCode(16)),
        ("z", KeyboardLayout(plain: [6: ";", 44: "z"], command: [6: "z", 44: "/"]), CGKeyCode(6)),
    ] {
        let fixture = KeyboardExecutorFixture(genericForegroundEnabled: true, keyboardLayout: { map })
        let prepared = try fixture.executor.preflight(
            expected: fixture.guardValue, application: fixture.application, marker: fixture.lease.marker,
            entries: [keyboardEntry(.keypress(key: key, modifiers: ["command"]))]
        )
        let result = fixture.executor.executePrepared(
            sourceIndex: 0, from: prepared, expected: fixture.guardValue, lease: fixture.lease
        )
        #expect(result.error == nil)
        #expect(fixture.poster.events.map(\.event) == [
            .virtualKeyDown(expected, .maskCommand), .virtualKeyUp(expected, .maskCommand)
        ])
    }
}

@Test func layoutSpecificUncertainOrChangedMappingsCannotDispatch() throws {
    let entries = [keyboardEntry(.keypress(key: "a", modifiers: ["command"]))]
    for candidate in [nil, KeyboardLayout(plain: [0: "q"]), KeyboardLayout(plain: [0: "a", 12: "a"])] {
        let fixture = KeyboardExecutorFixture(keyboardLayout: { candidate })
        #expect(throws: (any Error).self) {
            try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
                                            marker: fixture.lease.marker, entries: entries)
        }
        #expect(fixture.poster.events.isEmpty)
    }
    var current = KeyboardLayout.testUS
    let fixture = KeyboardExecutorFixture(keyboardLayout: { current })
    let prepared = try fixture.executor.preflight(expected: fixture.guardValue, application: fixture.application,
                                                   marker: fixture.lease.marker, entries: entries)
    current = KeyboardLayout(plain: [0: "q", 12: "a"])
    let result = fixture.executor.executePrepared(
        sourceIndex: 0, from: prepared, expected: fixture.guardValue, lease: fixture.lease
    )
    #expect(result.error != nil)
    #expect(fixture.poster.events.isEmpty)
    #expect(fixture.heldInputs.heldCount == 0)
}

@Test func layoutSpecificDigitAndPunctuationNeverAddModifiersOrGuessAPhysicalKey() throws {
    let french = KeyboardLayout(plain: [18: "&"], shifted: [18: "1"])
    let ime = KeyboardLayout(plain: [:], command: [43: ",", 47: "."])
    for (key, layout, modifiers, code, flags) in [
        ("1", french, ["command", "shift"], CGKeyCode(18), CGEventFlags([.maskCommand, .maskShift])),
        (",", ime, ["command"], CGKeyCode(43), CGEventFlags.maskCommand),
        (".", ime, ["command"], CGKeyCode(47), CGEventFlags.maskCommand),
    ] {
        let fixture = KeyboardExecutorFixture(genericForegroundEnabled: true, keyboardLayout: { layout })
        let prepared = try fixture.executor.preflight(
            expected: fixture.guardValue, application: fixture.application, marker: fixture.lease.marker,
            entries: [keyboardEntry(.keypress(key: key, modifiers: modifiers))]
        )
        let result = fixture.executor.executePrepared(
            sourceIndex: 0, from: prepared, expected: fixture.guardValue, lease: fixture.lease
        )
        #expect(result.error == nil)
        #expect(fixture.poster.events.map(\.event) == [.virtualKeyDown(code, flags), .virtualKeyUp(code, flags)])
    }
    for (key, layout, modifiers) in [
        ("1", french, ["command"]),
        (",", ime, ["control"]),
        (",", KeyboardLayout(plain: [:], command: [43: ",", 44: ","]), ["command"]),
        ("，", ime, ["command"]),
    ] {
        let fixture = KeyboardExecutorFixture(genericForegroundEnabled: true, keyboardLayout: { layout })
        #expect(throws: (any Error).self) {
            try fixture.executor.preflight(
                expected: fixture.guardValue, application: fixture.application, marker: fixture.lease.marker,
                entries: [keyboardEntry(.keypress(key: key, modifiers: modifiers))]
            )
        }
        #expect(fixture.poster.events.isEmpty)
    }
}
