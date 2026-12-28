import SwiftUI

struct Inventory: Decodable {
  let schemaVersion: Int
  let services: [Row]
  let volumes: [Volume]
  let backups: [Backup]
  let guestLimits: Limits
  struct Row: Decodable, Identifiable {
    let name, state: String
    let volume: String?
    let network: Network?
    var id: String { name }
  }
  struct Network: Decodable {
    let name: String
    let aliases: [String]?
    let ports: [Port]?
  }
  struct Port: Decodable { let host, guest: Int }
  struct Volume: Decodable, Identifiable {
    let name: String
    let valid: Bool
    let dataFormat: String?
    var id: String { name }
  }
  struct Backup: Decodable, Identifiable {
    let backup: String
    let valid: Bool
    let volume: String?
    var id: String { backup }
  }
  struct Limits: Decodable { let active, cpus, memoryMib: Int }
}

struct Usage: Decodable {
  let schemaVersion: Int
  let services: [Guest]
  let memoryBytes: Int64
  struct Guest: Decodable, Identifiable {
    let name: String
    let measured: Bool
    let memoryBytes, cpuUs: Int64?
    var id: String { name }
  }
}

/// Memory of the commands that the app started, from one `ps` table. The app
/// itself and other terminals are not included.
func childMemory(_ table: String, of root: Int32) -> (count: Int, bytes: Int64) {
  let rows = table.split(separator: "\n").compactMap { line -> (pid: Int32, parent: Int32, bytes: Int64)? in
    let fields = line.split(separator: " ", omittingEmptySubsequences: true)
    guard fields.count == 3, let pid = Int32(fields[0]), let parent = Int32(fields[1]), let size = Int64(fields[2])
    else { return nil }
    return (pid, parent, size * 1024)
  }
  let children = Dictionary(grouping: rows, by: \.parent)
  var pending = [root]
  var seen: Set<Int32> = [root]
  var found: (count: Int, bytes: Int64) = (0, 0)
  while let next = pending.popLast() {
    for row in children[next] ?? [] where seen.insert(row.pid).inserted {
      found.count += 1
      found.bytes += row.bytes
      pending.append(row.pid)
    }
  }
  return found
}

struct ImageReport: Decodable {
  let platform, manifestDigest: String
}

extension Workspace {
  func show(_ tab: Int) {
    activeTab = tab
    switch tab {
    case 2: refreshQueue()
    case 4: refreshServices()
    case 5: refreshStorage()
    case 6: refreshInventory()
    default: break
    }
  }

  func refreshInventory() {
    guard !folder.isEmpty, !listing else { return }
    let path = folder
    listing = true
    Task {
      defer { listing = false }
      do {
        let found = try await engine.read(Inventory.self, ["container", "inventory", path])
        guard path == folder else { return }
        guard found.schemaVersion == 1 else {
          throw Failure("Unsupported CLI event version. Update the desktop app.")
        }
        let measured = found.guestLimits.active == 0 ? nil : try? await engine.read(Usage.self, ["container", "usage", path])
        let table = try? await Engine(binary: URL(fileURLWithPath: "/bin/ps")).execute(["-axo", "pid=,ppid=,rss="])
        guard path == folder else { return }
        inventory = found
        usage = measured
        children = table.map { childMemory(String(decoding: $0, as: UTF8.self), of: getpid()) }
        inventoryError = nil
      } catch {
        guard path == folder else { return }
        inventory = nil
        inventoryError = error.localizedDescription
      }
    }
  }

  func verifyImage(_ path: String, platform: String) {
    guard !verifying else { return }
    verifying = true
    image = nil
    imageError = nil
    Task {
      defer { verifying = false }
      do {
        image = (path, try await engine.read(ImageReport.self, ["verify-image", path, platform]))
      } catch { imageError = error.localizedDescription }
    }
  }
}

struct DataView: View {
  let model: Workspace

  var body: some View {
    ScrollView {
      VStack(alignment: .leading, spacing: 12) {
        HStack {
          Text("Volumes and networks").font(.largeTitle.bold())
          Spacer()
          if model.listing { ProgressView().controlSize(.small) }
          Button("Refresh") { model.refreshInventory() }.disabled(model.listing)
        }
        Text("Saved state for this checkout. Open Services for a live check.").foregroundStyle(.secondary)
        if let message = model.inventoryError {
          Text(message).foregroundStyle(.orange).textSelection(.enabled)
        }
        if let data = model.inventory {
          UsageContent(guests: data.guestLimits.active, usage: model.usage, children: model.children)
          DataContent(data: data)
        }
      }.padding(24)
    }
  }
}

