import CoreGraphics

enum PanelGeometry {
    static func available(anchor: CGRect, visibleFrame: CGRect) -> CGRect {
        let inset = visibleFrame.insetBy(dx: 8, dy: 8)
        let top = max(inset.minY, min(inset.maxY, anchor.minY - 6))
        return CGRect(x: inset.minX, y: inset.minY, width: inset.width, height: top - inset.minY)
    }

    static func contentSize(anchor: CGRect, visibleFrame: CGRect) -> CGSize {
        let area = available(anchor: anchor, visibleFrame: visibleFrame)
        // Leave room for the popover's border and arrow outside the SwiftUI content.
        return CGSize(width: max(1, min(430, area.width - 32)),
                      height: max(1, min(570, area.height - 32)))
    }

    static func windowFrame(size: CGSize, anchor: CGRect, visibleFrame: CGRect) -> CGRect {
        let area = available(anchor: anchor, visibleFrame: visibleFrame)
        let width = min(size.width, area.width)
        let height = min(size.height, area.height)
        return CGRect(x: max(area.minX, min(anchor.midX - width / 2, area.maxX - width)),
                      y: area.maxY - height, width: width, height: height)
    }
}
