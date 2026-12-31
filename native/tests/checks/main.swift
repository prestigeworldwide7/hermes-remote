import CoreGraphics

func check(_ condition: @autoclosure () -> Bool, _ label: String) {
    guard condition() else { fatalError("FAIL: " + label) }
    print("PASS: " + label)
}

var reads = 0
var foreignReads = 0
var hid = [CGEventType: UInt32](dictionaryLiteral: (.mouseMoved, 1))
var synthetic: UInt32 = 0
let backend = HIDCounters { state, kind in
    reads += 1
    if state != .hidSystemState { foreignReads += 1; return synthetic }
    return hid[kind, default: 0]
}
var monitor = Monitor(sample: backend.sample)
check(monitor.tick() == nil && reads == 0, "never queries while disarmed")
check(monitor.arm() == "READY", "establishes baseline before READY")
synthetic = 999
check(monitor.tick() == nil && foreignReads == 0, "ordinary simulated app activity is not HID activity")
hid[.flagsChanged] = 1
let pre = reads
check(monitor.arm() == nil && reads == pre && monitor.tick() == "INPUT", "repeat ARM cannot erase concurrent physical input")
let post = reads
check(monitor.tick() == nil && reads == post, "one presence line then no more samples")
hid.removeAll()
check(monitor.arm() == "UNAVAILABLE", "empty or inaccessible counters fail closed")
hid[.mouseMoved] = 1
check(monitor.arm() == "READY", "explicit fresh ARM retries")
hid.removeAll()
check(monitor.tick() == "UNAVAILABLE" && monitor.baseline == nil, "loss of all counters revokes watch")
for type in HIDCounters.categories {
    hid = [.mouseMoved: 1, .keyDown: 1]
    _ = monitor.arm()
    hid[type, default: 0] += 1
    precondition(monitor.tick() == "INPUT")
}
check(Set(HIDCounters.categories).count == 16, "all 16 distinct aggregate categories signal presence")
hid = [.scrollWheel: UInt32.max, .mouseMoved: 1]
_ = monitor.arm(); hid[.scrollWheel] = 0
check(monitor.tick() == "INPUT", "counter rollover or nonzero-table reset stops agent")

// Actual CoreGraphics invocation, not the HID or combined-session tables.
// Isolate a new Quartz source. Do not create/post an event or read global activity.
guard let isolated = CGEventSource(stateID: .privateState) else { fatalError("no private Quartz source") }
let state = isolated.sourceStateID
check(state != .hidSystemState && state != .combinedSessionState, "real Quartz allocated a non-system, non-session source")
withExtendedLifetime(isolated) {
    let privateCount = CGEventSource.counterForEventType(state, eventType: .mouseMoved)
    check(privateCount == 0, "real counter API returned zero on an unused private source")
}
