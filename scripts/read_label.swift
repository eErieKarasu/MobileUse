// Optional local macOS OCR for supervised navigation labels only.
import Foundation
import Vision
import ImageIO
let args = Array(CommandLine.arguments.dropFirst())
guard args.count >= 5, let left = Int(args[0]), let top = Int(args[1]),
      let right = Int(args[2]), let bottom = Int(args[3]), right > left, bottom > top else {
    exit(2)
}
var output: [[String: Any]] = []
do {
for path in args.dropFirst(4) {
    guard let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil),
          let original = CGImageSourceCreateImageAtIndex(source, 0, nil),
          let cropped = original.cropping(to: CGRect(x: left, y: top, width: right-left+1, height: bottom-top+1)) else { exit(3) }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    request.usesLanguageCorrection = false
    try VNImageRequestHandler(cgImage: cropped, options: [:]).perform([request])
    let rows: [[String: Any]] = (request.results ?? []).compactMap { observation in
        guard let candidate = observation.topCandidates(1).first else { return nil }
        let box = observation.boundingBox
        return ["text": candidate.string, "confidence": candidate.confidence,
                "box": [Double(left)+box.minX*Double(cropped.width),
                        Double(top)+(1-box.maxY)*Double(cropped.height),
                        Double(left)+box.maxX*Double(cropped.width),
                        Double(top)+(1-box.minY)*Double(cropped.height)]]
    }
    output.append(["path": path, "rows": rows])
}
let data = try JSONSerialization.data(withJSONObject: output, options: [.sortedKeys])
print(String(data: data, encoding: .utf8)!)
} catch {
    FileHandle.standardError.write(Data("Local OCR failed\n".utf8))
    exit(4)
}
