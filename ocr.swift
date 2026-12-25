import Foundation
import Vision
import AppKit

// 用法: ocr <图片路径>
// 输出: JSON 数组，每项 {text, conf, x1, y1, x2, y2}，坐标是图片像素坐标、左上角原点

guard CommandLine.arguments.count >= 2 else {
    FileHandle.standardError.write("usage: ocr <image>\n".data(using: .utf8)!)
    exit(2)
}
let path = CommandLine.arguments[1]

guard let img = NSImage(contentsOfFile: path),
      let tiff = img.tiffRepresentation,
      let bmp = NSBitmapImageRep(data: tiff),
      let cg = bmp.cgImage else {
    FileHandle.standardError.write("cannot load image\n".data(using: .utf8)!)
    exit(3)
}

let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.recognitionLanguages = ["zh-Hans", "en-US"]
request.usesLanguageCorrection = true

let handler = VNImageRequestHandler(cgImage: cg, options: [:])
do {
    try handler.perform([request])
} catch {
    FileHandle.standardError.write("ocr failed: \(error)\n".data(using: .utf8)!)
    exit(4)
}

let W = CGFloat(cg.width)
let H = CGFloat(cg.height)
var out: [[String: Any]] = []

for obs in request.results ?? [] {
    guard let cand = obs.topCandidates(1).first else { continue }
    let bb = obs.boundingBox   // 归一化，原点左下
    let item: [String: Any] = [
        "text": cand.string,
        "conf": Double(cand.confidence),
        "x1": Double(bb.minX * W),
        "y1": Double((1 - bb.maxY) * H),
        "x2": Double(bb.maxX * W),
        "y2": Double((1 - bb.minY) * H),
    ]
    out.append(item)
}

if let data = try? JSONSerialization.data(withJSONObject: out, options: []),
   let s = String(data: data, encoding: .utf8) {
    print(s)
} else {
    print("[]")
}
