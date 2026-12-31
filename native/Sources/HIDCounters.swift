import CoreGraphics

// Only category totals; never create/read events, key states or pointer data.
// No combined-session fallback. No synthesized-event suppression intervals.
struct HIDCounters {
    typealias Read = (CGEventSourceStateID, CGEventType) -> UInt32
    let read: Read
    static let categories: [CGEventType] = [
        .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp,
        .otherMouseDown, .otherMouseUp, .mouseMoved, .leftMouseDragged,
        .rightMouseDragged, .otherMouseDragged, .scrollWheel, .keyDown,
        .keyUp, .flagsChanged, .tabletPointer, .tabletProximity
    ]
    func sample() -> UInt64? {
        let total = Self.categories.reduce(UInt64(0)) {
            $0 + UInt64(read(.hidSystemState, $1))
        }
        // Quartz returns no error alongside the counters. Do not interpret a
        // wholly empty/unreadable table as a healthy, quiet desktop.
        return total == 0 ? nil : total
    }
}
