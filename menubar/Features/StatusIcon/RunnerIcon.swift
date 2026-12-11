import AppKit

enum RunnerIconState: Hashable {
    case idle, running, busy, attention

    init(running: Int, capacity: Int, needsAttention: Bool) {
        if needsAttention { self = .attention }
        else if running <= 0 { self = .idle }
        else if running >= max(2, capacity) { self = .busy }
        else { self = .running }
    }

    var cadence: Double {
        switch self {
        case .running: return 1.6
        case .busy: return 2.8
        default: return 0
        }
    }
}

struct RunnerMotion {
    private(set) var phase = 0.0
    private(set) var cadence = 0.0
    private(set) var stride = 0.0
    var isResting: Bool { stride == 0 && cadence == 0 }

    mutating func advance(seconds: Double, state: RunnerIconState) {
        // Clamp sleep/wake gaps; keep the gait phase across every state change.
        let dt = min(max(seconds, 0), 0.1)
        let blend = 1 - exp(-dt / 0.18)
        let previousCadence = cadence
        cadence += (state.cadence - cadence) * blend
        stride += ((state.cadence > 0 ? 1.0 : 0.0) - stride) * blend
        phase = (phase + (previousCadence + cadence) * 0.5 * dt).truncatingRemainder(dividingBy: 1)
        if state.cadence == 0 && stride < 0.002 && cadence < 0.005 {
            stride = 0
            cadence = 0
        }
    }
}

enum RunnerIconDrawing {
    private static var frames: [RunnerIconState: [Int: NSImage]] = [:]

    static func image(phase: Double, stride: Double, state: RunnerIconState) -> NSImage {
        // Cache only settled poses; start/stop keeps its continuously blended stride.
        guard stride == 0 || stride >= 0.999 else {
            return render(phase: phase, stride: stride, state: state)
        }
        let frame = stride == 0 ? -1 : Int((phase * 60).rounded()) % 60
        if let image = frames[state]?[frame] { return image }
        let image = render(phase: stride == 0 ? 0 : Double(frame) / 60, stride: stride == 0 ? 0 : 1, state: state)
        frames[state, default: [:]][frame] = image
        return image
    }

    private static func render(phase: Double, stride: Double, state: RunnerIconState) -> NSImage {
        let image = NSImage(size: NSSize(width: 26, height: 20), flipped: false) { _ in
            NSColor.black.set()
            let angle = phase * 2 * Double.pi
            let bob = stride * 0.65 * (1 - cos(angle * 2)) / 2
            for side in [-1.0, 1.0] {
                let step = angle + (side > 0 ? Double.pi : 0)
                let hip = 14 + side * 1.3
                let foot = hip + sin(step) * 4.2 * stride
                let lift = max(0, cos(step)) * 2.5 * stride
                let leg = NSBezierPath()
                leg.lineWidth = 1.45
                leg.lineCapStyle = .round
                leg.lineJoinStyle = .round
                leg.move(to: NSPoint(x: hip, y: 10 + bob))
                leg.line(to: NSPoint(x: (hip + foot) / 2 + max(0, -cos(step)) * stride * 1.8,
                                     y: 6 + lift * 0.4))
                leg.line(to: NSPoint(x: foot, y: 2.2 + lift))
                leg.line(to: NSPoint(x: foot + 1.8, y: 2.2 + lift))
                leg.stroke()
            }
            let context = NSGraphicsContext.current!.cgContext
            context.saveGState()
            context.translateBy(x: stride * 0.6, y: bob)
            let crown = NSBezierPath()
            crown.move(to: NSPoint(x: 7.5, y: 10.7))
            crown.line(to: NSPoint(x: 9.1, y: 17.2))
            crown.curve(to: NSPoint(x: 13.3, y: 16.3), controlPoint1: NSPoint(x: 10, y: 18.6),
                        controlPoint2: NSPoint(x: 11.8, y: 16))
            crown.curve(to: NSPoint(x: 18.7, y: 17.4), controlPoint1: NSPoint(x: 15, y: 16.4),
                        controlPoint2: NSPoint(x: 16.7, y: 19))
            crown.line(to: NSPoint(x: 21.1, y: 11.3))
            crown.close()
            crown.fill()
            // A transparent hat band stays visible with both light and dark template tint.
            context.clear(CGRect(x: 8, y: 12.2, width: 13, height: 1.1))
            let brim = NSBezierPath()
            brim.move(to: NSPoint(x: 4.4, y: 11))
            brim.curve(to: NSPoint(x: 23.7, y: 11.4), controlPoint1: NSPoint(x: 10, y: 8.4),
                       controlPoint2: NSPoint(x: 20, y: 9))
            brim.line(to: NSPoint(x: 24, y: 12.5))
            brim.curve(to: NSPoint(x: 4.4, y: 12.1), controlPoint1: NSPoint(x: 17, y: 11.2),
                       controlPoint2: NSPoint(x: 11, y: 11.5))
            brim.close()
            brim.fill()
            context.restoreGState()
            if state == .attention {
                let mark = NSBezierPath()
                mark.lineWidth = 1.5
                mark.lineCapStyle = .round
                mark.move(to: NSPoint(x: 3, y: 7.2))
                mark.line(to: NSPoint(x: 3, y: 4.6))
                mark.stroke()
                NSBezierPath(ovalIn: NSRect(x: 2.25, y: 1.6, width: 1.5, height: 1.5)).fill()
            }
            return true
        }
        image.isTemplate = true
        image.accessibilityDescription = "중절모를 쓴 달리는 에이전트"
        return image
    }
}

