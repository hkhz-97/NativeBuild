import AppKit
import SwiftUI

/// A reviewed operation. `apply` runs only with the approval from this exact report.
struct Proposal: Identifiable {
  let id = UUID()
  let title, report: String
  /// Empty when the CLI blocked the plan.
  let apply: [String]

  private struct Header: Decodable {
    let approval, blocked, worker: String?
  }

  static func stack(_ action: String, _ folder: String, _ options: String, _ data: Data) throws -> Proposal {
    let header = try Engine.decode(Header.self, data)
    let report = String(decoding: data, as: UTF8.self)
    guard let approval = header.approval else {
      return Proposal(title: "This stack plan is blocked", report: report, apply: [])
    }
    return Proposal(
      title: action == "up" ? "Start this stack?" : "Remove this stack?", report: report,
      apply: [action, folder] + arguments(options) + ["--approve", approval])
  }

  static func image(_ folder: String, _ platform: String, _ flags: [String], _ output: String, _ data: Data) throws
    -> Proposal
  {
    let header = try Engine.decode(Header.self, data)
    if let blocked = header.blocked { throw Failure(blocked) }
    guard header.worker == "local" || header.approval != nil else { throw Failure("The worker plan has no approval.") }
    return Proposal(
      title: "Build this image?", report: String(decoding: data, as: UTF8.self),
      apply: ["build", folder, platform, output] + flags + (header.approval.map { ["--approve", $0] } ?? []))
  }

  /// One CLI argument per line, so that paths can contain spaces.
  static func arguments(_ text: String) -> [String] {
    text.split(whereSeparator: \.isNewline).map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
  }
}

extension Workspace {
  func reviewStack(_ action: String, options: String) {
    let path = folder
    propose([action, path] + Proposal.arguments(options)) { try Proposal.stack(action, path, options, $0) }
  }

  func reviewImage(platform: String, apple: Bool, target: String, output: String) {
    let path = folder
    let flags =
      (apple ? ["--mode", "auto", "--worker", "apple"] : []) + (target.isEmpty ? [] : ["--target", target])
    propose(["explain", path, platform] + flags) { try Proposal.image(path, platform, flags, output, $0) }
  }

  private func propose(_ args: [String], _ make: @escaping @MainActor (Data) throws -> Proposal) {
    guard !folder.isEmpty, !proposing else { return }
    let path = folder
    proposing = true
    proposal = nil
    proposalError = nil
    applied = nil
    Task {
      defer { proposing = false }
      do {
        let made: Proposal
        do { made = try make(try await engine.execute(args)) } catch let failure as Failure where !failure.output.isEmpty {
          guard let blocked = try? make(failure.output) else { throw failure }
          made = blocked
        }
        if path == folder { proposal = made }
      } catch { if path == folder { proposalError = error.localizedDescription } }
    }
  }

  func apply(_ accepted: Proposal) {
    guard !proposing, !accepted.apply.isEmpty else { return }
    proposing = true
    proposal = nil
    Task {
      defer { proposing = false }
      do {
        applied = String(decoding: try await engine.execute(accepted.apply), as: UTF8.self)
      } catch { proposalError = error.localizedDescription }
      if activeTab == 4 { refreshServices() }
    }
  }
}

struct ProposalView: View {
  let model: Workspace

  var body: some View {
    VStack(alignment: .leading, spacing: 10) {
      if model.proposing { ProgressView().controlSize(.small) }
      if let message = model.proposalError {
        Text(message).foregroundStyle(.orange).textSelection(.enabled)
      }
      if let text = model.applied { Text("Finished. \(text)").textSelection(.enabled).lineLimit(6) }
      if let proposal = model.proposal {
        Text(proposal.title).font(.headline)
        ScrollView {
          Text(proposal.report).font(.system(.callout, design: .monospaced)).textSelection(.enabled)
            .frame(maxWidth: .infinity, alignment: .leading).padding()
        }.frame(minHeight: 120, maxHeight: 280).background(.black.opacity(0.3), in: RoundedRectangle(cornerRadius: 10))
        HStack {
          if !proposal.apply.isEmpty { Button("Approve and run") { model.apply(proposal) } }
          Button("Close") { model.proposal = nil }
        }
      }
    }
  }
}

struct StackControls: View {
  let model: Workspace
  @State private var options = ""

  var body: some View {
    DisclosureGroup("Compose stack") {
      VStack(alignment: .leading, spacing: 10) {
        Text("Options for up and down, one argument per line. For example --layout, then web=/path/to/image.")
          .foregroundStyle(.secondary)
        TextEditor(text: $options).font(.system(.body, design: .monospaced)).frame(height: 80)
        HStack {
          Button("Review start") { model.reviewStack("up", options: options) }
          Button("Review removal") { model.reviewStack("down", options: options) }
        }.disabled(model.proposing)
        ProposalView(model: model)
      }.padding(.top, 8)
    }
  }
}

struct ImageBuild: View {
  let model: Workspace
  let platform: String
  @State private var apple = false
  @State private var target = ""

  var body: some View {
    VStack(alignment: .leading, spacing: 10) {
      Text("Build this project's Dockerfile").font(.headline)
      HStack {
        Toggle("Use the Apple Container worker", isOn: $apple)
        TextField("Target stage", text: $target).frame(width: 160)
        Button("Review build…") {
          let panel = NSSavePanel()
          panel.title = "Choose a new image folder"
          panel.nameFieldStringValue = "image"
          if panel.runModal() == .OK, let url = panel.url {
            model.reviewImage(platform: platform, apple: apple, target: target, output: url.path)
          }
        }.disabled(model.proposing || model.folder.isEmpty)
      }
      ProposalView(model: model)
    }
  }
}
