import Foundation
import Testing

@testable import NativeBuild

@Test func unsupportedQueueVersion() {
  let bad = Data(#"{"schema_version":2,"requests":[]}"#.utf8)
  #expect(throws: Failure.self) { try Engine.decode(Queue.self, bad) }
}

@Test func unknownHistoryVersion() {
  let history = Data(
    #"[{"schema_version":2,"run_id":7,"started_at_ms":200,"project":"sample","task":"check","status":"passed","checks":{}}]"#
      .utf8)
  #expect(throws: Failure.self) { try Engine.decode([Run].self, history) }
}

@Test func schedulerReasons() throws {
  let data = Data(
    #"{"schema_version":1,"paused":true,"requests":[{"request_id":3,"project":"sample","task":"verify","queued_ms":400,"status":"queued","reason":"paused"}]}"#
      .utf8)
  let queue = try Engine.decode(Queue.self, data)
  #expect(queue.paused == true)
  #expect(queue.requests.first?.reason == "paused")
  #expect(queue.requests.first?.queuedMs == 400)
}

@Test func missingCountersStayMissing() throws {
  let report = Data(
    #"{"samples":[{"rss_bytes":null,"cpu_pct":null},{"rss_bytes":1048576,"cpu_pct":57.1}]}"#.utf8)
  let samples = try Engine.decode(Metrics.self, report).samples
  #expect(samples.compactMap(\.cpuPct) == [57.1])
  #expect(samples.compactMap(\.rssBytes) == [1_048_576])
}

@Test func taskOutputCannotSupplyRunIdentity() async throws {
  let engine = Engine(binary: URL(fileURLWithPath: "/bin/sh"))
  let stdout = try await engine.execute([
    "-c", #"printf '{"run_id":999}\n' >&2; printf 'trusted\n'"#,
  ])
  #expect(String(decoding: stdout, as: UTF8.self) == "trusted\n")
}

@Test func failedCommandReportsDiagnostics() async {
  let engine = Engine(binary: URL(fileURLWithPath: "/bin/sh"))
  do {
    try await engine.execute(["-c", "echo 'stale approval' >&2; exit 1"])
    Issue.record("Expected an error")
  } catch {
    #expect(error.localizedDescription.contains("stale approval"))
  }
}

@Test func repeatedProcessExit() async throws {
  let engine = Engine(binary: URL(fileURLWithPath: "/usr/bin/true"))
  for _ in 0..<25 {
    let output = try await engine.execute([])
    #expect(output.isEmpty)
  }
}

@Test func lineFramingAndPartialFinalLine() async throws {
  let engine = Engine(binary: URL(fileURLWithPath: "/bin/sh"))
  let (lines, sink) = AsyncStream<String>.makeStream()
  try await engine.execute(["-c", #"printf 'first\nsecond\nlast'"#]) { data, diagnostic in
    if !diagnostic { sink.yield(String(decoding: data, as: UTF8.self)) }
  }
  sink.finish()
  var seen = [String]()
  for await value in lines { seen.append(value) }
  #expect(seen == ["first", "second", "last"])
}

@Test func diagnosticsSurviveLargeResourceReport() async throws {
  let engine = Engine(binary: URL(fileURLWithPath: "/bin/sh"))
  do {
    try await engine.execute([
      "-c", #"echo 'check failed' >&2; printf 'nativebuild.resources.v1 %09000d\n' 0 >&2; exit 1"#,
    ])
    Issue.record("Expected an error")
  } catch {
    #expect(error.localizedDescription == "check failed")
  }
}

@Test(.enabled(if: ProcessInfo.processInfo.environment["DESKTOP_TEST_CLI"] != nil))
func bundledCheck() async throws {
  let env = ProcessInfo.processInfo.environment
  let executable = try #require(env["DESKTOP_TEST_CLI"])
  let state = try #require(env["NATIVEBUILD_HOME"])
  let engine = Engine(binary: URL(fileURLWithPath: executable))
  let fixture = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
    .deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent(
      "fixtures/sqlite-web")
  let folder = URL(fileURLWithPath: state).deletingLastPathComponent()
    .appendingPathComponent("fixture " + UUID().uuidString)
  try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
  defer { try? FileManager.default.removeItem(at: folder) }
  for file in ["app.js", "package.json", "package-lock.json", "web.mjs", ".node-version"] {
    try FileManager.default.copyItem(
      at: fixture.appendingPathComponent(file), to: folder.appendingPathComponent(file))
  }
  let info = try await engine.read(Inspection.self, ["inspect", folder.path])
  let check = try #require(info.tasks["check"])
  try #require(check.command == "node --check app.js")
  let args = ["run", folder.path, "check", "--approve", check.approval]
  let (events, sink) = AsyncStream<Data>.makeStream()
  try await engine.execute(args) { data, diagnostic in
    if !diagnostic { sink.yield(data) }
  }
  sink.finish()
  var runs = [Run]()
  for await line in events { runs.append(try Engine.decode(Run.self, line)) }
  #expect(runs.map(\.status) == ["running", "passed"])
  #expect(runs.first?.id == runs.last?.id)
  let history = try await engine.read([Run].self, ["history", folder.path])
  #expect(history.first?.id == runs.last?.id)
  _ = try await engine.read(Queue.self, ["queue", "--json"])
  try "invalid (".write(
    to: folder.appendingPathComponent("app.js"), atomically: true, encoding: .utf8)
  await #expect(throws: Failure.self) { try await engine.execute(args) }
  let updated = try await engine.read([Run].self, ["history", folder.path])
  #expect(updated.count == history.count)
}
