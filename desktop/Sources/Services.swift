import SwiftUI

struct Service: Decodable, Identifiable, Equatable {
  let name, state, runtime, manifestDigest: String
  let generation: Int
  let healthPort: Int?
  var id: String { name }
  var running: Bool { !["stopped", "stopping"].contains(state) }
}

struct Doctor: Decodable {
  let tools: [Tool]
  struct Tool: Decodable, Identifiable {
    let name, status: String
    let expected, installed: String?
    var id: String { name }
  }
}

extension Workspace {
  func refreshServices() {
    guard !folder.isEmpty, !servicing else { return }
    let path = folder
    servicing = true
    Task {
      defer { servicing = false }
      do {
        let found = try await engine.read([Service].self, ["container", "ps", path])
        guard path == folder else { return }
        services = found
        serviceError = nil
      } catch {
        services = nil
        serviceError = error.localizedDescription
      }
    }
  }

  func showLogs(_ service: Service) {
    serviceTask(["container", "logs", folder, service.name, "--tail", "200"]) { data in
      self.serviceLog = (service.name, String(decoding: data, as: UTF8.self))
    }
  }

  func stopService(_ service: Service) {
    serviceTask(["container", "stop", folder, service.name]) { _ in }
  }

  private func serviceTask(_ args: [String], then finish: @escaping @MainActor (Data) -> Void) {
    guard !servicing else { return }
    let path = folder
    if idleSince[args[3]] != nil { idleSince[args[3]] = Date() }
    servicing = true
    Task {
      do {
        let data = try await engine.execute(args)
        if path == folder {
          finish(data)
          serviceError = nil
        }
      } catch { serviceError = error.localizedDescription }
      let failure = serviceError
      servicing = false
      // A failed stop can still change the state. Read it back in both cases.
      if args[1] == "stop" {
        if let found = try? await engine.read([Service].self, ["container", "ps", path]), path == folder {
          services = found
        }
        serviceError = failure
      }
    }
  }

  func control(_ args: [String]) {
    Task {
      do {
        try await engine.execute(["queue"] + args)
        error = nil
      } catch { self.error = error.localizedDescription }
      queue = try? await engine.read(Queue.self, ["queue", "--json"])
    }
  }
}

struct ServicesView: View {
  let model: Workspace
  @State private var stopping: Service?

  var body: some View {
    VStack(alignment: .leading, spacing: 16) {
      HStack {
        Text("Services").font(.largeTitle.bold())
        Spacer()
        if model.servicing { ProgressView().controlSize(.small) }
        Button("Refresh") { model.refreshServices() }.disabled(model.servicing)
      }
      Text("Services that NativeBuild started for this checkout. Restart or remove one service with the CLI.")
        .foregroundStyle(.secondary)
      StackControls(model: model)
      if let message = model.serviceError {
        Text(message).foregroundStyle(.orange).textSelection(.enabled)
      }
      if let services = model.services {
        if services.isEmpty {
          ContentUnavailableView("No services", systemImage: "shippingbox")
        } else {
          List(services) { service in
            HStack(spacing: 12) {
              Circle().fill(color(service.state)).frame(width: 8, height: 8)
              Text(service.name).bold()
              Text(service.state).foregroundStyle(.secondary)
              Spacer()
              Text(service.manifestDigest.dropFirst(7).prefix(12)).font(.callout.monospaced())
                .foregroundStyle(.secondary).help(service.manifestDigest)
              Text("Generation \(service.generation)").foregroundStyle(.secondary)
              Toggle(
                "Stop when idle",
                isOn: Binding(get: { model.idleSince[service.name] != nil }, set: { model.stopWhenIdle(service, $0) })
              ).disabled(!service.running)
                .help("Stops after 10 minutes without a run or a connection to a published port. Traffic between containers does not count.")
              Button("Logs") { model.showLogs(service) }
              Button("Stop…") { stopping = service }.disabled(!service.running)
            }.padding(.vertical, 6).disabled(model.servicing)
          }.listStyle(.inset).frame(minHeight: 120)
        }
      }
      if let (name, text) = model.serviceLog {
        Text("Last 200 log lines from \(name)").font(.headline)
        ScrollView {
          Text(text.isEmpty ? "No output" : text).font(.system(.body, design: .monospaced))
            .frame(maxWidth: .infinity, alignment: .leading).textSelection(.enabled).padding()
        }.background(.black.opacity(0.3), in: RoundedRectangle(cornerRadius: 10))
      }
    }.padding(24)
      .confirmationDialog(
        "Stop \(stopping?.name ?? "")?", isPresented: Binding(get: { stopping != nil }, set: { if !$0 { stopping = nil } }),
        presenting: stopping
      ) { service in
        Button("Stop \(service.name)", role: .destructive) { model.stopService(service) }
      } message: { _ in
        Text("Its volume and backups stay. Other projects are not affected.")
      }
  }

  func color(_ state: String) -> Color {
    switch state {
    case "healthy": .mint
    case "stopped": .gray
    case "unhealthy": .red
    default: .yellow
    }
  }
}
