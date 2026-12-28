import Charts
import SwiftUI

let lime = Color(red: 0.75, green: 0.97, blue: 0.46)
private let panel = Color(white: 0.09)
private let surface = Color(white: 0.115)
private let base = Color(white: 0.061)

extension Dashboard {
  var layout: some View {
    VStack(spacing: 0) {
      header
      Divider()
      HStack(spacing: 0) {
        rail
        Divider()
        if model.folder.isEmpty {
          ContentUnavailableView {
            Label("Open a local project", systemImage: "square.stack.3d.up")
          } description: {
            Text("Review the command and source before starting each run.")
          } actions: {
            Button("Choose folder…") { model.choose() }.buttonStyle(.borderedProminent)
          }
        } else {
          VStack(spacing: 0) {
            if ![2, 4, 5, 6, 7].contains(model.activeTab) { timeline.padding(24) }
            tabs
            Divider()
            results.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
              .background(Color.black.opacity(0.18))
          }.background(base)
          Divider()
          resources.frame(width: 275)
        }
      }
      Divider()
      HStack {
        Circle().fill(model.inspection == nil ? .gray : lime).frame(width: 6, height: 6)
        Text(
          model.loading ? "Inspecting…" : model.inspection == nil ? "Local CLI" : "CLI connected")
        Divider().frame(height: 12).padding(.horizontal, 6)
        Text("macOS · " + ProcessInfo.processInfo.operatingSystemVersionString)
        Spacer()
        if let ms = model.run?.details?.queuedMs { Text("Queued \(ms) ms") }
        Text("Desktop preview")
      }.font(.caption).foregroundStyle(.secondary).padding(.horizontal, 20).frame(height: 30)
    }
    .background(panel)

  }

  var header: some View {
    HStack(spacing: 14) {
      Text("N").font(.title2.bold()).foregroundStyle(.black).frame(width: 26, height: 26)
        .background(lime, in: RoundedRectangle(cornerRadius: 7))
      Text("NativeBuild").font(.title3.bold())
      Divider().frame(height: 20)
      Menu {
        ForEach(model.folders, id: \.self) { path in Button(path) { model.open(path) } }
        Button("Open project…") { model.choose() }
      } label: {
        Label(
          model.inspection?.name
            ?? (model.folder.isEmpty
              ? "Projects" : URL(fileURLWithPath: model.folder).lastPathComponent),
          systemImage: "shippingbox")
      }.menuStyle(.borderlessButton).fixedSize().help(model.folder).disabled(model.busy)
      if !model.branch.isEmpty {
        Label(model.branch, systemImage: "arrow.triangle.branch").font(.callout.monospaced())
          .foregroundStyle(.secondary).lineLimit(1)
      }
      Spacer()
      Button {
        model.open(model.folder)
      } label: {
        Image(systemName: "arrow.clockwise")
      }
      .buttonStyle(.plain).disabled(model.busy || model.folder.isEmpty).help("Refresh")
      .keyboardShortcut("r")
      Button {
        query = ""
        model.commands = true
      } label: {
        Label("Commands   ⌘K", systemImage: "magnifyingglass")
      }.keyboardShortcut("k").disabled(model.busy)
      Button {
        model.activeTab = 2
        model.refreshQueue()
      } label: {
        Label("Scheduler", systemImage: "server.rack")
      }.buttonStyle(.plain).disabled(model.busy || model.folder.isEmpty)
    }.padding(.leading, 90).padding(.trailing, 24).frame(height: 60)
  }

  var rail: some View {
    VStack(spacing: 14) {
      ForEach([1, 2, 4, 6, 7, 5, 3, 0], id: \.self) { index in
        let icon = [
          "checkmark", "waveform.path.ecg", "square.3.layers.3d", "exclamationmark.circle",
          "shippingbox", "internaldrive", "externaldrive.connected.to.line.below", "opticaldisc",
        ][index]
        let name = ["Run history", "Output", "Machine queue", "Diagnostics", "Services", "Storage", "Data", "Images"][index]
        Button {
          model.show(index)
        } label: {
          Image(systemName: icon).font(.title3).frame(width: 40, height: 40)
            .foregroundStyle(model.activeTab == index ? lime : Color.secondary)
            .background(
              model.activeTab == index ? lime.opacity(0.09) : .clear,
              in: RoundedRectangle(cornerRadius: 10))
        }.buttonStyle(.plain).help(name).accessibilityLabel(name).disabled(model.folder.isEmpty)
      }
      Spacer()
      Button {
        model.choose()
      } label: {
        Image(systemName: "folder.badge.plus").font(.title3)
      }
      .keyboardShortcut("o").buttonStyle(.plain).disabled(model.busy).help("Open project…")
      .accessibilityLabel("Open project")
    }.padding(.vertical, 24).frame(width: 66)
  }

