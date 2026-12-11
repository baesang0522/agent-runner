// Runs the production status-item controller without jobs, network, or state changes.
// swiftc -O menubar/Features/StatusIcon/RunnerIcon.swift tests/benchmark_runner_icon.swift -o /tmp/icon-benchmark
import AppKit
import Darwin

@MainActor final class IconBenchmark: NSObject, NSApplicationDelegate {
    var item: NSStatusItem!
    var icon: RunnerStatusIcon!
    let modes = [("idle", 0), ("running", 1), ("busy", 4)]
    let seconds = Double(CommandLine.arguments.dropFirst().first ?? "20")!

    func cpuSeconds() -> Double {
        var usage = rusage()
        getrusage(RUSAGE_SELF, &usage)
        return Double(usage.ru_utime.tv_sec + usage.ru_stime.tv_sec)
            + Double(usage.ru_utime.tv_usec + usage.ru_stime.tv_usec) / 1_000_000
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        icon = RunnerStatusIcon(button: item.button!)
        measure(0)
    }

    func measure(_ index: Int) {
        guard index < modes.count else { NSApp.terminate(nil); return }
        let (name, count) = modes[index]
        icon.update(running: count, capacity: 4, needsAttention: false, summary: "CPU 측정")
        DispatchQueue.main.asyncAfter(deadline: .now() + 3) {
            let started = ProcessInfo.processInfo.systemUptime
            let cpu = self.cpuSeconds()
            DispatchQueue.main.asyncAfter(deadline: .now() + self.seconds) {
                let elapsed = ProcessInfo.processInfo.systemUptime - started
                let used = self.cpuSeconds() - cpu
                let row: [String: Any] = ["mode": name, "wall_seconds": elapsed,
                    "cpu_seconds": used, "cpu_percent": used / elapsed * 100,
                    "reduce_motion": NSWorkspace.shared.accessibilityDisplayShouldReduceMotion]
                let data = try! JSONSerialization.data(withJSONObject: row, options: [.sortedKeys])
                print(String(data: data, encoding: .utf8)!)
                fflush(stdout)
                self.measure(index + 1)
            }
        }
    }
}

@main struct BenchmarkMain {
    @MainActor static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let delegate = IconBenchmark()
        app.delegate = delegate
        app.run()
        withExtendedLifetime(delegate) {}
    }
}
