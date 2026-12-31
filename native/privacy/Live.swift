// Production adapter. Nothing runs at import/build. The only output is sanitized PNG.
import AppKit
import ApplicationServices
import Carbon
import ScreenCaptureKit

private func preflight() throws {
    var count: UInt32 = 0
    guard CGGetOnlineDisplayList(0, nil, &count) == .success,
          let session = CGSessionCopyCurrentDictionary() as? [String: Any] else { throw Denied() }
    let id = CGMainDisplayID()
    let lock = session["CGSSessionScreenIsLocked"]
    let active = (session[kCGSessionOnConsoleKey] as? Bool == true)
        && (session[kCGSessionLoginDoneKey] as? Bool == true)
        && (session[kCGSessionUserIDKey] as? UInt32 == getuid())
        && (lock == nil || lock as? Bool == false)
        && CGDisplayIsActive(id) != 0 && CGDisplayIsAsleep(id) == 0 && CGDisplayRotation(id) == 0
    try gate(accessibility: AXIsProcessTrusted(), recording: CGPreflightScreenCaptureAccess(),
             secureInput: IsSecureEventInputEnabled(), displayCount: Int(count), sessionActive: active)
}

private func attribute(_ element: AXUIElement, _ name: String, optional: Bool = false) throws -> CFTypeRef? {
    var value: CFTypeRef?
    let status = AXUIElementCopyAttributeValue(element, name as CFString, &value)
    if optional && (status == .attributeUnsupported || status == .noValue) { return nil }
    guard status == .success, let value else { throw Denied() }
    return value
}

private func axElement(_ value: CFTypeRef?) throws -> AXUIElement {
    guard let value, CFGetTypeID(value) == AXUIElementGetTypeID() else { throw Denied() }
    return value as! AXUIElement
}

private func owner(_ element: AXUIElement) throws -> pid_t {
    var pid: pid_t = 0
    guard AXUIElementGetPid(element, &pid) == .success, pid > 0 else { throw Denied() }
    return pid
}

private func elements(_ element: AXUIElement, _ name: String, limit: Int, optional: Bool = false) throws -> [AXUIElement] {
    var n = 0
    let status = AXUIElementGetAttributeValueCount(element, name as CFString, &n)
    if optional && status == .attributeUnsupported { return [] }
    guard status == .success, (0...limit).contains(n) else { throw Denied() }
    if n == 0 { return [] }
    var raw: CFArray?
    // Ask for one extra: detect a growing tree instead of trusting a truncated prefix.
    guard AXUIElementCopyAttributeValues(element, name as CFString, 0, n + 1, &raw) == .success,
          let raw, CFArrayGetCount(raw) == n else { throw Denied() }
    return try (raw as NSArray).map { try axElement($0 as CFTypeRef) }
}

private func axFrame(_ element: AXUIElement) throws -> CGRect {
    func read(_ name: String, _ type: AXValueType, _ pointer: UnsafeMutableRawPointer) throws {
        guard let value = try attribute(element, name), CFGetTypeID(value) == AXValueGetTypeID() else { throw Denied() }
        let ax = value as! AXValue
        guard AXValueGetType(ax) == type, AXValueGetValue(ax, type, pointer) else { throw Denied() }
    }
    var p = CGPoint.zero, s = CGSize.zero
    try read(kAXPositionAttribute, .cgPoint, &p)
    try read(kAXSizeAttribute, .cgSize, &s)
    let rect = CGRect(origin: p, size: s)
    guard measurable(rect) else { throw Denied() }
    return rect
}

private struct Identity: Equatable {
    var window: AXUIElement
    var focus: AXUIElement
    var tree: Tree<AXUIElement>
}

private typealias Sample = Observation<Identity, SCWindow>

