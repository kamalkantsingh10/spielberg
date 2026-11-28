import SwiftUI

/// Minimal recording screen: preview, Record, lens toggle, pinch-zoom, status.
struct CameraView: View {
    @StateObject private var camera = CameraController()
    @State private var pinchBaseZoom: CGFloat?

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
                if let status = camera.statusMessage {
                    Text(status)
                        .foregroundStyle(.yellow)
                        .multilineTextAlignment(.center)
                }
            }
            .font(.footnote.monospacedDigit())
            .foregroundStyle(.white)
            .padding(8)
            .background(.black.opacity(0.5), in: RoundedRectangle(cornerRadius: 8))

            Spacer()

            elapsed

            zoomStopButtons

            HStack(spacing: 32) {
                Color.clear.frame(width: 72, height: 1)
                recordButton
                Text(zoomText)
                    .font(.callout.monospacedDigit())
                    .foregroundStyle(.white)
                    .frame(width: 72)
            }
        }
        .padding()
    }

    @ViewBuilder
    private var elapsed: some View {
        if case let .recording(since) = camera.recordingState {
            TimelineView(.periodic(from: since, by: 1)) { context in
                Text(Self.format(context.date.timeIntervalSince(since)))
                    .font(.title3.monospacedDigit().weight(.semibold))
                    .foregroundStyle(.white)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 4)
                    .background(.red, in: Capsule())
            }
        }
    }

    private var recordButton: some View {
        Button {
            camera.toggleRecording()
        } label: {
            ZStack {
                Circle()
                    .strokeBorder(.white, lineWidth: 4)
                    .frame(width: 76, height: 76)
                if camera.isRecordingActive {
                    RoundedRectangle(cornerRadius: 6)
                        .fill(.red)
                        .frame(width: 30, height: 30)
                } else {
                    Circle()
                        .fill(.red)
                        .frame(width: 60, height: 60)
                }
            }
        }
        .disabled(camera.recordingState == .starting || camera.recordingState == .stopping)
        .accessibilityLabel(camera.isRecordingActive ? "Stop recording" : "Record")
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
