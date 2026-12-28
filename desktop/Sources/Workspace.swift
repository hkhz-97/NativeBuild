import SwiftUI

@MainActor @Observable
final class Workspace {
  let engine: Engine
  init(binary: URL = Bundle.main.bundleURL.appendingPathComponent("Contents/Helpers/nativebuild")) {
    engine = Engine(binary: binary)
  }
  var folders = UserDefaults.standard.stringArray(forKey: "folders") ?? []
  var folder = ""
  var inspection: Inspection?
  var runs: [Run] = []
  var queue: Queue?
  var loading = false
  var running = false
  var busy: Bool { loading || running }
  var log = ""
  var error: String?
  var current: Run?
  var selectedTask = ""
  var reviewing = false
  var activeTab = 0
  var metrics: Metrics?
  var branch = ""
  var commands = false
  var viewing: Int?
  var outputID: Int?
  var services: [Service]?
  var servicing = false
  var serviceError: String?
  var serviceLog: (String, String)?
  /// When each service that may stop itself was last used.
  var idleSince: [String: Date] = [:]
  @ObservationIgnored var idleTimer: Task<Void, Never>?
  @ObservationIgnored var idleLimit: TimeInterval = 600
  @ObservationIgnored var idleCheck: Duration = .seconds(30)
  @ObservationIgnored var lsof = URL(fileURLWithPath: "/usr/sbin/lsof")
  var tools: [Doctor.Tool] = []
  var proposal: Proposal?
  var proposing = false
  var proposalError: String?
  var applied: String?
  var inventory: Inventory?
  var usage: Usage?
  var children: (count: Int, bytes: Int64)?
  var listing = false
  var inventoryError: String?
  var image: (String, ImageReport)?
  var verifying = false
  var imageError: String?
  var storage: Storage?
  var storing = false
  var storageError: String?
  private var follower: Task<Void, Never>?
  /// A run that this window did not start, such as one from a terminal or an earlier session.
  var attached: Run? { running ? nil : runs.first { $0.status == "running" } }
  var stoppable: Run? {
    let run = current ?? attached
    return run?.status == "running" ? run : nil
  }
  var lastFullCheck: Run? { runs.first { ["passed", "failed"].contains($0.checks["full"]) } }
  var previewURL: URL? {
    guard running, selectedTask == "preview",
      let match = log.firstMatch(of: /http:\/\/127\.0\.0\.1:\d+/)
    else { return nil }
    return URL(string: String(match.output))
  }
  /// The first task this project offers from a preferred order.
  func offered(_ names: [String]) -> String? { names.first { inspection?.tasks[$0] != nil } }
  var run: Run? {
    if running { return current }
    return runs.first { $0.id == viewing } ?? runs.first
  }
  func select(_ name: String) {
    selectedTask = name
    commands = false
    reviewing = true
  }

  func choose() {
    let panel = NSOpenPanel()
    panel.canChooseDirectories = true
    panel.canChooseFiles = false
    panel.prompt = "Inspect project"
    if panel.runModal() == .OK, let url = panel.url { open(url.path) }
  }

  func refreshQueue() {
    Task {
      do { queue = try await engine.read(Queue.self, ["queue", "--json"]) } catch {
        queue = nil
        self.error = error.localizedDescription
      }
    }
  }

  func open(_ path: String) {
    guard !busy, !path.isEmpty else { return }
    if folder != path {
      log = ""
      branch = ""
      metrics = nil
      viewing = nil
      outputID = nil
      runs = []
      services = nil
      serviceLog = nil
      serviceError = nil
      inventory = nil
      usage = nil
      children = nil
      inventoryError = nil
      resetIdleStops()
      proposal = nil
      proposalError = nil
      applied = nil
      tools = []
      activeTab = 0
      selectedTask = ""
    }
    folder = path
    folders.removeAll { $0 == path }
    folders.insert(path, at: 0)
    UserDefaults.standard.set(folders, forKey: "folders")
    loading = true
    inspection = nil
    queue = nil
    error = nil
    Task {
      defer { loading = false }
      do {
        let info = try await engine.read(Inspection.self, ["inspect", path])
        inspection = info
        let git = Engine(binary: URL(fileURLWithPath: "/usr/bin/git"))
        let head = try? await git.execute(["-C", path, "branch", "--show-current"])
        branch = String(decoding: head ?? Data(), as: UTF8.self).trimmingCharacters(
          in: .whitespacesAndNewlines)
        if info.tasks[selectedTask] == nil {
          selectedTask = info.tasks["check"] == nil ? info.tasks.keys.sorted().first ?? "" : "check"
        }
        runs = try await engine.read([Run].self, ["history", path])
        queue = try await engine.read(Queue.self, ["queue", "--json"])
        tools = (try? await engine.read(Doctor.self, ["doctor", path]))?.tools ?? []
        follow(path)
      } catch { self.error = error.localizedDescription }
      if activeTab == 4 { refreshServices() }
      if activeTab == 6 { refreshInventory() }
    }
  }

  /// Read the shared timeline until a run from another client ends. Idle windows never poll.
  private func follow(_ path: String) {
    follower?.cancel()
    guard attached != nil else { return }
    follower = Task {
      while !Task.isCancelled, !running, path == folder, attached != nil {
        try? await Task.sleep(for: .seconds(1))
        guard !Task.isCancelled, !running,
          let latest = try? await engine.read([Run].self, ["history", path]), path == folder, !running
        else { continue }
        runs = latest
      }
    }
  }

  func start() {
    reviewing = false
    guard !busy, let info = inspection, let plan = info.tasks[selectedTask] else { return }
    let name = selectedTask
    follower?.cancel()
    let args = ["run", folder, name, "--approve", plan.approval]
    metrics = nil
    viewing = nil
    outputID = nil
    running = true
    activeTab = 1
    log = "$ " + plan.command + "\n"
    error = nil
    Task {
      let (events, sink) = AsyncStream<(Data, Bool)>.makeStream()
      let reader = Task {
        for await (line, diagnostic) in events {
          if diagnostic {
            if line.starts(with: Metrics.prefix.utf8) {
              metrics = try? Engine.decode(Metrics.self, line.dropFirst(Metrics.prefix.utf8.count))
            } else if !line.isEmpty {
              append(String(decoding: line, as: UTF8.self))
            }
          } else {
            do {
              let run = try Engine.decode(Run.self, line)
              guard run.project == info.project, run.task == name else {
                throw Failure("Unexpected run identity.")
              }
              current = run
              viewing = run.id
              outputID = run.id
              runs.removeAll { $0.id == run.id }
              runs.insert(run, at: 0)
              append("#\(run.id)  \(run.task)  ·  \(run.status)")
            } catch { self.error = error.localizedDescription }
          }
        }
      }
      do {
        try await engine.execute(args) { data, diagnostic in sink.yield((data, diagnostic)) }
      } catch { self.error = error.localizedDescription }
      sink.finish()
      await reader.value
      current = nil
      running = false
      let lastError = error
      open(folder)
      error = lastError
    }
  }

  func append(_ line: String) {
    log += line + "\n"
    if log.utf8.count > 128000 { log = String(log.suffix(60000)) }
  }

  func stop() {
    guard let run = stoppable else { return }
    Task {
      do {
        try await engine.execute(["stop", String(run.id)])
        append("Stop requested for #\(run.id)")
      } catch { self.error = error.localizedDescription }
    }
  }
}