private func inspect() async throws -> Sample {
    try preflight()
    guard let front = NSWorkspace.shared.frontmostApplication,
          front.activationPolicy == .regular, front.isActive, let bundle = front.bundleIdentifier,
          !["com.apple.loginwindow", "com.apple.SecurityAgent", "com.apple.authorizationhost"].contains(bundle)
    else { throw Denied() }
    let pid = front.processIdentifier
    let system = AXUIElementCreateSystemWide()
    let app = try axElement(attribute(system, kAXFocusedApplicationAttribute))
    guard try owner(app) == pid else { throw Denied() }
    let focus = try axElement(attribute(system, kAXFocusedUIElementAttribute))
    let window = try axElement(attribute(app, kAXFocusedWindowAttribute))
    guard try owner(window) == pid, try owner(focus) == pid,
          try axElement(attribute(app, kAXFocusedUIElementAttribute)) == focus else { throw Denied() }
    let rect = try axFrame(window)
    // No private AX-to-window-ID API or title matching. Reject duplicate frames on either side.
    let twins = try elements(app, kAXWindowsAttribute, limit: 128).filter { try axFrame($0) == rect }
    guard try uniqueWindow(twins) == window else { throw Denied() }
    let tree = try inspectTree(root: window, focus: focus, describe: { node, remaining in
        guard try owner(node) == pid, let role = try attribute(node, kAXRoleAttribute) as? String else { throw Denied() }
        let subrole = try attribute(node, kAXSubroleAttribute, optional: true)
        let identifier = try attribute(node, kAXIdentifierAttribute, optional: true)
        guard subrole == nil || subrole is String, identifier == nil || identifier is String else { throw Denied() }
        return NodeInfo(role: role, subrole: subrole as? String,
                        children: try elements(node, kAXChildrenAttribute, limit: remaining, optional: true),
                        sensitiveID: sensitiveTag(identifier as? String ?? ""))
    }, frame: axFrame)
    try preflight()
    let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
    let display = try uniqueWindow(content.displays)
    guard display.displayID == CGMainDisplayID(), display.frame == CGDisplayBounds(display.displayID) else { throw Denied() }
    let target = try uniqueWindow(content.windows.filter { $0.owningApplication?.processID == pid && $0.frame == rect })
    guard target.isOnScreen, target.isActive, target.windowLayer == 0 else { throw Denied() }
    // Read only ordered window IDs, PIDs and levels from the metadata. Never the titles.
    guard let stack = CGWindowListCopyWindowInfo([.optionOnScreenAboveWindow, .optionIncludingWindow,
                                                   .excludeDesktopElements], target.windowID) as? [[String: Any]]
    else { throw Denied() }
    try confirmForemost(target: target.windowID, pid: pid, layers: stack.map { info in
        guard let id = info[kCGWindowNumber as String] as? CGWindowID,
              let owner = info[kCGWindowOwnerPID as String] as? pid_t,
              let level = info[kCGWindowLayer as String] as? Int else { throw Denied() }
        return WindowLayer(id: id, pid: owner, level: level)
    })
    let state = Snapshot(displayID: display.displayID, screen: display.frame, pid: pid,
                         windowID: target.windowID, window: rect, masks: tree.masks)
    return Observation(state: state, identity: Identity(window: window, focus: focus, tree: tree), target: target)
}

private func grab(_ sample: Sample) async throws -> CGImage {
    try preflight()
    let filter = SCContentFilter(desktopIndependentWindow: sample.target)
    guard filter.contentRect.size == sample.state.window.size else { throw Denied() }
    let config = SCStreamConfiguration()
    config.width = Int(sample.state.window.width)
    config.height = Int(sample.state.window.height)
    config.scalesToFit = true
    config.preservesAspectRatio = true
    config.ignoreShadowsSingleWindow = true
    config.includeChildWindows = false
    config.showsCursor = false
    config.capturesAudio = false
    // Leave presenter-overlay privacy alerts at the system default.
    return try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
}

@main struct PrivateCapture {
    static func main() async {
        guard CommandLine.arguments.dropFirst() == ["--capture-v2"] else { exit(2) }
        do {
            let data = try await checkedCapture(inspect: inspect, grab: grab)
            try preflight()
            try FileHandle.standardOutput.write(contentsOf: data)
        } catch { exit(1) }
    }
}
