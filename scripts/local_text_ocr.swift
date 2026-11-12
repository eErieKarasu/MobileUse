// Read-only, application-independent OCR worker. PNG in on stdin, JSON out.
// No paths from screenshots, no input APIs, no game/task-specific vocabulary.
import Foundation
import Vision
import ImageIO

do {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    guard data.count <= 100_000_000,
          let source = CGImageSourceCreateWithData(data as CFData, nil),
          let image = CGImageSourceCreateImageAtIndex(source, 0, nil),
          image.width * image.height <= 25_000_000 else { exit(2) }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hans", "zh-Hant", "en-US"]
    request.usesLanguageCorrection = false
    try VNImageRequestHandler(cgImage: image, orientation: .up, options: [:]).perform([request])
    let spans: [[String: Any]] = (request.results ?? []).compactMap { item in
        guard let text = item.topCandidates(1).first else { return nil }
        let b = item.boundingBox
        // Explicit normalized top-left xyxy, exclusive edges; host rounds outward.
        return ["text": text.string, "score": text.confidence,
                "left": b.minX, "top": 1 - b.maxY, "right": b.maxX, "bottom": 1 - b.minY]
    }
    let output: [String: Any] = ["version": 1, "width": image.width, "height": image.height,
        "revision": request.revision, "coordinate_space": "normalized_top_left_xyxy", "spans": spans]
    let encoded = try JSONSerialization.data(withJSONObject: output, options: [.sortedKeys])
    FileHandle.standardOutput.write(encoded)
} catch {
    let code = (error as NSError).code
    FileHandle.standardError.write(Data("Local text recognition failed (code \(code))\n".utf8))
    exit(3)
}
