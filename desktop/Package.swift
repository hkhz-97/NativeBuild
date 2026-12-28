// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "NativeBuild",
    platforms: [.macOS(.v14)],
    targets: [
        .executableTarget(name: "NativeBuild", path: "Sources"),
        .testTarget(name: "DesktopTests", dependencies: ["NativeBuild"], path: "Tests")
    ]
)
