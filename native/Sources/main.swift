import CoreGraphics
import Darwin

let hid = HIDCounters(read: CGEventSource.counterForEventType(_:eventType:))
exit(runMonitor(sample: hid.sample))
