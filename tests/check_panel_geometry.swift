import CoreGraphics

@main struct PanelGeometryChecks {
    static func main() {
        let cases: [(CGRect, CGRect)] = [
            (CGRect(x: 0, y: 0, width: 1440, height: 875), CGRect(x: 1050, y: 875, width: 30, height: 25)),
            (CGRect(x: 0, y: 40, width: 800, height: 450), CGRect(x: 775, y: 490, width: 25, height: 25)),
            (CGRect(x: -1920, y: 0, width: 1920, height: 1055), CGRect(x: -1915, y: 1055, width: 30, height: 25)),
            (CGRect(x: 100, y: 900, width: 1440, height: 875), CGRect(x: 1450, y: 1775, width: 30, height: 25)),
            (CGRect(x: 0, y: -800, width: 1280, height: 775), CGRect(x: 1000, y: -25, width: 30, height: 25)),
            (CGRect(x: 0, y: 0, width: 360, height: 400), CGRect(x: 330, y: 400, width: 30, height: 25)),
        ]
        for (visible, anchor) in cases {
            let content = PanelGeometry.contentSize(anchor: anchor, visibleFrame: visible)
            let decorated = CGSize(width: content.width + 20, height: content.height + 28)
            let window = PanelGeometry.windowFrame(size: decorated, anchor: anchor, visibleFrame: visible)
            assert(visible.contains(window), "Panel must remain inside the actual screen, including nonzero origins")
            assert(window.maxY <= anchor.minY - 6, "Panel must open below the menu bar")
            assert(window.size == decorated, "Content must reserve enough room for window decorations")
            assert(content.height <= 570 && content.width <= 430)
        }
        print("Panel geometry: 6 screen/anchor cases passed")
    }
}
