import ApplicationServices
import Foundation

struct MenuKeyEquivalent: Equatable {
    let key: String
    let modifiers: [String]
    var json: JSONValue {
        .object(["key": .string(key), "modifiers": .array(modifiers.map(JSONValue.string))])
    }

    static func observe(_ item: AXUIElement,
                        read: (AXUIElement, String) -> (AXError, CFTypeRef?) = observationAXAttribute) -> Self? {
        observe(item, keyboardLayout: KeyboardLayout.current, read: read)
    }

    static func observe(_ item: AXUIElement, keyboardLayout: KeyboardLayout.Reader,
                        read: (AXUIElement, String) -> (AXError, CFTypeRef?)) -> Self? {
        func value(_ attribute: String) -> CFTypeRef? {
            let (status, result) = read(item, attribute)
            return status == .success ? result : nil
        }
        let character = value("AXMenuItemCmdChar") as? String
        var key: String?
        if let character, character.count == 1 {
            let named = ["\r": "return", "\n": "return", "\t": "tab", " ": "space", "\u{1b}": "escape", "\u{7f}": "delete"]
            if let name = named[character] { key = name }
            else if character.unicodeScalars.allSatisfy({ !CharacterSet.controlCharacters.contains($0) && $0.properties.generalCategory != .privateUse }) {
                key = character.lowercased()
            }
        }
        guard let raw = (value("AXMenuItemCmdModifiers") as? NSNumber)?.intValue,
              raw >= 0, raw & ~15 == 0 else { return nil }
        if key == nil, let v = value("AXMenuItemCmdVirtualKey") as? NSNumber, v.intValue > 0 {
            key = menuNameForVirtualKey(v.intValue, command: raw & 8 == 0, shift: raw & 1 != 0, read: keyboardLayout)
        }
        guard let key else { return nil }
        var modifiers: [String] = []
        if raw & 8 == 0 { modifiers.append("command") }
        if raw & 1 != 0 { modifiers.append("shift") }
        if raw & 2 != 0 { modifiers.append("option") }
        if raw & 4 != 0 { modifiers.append("control") }
        return Self(key: key, modifiers: modifiers)
    }
}