struct UsageContent: View {
  let guests: Int
  let usage: Usage?
  let children: (count: Int, bytes: Int64)?

  var body: some View {
    VStack(alignment: .leading, spacing: 6) {
      Text("Memory in use").font(.headline).padding(.top, 8)
      line("Commands started by this app", children.map { $0.bytes })
      line("Virtual machines", machines)
      ForEach(usage?.services ?? []) { guest in
        line("    " + guest.name, guest.measured ? guest.memoryBytes : nil)
      }
      if let machines, let children { line("Total", machines + children.bytes) }
    }.textSelection(.enabled)
  }

  private var machines: Int64? {
    if guests == 0 { return 0 }
    guard let usage, usage.services.allSatisfy(\.measured) else { return nil }
    return usage.memoryBytes
  }

  private func line(_ name: String, _ bytes: Int64?) -> some View {
    HStack {
      Text(name)
      Spacer()
      if let bytes { Text(bytes, format: .byteCount(style: .memory)) } else { Text("Not measured").foregroundStyle(.orange) }
    }
  }
}

struct DataContent: View {
  let data: Inventory

  var body: some View {
    VStack(alignment: .leading, spacing: 12) {
      Text("Virtual machines").font(.headline).padding(.top, 8)
      Text(
        data.guestLimits.active == 0
          ? "No active guests"
          : "\(data.guestLimits.active) active, limited to \(data.guestLimits.cpus) CPUs and \(data.guestLimits.memoryMib) MiB in total"
      )
      Text("Volumes").font(.headline).padding(.top, 8)
      if data.volumes.isEmpty { Text("No volumes").foregroundStyle(.secondary) }
      ForEach(data.volumes) { volume in
        row(volume.name, volume.valid ? volume.dataFormat ?? "" : "Damaged",
          data.services.filter { $0.volume == volume.name }.map(\.name).joined(separator: ", "))
      }
      Text("Backups").font(.headline).padding(.top, 8)
      if data.backups.isEmpty { Text("No backups").foregroundStyle(.secondary) }
      ForEach(data.backups) { backup in
        row(String(backup.backup.prefix(12)), backup.valid ? "" : "Damaged", backup.volume ?? "")
      }
      Text("Networks").font(.headline).padding(.top, 8)
      if !data.services.contains(where: { $0.network != nil }) {
        Text("No service uses a network").foregroundStyle(.secondary)
      }
      ForEach(data.services) { service in
        if let network = service.network {
          row(service.name, (network.aliases ?? []).joined(separator: ", "), ports(network))
        }
      }
    }
  }

  private func ports(_ network: Inventory.Network) -> String {
    (network.ports ?? []).map { "127.0.0.1:\($0.host) to \($0.guest)" }.joined(separator: ", ")
  }

  private func row(_ name: String, _ detail: String, _ trailing: String) -> some View {
    HStack {
      Text(name).bold()
      Text(detail).foregroundStyle(.secondary)
      Spacer()
      Text(trailing).foregroundStyle(.secondary)
    }.textSelection(.enabled)
  }
}

struct ImagesView: View {
  let model: Workspace
  @State private var picking = false
  @State private var platform = "linux/arm64"

  var body: some View {
    VStack(alignment: .leading, spacing: 16) {
      Text("Images").font(.largeTitle.bold())
      Text("Check the files and digests of a local OCI image folder. Pull and push images with the CLI.")
        .foregroundStyle(.secondary)
      HStack {
        Picker("Platform", selection: $platform) {
          ForEach(["linux/arm64", "linux/amd64"], id: \.self) { Text($0) }
        }.fixedSize()
        Button("Choose image folder…") { picking = true }.disabled(model.verifying)
        if model.verifying { ProgressView().controlSize(.small) }
      }
      if let message = model.imageError {
        Text(message).foregroundStyle(.orange).textSelection(.enabled)
      }
      if let (path, report) = model.image {
        Text("Verified for \(report.platform)").foregroundStyle(.mint)
        Text(path)
        Text(report.manifestDigest).font(.body.monospaced())
      }
      Divider()
      ImageBuild(model: model, platform: platform)
      Spacer()
    }.textSelection(.enabled).padding(24).frame(maxWidth: .infinity, alignment: .leading)
      .fileImporter(isPresented: $picking, allowedContentTypes: [.folder]) { result in
        if let url = try? result.get() { model.verifyImage(url.path, platform: platform) }
      }
  }
}
