import SwiftUI

@main
struct SpielbergApp: App {
    /// App-scoped hub link; started by `CameraView` once the camera is configured.
    @StateObject private var hub = HubClient()

    var body: some Scene {
        WindowGroup {
            CameraView(hub: hub)
        }
    }
}