  var tabs: some View {
    HStack(spacing: 22) {
      ForEach([1, 0, 3, 2, 4, 6, 7, 5], id: \.self) { i in
        Button {
          model.show(i)
        } label: {
          Text(["Run history", "Output", "Queue", "Diagnostics", "Services", "Storage", "Data", "Images"][i]).fontWeight(.semibold)
            .foregroundStyle(model.activeTab == i ? .primary : .secondary)
            .padding(.vertical, 12)
            .overlay(alignment: .bottom) {
              if model.activeTab == i { Rectangle().fill(lime).frame(height: 2) }
            }
        }.buttonStyle(.plain)
      }
      Spacer()
    }.padding(.horizontal, 24)
  }

  var commandMenu: some View {
    let tasks = (model.inspection?.tasks.keys.map { $0 } ?? []).sorted()
    return VStack(spacing: 0) {
      HStack {
        Image(systemName: "magnifyingglass").foregroundStyle(lime)
        TextField("Find a command…", text: $query).textFieldStyle(.plain).font(.title3)
        Button("Esc") { model.commands = false }.keyboardShortcut(.cancelAction)
      }.padding(18)
      Divider()
      ScrollView {
        VStack(spacing: 4) {
          if !model.folder.isEmpty {
            command("Show latest run", "waveform.path.ecg") {
              model.viewing = nil
              model.activeTab = 1
            }
            command("Inspect scheduler", "square.3.layers.3d") {
              model.activeTab = 2
              model.refreshQueue()
            }
            if let failed = model.runs.first(where: { $0.status == "failed" }) {
              command("Jump to last failure", "exclamationmark.circle") {
                model.viewing = failed.id
                model.activeTab = 3
              }
            }
            if let passed = model.runs.first(where: { $0.status == "passed" }) {
              command("View last successful run", "checkmark") {
                model.viewing = passed.id
                model.activeTab = 0
              }
            }
          }
          command("Open project…", "folder") { model.choose() }
          Divider()
          ForEach(tasks, id: \.self) { task in
            command("Run " + task, "play") { model.select(task) }
          }
        }.padding(12)
      }
    }.background(surface).frame(width: 540, height: 390).preferredColorScheme(.dark)
  }

  @ViewBuilder func command(_ title: String, _ symbol: String, _ action: @escaping () -> Void)
    -> some View
  {
    if query.isEmpty || title.localizedCaseInsensitiveContains(query) {
      Button {
        model.commands = false
        action()
      } label: {
        Label(title, systemImage: symbol).frame(maxWidth: .infinity, alignment: .leading).padding(
          10
        ).contentShape(Rectangle())
      }.buttonStyle(.plain).background(.white.opacity(0.035), in: RoundedRectangle(cornerRadius: 8))
    }
  }

  var scheduler: some View {
    VStack(alignment: .leading, spacing: 22) {
      Text("Scheduler").font(.largeTitle.bold())
      if let queue = model.queue {
        let waiting = queue.requests.filter { $0.status == "queued" }
        let active = queue.requests.filter { $0.status == "running" }
        Text(
          "\(active.count) running   ·   \(waiting.count) waiting   ·   \(queue.paused == true ? "Paused" : "All projects")"
        )
        .foregroundStyle(.secondary)
        HStack {
          Button(queue.paused == true ? "Resume admissions" : "Pause admissions") {
            model.control([queue.paused == true ? "resume" : "pause"])
          }
          Text("Applies to every project that shares this state directory.").font(.caption)
            .foregroundStyle(.secondary)
        }
        if let first = waiting.first {
          VStack(alignment: .leading, spacing: 10) {
            Text("\(first.task) #\(first.id)").foregroundStyle(lime)
            Text(
              first.reason?.replacingOccurrences(of: "_", with: " ").capitalized
                ?? "Waiting for admission"
            ).font(.title2.bold())
            Text("Queued for \(first.queuedMs) ms")
          }.frame(maxWidth: .infinity, alignment: .leading).padding(20).background(
            lime.opacity(0.08), in: RoundedRectangle(cornerRadius: 16))
        }
        if queue.requests.isEmpty {
          ContentUnavailableView(
            "Queue empty", systemImage: "tray",
            description: Text("Refresh to check for new requests."))
        } else {
          ScrollView {
            ForEach(queue.requests) { request in
              HStack {
                Text("#\(request.id)").foregroundStyle(.secondary)
                Text(request.task).bold()
                Text(request.status).foregroundStyle(lime)
                Text(request.reason ?? "").lineLimit(1)
                Spacer()
                Text("\(request.queuedMs) ms queued").monospacedDigit()
                if request.status == "queued" {
                  Button("Cancel") { model.control(["cancel", String(request.id)]) }
                }
              }.padding(.vertical, 12)
              Divider()
            }
          }
        }
      } else {
        Text(model.loading ? "Loading…" : model.error ?? "Queue unavailable")
      }
      Spacer()
    }.padding(26)
  }
}

