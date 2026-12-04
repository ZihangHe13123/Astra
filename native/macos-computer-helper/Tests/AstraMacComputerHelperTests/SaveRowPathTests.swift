@testable import AstraMacComputerHelperCore
import ApplicationServices
import Foundation
import Darwin
import Testing

private final class SaveRowFixture: AXNodeAttributeProvider {
    let role: String
    let url: URL?
    var native: AXUIElement?
    var offered: [String] = []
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
    func actions() -> [BoundedAXStringResult] { offered.map { .init(value: $0, status: .complete) } }
    func children(remaining: Int) -> [any AXNodeAttributeProvider] { Array(kids.prefix(remaining)) }
    func sourceElement() -> AXUIElement? { native }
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

@Test(arguments: ["list", "table", "twoURLs", "deeper", "file", "package", "noOpen", "noURL", "otherApp", "browserCells"])
func finderListRowsReadOnlyTheUniqueLocalFilenameInAnImmediateCell(_ scenario: String) throws {
    let fm = FileManager.default
    let base = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try fm.createDirectory(at: base, withIntermediateDirectories: false)
    defer { try? fm.removeItem(at: base) }
    let item = base.appendingPathComponent(scenario == "package" ? "Fixture.app" : "Fixture")
    if scenario == "file" { try Data().write(to: item) }
    else { try fm.createDirectory(at: item, withIntermediateDirectories: false) }
    let field = SaveRowFixture("AXTextField", url: scenario == "noURL" ? nil : item)
    field.native = AXUIElementCreateApplication(8501)
    field.offered = scenario == "noOpen" ? [] : ["AXOpen"]
    var cells = [SaveRowFixture("AXCell", [scenario == "deeper" ? SaveRowFixture("AXGroup", [field]) : field]),
                 SaveRowFixture("AXCell", [SaveRowFixture("AXTextField")])]
    if scenario == "twoURLs" {
        let other = SaveRowFixture("AXTextField", url: item)
        cells.append(SaveRowFixture("AXCell", [other]))
    }
    let row = SaveRowFixture("AXRow", cells)
    let table = SaveRowFixture(scenario == "table" ? "AXTable" : "AXOutline", [row])
    let root = scenario == "browserCells" ? SaveRowFixture("AXBrowser", [SaveRowFixture("AXList", [row])]) : table
    let tree = AXNodeReader.read(provider: root, windowBounds: .zero,
                                 browser: SaveBrowserAncestry(isFinder: scenario != "otherApp"))
    let observed = scenario == "browserCells" ? tree.children.first?.children.first : tree.children.first
    let valid = ["list", "table", "file", "package"].contains(scenario)
    let canonical = try #require(realpath(item.path, nil))
    defer { free(canonical) }
    #expect(observed?.saveRowPath?.path == (valid ? String(cString: canonical) : nil))
    #expect(observed?.saveRowPath?.kind == (valid ? (["file", "package"].contains(scenario) ? "file" : "directory") : nil))
    if valid { #expect(observed?.saveRowPath?.finderListFilename == field.native) }
}

@Test func finderFolderOpenRevalidatesTheReceiverAndExactDirectoryBeforeAXOpen() {
    let row = AXUIElementCreateApplication(90), name = AXUIElementCreateApplication(91), other = AXUIElementCreateApplication(92)
    let list = SaveRowPath(path: "/private/tmp/example", kind: "directory", finderListFilename: name)
    let column = SaveRowPath(path: list.path, kind: "directory")
    func receiver(_ path: SaveRowPath, _ expected: AXUIElement?, _ live: SaveRowPath?, _ child: AXUIElement? = nil) -> AXUIElement? {
        currentDirectoryOpenReceiver(row: row, path: path, filename: expected,
                                     readPath: { _, _ in live }, columnFilename: { _, _ in child })
    }
    #expect(receiver(list, name, list) == name)
    #expect(receiver(column, nil, column) == row)
    #expect(receiver(column, name, column, name) == name)
    #expect(receiver(list, name, SaveRowPath(path: "/private/tmp/other", kind: "directory", finderListFilename: name)) == nil)
    #expect(receiver(list, name, SaveRowPath(path: list.path, kind: "directory", finderListFilename: other)) == nil)
    #expect(receiver(column, name, column, other) == nil)
    #expect(receiver(column, name, nil) == nil)
}
