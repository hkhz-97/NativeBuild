import AppKit
import Foundation
import SwiftUI
import Testing

@testable import NativeBuild

@MainActor private func eventually(_ what: String, _ done: () -> Bool) async throws {
  for _ in 0..<150 {
    if done() { return }
    try await Task.sleep(for: .milliseconds(100))
  }
  throw Failure("Timed out: " + what)
}

private func directory() throws -> URL {
  let url = FileManager.default.temporaryDirectory.appendingPathComponent("desktop " + UUID().uuidString)
  try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
  return url
}

/// A CLI stand-in that records each call and keeps one service in a file.
private func fakeCLI(_ work: URL) throws -> URL {
  let binary = work.appendingPathComponent("nativebuild")
  try """
  #!/bin/sh
  cd "$(dirname "$0")"
  echo "$*" >> calls
  state=$(cat state 2>/dev/null || echo healthy)
  case "$1 $2" in
    "inspect "*) echo '{"project":"p","name":"demo","tasks":{}}' ;;
    "history "*) echo '[]' ;;
    "queue --json") echo '{"schema_version":1,"requests":[]}' ;;
    "queue pause") ;;
    "doctor "*) echo '{"ok":true,"tools":[{"name":"node","status":"ok","installed":"26.0.0"}]}' ;;
    "container ps") printf '[{"name":"web","state":"%s","generation":2,"manifest_digest":"sha256:abc","runtime":"apple","health_port":null}]' "$state" ;;
    "container inventory") printf '{"schema_version":1,"live":false,"services":[{"name":"web","state":"'"$state"'","volume":"books","network":{"name":"n","aliases":["shop"],"ports":[{"host":8080,"guest":80}]}}],"volumes":[{"name":"books","valid":true,"data_format":"files"},{"name":"old","valid":false}],"backups":[{"backup":"abc","valid":false}],"guest_limits":{"active":1,"cpus":2,"memory_mib":2048}}' ;;
    "container usage") printf '{"schema_version":1,"services":[{"name":"web","measured":true,"memory_bytes":5242880,"cpu_us":70}],"memory_bytes":5242880,"cpu_us":70}' ;;
    "verify-image /good") echo '{"platform":"linux/arm64","manifest_digest":"sha256:abc"}' ;;
    "verify-image /bad") echo 'digest mismatch' >&2; exit 1 ;;
    "up $PWD") case "$*" in *--approve*) [ "$*" = "up $PWD --layout web=/my images/web --approve a1" ] || exit 8; echo started ;; *) echo '{"approval":"a1"}' ;; esac ;;
    "down $PWD") echo '{"approval":null,"blockers":["volume in use"]}'; exit 1 ;;
    "container logs") echo 'ready' ;;
    "container stop") echo stopped > state; if [ -f refuse ]; then echo 'has dependents' >&2; exit 1; fi ;;
    "storage ") if [ -f cleaned ]; then caches=''; else caches='{"id":"abc","kind":"next_compiler_cache","approval":"d1","bytes":5000,"modified_at_ms":1000}'; fi
      printf '{"schema_version":1,"caches":[%s],"kept_bytes":{"builds":7000}}' "$caches" ;;
    "storage --clean") [ "$*" = "storage --clean abc --approve d1" ] && touch cleaned ;;
    *) exit 9 ;;
  esac
  """.write(to: binary, atomically: true, encoding: .utf8)
  try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: binary.path)
  return binary
}

@MainActor @Test func servicesAreReadOnRequestAndStopped() async throws {
  let work = try directory()
  defer { try? FileManager.default.removeItem(at: work) }
  let model = Workspace(binary: try fakeCLI(work))
  model.open(work.path)
  try await eventually("open") { !model.loading }
  #expect(model.error == nil)
  #expect(model.tools.map(\.name) == ["node"])
  let calls = { (try? String(contentsOf: work.appendingPathComponent("calls"), encoding: .utf8)) ?? "" }
  #expect(!calls().contains("container"))
  model.refreshServices()
  try await eventually("services") { model.services != nil }
  let web = try #require(model.services?.first)
  #expect(web.running && web.healthPort == nil)
  model.showLogs(web)
  try await eventually("logs") { !model.servicing }
  #expect(model.serviceLog?.1 == "ready\n")
  try "".write(to: work.appendingPathComponent("refuse"), atomically: true, encoding: .utf8)
  model.stopService(web)
  try await eventually("stop") { model.services?.first?.state == "stopped" }
  #expect(model.serviceError == "has dependents")
  #expect(calls().contains("container stop \(work.path) web"))
}

