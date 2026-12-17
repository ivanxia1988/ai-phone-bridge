// One on-device Mandarin recognizer per track. Reads only mono PCM16 from stdin.
import AVFoundation
import Foundation
import Speech

@main
struct LocalSpeech {
    static func emit(_ message: [String: Any]) throws {
        var line = try JSONSerialization.data(withJSONObject: message)
        line.append(10)
        try FileHandle.standardOutput.write(contentsOf: line)
    }

    static func main() async {
        do { try await run() } catch { exit(1) }
    }

    static func run() async throws {
        let locale = Locale(identifier: "zh_CN")
        guard CommandLine.arguments.count == 2,
              await DictationTranscriber.installedLocales.contains(where: { $0.identifier == locale.identifier })
        else { exit(1) }
        let argument = CommandLine.arguments[1]
        if argument == "--check" { return }
        guard let rate = Int(argument), [8000, 16000].contains(rate),
              let format = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: Double(rate),
                                         channels: 1, interleaved: false)
        else { exit(1) }

        let module = DictationTranscriber(locale: locale, contentHints: [],
            transcriptionOptions: [.punctuation], reportingOptions: [.volatileResults, .frequentFinalization],
            attributeOptions: [.audioTimeRange])
        let analyzer = SpeechAnalyzer(modules: [module])
        let (input, sender) = AsyncStream<AnalyzerInput>.makeStream(bufferingPolicy: .bufferingOldest(200))
        let output = Task {
            for try await result in module.results {
                let firstWord = result.text.runs.lazy.compactMap { $0.audioTimeRange }.first
                try emit(["seconds": (firstWord ?? result.range).start.seconds, "final": result.isFinal,
                          "text": String(result.text.characters)])
            }
        }
        try await analyzer.prepareToAnalyze(in: format)
        try await analyzer.start(inputSequence: input)
        try emit(["ready": true])
        // Pipe reads can block. Keep the result consumer running between audio packets.
        try await Task.detached {
            defer { sender.finish() }
            var data = Data()
            let size = rate / 10  // 50 ms, two bytes per sample
            var quiet = 0, speaking = false, elapsed = 0, totalFrames = 0
            var noise = 20.0
            while true {
                let bytes = try FileHandle.standardInput.read(upToCount: size - data.count)
                if let bytes, !bytes.isEmpty {
                    data.append(bytes)
                    if data.count < size { continue }
                }
                guard !data.isEmpty else { break }
                let frames = AVAudioFrameCount(data.count / 2)
                guard data.count.isMultiple(of: 2),
                      let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames)
                else { exit(1) }
                buffer.frameLength = frames
                data.copyBytes(to: UnsafeMutableRawBufferPointer(start: buffer.int16ChannelData![0],
                                                                 count: data.count))
                // Ask for a sentence boundary at a pause, without filtering out quiet speech.
                let samples = UnsafeBufferPointer(start: buffer.int16ChannelData![0], count: Int(frames))
                let level = Double(samples.reduce(0) { $0 + abs(Int($1)) }) / Double(frames)
                guard case .enqueued = sender.yield(AnalyzerInput(buffer: buffer)) else { exit(1) }
                totalFrames += Int(frames)
                noise += (level - noise) * (level < noise ? 0.3 : 0.01)
                elapsed += 1
                if level > min(120, max(16, noise * 2)) {
                    speaking = true
                    quiet = 0
                } else {
                    quiet += 1
                }
                if speaking && (quiet >= 16 || elapsed >= 400) {
                    // Finalization may wait for more input. Do not block the pipe reader.
                    let cut = CMTime(value: Int64(totalFrames - rate / 3), timescale: Int32(rate))
                    Task { try? await analyzer.finalize(through: cut) }
                    speaking = false
                    elapsed = 0
                }
                if !speaking { elapsed = 0 }
                data.removeAll(keepingCapacity: true)
            }
        }.value
        try await analyzer.finalizeAndFinishThroughEndOfInput()
        try await output.value
    }
}
