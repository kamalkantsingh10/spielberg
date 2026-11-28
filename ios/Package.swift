// swift-tools-version: 6.0

import PackageDescription

let package = Package(
    name: "Spielberg",
    platforms: [
        .iOS(.v17),
    ],
    products: [
        // An xtool project should contain exactly one library product,
        // representing the main app.
        .library(
            name: "Spielberg",
            targets: ["Spielberg"]
        ),
    ],
    targets: [
        .target(
            name: "Spielberg"
        ),
    ],
    // Swift 5 mode: AVFoundation types are not Sendable, and Swift 6 strict
    // concurrency adds friction without buying much in a single-screen app.
    swiftLanguageModes: [.v5]
)
