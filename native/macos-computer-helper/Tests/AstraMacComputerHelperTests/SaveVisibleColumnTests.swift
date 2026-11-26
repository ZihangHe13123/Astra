@testable import AstraMacComputerHelperCore
import ApplicationServices
import Foundation
import Testing

private final class VisibleColumnFixture: AXNodeAttributeProvider {
    let role: String
    let name: String
    let childrenList: [VisibleColumnFixture]
    var sampled: [Int]?
    var selected: [Int] = []
    var boundsReads = 0

    init(_ role: String, _ name: String = "", children: [VisibleColumnFixture] = []) {
        self.role = role
        self.name = name
        childrenList = children
    }

    func stringValue(for attribute: String) -> BoundedAXStringResult {
        .init(value: attribute == kAXRoleAttribute ? role : attribute == kAXTitleAttribute ? name : nil,
              status: .complete)
    }
    func bounds() -> CGRect { boundsReads += 1; return .zero }
    func boolValue(for attribute: String) -> Bool? { nil }
    func actions() -> [BoundedAXStringResult] { [] }
    func sourceElement() -> AXUIElement? { nil }
    func children(remaining: Int) -> [any AXNodeAttributeProvider] { Array(childrenList.prefix(remaining)) }
    func visibleColumnChildren(remaining: Int) -> (children: [any AXNodeAttributeProvider], omitted: Int)? {
        guard let sampled, let kept = orderedSaveColumnRows(
            count: childrenList.count, visible: sampled, selected: selected, children: { Array($0) }
        ) else { return nil }
        return (kept.prefix(remaining).map { childrenList[$0] }, childrenList.count - kept.count)
    }
}

@Test(arguments: [60, 484])
func snapshotIncludesVisibleAndSelectedSaveRowsWithoutReadingOffscreenRows(_ count: Int) throws {
    let rows = (0..<count).map { VisibleColumnFixture("AXRow", "row-\($0)") }
    let column = VisibleColumnFixture("AXList", children: rows)
    let visible = Array((count / 2)..<(count / 2 + 8))
    column.sampled = Array(visible.reversed())
    column.selected = [1, count / 2]
    let later = VisibleColumnFixture("AXList", children: [VisibleColumnFixture("AXRow", "later column")])
    let browser = VisibleColumnFixture("AXBrowser", children: [column, later])
    let start = ContinuousClock.now
    let tree = AXNodeReader.read(provider: browser, windowBounds: .zero)
    #expect(start.duration(to: .now) < .seconds(3))
    let object = try #require(try JSONSerialization.jsonObject(with: JSONEncoder().encode(
        AXSerializer.serialize(tree).asJSON())) as? [String: Any])
    let columns = try #require(object["children"] as? [[String: Any]])
    try #require(columns.count == 2)
    let expected = count > 60 ? [1] + visible : Array(0..<count)
    let first = try #require(columns[0]["children"] as? [[String: Any]])
    #expect(first.compactMap { $0["title"] as? String } == expected.map { "row-\($0)" })
    #expect((columns[0]["omitted_children"] as? Int) == (count > 60 ? count - expected.count : nil))
    #expect(rows.enumerated().filter { $0.element.boundsReads > 0 }.map(\.offset) == expected)
    #expect((columns[1]["children"] as? [[String: Any]])?.first?["title"] as? String == "later column")
}
