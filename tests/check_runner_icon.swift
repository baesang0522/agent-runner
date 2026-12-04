import AppKit
import ImageIO

@main struct RunnerIconChecks {
    static func main() throws {
        assert(RunnerIconState(running: 0, capacity: 2, needsAttention: false) == .idle)
        assert(RunnerIconState(running: 1, capacity: 2, needsAttention: false) == .running)
        assert(RunnerIconState(running: 2, capacity: 2, needsAttention: false) == .busy)
        assert(RunnerIconState(running: 2, capacity: 4, needsAttention: false) == .running)
        assert(RunnerIconState(running: 4, capacity: 4, needsAttention: false) == .busy)
        assert(RunnerIconState(running: 2, capacity: 2, needsAttention: true) == .attention)
        var motion = RunnerMotion()
        motion.advance(seconds: 1.0 / 30, state: .running)
        assert(motion.stride > 0 && motion.stride < 0.2, "Start must blend out of the standing pose")
        assert(motion.cadence > 0 && motion.cadence < 0.3, "Start must ramp up, not jump to full speed")
        for _ in 0..<30 { motion.advance(seconds: 1.0 / 30, state: .running) }
        assert(motion.stride > 0.99 && abs(motion.cadence - 1.6) < 0.01)
        let previous = motion
        motion.advance(seconds: 0, state: .busy)
        assert(motion.phase == previous.phase && motion.stride == previous.stride, "Changing speed must not reset the pose")
        motion.advance(seconds: 1.0 / 30, state: .busy)
        assert(motion.cadence > previous.cadence && motion.cadence < 1.9)
        for _ in 0..<40 { motion.advance(seconds: 1.0 / 30, state: .busy) }
        assert(abs(motion.cadence - 2.8) < 0.01)
        motion.advance(seconds: 1.0 / 30, state: .idle)
        assert(motion.stride > 0.8, "Stop must settle rather than snap to a standing pose")
        for _ in 0..<60 { motion.advance(seconds: 1.0 / 30, state: .idle) }
        assert(motion.isResting, "Idle must settle completely so the frame timer can stop")
        let restingPhase = motion.phase
        motion.advance(seconds: 0, state: .running)
        assert(motion.phase == restingPhase && motion.stride == 0)
        motion.advance(seconds: 600, state: .busy)
        assert(motion.stride < 0.5, "A wake gap must not jump directly into a full stride")
        for index in 0..<120 {
            motion.advance(seconds: 1.0 / 30, state: index % 2 == 0 ? .idle : .busy)
            assert(motion.phase >= 0 && motion.phase < 1 && motion.stride >= 0 && motion.stride <= 1)
        }
        for state in [RunnerIconState.idle, .running, .busy, .attention] {
            let image = RunnerIconDrawing.image(phase: 0.2, stride: state.cadence > 0 ? 1 : 0, state: state)
            assert(image.isTemplate && image.size == NSSize(width: 26, height: 20))
            assert(image.cgImage(forProposedRect: nil, context: nil, hints: nil) != nil)
        }
        print("Runner icon: state mapping, smooth start/stop/speed changes, wake gaps and rendering passed")

        // Optional preview uses the production renderer; it never changes live task records.
        if CommandLine.arguments.count == 2 {
            let folder = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            let gif = CGImageDestinationCreateWithURL(folder.appendingPathComponent("motion.gif") as CFURL,
                                                      "com.compuserve.gif" as CFString, 240, nil)!
            CGImageDestinationSetProperties(gif, [kCGImagePropertyGIFDictionary: [kCGImagePropertyGIFLoopCount: 0]] as CFDictionary)
            var preview = RunnerMotion()
            for frame in 0..<240 {
                let state: RunnerIconState = frame < 30 ? .idle : frame < 100 ? .running : frame < 170 ? .busy : .idle
                preview.advance(seconds: 1.0 / 30, state: state)
                let image = RunnerIconDrawing.image(phase: preview.phase, stride: preview.stride, state: state)
                let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 104, pixelsHigh: 80,
                                              bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true,
                                              isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
                NSGraphicsContext.saveGraphicsState()
                NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
                NSColor.white.setFill()
                NSRect(x: 0, y: 0, width: 104, height: 80).fill()
                image.draw(in: NSRect(x: 0, y: 0, width: 104, height: 80))
                NSGraphicsContext.restoreGraphicsState()
                CGImageDestinationAddImage(gif, bitmap.cgImage!,
                    [kCGImagePropertyGIFDictionary: [kCGImagePropertyGIFDelayTime: 1.0 / 30]] as CFDictionary)
                try bitmap.representation(using: .png, properties: [:])!.write(to: folder.appendingPathComponent(String(format: "%03d.png", frame)))
            }
            assert(CGImageDestinationFinalize(gif))
        }
    }
}
