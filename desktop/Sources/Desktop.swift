import SwiftUI

@main
struct Desktop: App {
  @State private var model = Workspace()
  var body: some Scene {
    Window("NativeBuild", id: "main") {
      Dashboard(model: model)
        .preferredColorScheme(.dark)
        .tint(lime)
        .frame(minWidth: 960, minHeight: 610)
        .onAppear {
          if model.folder.isEmpty, let path = model.folders.first { model.open(path) }
        }
    }
    .defaultSize(width: 1240, height: 800)
    .windowStyle(.hiddenTitleBar)
    MenuBarExtra("NativeBuild", systemImage: model.stoppable != nil ? "hammer.fill" : "square.stack.3d.up") {
      MenuContents(model: model)
    }
  }
}

struct MenuContents: View {
  @Environment(\.openWindow) var openWindow
  let model: Workspace
  var body: some View {
    if let run = model.runs.first { Text("\(run.task) · \(run.status)") }
    Button("Show NativeBuild") {
      openWindow(id: "main")
      NSApp.activate(ignoringOtherApps: true)
    }
    if model.stoppable != nil { Button("Stop run") { model.stop() } }
    if let url = model.previewURL { Link("Open preview", destination: url) }
    Divider()
    Button("Quit NativeBuild") { NSApp.terminate(nil) }.disabled(model.running)
  }
}

struct Dashboard: View {
  @Bindable var model: Workspace
  @State var query = ""
  var body: some View {
    layout
      .sheet(
        isPresented: Binding(
          get: { model.commands || model.reviewing },
          set: {
            if !$0 {
              model.commands = false
              model.reviewing = false
            }
          })
      ) {
        if model.commands {
          commandMenu
        } else if let plan = model.inspection?.tasks[model.selectedTask] {
          VStack(alignment: .leading, spacing: 16) {
            Text("Run \(model.selectedTask)?").font(.title2.bold())
            Text(model.folder).textSelection(.enabled)
            ScrollView {
              Text(plan.command).font(.system(.body, design: .monospaced))
                .frame(maxWidth: .infinity, alignment: .leading).textSelection(.enabled)
            }.frame(maxHeight: 140)
            Text(
              "Only run trusted projects. Review the project scripts and source before approving this snapshot."
            )
            if model.selectedTask.hasSuffix("-in-place") {
              Label(
                "This task writes directly to the checkout.",
                systemImage: "exclamationmark.triangle"
              )
              .foregroundStyle(.orange)
            }
            Text(plan.approval).font(.caption.monospaced()).foregroundStyle(.secondary)
              .textSelection(
                .enabled)
            HStack {
              Spacer()
              Button("Cancel") { model.reviewing = false }.keyboardShortcut(.cancelAction)
              Button("Approve and run") { model.start() }.buttonStyle(.borderedProminent)
            }
          }.padding(24).frame(width: 520).preferredColorScheme(.dark)
        }
      }
  }

  @ViewBuilder var results: some View {
    switch model.activeTab {
    case 3:
      ScrollView {
        VStack(alignment: .leading, spacing: 12) {
          Text("Diagnostics").font(.headline)
          if let error = model.error { Text(error).foregroundStyle(.orange) }
          if let run = model.run {
            if run.details?.interrupted == true {
              Text("The controller of this run stopped before it finished. Run it again.").foregroundStyle(.orange)
            }
            ForEach(run.checks.keys.sorted(), id: \.self) { key in
              LabeledContent(key, value: run.checks[key] ?? "unknown")
            }
          }
        }.padding(24).textSelection(.enabled)
      }
    case 1:
      ScrollView {
        Text(
          model.outputID != nil && model.outputID != model.run?.id
            ? "Output is available only for the last local run."
            : model.log.isEmpty ? "Output from your next run will appear here." : model.log
        )
        .font(.system(.body, design: .monospaced)).textSelection(.enabled)
        .frame(maxWidth: .infinity, alignment: .leading).padding()
      }.background(.black.opacity(0.3), in: RoundedRectangle(cornerRadius: 10))
    case 2:
      scheduler
    case 4:
      ServicesView(model: model)
    case 5:
      StorageView(model: model)
    case 6:
      DataView(model: model)
    case 7:
      ImagesView(model: model)
    default:
      if model.runs.isEmpty {
        ContentUnavailableView(
          "No runs yet", systemImage: "clock",
          description: Text("Choose a task to review its command."))
      } else {
        List(model.runs) { run in
          DisclosureGroup {
            Button("View timeline") { model.viewing = run.id }.disabled(model.busy)
            ForEach(run.checks.keys.sorted(), id: \.self) { key in
              LabeledContent(key, value: run.checks[key] ?? "unknown")
            }
          } label: {
            HStack(spacing: 12) {
              Circle().fill(
                run.status == "passed" ? Color.mint : run.status == "failed" ? .red : .yellow
              )
              .frame(width: 8, height: 8)
              Text(run.task).bold()
              Text(run.status).foregroundStyle(.secondary)
              Spacer()
              Text(
                Date(timeIntervalSince1970: Double(run.startedAtMs) / 1000),
                format: .dateTime.day().month().hour().minute())
              Text(run.elapsedMs.map { "\($0) ms" } ?? "—").frame(width: 86, alignment: .trailing)
              Text("#\(run.id)").foregroundStyle(.secondary)
            }.monospacedDigit().padding(.vertical, 8)
          }
        }.listStyle(.inset)
      }
    }
  }
}
