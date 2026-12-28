import Foundation

struct Failure: LocalizedError {
  let message: String
  /// Protocol data that the CLI printed before it failed, such as a blocked plan.
  let output: Data
  init(_ message: String, output: Data = Data()) {
    self.message = message
    self.output = output
  }
  var errorDescription: String? { message }
}

struct Inspection: Decodable {
  let project: String
  let name: String?
  let pins: [String: String?]?
  let tasks: [String: Plan]
  struct Plan: Decodable {
    let command: String
    let approval: String
  }
}

struct Run: Decodable, Identifiable {
  let schemaVersion, runId, startedAtMs: Int
  let task, status, project: String
  let sourceHash: String?
  struct Details: Decodable {
    let durationsMs: [String: Int]?
    let queuedMs: Int?
    let interrupted: Bool?
  }
  let details: Details?
  let elapsedMs: Int?
  let checks: [String: String]
  var id: Int { runId }
}

struct Queue: Decodable {
  let schemaVersion: Int
  let paused: Bool?
  let requests: [Request]
  struct Request: Decodable, Identifiable {
    let requestId, queuedMs: Int
    let task, status, project: String
    let reason: String?
    var id: Int { requestId }
  }
}

struct Engine: Sendable {
  let binary: URL

  static func decode<T: Decodable>(_ type: T.Type, _ data: Data) throws -> T {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    let value = try decoder.decode(type, from: data)
    let versions =
      (value as? [Run])?.map(\.schemaVersion)
      ?? [(value as? Run)?.schemaVersion ?? (value as? Queue)?.schemaVersion ?? 1]
    guard versions.allSatisfy({ $0 == 1 }) else {
      throw Failure("Unsupported CLI event version. Update the desktop app.")
    }
    return value
  }

  func read<T: Decodable & Sendable>(_ type: T.Type, _ args: [String]) async throws -> T {
    try Self.decode(type, await execute(args))
  }

  // Only the CLI's stdout is trusted as protocol data. Task output goes to stderr.
  @discardableResult
  func execute(_ args: [String], onLine: (@Sendable (Data, Bool) -> Void)? = nil) async throws
    -> Data
  {
    try await Task.detached {
      let process = Process()
      process.executableURL = binary
      process.arguments = args
      var env = ProcessInfo.processInfo.environment
      env["PATH"] = (env["PATH"] ?? "/usr/bin:/bin") + ":/opt/homebrew/bin:/usr/local/bin"
      if args.first == "run" { env["NATIVEBUILD_MEASURE_RESOURCES"] = "1" }
      process.environment = env
      let output = Pipe()
      let errors = Pipe()
      process.standardOutput = output
      process.standardError = errors
      process.standardInput = FileHandle.nullDevice
      let exit = AsyncStream<Int32>.makeStream()
      process.terminationHandler = { child in
        exit.continuation.yield(child.terminationStatus)
        exit.continuation.finish()
      }
      try process.run()
      let diagnostics = AsyncStream<Data>.makeStream()
      DispatchQueue.global().async {
        diagnostics.continuation.yield(
          drain(errors.fileHandleForReading, error: true, callback: onLine))
        diagnostics.continuation.finish()
      }
      let data = drain(output.fileHandleForReading, error: false, callback: onLine)
      var iterator = diagnostics.stream.makeAsyncIterator()
      let message = await iterator.next() ?? Data()
      var statuses = exit.stream.makeAsyncIterator()
      let status = await statuses.next() ?? -1
      guard status == 0 else {
        let detail = String(decoding: message, as: UTF8.self)
          .trimmingCharacters(in: .whitespacesAndNewlines).suffix(1600)
        throw Failure(
          detail.isEmpty ? "CLI exited with status \(status)" : String(detail), output: data)
      }
      return data
    }.value
  }
}

private func drain(
  _ handle: FileHandle, error: Bool,
  callback: (@Sendable (Data, Bool) -> Void)?
) -> Data {
  var result = Data()
  var pending = Data()
  while true {
    let chunk = handle.availableData
    if chunk.isEmpty { break }
    if !error && callback == nil {
      result.append(chunk)
      continue
    }
    func emit(_ line: Data) {
      if error && !line.starts(with: Metrics.prefix.utf8) {
        result.append(line)
        result.append(10)
        result = result.suffix(8192)
      }
      callback?(line, error)
    }
    pending.append(chunk)
    while let end = pending.firstIndex(of: 10) {
      emit(pending.prefix(upTo: end))
      pending.removeSubrange(...end)
    }
    if pending.count > 2_097_152 && error {
      emit(pending)
      pending.removeAll()
    }
  }
  if !pending.isEmpty {
    if error && !pending.starts(with: Metrics.prefix.utf8) { result.append(pending) }
    callback?(pending, error)
  }
  return result
}

struct Metrics: Decodable {
  struct Sample: Decodable {
    let cpuPct, rssBytes: Double?
  }
  let samples: [Sample]
  static let prefix = "nativebuild.resources.v1 "
}
