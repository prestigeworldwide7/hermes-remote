// Pure privacy policy and image compositor. No desktop, AX, filesystem or network APIs.
import Foundation
import CoreGraphics
import ImageIO
import UniformTypeIdentifiers

struct Denied: Error {}

func gate(accessibility: Bool, recording: Bool, secureInput: Bool, displayCount: Int,
          sessionActive: Bool) throws {
    guard accessibility, recording, !secureInput, displayCount == 1, sessionActive else { throw Denied() }
}

// Err towards masking: an ordinary-looking text field may be a login/password
// field, even if it has no secure subrole. Do not ask for values, labels or titles.
private let inputRoles: Set<String> = ["AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"]
private let containers: Set<String> = ["AXWindow", "AXGroup", "AXSplitGroup", "AXToolbar", "AXScrollArea", "AXTabGroup", "AXList", "AXRow", "AXCell", "AXTable", "AXOutline", "AXRadioGroup"]
private let leaves: Set<String> = ["AXButton", "AXRadioButton", "AXCheckBox", "AXPopUpButton", "AXMenuButton", "AXStaticText", "AXScrollBar", "AXSlider", "AXSplitter", "AXProgressIndicator", "AXValueIndicator", "AXImage", "AXLink", "AXDisclosureTriangle"]

func sensitiveTag(_ tag: String) -> Bool {
    let tag = tag.lowercased()
    return ["secure", "password", "passwd", "passphrase", "passcode", "one-time-code"].contains(where: tag.contains)
}

func maskRole(_ role: String, _ subrole: String?, focused: Bool, hasChildren: Bool, sensitiveID: Bool = false) throws -> Bool {
    // An explicit secure marker vetoes the entire window, even when focus is elsewhere.
    guard !sensitiveID, !sensitiveTag(role), !sensitiveTag(subrole ?? "") else { throw Denied() }
    if inputRoles.contains(role) {
        guard !focused else { throw Denied() }
        return true
    }
    guard leaves.contains(role) || (containers.contains(role) && hasChildren) else { throw Denied() }
    return false
}

func uniqueWindow<T>(_ candidates: [T]) throws -> T {
    guard candidates.count == 1 else { throw Denied() }
    return candidates[0]
}

struct WindowLayer {
    var id: CGWindowID
    var pid: pid_t
    var level: Int
}

func confirmForemost(target: CGWindowID, pid: pid_t, layers: [WindowLayer]) throws {
    for w in layers {
        if w.id == target {
            guard w.pid == pid && w.level == 0 else { throw Denied() }
            return
        }
        // Another normal window or an app-owned sheet/palette is ahead of our AX target.
        guard w.level > 0, w.pid != pid else { throw Denied() }
    }
    throw Denied()
}

struct NodeInfo<Node: Hashable>: Equatable {
    var role: String
    var subrole: String?
    var children: [Node]
    var sensitiveID: Bool = false
}

struct Tree<Node: Hashable>: Equatable {
    var signature: [Node: NodeInfo<Node>] = [:]
    var masks: [CGRect] = []
}

func inspectTree<N: Hashable>(root: N, focus: N, describe: (N, Int) throws -> NodeInfo<N>,
                              frame: (N) throws -> CGRect) throws -> Tree<N> {
    var tree = Tree<N>()
    func visit(_ node: N, depth: Int, inMasked: Bool) throws {
        let remaining = 1024 - tree.signature.count - 1
        guard depth <= 40, remaining >= 0, tree.signature[node] == nil else { throw Denied() }
        let info = try describe(node, remaining)
        guard info.children.count <= remaining, node != root || info.role == "AXWindow",
              !(inMasked && node == focus) else { throw Denied() }
        let mask = try maskRole(info.role, info.subrole, focused: node == focus,
                                hasChildren: !info.children.isEmpty, sensitiveID: info.sensitiveID)
        tree.signature[node] = info
        if mask { tree.masks.append(try frame(node)) }
        for child in info.children { try visit(child, depth: depth + 1, inMasked: inMasked || mask) }
    }
    try visit(root, depth: 0, inMasked: false)
    guard tree.signature[focus] != nil else { throw Denied() }
    return tree
}

func measurable(_ r: CGRect) -> Bool {
    [r.origin.x, r.origin.y, r.size.width, r.size.height, r.maxX, r.maxY].allSatisfy(\.isFinite)
        && r.size.width > 0 && r.size.height > 0
}

struct Snapshot: Equatable {
    var displayID: CGDirectDisplayID
    var screen: CGRect
    var pid: pid_t
    var windowID: CGWindowID
    var window: CGRect
    var masks: [CGRect]

    func validate() throws {
        guard measurable(screen), screen.origin == .zero, screen.integral == screen,
              screen.width <= 8192, screen.height <= 8192, screen.width * screen.height <= 16_000_000,
              measurable(window), window.integral == window, screen.contains(window),
              masks.allSatisfy({ measurable($0) && window.contains($0) }) else { throw Denied() }
    }
}

struct Observation<Identity: Equatable, Target> {
    var state: Snapshot
    var identity: Identity
    var target: Target
}

func checkedCapture<I, T>(inspect: () async throws -> Observation<I, T>,
                          grab: (Observation<I, T>) async throws -> CGImage) async throws -> Data {
    let before = try await inspect()
    try before.state.validate()
    let isolated = try await grab(before)
    let after = try await inspect()
    guard before.identity == after.identity else { throw Denied() }
    return try sanitizedPNG(isolated, before: before.state, after: after.state)
}

private func sanitizedPNG(_ isolated: CGImage, before: Snapshot, after: Snapshot) throws -> Data {
    try before.validate()
    guard before == after, isolated.width == Int(before.window.width), isolated.height == Int(before.window.height),
          let space = CGColorSpace(name: CGColorSpace.sRGB),
          let canvas = CGContext(data: nil, width: Int(before.screen.width), height: Int(before.screen.height),
                                 bitsPerComponent: 8, bytesPerRow: 0, space: space,
                                 bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else { throw Denied() }
    // Quartz draws in bottom-left coordinates; SC/AX frames use top-left.
    func quartz(_ r: CGRect) -> CGRect {
        CGRect(x: r.minX, y: before.screen.height - r.maxY, width: r.width, height: r.height)
    }
    canvas.setShouldAntialias(false)
    canvas.interpolationQuality = .none
    canvas.setFillColor(gray: 0, alpha: 1)
    canvas.fill(before.screen)
    canvas.draw(isolated, in: quartz(before.window))
    for r in before.masks {
        canvas.fill(quartz(r.insetBy(dx: -3, dy: -3).integral))
    }
    // Encode a new opaque bitmap; no original PNG metadata, thumbnail or alpha payload.
    let out = NSMutableData()
    guard let frame = canvas.makeImage(),
          let encoder = CGImageDestinationCreateWithData(out, UTType.png.identifier as CFString, 1, nil)
    else { throw Denied() }
    CGImageDestinationAddImage(encoder, frame, nil)
    guard CGImageDestinationFinalize(encoder), out.length <= 64 * 1024 * 1024 else { throw Denied() }
    return out as Data
}
