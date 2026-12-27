@testable import AstraMacComputerHelperCore
import ApplicationServices
import Carbon.HIToolbox
import CoreGraphics
import Foundation
import Testing

@Test @MainActor func layoutSpecificMacOSTablesTranslateLettersWithoutSelectingAnInputSource() throws {
    for (id, key, expected) in [
        ("French", "a", 12), ("German", "z", 16), ("US", "a", 0), ("ABC", "y", 16),
        ("DVORAK-QWERTYCMD", "z", 6),
    ] {
        let attributes = [kTISPropertyInputSourceID as String: "com.apple.keylayout.\(id)"] as CFDictionary
        let sources = TISCreateInputSourceList(attributes, true)?.takeRetainedValue() as? [TISInputSource]
        // This is a read-only check of layouts supplied by the running version of macOS.
        // The synthetic tests exercise the same cases even on hosts without all the layouts.
        guard let source = sources?.first else { continue }
        let layout = try #require(KeyboardLayout.read(source))
        let code = KeyboardLayout.shortcut(key, command: true, shift: false, read: { layout })
        #expect(code == CGKeyCode(expected))
        #expect(menuNameForVirtualKey(expected, command: true, read: { layout }) == key)
        if id == "French" {
            #expect(layout.name(for: 0, command: true) == "q")
            #expect(layout.typing("A")?.0 == 12)
            #expect(layout.typing("A")?.1 == .maskShift)
            #expect(KeyboardLayout.shortcut("1", command: false, shift: false, read: { layout }) == nil)
            #expect(KeyboardLayout.shortcut("1", command: false, shift: true, read: { layout }) == 18)
            #expect(menuNameForVirtualKey(18, command: false, shift: true, read: { layout }) == "1")
            #expect(menuNameForVirtualKey(18, command: true, shift: true, read: { layout }) == "1")
        }
        if id == "DVORAK-QWERTYCMD" {
            #expect(layout.name(for: 6, command: false) == ";")
        }
    }
}

@Test func layoutSpecificSystemPerformerKeepsModifiersAndDoesNotGuessOrPaste() throws {
    final class Recorder: SyntheticInputPosting {
        var events: [SyntheticInputEvent] = []
        func preflight() -> Bool { true }
        func post(_ event: SyntheticInputEvent) throws { events.append(event) }
    }
    let recorder = Recorder()
    let targetAX = AXUIElementCreateApplication(11)
    let target = ActionElement(element: targetAX, bounds: CGRect(x: 1, y: 1, width: 40, height: 20),
                               role: "AXTextArea", subrole: nil, actions: [])
    var layout: KeyboardLayout? = KeyboardLayout(plain: [12: "a", 0: "q", 9: "v"])
    var switchOnFocus = false
    let performer = SystemActionPerformer(
        state: { ActionTargetState(pid: 11, windowID: 22, bounds: CGRect(x: 0, y: 0, width: 100, height: 100),
                                   axIdentity: 33) },
        lookup: { _, _ in target },
        inputPoster: recorder, heldInputs: HeldInputRegistry(), focusedKeyboard: { _ in
            if switchOnFocus { layout = .testUS }
            return target
        },
        keyboardLayout: { layout }
    )
    func press(_ key: String) throws {
        let action = ResolvedAction(source: .keypress(key: key, modifiers: ["command"], elementRef: "field"),
                                    method: .keypress, screenPoint: nil, endScreenPoint: nil,
                                    element: targetAX, verifiedElement: target)
        _ = try performer.perform(action)
    }
    try press("a")
    #expect(recorder.events == [.virtualKeyDown(12, .maskCommand), .virtualKeyUp(12, .maskCommand)])
    #expect(throws: ActionPerformFailure.self) { try press("v") }
    switchOnFocus = true
    #expect(throws: ActionPerformFailure.self) { try press("a") }
    switchOnFocus = false
    layout = nil
    #expect(throws: ActionPerformFailure.self) { try press("a") }
    #expect(recorder.events.count == 2)
    try press("return")
    #expect(recorder.events.suffix(2) == [.virtualKeyDown(36, .maskCommand), .virtualKeyUp(36, .maskCommand)])
}

@Test func virtualMenuKeysRespectShiftAndTheCommandLayerForPunctuation() {
    let item = AXUIElementCreateApplication(1_000_072)
    func menu(_ code: Int, _ flags: Int, _ layout: KeyboardLayout?, character: String? = nil) -> MenuKeyEquivalent? {
        MenuKeyEquivalent.observe(item, keyboardLayout: { layout }) { _, name in
            switch name {
            case "AXMenuItemCmdVirtualKey": return (.success, NSNumber(value: code))
            case "AXMenuItemCmdModifiers": return (.success, NSNumber(value: flags))
            case "AXMenuItemCmdChar": return (.success, character as CFString?)
            default: return (.noValue, nil)
            }
        }
    }
    let french = KeyboardLayout(plain: [18: "&", 47: ";"], shifted: [18: "1", 47: "."])
    #expect(menu(18, 1, french) == MenuKeyEquivalent(key: "1", modifiers: ["command", "shift"]))
    #expect(menu(18, 9, french) == MenuKeyEquivalent(key: "1", modifiers: ["shift"]))
    #expect(menu(47, 1, french) == MenuKeyEquivalent(key: ".", modifiers: ["command", "shift"]))
    #expect(menu(18, 0, french)?.key != "1")
    // An IME may expose a Latin command layer without an ASCII punctuation key in plain text.
    let ime = KeyboardLayout(plain: [:], command: [43: ",", 47: "."])
    #expect(menu(43, 0, ime) == MenuKeyEquivalent(key: ",", modifiers: ["command"]))
    #expect(menu(47, 0, ime) == MenuKeyEquivalent(key: ".", modifiers: ["command"]))
    #expect(menu(43, 8, ime) == nil)
    #expect(menu(43, 0, nil) == nil)
    #expect(menu(43, 0, ime, character: "，")?.key == "，")
    #expect(menu(43, 0, KeyboardLayout(plain: [:], command: [43: ",", 44: ","])) == nil)
    #expect(menu(18, 1, KeyboardLayout(plain: [19: "1"], shifted: [18: "1"])) == nil)
}