extension Dashboard {
  var timeline: some View {
    let run = model.run
    let stages = run?.details?.durationsMs ?? [:]
    let status =
      model.running ? (run == nil ? "Starting" : "Running") : run?.status.capitalized ?? "Ready"
    let accent = status == "Failed" ? Color.red : lime
    return VStack(spacing: 0) {
      HStack(spacing: 14) {
        Image(
          systemName: status == "Passed"
            ? "checkmark" : status == "Failed" ? "exclamationmark" : "terminal"
        )
        .font(.title3.bold()).foregroundStyle(accent).frame(width: 42, height: 42).overlay(
          Circle().stroke(accent, lineWidth: 2))
        VStack(alignment: .leading, spacing: 6) {
          HStack {
            Text((run?.task ?? model.selectedTask).capitalized).font(.title.bold()).lineLimit(1)
            Text(status).font(.caption.bold()).foregroundStyle(accent)
              .padding(.horizontal, 9).padding(.vertical, 4).background(
                accent.opacity(0.09), in: Capsule())
          }
          if let run {
            Text(
              "Run #\(run.id)   ·   \(run.sourceHash?.prefix(7) ?? "")   ·   \(Date(timeIntervalSince1970:Double(run.startedAtMs)/1000).formatted(date:.omitted,time:.standard))"
            )
            .foregroundStyle(.secondary).font(.caption)
          } else {
            Text("Review the command before running").foregroundStyle(.secondary)
          }
        }
        Spacer()
        if let ms = run?.elapsedMs { Label("\(ms) ms", systemImage: "clock").monospacedDigit() }
        if let url = model.previewURL { Link("Open preview", destination: url) }
        if model.running || model.stoppable?.id == run?.id && run != nil {
          Button("Stop run") { model.stop() }.disabled(model.stoppable == nil)
        } else {
          if let name = model.offered(["check", "typecheck", "test"]) {
            Button("Check change") { model.select(name) }.disabled(model.busy)
          }
          if let name = model.offered(["verify", "preflight-in-place", "test"]) {
            Button("Check all") { model.select(name) }.disabled(model.busy)
          }
          if let name = model.offered(["preview"]) {
            Button("Start preview") { model.select(name) }.disabled(model.busy)
          }
          Button {
            model.reviewing = true
          } label: {
            Label("Run " + model.selectedTask, systemImage: "play.fill").fontWeight(.semibold)
              .foregroundStyle(.black).padding(.horizontal, 15).padding(.vertical, 10).background(
                lime, in: Capsule())
          }.buttonStyle(.plain).disabled(
            model.busy || model.inspection?.tasks[model.selectedTask] == nil)
        }
      }.padding(22).background {
        Canvas { context, size in
          for i in 0...13 {
            var line = Path()
            let x = size.width * 0.53
            let y = size.height / 2
            let d = Double(i) * 3
            line.move(to: CGPoint(x: x - 110, y: y))
            line.addCurve(
              to: CGPoint(x: x + 110, y: y), control1: CGPoint(x: x - 30, y: y - 92 + d),
              control2: CGPoint(x: x + 25, y: y + 86 - d))
            context.stroke(line, with: .color(accent.opacity(0.16)), lineWidth: 0.65)
          }
        }
      }.background(
        LinearGradient(
          colors: [accent.opacity(0.09), accent.opacity(0.015)], startPoint: .leading,
          endPoint: .trailing))
      Divider()
      VStack(alignment: .leading, spacing: 16) {
        Text("Task timeline").font(.headline)
        if let message = model.error {
          Text(message).foregroundStyle(.orange).lineLimit(3).help(message).textSelection(.enabled)
        }
        if let run {
          let total = max(1, run.elapsedMs ?? 1)
          timing(run.task, run.elapsedMs, total, accent)
          if !stages.isEmpty {
            ScrollView {
              ForEach(stages.keys.sorted(), id: \.self) { key in
                timing(key, stages[key], total, Color.gray)
              }
            }.frame(maxHeight: 145)
          }
        } else {
          Text(model.loading ? "Inspecting…" : "No recorded runs").foregroundStyle(.secondary)
        }
      }.padding(20).frame(maxWidth: .infinity, alignment: .leading)
    }.background(surface, in: RoundedRectangle(cornerRadius: 18))
      .clipShape(RoundedRectangle(cornerRadius: 18))
      .overlay(RoundedRectangle(cornerRadius: 18).stroke(.white.opacity(0.1)))
  }

