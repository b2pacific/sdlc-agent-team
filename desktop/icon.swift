// Draws the app icon: the hub with its sessions around it, one of which needs you.
// Usage: icon <folder.iconset>
import AppKit

func color(_ hex: Int) -> CGColor {
    CGColor(srgbRed: CGFloat(hex >> 16 & 255) / 255, green: CGFloat(hex >> 8 & 255) / 255, blue: CGFloat(hex & 255) / 255, alpha: 1)
}

func draw(_ c: CGContext) {     // on Apple's 1024 grid
    let body = CGRect(x: 100, y: 100, width: 824, height: 824), center = CGPoint(x: 512, y: 512)
    let shape = CGPath(roundedRect: body, cornerWidth: 186, cornerHeight: 186, transform: nil)
    c.saveGState()
    let unit = CGFloat(c.width) / 1024      // shadows ignore the scale
    c.setShadow(offset: CGSize(width: 0, height: -10 * unit), blur: 24 * unit, color: CGColor(gray: 0, alpha: 0.3))
    c.addPath(shape); c.setFillColor(color(0x1f6b4a)); c.fillPath()
    c.restoreGState()
    c.saveGState()
    c.addPath(shape); c.clip()
    let shades = CGGradient(colorsSpace: CGColorSpace(name: CGColorSpace.sRGB), colors: [color(0x2f8f66), color(0x15503a)] as CFArray, locations: [0, 1])!
    c.drawLinearGradient(shades, start: CGPoint(x: 512, y: 924), end: CGPoint(x: 512, y: 100), options: [])
    c.restoreGState()

    func dot(_ p: CGPoint, _ radius: CGFloat, _ fill: Int) {
        c.setFillColor(color(fill))
        c.fillEllipse(in: CGRect(x: p.x - radius, y: p.y - radius, width: 2 * radius, height: 2 * radius))
    }
    let sessions = (0..<5).map { i -> CGPoint in
        let angle = CGFloat.pi * (0.5 - 2 * CGFloat(i) / 5)
        return CGPoint(x: center.x + 262 * cos(angle), y: center.y - 14 + 262 * sin(angle))
    }
    let hub = CGPoint(x: center.x, y: center.y - 14)
    c.setStrokeColor(color(0x8fd3b1)); c.setLineWidth(30); c.setLineCap(.round)
    for p in sessions { c.move(to: hub); c.addLine(to: p) }
    c.strokePath()
    for (i, p) in sessions.enumerated() { dot(p, 66, i == 1 ? 0xf6b04e : 0xdff3e8) }
    dot(hub, 122, 0xffffff)
}

let folder = CommandLine.arguments[1]
try FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
for points in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let size = points * scale
        let c = CGContext(data: nil, width: size, height: size, bitsPerComponent: 8, bytesPerRow: 0,
                          space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
        c.scaleBy(x: CGFloat(size) / 1024, y: CGFloat(size) / 1024)
        draw(c)
        let png = NSBitmapImageRep(cgImage: c.makeImage()!).representation(using: .png, properties: [:])!
        try png.write(to: URL(fileURLWithPath: "\(folder)/icon_\(points)x\(points)\(scale == 2 ? "@2x" : "").png"))
    }
}
