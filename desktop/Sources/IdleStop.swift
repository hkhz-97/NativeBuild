import Foundation

/// Services that the user asked to stop when unused. The choice ends when the app
/// closes or opens another project. The CLI still refuses a service with an active
/// command or a dependent service.
extension Workspace {
  func stopWhenIdle(_ service: Service, _ enabled: Bool) {
    idleSince[service.name] = enabled ? Date() : nil
    if idleSince.isEmpty {
      idleTimer?.cancel()
      idleTimer = nil
    } else if idleTimer == nil {
      idleTimer = Task {
        while !Task.isCancelled {
          try? await Task.sleep(for: idleCheck)
          if !Task.isCancelled { await stopIdleServices() }
        }
      }
    }
  }

  func resetIdleStops() {
    idleTimer?.cancel()
    idleTimer = nil
    idleSince = [:]
  }

  func stopIdleServices() async {
    let path = folder
    guard !servicing, !proposing else { return touch() }
    // An unknown answer counts as use.
    guard let latest = try? await engine.read([Run].self, ["history", path]),
      let state = try? await engine.read(Inventory.self, ["container", "inventory", path]), path == folder
    else { return touch() }
    for (name, since) in idleSince {
      guard let row = state.services.first(where: { $0.name == name }), row.state != "stopped" else {
        idleSince[name] = nil
        continue
      }
      var connected = false
      for port in row.network?.ports ?? [] where !connected {
        let table = try? await Engine(binary: lsof).execute(["-nP", "-iTCP:\(port.host)"])
        connected = Self.connected(String(decoding: table ?? Data(), as: UTF8.self), port: port.host)
      }
      guard path == folder else { return }
      let used =
        connected || latest.contains { $0.status == "running" || Double($0.startedAtMs) / 1000 > since.timeIntervalSince1970 }
      if used {
        idleSince[name] = Date()
      } else if Date().timeIntervalSince(since) >= idleLimit {
        do {
          try await engine.execute(["container", "stop", path, name])
          idleSince[name] = nil
        } catch {
          idleSince[name] = Date()
          if path == folder { serviceError = error.localizedDescription }
        }
        if path == folder, activeTab == 4 { refreshServices() }
      }
      guard path == folder else { return }
    }
    if idleSince.isEmpty { resetIdleStops() }
  }

  private func touch() {
    for name in idleSince.keys { idleSince[name] = Date() }
  }

  /// macOS can hide sockets from a process and still report success. Trust an
  /// unused port only when its own listener is visible.
  nonisolated static func connected(_ table: String, port: Int) -> Bool {
    !table.contains(":\(port) (LISTEN)") || table.contains("(ESTABLISHED)")
  }
}