  func timing(_ label: String, _ ms: Int?, _ total: Int, _ color: Color) -> some View {
    HStack {
      Text(label).lineLimit(1).frame(width: 112, alignment: .leading)
      Text(ms.map { "\($0) ms" } ?? "—").foregroundStyle(.secondary).frame(
        width: 80, alignment: .trailing)
      GeometryReader { geo in
        Capsule().fill(.white.opacity(0.04))
        if let ms {
          RoundedRectangle(cornerRadius: 3).fill(
            LinearGradient(
              colors: [color.opacity(0.5), color.opacity(0.85)], startPoint: .leading,
              endPoint: .trailing)
          )
          .frame(width: max(1, geo.size.width * min(1, Double(ms) / Double(total))))
        }
      }.frame(height: 13)
    }.frame(height: 30)
  }

  var resources: some View {
    let samples = model.outputID == model.run?.id ? model.metrics?.samples ?? [] : []
    return VStack(alignment: .leading, spacing: 22) {
      HStack {
        Text("Run resources").font(.headline)
        Spacer()
        Text("Peak values").font(.caption).foregroundStyle(.secondary)
      }
      ResourceChart(
        title: "CPU", symbol: "cpu", values: samples.compactMap(\.cpuPct), unit: "%", tint: lime)
      Divider()
      ResourceChart(
        title: "Memory", symbol: "memorychip",
        values: samples.compactMap(\.rssBytes).map { $0 / 1_048_576 }, unit: "MiB",
        tint: Color(red: 0.55, green: 0.63, blue: 0.7))
      Divider()
      Label("Local runner", systemImage: "desktopcomputer").bold()
      LabeledContent("Cores", value: String(ProcessInfo.processInfo.processorCount))
      LabeledContent(
        "Memory", value: "\(ProcessInfo.processInfo.physicalMemory / 1_073_741_824) GiB")
      ForEach(model.tools.filter { $0.installed != nil }) { tool in
        LabeledContent(tool.name, value: tool.installed ?? "").foregroundStyle(
          tool.status == "ok" ? Color.primary : .orange)
      }
      if let full = model.lastFullCheck {
        LabeledContent("Last full check", value: "\(full.checks["full"] ?? "") · #\(full.id)")
      }
      Spacer(minLength: 0)
    }.padding(22)
  }
}

struct ResourceChart: View {
  let title, symbol: String
  let values: [Double]
  let unit: String
  let tint: Color
  func value(_ n: Double) -> String { String(format: "%.1f", n) + " " + unit }
  var body: some View {
    let sorted = values.sorted()
    VStack(alignment: .leading, spacing: 12) {
      HStack {
        Label(title, systemImage: symbol).bold()
        Spacer()
        Text(sorted.last.map(value) ?? "—").font(.title2.bold())
      }
      if let low = sorted.first, let peak = sorted.last {
        let median = (sorted[(sorted.count - 1) / 2] + sorted[sorted.count / 2]) / 2
        Chart(values.indices, id: \.self) { i in
          if unit == "%" {
            LineMark(x: .value("Sample", i), y: .value(title, values[i])).foregroundStyle(tint)
            AreaMark(x: .value("Sample", i), y: .value(title, values[i])).foregroundStyle(
              LinearGradient(
                colors: [tint.opacity(0.24), .clear], startPoint: .top, endPoint: .bottom))
            if values.count == 1 {
              PointMark(x: .value("Sample", i), y: .value(title, values[i])).foregroundStyle(tint)
            }
          } else {
            BarMark(x: .value("Sample", i), y: .value(title, values[i])).foregroundStyle(tint)
          }
        }.chartXAxis(.hidden).chartYAxis(.hidden).frame(height: 74)
        HStack {
          ForEach(0..<3, id: \.self) { i in
            VStack(alignment: .leading, spacing: 5) {
              Text(["Low", "Median", "Peak"][i]).foregroundStyle(.secondary)
              Text(value([low, median, peak][i])).lineLimit(1).minimumScaleFactor(0.7)
            }.frame(maxWidth: .infinity, alignment: .leading)
          }
        }.font(.caption)
      } else {
        Text("No recorded samples").foregroundStyle(.secondary).frame(height: 84)
      }
    }
  }
}
