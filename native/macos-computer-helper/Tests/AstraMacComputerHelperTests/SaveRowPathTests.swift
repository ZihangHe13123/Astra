@testable import AstraMacComputerHelperCore
import ApplicationServices
import Foundation
import Darwin
import Testing

private final class SaveRowFixture: AXNodeAttributeProvider {
    let role: String
    let url: URL?
    let kids: [SaveRowFixture]
    let local: Bool

    init(_ role: String, url: URL? = nil, local: Bool = true, _ kids: [SaveRowFixture] = []) {
        self.role = role
        self.url = url
        self.kids = kids
        self.local = local
    }

    func stringValue(for attribute: String) -> BoundedAXStringResult {
        .init(value: attribute == kAXRoleAttribute ? role : nil, status: .complete)
    }
    func boolValue(for attribute: String) -> Bool? { nil }
    func bounds() -> CGRect { .zero }
    func actions() -> [BoundedAXStringResult] { [] }
    func children(remaining: Int) -> [any AXNodeAttributeProvider] { Array(kids.prefix(remaining)) }
    func sourceElement() -> AXUIElement? { nil }
    func fileURL() -> URL? { url }
    func fileProperties(_ url: URL) -> (directory: Bool, package: Bool, local: Bool)? {
        saveRowProperties(url).map { ($0.directory, $0.package, local && $0.local) }
    }
}

@Test(arguments: ["row", "text", "file", "package", "https", "remote", "control", "twoFields", "outside"])
func saveRowWireEvidence(_ variant: String) throws {
    let fm = FileManager.default
    let base = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try fm.createDirectory(at: base, withIntermediateDirectories: false)
    defer { try? fm.removeItem(at: base) }
    let name = variant == "package" ? "Test.app" : variant == "control" ? "two\nlines" : "target"
    let url = base.appendingPathComponent(name)
    if variant == "file" { try Data().write(to: url) }
    else { try fm.createDirectory(at: url, withIntermediateDirectories: false) }
    let candidate = variant == "https" ? URL(string: "https://example.invalid/item")! : url
    let childURL = ["text", "twoFields"].contains(variant)
    var children = [SaveRowFixture("AXTextField", url: childURL ? candidate : nil)]
    if variant == "twoFields" { children.append(SaveRowFixture("AXTextField")) }
    let row = SaveRowFixture("AXGroup", url: childURL ? nil : candidate, local: variant != "remote", children)
    let root = SaveRowFixture(variant == "outside" ? "AXGroup" : "AXBrowser",
                              [SaveRowFixture("AXList", [row])])
    let observation = AXSerializer.serialize(AXNodeReader.read(provider: root, windowBounds: .zero))
    let json = try #require(try JSONSerialization.jsonObject(with: JSONEncoder().encode(
        snapshotAXTreeJSON(observation, subtree: true))) as? [String: Any])
    let list = try #require((json["children"] as? [[String: Any]])?.first)
    let observed = try #require((list["children"] as? [[String: Any]])?.first)
    let proven = ["row", "text", "file", "package"].contains(variant)
    let resolved = try #require(realpath(url.path, nil))
    defer { free(resolved) }
    #expect(observed["local_path"] as? String == (proven ? String(cString: resolved) : nil))
    #expect(observed["local_kind"] as? String == (proven ? (["file", "package"].contains(variant) ? "file" : "directory") : nil))
    #expect((json["observation_capabilities"] as? [String])?.contains("save_row_path_v1") == true)
}