@MainActor @Test func storageRemovesOnlyTheListedCache() async throws {
  let work = try directory()
  defer { try? FileManager.default.removeItem(at: work) }
  let model = Workspace(binary: try fakeCLI(work))
  model.refreshStorage()
  try await eventually("storage") { model.storage != nil && !model.storing }
  #expect(model.storage?.keptBytes == ["builds": 7000])
  model.clean(try #require(model.storage?.caches.first))
  try await eventually("clean") { !model.storing }
  #expect(model.storageError == nil && model.storage?.caches == [])
}

@MainActor @Test func dataAndImagesReportDamage() async throws {
  let work = try directory()
  defer { try? FileManager.default.removeItem(at: work) }
  let model = Workspace(binary: try fakeCLI(work))
  model.open(work.path)
  try await eventually("open") { !model.loading }
  model.show(6)
  try await eventually("inventory") { !model.listing }
  let data = try #require(model.inventory)
  #expect(data.volumes.map(\.valid) == [true, false] && data.backups.first?.volume == nil)
  #expect(data.guestLimits.memoryMib == 2048 && data.services.first?.network?.ports?.first?.host == 8080)
  #expect(model.usage?.memoryBytes == 5_242_880 && model.children != nil)
  let family = childMemory("10 1 4\n11 10 8\n12 11 16\n13 1 32\nbad\n", of: 10)
  #expect(family.count == 2 && family.bytes == 24 * 1024, "Neither the app nor a stranger counts")
  model.verifyImage("/good", platform: "linux/arm64")
  try await eventually("image") { !model.verifying }
  #expect(model.image?.1.manifestDigest == "sha256:abc" && model.imageError == nil)
  if let folder = ProcessInfo.processInfo.environment["DESKTOP_RENDER_DIR"] {
    for (name, view) in [("data", AnyView(VStack(alignment: .leading) {
      UsageContent(guests: data.guestLimits.active, usage: model.usage, children: model.children)
      DataContent(data: data)
    })), ("images", AnyView(ImagesView(model: model)))] {
      let renderer = ImageRenderer(content: view.frame(width: 900, height: 560).background(.black).environment(\.colorScheme, .dark))
      let image = try #require(renderer.nsImage?.tiffRepresentation)
      let png = try #require(NSBitmapImageRep(data: image)?.representation(using: .png, properties: [:]))
      try png.write(to: URL(fileURLWithPath: folder).appendingPathComponent(name + ".png"))
    }
  }
  model.verifyImage("/bad", platform: "linux/arm64")
  try await eventually("bad image") { !model.verifying }
  #expect(model.image == nil && model.imageError == "digest mismatch")
}

@MainActor @Test func stacksRunOnlyTheReviewedPlan() async throws {
  let work = try directory()
  defer { try? FileManager.default.removeItem(at: work) }
  let model = Workspace(binary: try fakeCLI(work))
  model.open(work.path)
  try await eventually("open") { !model.loading }
  model.reviewStack("up", options: "--layout\nweb=/my images/web\n")
  try await eventually("review") { !model.proposing }
  let calls = try String(contentsOf: work.appendingPathComponent("calls"), encoding: .utf8)
  #expect(!calls.contains("--approve"))
  model.apply(try #require(model.proposal))
  try await eventually("apply") { !model.proposing }
  #expect(model.applied == "started\n" && model.proposalError == nil && model.proposal == nil)
  model.reviewStack("down", options: "")
  try await eventually("empty plan") { !model.proposing }
  let blocked = try #require(model.proposal)
  #expect(blocked.apply.isEmpty && blocked.report.contains("volume in use"))
  model.apply(blocked)
  #expect(!model.proposing)
}

@MainActor @Test func realCLIExportsAnImage() async throws {
  guard let path = ProcessInfo.processInfo.environment["DESKTOP_TEST_CLI"] else { return }
  let work = try directory()
  defer { try? FileManager.default.removeItem(at: work) }
  try "FROM scratch\nCOPY index.html /index.html\n".write(
    to: work.appendingPathComponent("Dockerfile"), atomically: true, encoding: .utf8)
  try "hello".write(to: work.appendingPathComponent("index.html"), atomically: true, encoding: .utf8)
  let model = Workspace(binary: URL(fileURLWithPath: path))
  model.folder = work.path
  let output = FileManager.default.temporaryDirectory.appendingPathComponent("image " + UUID().uuidString)
  defer { try? FileManager.default.removeItem(at: output) }
  model.reviewImage(platform: "linux/arm64", apple: false, target: "", output: output.path)
  try await eventually("review") { !model.proposing }
  #expect(!FileManager.default.fileExists(atPath: output.path))
  model.apply(try #require(model.proposal))
  try await eventually("build") { !model.proposing }
  #expect(model.proposalError == nil)
  model.verifyImage(output.path, platform: "linux/arm64")
  try await eventually("verify") { !model.verifying }
  #expect(model.image?.1.manifestDigest.hasPrefix("sha256:") == true)
  try "RUN true\n".write(to: work.appendingPathComponent("Dockerfile"), atomically: true, encoding: .utf8)
  model.reviewImage(platform: "linux/arm64", apple: false, target: "", output: output.path + "2")
  try await eventually("refusal") { !model.proposing }
  #expect(model.proposal == nil && model.proposalError != nil)
}

@MainActor @Test func idleServicesStopOnlyWhenUnused() async throws {
  let work = try directory()
  defer { try? FileManager.default.removeItem(at: work) }
  let model = Workspace(binary: try fakeCLI(work))
  let lsof = work.appendingPathComponent("lsof")
  let listener = "container 1 me 3u IPv4 0x1 0t0 TCP 127.0.0.1:8080 (LISTEN)"
  let connect = { (line: String) in
    try "#!/bin/sh\necho '\(line)'\n".write(to: lsof, atomically: true, encoding: .utf8)
    try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: lsof.path)
  }
  let state = { (try? String(contentsOf: work.appendingPathComponent("state"), encoding: .utf8)) ?? "" }
  model.lsof = lsof
  model.open(work.path)
  try await eventually("open") { !model.loading }
  model.refreshServices()
  try await eventually("services") { model.services != nil }
  let web = try #require(model.services?.first)
  #expect(model.idleSince.isEmpty && model.idleTimer == nil)
  model.stopWhenIdle(web, true)
  let old = Date(timeIntervalSinceNow: -601)

  try connect(listener)
  await model.stopIdleServices()
  #expect(state() == "", "A recently used service stays")

  model.idleSince["web"] = old
  try connect(listener + "\nnc 2 me 3u IPv4 0x2 0t0 TCP 127.0.0.1:50000->127.0.0.1:8080 (ESTABLISHED)")
  await model.stopIdleServices()
  #expect(state() == "" && model.idleSince["web"]! > old)

  model.idleSince["web"] = old
  model.lsof = work.appendingPathComponent("missing")
  await model.stopIdleServices()
  #expect(state() == "" && model.idleSince["web"]! > old, "An unknown answer counts as use")

  model.lsof = lsof
  model.idleSince["web"] = old
  try connect("")
  await model.stopIdleServices()
  #expect(state() == "" && model.idleSince["web"]! > old, "A hidden listener counts as use")

  model.idleSince["web"] = old
  try connect(listener)
  await model.stopIdleServices()
  #expect(state() == "stopped\n" && model.idleSince.isEmpty && model.idleTimer == nil)
}

/// Run through `desktop/idle_live.py`, which starts one real service with a published port.
@MainActor @Test(.enabled(if: ProcessInfo.processInfo.environment["DESKTOP_LIVE_PROJECT"] != nil))
func realServiceStopsAfterItsLastConnection() async throws {
  let env = ProcessInfo.processInfo.environment
  let limit = try #require(Double(env["DESKTOP_LIVE_IDLE"] ?? ""))
  let model = Workspace(binary: URL(fileURLWithPath: try #require(env["DESKTOP_TEST_CLI"])))
  model.idleLimit = limit
  model.idleCheck = .seconds(min(30, limit / 5))
  model.open(try #require(env["DESKTOP_LIVE_PROJECT"]))
  try await eventually("open") { !model.loading }
  model.show(6)
  try await eventually("usage") { !model.listing }
  let usage = try #require(model.usage)
  #expect(usage.services.map(\.name) == ["web"] && usage.memoryBytes > 1 << 20)
  model.refreshServices()
  try await eventually("services") { model.services != nil }
  let port = try #require(model.inventory?.services.first?.network?.ports?.first?.host)

  let client = Process()
  client.executableURL = URL(fileURLWithPath: "/usr/bin/nc")
  client.arguments = ["127.0.0.1", String(port)]
  let input = Pipe()
  client.standardInput = input
  try client.run()
  defer { client.terminate() }
  model.stopWhenIdle(try #require(model.services?.first), true)
  try await Task.sleep(for: .seconds(limit * 1.5))
  #expect(client.isRunning && model.idleSince["web"] != nil, "A connected service stays")
  try input.fileHandleForWriting.close()
  client.terminate()
  client.waitUntilExit()

  let closed = Date()
  while model.idleSince["web"] != nil, Date().timeIntervalSince(closed) < limit * 1.1 + 30 {
    try await Task.sleep(for: .seconds(1))
  }
  let seconds = Date().timeIntervalSince(closed)
  print("Stopped after", Int(seconds), "seconds. Guest memory was", usage.memoryBytes / 1_048_576, "MiB")
  #expect(model.idleSince.isEmpty && model.serviceError == nil && seconds > limit * 0.7)
}

@MainActor @Test func servicePanelRenders() async throws {
  let work = try directory()
  defer { try? FileManager.default.removeItem(at: work) }
  let model = Workspace(binary: try fakeCLI(work))
  model.open(work.path)
  try await eventually("open") { !model.loading }
  model.refreshServices()
  try await eventually("services") { model.services != nil && !model.servicing }
  model.showLogs(try #require(model.services?.first))
  try await eventually("logs") { model.serviceLog != nil && !model.servicing }
  model.activeTab = 4
  let view = NSHostingView(rootView: Dashboard(model: model).preferredColorScheme(.dark))
  view.appearance = NSAppearance(named: .darkAqua)
  view.frame = NSRect(x: 0, y: 0, width: 1240, height: 800)
  let window = NSWindow(contentRect: view.frame, styleMask: [.borderless], backing: .buffered, defer: true)
  window.contentView = view
  view.layoutSubtreeIfNeeded()
  try await Task.sleep(for: .milliseconds(300))
  let image = try #require(view.bitmapImageRepForCachingDisplay(in: view.bounds))
  view.cacheDisplay(in: view.bounds, to: image)
  if let path = ProcessInfo.processInfo.environment["DESKTOP_TEST_IMAGE"] {
    try image.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: path))
  }
  #expect(image.pixelsWide >= 1240)
}

@MainActor @Test(.enabled(if: ProcessInfo.processInfo.environment["DESKTOP_TEST_CLI"] != nil))
func reopenedWindowFollowsAndStopsTheSameRun() async throws {
  _ = try #require(ProcessInfo.processInfo.environment["NATIVEBUILD_HOME"], "Keep test runs out of the real history")
  let work = try directory()
  defer { try? FileManager.default.removeItem(at: work) }
  let source = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
    .deletingLastPathComponent().appendingPathComponent("fixtures/sqlite-web")
  for file in ["app.js", "package.json", "package-lock.json", "web.mjs", ".node-version"] {
    try FileManager.default.copyItem(
      at: source.appendingPathComponent(file), to: work.appendingPathComponent(file))
  }
  try "setInterval(() => {}, 1000)".write(
    to: work.appendingPathComponent("check.mjs"), atomically: true, encoding: .utf8)
  let binary = URL(fileURLWithPath: try #require(ProcessInfo.processInfo.environment["DESKTOP_TEST_CLI"]))
  let terminal = Engine(binary: binary)
  let info = try await terminal.read(Inspection.self, ["inspect", work.path])
  let approval = try #require(info.tasks["test"]).approval
  let run = Task { try? await terminal.execute(["run", work.path, "test", "--approve", approval]) }

  var id: Int?
  for _ in 0..<2 {
    let model = Workspace(binary: binary)
    for _ in 0..<50 where model.attached == nil {
      model.open(work.path)
      try await eventually("open") { !model.loading }
      try await Task.sleep(for: .milliseconds(100))
    }
    let attached = try #require(model.attached)
    #expect(id == nil || id == attached.id)
    #expect(!model.running && model.stoppable?.id == attached.id)
    if id != nil {
      let asked = ContinuousClock.now
      model.stop()
      try await eventually("cancelled") { model.runs.first?.status == "cancelled" }
      let elapsed = ContinuousClock.now - asked
      print("Stop shown after", elapsed)
      #expect(elapsed < .seconds(2))
      #expect(model.attached == nil && model.stoppable == nil)
    }
    id = attached.id
  }
  _ = await run.value
}

/// Set `DESKTOP_DEMO_PROJECTS` to disposable, installed projects separated by colons.
@MainActor @Test(.enabled(if: ProcessInfo.processInfo.environment["DESKTOP_DEMO_PROJECTS"] != nil))
func mainActionsWorkOnEachProfile() async throws {
  let env = ProcessInfo.processInfo.environment
  _ = try #require(env["NATIVEBUILD_HOME"], "Keep test runs out of the real history")
  let binary = URL(fileURLWithPath: try #require(env["DESKTOP_TEST_CLI"]))
  for path in try #require(env["DESKTOP_DEMO_PROJECTS"]).split(separator: ":").map(String.init) {
    let model = Workspace(binary: binary)
    model.open(path)
    try await eventually("open") { !model.loading }

    for names in [["check", "typecheck", "test"], ["verify", "preflight-in-place", "test"]] {
      model.select(try #require(model.offered(names)))
      model.start()
      try await eventually("finished") { !model.busy }
      #expect(model.error == nil && model.runs.first?.status == "passed", "\(path) \(model.selectedTask) \(model.log)")
      print(path, model.selectedTask, model.runs.first?.status ?? "missing", model.runs.first?.elapsedMs ?? 0, "ms")
    }

    let preview = model.offered(["preview"])
    model.select(try #require(preview ?? model.offered(["verify"])))
    model.start()
    try await eventually("started") { model.stoppable != nil && (preview == nil || model.previewURL != nil) }
    let id = try #require(model.stoppable).id
    let url = model.previewURL
    if let url {
      let (_, response) = try await URLSession.shared.data(from: url)
      #expect((response as? HTTPURLResponse)?.statusCode == 200)
    }

    let reopened = Workspace(binary: binary)
    reopened.open(path)
    try await eventually("reopened") { !reopened.loading }
    #expect(reopened.attached?.id == id && !reopened.running)
    let asked = ContinuousClock.now
    reopened.stop()
    try await eventually("stopped") { reopened.runs.first?.status == "cancelled" && !model.busy }
    #expect(ContinuousClock.now - asked < .seconds(2))
    #expect(reopened.runs.first?.id == id && model.runs.first?.id == id && model.previewURL == nil)
    if let url {
      await #expect(throws: (any Error).self) { try await URLSession.shared.data(from: url) }
    }
    print(path, model.selectedTask, "stopped from the reopened window after", ContinuousClock.now - asked)
  }
}
