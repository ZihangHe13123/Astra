import Carbon.HIToolbox
import CoreGraphics
import Foundation

/// The main typing area, independent of the numeric keypad and function row.
/// Never infer a physical position from an ASCII letter or add modifiers to a shortcut.
struct KeyboardLayout {
    typealias Reader = () -> KeyboardLayout?
    typealias Map = [CGKeyCode: String]

    private let plain: Map
    private let command: Map
    private let shifted: Map
    private let commandShifted: Map
    static let controls: Map = [
        36: "return", 48: "tab", 49: "space", 51: "delete", 53: "escape",
        123: "left", 124: "right", 125: "down", 126: "up",
    ]

    init(plain: Map, command: Map? = nil, shifted: Map = [:], commandShifted: Map? = nil) {
        self.plain = plain
        self.command = command ?? plain
        self.shifted = shifted
        self.commandShifted = commandShifted ?? shifted
    }

    static func current() -> KeyboardLayout? {
        KeyboardInputSourceReadGate.shared.read {
            guard let source = TISCopyCurrentKeyboardLayoutInputSource()?.takeRetainedValue() else { return nil }
            return read(source)
        }
    }

    static func read(_ source: TISInputSource) -> KeyboardLayout? {
        guard Thread.isMainThread,
              let raw = TISGetInputSourceProperty(source, kTISPropertyUnicodeKeyLayoutData) else { return nil }
        let data = Unmanaged<CFData>.fromOpaque(raw).takeUnretainedValue()
        guard CFDataGetLength(data) >= MemoryLayout<UCKeyboardLayout>.size,
              let bytes = CFDataGetBytePtr(data) else { return nil }
        let keyboardType = UInt32(LMGetKbdType())
        return withExtendedLifetime(data) {
            let layout = UnsafeRawPointer(bytes).assumingMemoryBound(to: UCKeyboardLayout.self)
            func map(_ modifiers: Int) -> Map {
                var result: Map = [:]
                var units = [UniChar](repeating: 0, count: 8)
                // Include the ISO extra position, grave key and JIS yen/underscore.
                for key in Array(0...35) + Array(37...47) + [50, 93, 94] {
                    var dead: UInt32 = 0
                    var count = 0
                    let code = CGKeyCode(key)
                    let status = UCKeyTranslate(
                        layout, code, UInt16(kUCKeyActionDown), UInt32(modifiers >> 8),
                        keyboardType, 0, &dead, units.count, &count, &units
                    )
                    guard status == noErr, dead == 0, count == 1, (32...126).contains(units[0]) else { continue }
                    result[code] = String(decoding: units.prefix(count), as: UTF16.self)
                }
                return result
            }
            return KeyboardLayout(plain: map(0), command: map(cmdKey), shifted: map(shiftKey),
                                  commandShifted: map(cmdKey | shiftKey))
        }
    }

    private static func unique(_ value: String, in map: Map, fold: Bool) -> CGKeyCode? {
        var found: CGKeyCode?
        for (code, text) in map where (fold ? text.lowercased() : text) == value {
            guard found == nil else { return nil }
            found = code
        }
        return found
    }

    static func shortcut(_ value: String, command: Bool, shift: Bool, read: Reader) -> CGKeyCode? {
        let name = canonicalComputerKey(value)
        guard ApprovedKeyChord.supportsKeyName(name) else { return nil }
        if let control = controls.first(where: { $0.value == name }) { return control.key }
        guard let layout = read() else { return nil }
        let base = command ? layout.command : layout.plain
        // Some layouts change when Command is held (e.g. Dvorak – QWERTY Command).
        if base.values.contains(where: { $0.lowercased() == name }) {
            return unique(name, in: base, fold: true)
        }
        guard shift else { return nil }
        return unique(name, in: command ? layout.commandShifted : layout.shifted, fold: true)
    }

    func typing(_ character: Character) -> (CGKeyCode, CGEventFlags)? {
        let text = String(character)
        guard text.utf8.count == 1 else { return nil }
        if text == " " { return (49, []) }
        if let code = Self.unique(text, in: plain, fold: false) { return (code, []) }
        return Self.unique(text, in: shifted, fold: false).map { ($0, .maskShift) }
    }

    func name(for code: CGKeyCode, command: Bool) -> String? {
        (command ? self.command : plain)[code]?.lowercased()
    }
}
