import Darwin

// A single thread owns stdin, sampling and the baseline. nil means no read
// deadline: an idle/disarmed helper blocks on its control pipe indefinitely.
struct Monitor {
    let sample: () -> UInt64?
    private(set) var baseline: UInt64? = nil

    mutating func arm() -> String? {
        guard baseline == nil else { return nil } // never rebaseline a live watch
        baseline = sample()
        return baseline == nil ? "UNAVAILABLE" : "READY"
    }

    mutating func tick() -> String? {
        guard let previous = baseline else { return nil }
        guard let now = sample() else { baseline = nil; return "UNAVAILABLE" }
        guard now != previous else { return nil }
        baseline = nil // stop before notifying; do not expose the event cadence
        return "INPUT"
    }
}

private func emit(_ message: String?) {
    guard let message else { return }
    let line = Array((message + "\n").utf8)
    // All protocol lines are smaller than PIPE_BUF (stdout is a parent pipe).
    while true {
        let n = line.withUnsafeBytes { Darwin.write(STDOUT_FILENO, $0.baseAddress, $0.count) }
        if n == line.count { return }
        if n < 0 && errno == EINTR { continue }
        exit(1)
    }
}

func runMonitor(sample: @escaping () -> UInt64?) -> Int32 {
    // Never treat the user's terminal as a command source.
    var metadata = stat()
    guard fstat(STDIN_FILENO, &metadata) == 0,
          metadata.st_mode & S_IFMT == S_IFIFO || metadata.st_mode & S_IFMT == S_IFSOCK
    else { emit("UNAVAILABLE"); return 1 }
    var monitor = Monitor(sample: sample)
    var pipe = pollfd(fd: STDIN_FILENO, events: Int16(POLLIN), revents: 0)
    var buffer = [UInt8](repeating: 0, count: 256)
    var command: [UInt8] = []
    while true {
        let armed = monitor.baseline != nil
        let result = poll(&pipe, 1, armed ? 30 : -1)
        if result < 0 && errno == EINTR { continue }
        if result < 0 || pipe.revents & Int16(POLLNVAL | POLLERR) != 0 {
            emit("UNAVAILABLE"); return 1
        }
        if result == 0 { emit(monitor.tick()); continue }
        // EOF/revoked parent wins over any trailing commands.
        if pipe.revents & Int16(POLLHUP) != 0 { return 0 }
        let n = buffer.withUnsafeMutableBytes { Darwin.read(STDIN_FILENO, $0.baseAddress, $0.count) }
        if n < 0 && errno == EINTR { continue }
        if n < 0 { emit("UNAVAILABLE"); return 1 }
        if n == 0 { return 0 }
        for b in buffer.prefix(n) {
            if b == 10 {
                if command == Array("ARM".utf8) { emit(monitor.arm()) }
                else if command == Array("DISARM".utf8) { monitor = Monitor(sample: sample) }
                else { emit("UNAVAILABLE"); return 1 }
                command.removeAll(keepingCapacity: true)
            } else {
                guard command.count < 6 else { emit("UNAVAILABLE"); return 1 }
                command.append(b)
            }
        }
        // Repeated ARM messages cannot postpone detection indefinitely.
        if armed { emit(monitor.tick()) }
    }
}
