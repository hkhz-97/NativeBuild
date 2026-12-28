import SwiftUI

struct Storage: Decodable {
  let schemaVersion: Int
  let caches: [Cache]
  let keptBytes: [String: Int]
  struct Cache: Decodable, Identifiable, Equatable {
    let id, approval: String
    let bytes, modifiedAtMs: Int
  }
}

extension Workspace {
  func refreshStorage() {
    storageTask(nil)
  }

  func clean(_ cache: Storage.Cache) {
    storageTask(["storage", "--clean", cache.id, "--approve", cache.approval])
  }

  private func storageTask(_ change: [String]?) {
    guard !storing else { return }
    storing = true
    storageError = nil
    Task {
      defer { storing = false }
      do { if let change { try await engine.execute(change) } } catch {
        storageError = error.localizedDescription
      }
      do {
        let report = try await engine.read(Storage.self, ["storage"])
        guard report.schemaVersion == 1 else {
          throw Failure("Unsupported CLI event version. Update the desktop app.")
        }
        storage = report
      } catch {
        storage = nil
        storageError = error.localizedDescription
      }
    }
  }
}

struct StorageView: View {
  let model: Workspace
  @State private var removing: Storage.Cache?
  private let names = [
    "builds": "Exported builds", "dependencies": "npm installations",
    "incremental": "TypeScript state", "next-swc-v1": "Saved compilers",
  ]

  var body: some View {
    ScrollView {
      VStack(alignment: .leading, spacing: 16) {
        HStack {
          Text("Storage").font(.largeTitle.bold())
          Spacer()
          if model.storing { ProgressView().controlSize(.small) }
          Button("Refresh") { model.refreshStorage() }.disabled(model.storing)
        }
        if let message = model.storageError {
          Text(message).foregroundStyle(.orange).textSelection(.enabled)
        }
        if let storage = model.storage {
          Text("Next.js compiler caches").font(.headline)
          Text("The next build recreates a removed cache and takes longer.").foregroundStyle(.secondary)
          if storage.caches.isEmpty { Text("No compiler caches") }
          ForEach(storage.caches) { cache in
            HStack {
              Text(cache.id.prefix(12)).font(.body.monospaced()).help(cache.id)
              Text(
                Date(timeIntervalSince1970: Double(cache.modifiedAtMs) / 1000),
                format: .dateTime.day().month().hour().minute()
              ).foregroundStyle(.secondary)
              Spacer()
              Text(Int64(cache.bytes), format: .byteCount(style: .file)).monospacedDigit()
              Button("Remove…") { removing = cache }.disabled(model.storing)
            }
            Divider()
          }
          Text("Kept by this app").font(.headline).padding(.top, 8)
          ForEach(storage.keptBytes.keys.sorted(), id: \.self) { key in
            HStack {
              Text(names[key] ?? key)
              Spacer()
              Text(Int64(storage.keptBytes[key] ?? 0), format: .byteCount(style: .file)).monospacedDigit()
            }
          }
        }
      }.padding(24)
    }
    .confirmationDialog(
      "Remove this compiler cache?",
      isPresented: Binding(get: { removing != nil }, set: { if !$0 { removing = nil } }), presenting: removing
    ) { cache in
      Button("Remove cache", role: .destructive) { model.clean(cache) }
    } message: { _ in
      Text("Builds, run history, volumes and backups stay.")
    }
  }
}
