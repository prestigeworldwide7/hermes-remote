import Darwin

// Test executable only. It cannot access CoreGraphics. Scripted lifetime
// count samples are independent of actual keyboard/mouse activity.
var stream = CommandLine.arguments.dropFirst().makeIterator()
var last: UInt64?
exit(runMonitor {
    if let next = stream.next() { last = UInt64(next) }
    return last
})
