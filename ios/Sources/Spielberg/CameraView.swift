import SwiftUI

/// Recording screen: preview, hub connection state, recording status (recording
/// is driven by the hub only; there is no local Record button), lock badges, zoom
/// stops, pinch-zoom and the device label.
struct CameraView: View {
    @ObservedObject var hub: HubClient
    @StateObject private var camera = CameraController()
    @State private var pinchBaseZoom: CGFloat?
    @State private var editingLabel = false
    @State private var labelDraft = ""
    @State private var labelError: String?

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()

            if let permission = camera.permissionMessage {
                Text(permission)
                    .font(.title3.weight(.semibold))
                    .foregroundStyle(.white)
                    .multilineTextAlignment(.center)
                    .padding()
            } else {
                PreviewView(controller: camera)
                    .ignoresSafeArea()
                    .gesture(pinch)
                controls
            }
        }
        .onAppear { camera.start() }
        .onChange(of: camera.isSessionReady) { _, ready in
            if ready { hub.start(camera: camera) }
        }
        .alert("Device label", isPresented: $editingLabel) {
            TextField(Identity.defaultLabel, text: $labelDraft)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
            Button("Save") { labelError = hub.setLabel(labelDraft) }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("The name the hub knows this phone by (used in clip file names). a-z, 0-9, _ and -, up to 32 characters.")
        }
        .statusBarHidden()
    }

    private var pinch: some Gesture {
        MagnifyGesture()
            .onChanged { value in
                let base = pinchBaseZoom ?? camera.zoomFactor
                if pinchBaseZoom == nil { pinchBaseZoom = base }
                camera.setZoom(base * value.magnification)
            }
            .onEnded { _ in pinchBaseZoom = nil }
    }

    private var controls: some View {
        VStack(spacing: 12) {
            VStack(spacing: 4) {
                if !camera.formatLabel.isEmpty {
                    Text(camera.formatLabel)
                }
                lockBadges
                if let status = camera.statusMessage {
                    Text(status)
                        .foregroundStyle(.yellow)
                        .multilineTextAlignment(.center)
                }
                hubLine
            }
            .font(.footnote.monospacedDigit())
            .foregroundStyle(.white)
            .padding(8)
            .background(.black.opacity(0.5), in: RoundedRectangle(cornerRadius: 8))

            Spacer()

            recordingStatus

            HStack(spacing: 12) {
                zoomStopButtons
                Text(zoomText)
                    .font(.callout.monospacedDigit())
                    .foregroundStyle(.white)
            }
        }
        .padding()
    }

    /// "AF-L / AE-L / AWB-L" for each lock that is on (set by the hub's configure_camera).
    @ViewBuilder
    private var lockBadges: some View {
        let badges = [("AF-L", camera.focusLocked), ("AE-L", camera.exposureLocked),
                      ("AWB-L", camera.whiteBalanceLocked)].filter { $0.1 }.map { $0.0 }
        if !badges.isEmpty {
            HStack(spacing: 4) {
                ForEach(badges, id: \.self) { badge in
                    Text(badge)
                        .font(.caption2.weight(.bold))
                        .foregroundStyle(.black)
                        .padding(.horizontal, 5)
                        .padding(.vertical, 1)
                        .background(.yellow, in: RoundedRectangle(cornerRadius: 3))
                }
            }
            .accessibilityElement(children: .combine)
        }
    }

    /// Hub connection state plus the label control (tap to edit).
    @ViewBuilder
    private var hubLine: some View {
        HStack(spacing: 8) {
            Label(hub.statusText, systemImage: hubIcon)
                .foregroundStyle(hubColor)
            Button {
                labelDraft = hub.label
                labelError = nil
                editingLabel = true
            } label: {
                Label(hub.label, systemImage: "pencil")
                    .foregroundStyle(.white)
            }
            .accessibilityLabel("Edit device label \(hub.label)")
        }
        if let upload = hub.uploadStatus {
            Text(upload)
                .foregroundStyle(.cyan)
        }
        if let error = hub.identityError {
            Text(error)
                .foregroundStyle(.red)
                .multilineTextAlignment(.center)
        }
        if let error = hub.lastError, hub.status != .permissionDenied {
            Text(error)
                .foregroundStyle(.orange)
                .multilineTextAlignment(.center)
        }
        if let labelError {
            Text(labelError)
                .foregroundStyle(.red)
                .multilineTextAlignment(.center)
        }
    }

    private var hubIcon: String {
        switch hub.status {
        case .connected: return "wifi"
        case .permissionDenied: return "wifi.exclamationmark"
        case .waitingForCamera: return "camera"
        case .searching, .reconnecting: return "wifi.slash"
        }
    }

    private var hubColor: Color {
        switch hub.status {
        case .connected: return .green
        case .permissionDenied: return .red
        case .waitingForCamera, .searching, .reconnecting: return .yellow
        }
    }

    /// `● REC <clip> mm:ss` while the hub has this camera recording; otherwise the hub's session
    /// state from `session.status` (`⏸ PAUSED · <session>`, `● ARMED`, `⬆ collecting`) or `idle`.
    @ViewBuilder
    private var recordingStatus: some View {
        switch camera.recordingState {
        case let .recording(since, clip):
            TimelineView(.periodic(from: since, by: 1)) { context in
                Text("● REC \(clip) \(Self.format(context.date.timeIntervalSince(since)))")
                    .font(.callout.monospacedDigit().weight(.semibold))
                    .foregroundStyle(.white)
                    .lineLimit(1)
                    .minimumScaleFactor(0.6)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 4)
                    .background(.red, in: Capsule())
            }
        case .starting:
            statusCapsule("● starting…")
        case .stopping:
            statusCapsule("■ stopping…")
        case .idle:
            switch hub.sessionStatus?.state {
            case "paused":
                statusCapsule("⏸ PAUSED · \(hub.sessionStatus?.sessionID ?? "")", color: .black,
                              background: .orange)
            case "armed":
                statusCapsule("● ARMED")
            case "collecting":
                statusCapsule("⬆ collecting")
            default:
                statusCapsule("idle")
            }
        }
    }

    private func statusCapsule(_ text: String, color: Color = .white,
                               background: Color = .black.opacity(0.5)) -> some View {
        Text(text)
            .font(.callout.monospacedDigit())
            .foregroundStyle(color)
            .lineLimit(1)
            .minimumScaleFactor(0.6)
            .padding(.horizontal, 10)
            .padding(.vertical, 4)
            .background(background, in: Capsule())
    }

    /// Index of the stop nearest the current zoom (highlighted).
    private var nearestStopIndex: Int? {
        camera.zoomStops.indices.min { a, b in
            abs(camera.zoomStops[a] - camera.zoomFactor) < abs(camera.zoomStops[b] - camera.zoomFactor)
        }
    }

    /// One button per hardware zoom stop (lens switches and sensor crops).
    private var zoomStopButtons: some View {
        HStack(spacing: 4) {
            ForEach(Array(camera.zoomStops.enumerated()), id: \.offset) { index, stop in
                let label = Self.displayLabel(stop, switchOver: camera.switchOverFactor)
                let active = index == nearestStopIndex
                Button {
                    camera.rampToZoomStop(stop)
                } label: {
                    Text(label)
                        .font(.caption.weight(.bold))
                        .foregroundStyle(active ? .black : .white)
                        .frame(minWidth: 36, minHeight: 30)
                        .padding(.horizontal, 2)
                        .background(active ? Color.yellow : Color.clear, in: Capsule())
                }
                .accessibilityLabel("Zoom \(label)")
            }
        }
        .padding(2)
        .background(.black.opacity(0.5), in: Capsule())
    }

    /// Stop label: factor ÷ first switch-over factor, e.g. "0.5×", "1×", "2×".
    private static func displayLabel(_ factor: CGFloat, switchOver: CGFloat) -> String {
        let shown = (factor / max(switchOver, 0.01) * 10).rounded() / 10
        return shown.rounded() == shown ? "\(Int(shown))×" : String(format: "%.1f×", shown)
    }

    /// Zoom as the user sees it: factor ÷ switch-over factor (1.0 → "0.5×").
    private var zoomText: String {
        let shown = camera.zoomFactor / max(camera.switchOverFactor, 0.01)
        return String(format: "%.1f×", shown)
    }

    private static func format(_ interval: TimeInterval) -> String {
        let total = max(0, Int(interval))
        let h = total / 3600, m = (total % 3600) / 60, s = total % 60
        return h > 0 ? String(format: "%d:%02d:%02d", h, m, s) : String(format: "%02d:%02d", m, s)
    }
}