@MainActor final class RunnerStatusIcon {
    private weak var button: NSStatusBarButton?
    private var motion = RunnerMotion()
    private var state = RunnerIconState.idle
    private var timer: Timer?
    private var lastFrame = ProcessInfo.processInfo.systemUptime
    private var accessibilityObserver: NSObjectProtocol?
    private var reducedMotion = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion

    init(button: NSStatusBarButton) {
        self.button = button
        button.title = ""
        button.imagePosition = .imageOnly
        accessibilityObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.accessibilityDisplayOptionsDidChangeNotification, object: nil, queue: .main
        ) { [weak self] _ in
            Task { @MainActor in self?.refreshAnimation() }
        }
        draw()
    }

    func update(running: Int, capacity: Int, needsAttention: Bool, summary: String) {
        state = RunnerIconState(running: running, capacity: capacity, needsAttention: needsAttention)
        button?.toolTip = "Agent Runner · \(summary) · 실행 \(running) / \(capacity)"
        button?.setAccessibilityLabel("Agent Runner, \(summary), 실행 중인 작업 \(running)개")
        refreshAnimation()
    }

    private func refreshAnimation() {
        reducedMotion = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
        if reducedMotion || (state.cadence == 0 && motion.isResting) {
            timer?.invalidate()
            timer = nil
        } else if timer == nil {
            lastFrame = ProcessInfo.processInfo.systemUptime
            let timer = Timer(timeInterval: 1.0 / 15, repeats: true) { [weak self] _ in
                Task { @MainActor in self?.tick() }
            }
            timer.tolerance = 0.006
            RunLoop.main.add(timer, forMode: .common)
            self.timer = timer
        }
        draw()
    }

    private func tick() {
        let now = ProcessInfo.processInfo.systemUptime
        motion.advance(seconds: now - lastFrame, state: state)
        lastFrame = now
        draw()
        if state.cadence == 0 && motion.isResting {
            timer?.invalidate()
            timer = nil
        }
    }

    private func draw() {
        let stride = reducedMotion ? (state.cadence > 0 ? 0.8 : 0) : motion.stride
        let image = RunnerIconDrawing.image(phase: reducedMotion ? 0.2 : motion.phase, stride: stride, state: state)
        if button?.image !== image { button?.image = image }
    }

    deinit {
        timer?.invalidate()
        if let observer = accessibilityObserver { NSWorkspace.shared.notificationCenter.removeObserver(observer) }
    }
}
