import AVFoundation
import Combine
import UIKit

/// Owns the capture session and all AVFoundation logic.
///
/// Threading: every `AVCaptureSession` / device / output call happens on
/// `sessionQueue`. `@Published` properties are only written on the main queue.
/// That manual discipline is why the class is `@unchecked Sendable`.
final class CameraController: NSObject, ObservableObject, @unchecked Sendable {
    enum RecordingState: Equatable {
        case idle
        case starting
        case recording(since: Date)
        case stopping
    }

    // MARK: UI state (main queue only)

    @Published private(set) var recordingState: RecordingState = .idle
    /// Non-nil when camera or mic access is denied; replaces the preview.
    @Published private(set) var permissionMessage: String?
    /// Setup or recording errors and status lines.
    @Published private(set) var statusMessage: String?
    /// Active format, e.g. "3840×2160 · 30 fps · HEVC".
    @Published private(set) var formatLabel: String = ""
    /// Current `videoZoomFactor` of the virtual device.
    @Published private(set) var zoomFactor: CGFloat = 1
    /// First switch-over factor (ultra-wide → wide). Zoom shown as factor ÷ this.
    @Published private(set) var switchOverFactor: CGFloat = 2
    /// Real zoom stops the hardware reports (lens switches and sensor crops), ascending.
    @Published private(set) var zoomStops: [CGFloat] = []
    /// True once the session is configured and running (the hub link starts then).
    @Published private(set) var isSessionReady = false

    let session = AVCaptureSession()

    // MARK: Session-queue state

    private let sessionQueue = DispatchQueue(label: "com.backyardbotics.spielberg.session")
    private let movieOutput = AVCaptureMovieFileOutput()
    private var videoDevice: AVCaptureDevice?
    private var isConfigured = false

    // MARK: Main-queue state

    private var started = false
    private weak var previewLayer: AVCaptureVideoPreviewLayer?
    private var uiDevice: AVCaptureDevice?
    private var rotationCoordinator: AVCaptureDevice.RotationCoordinator?
    private var observations: [NSKeyValueObservation] = []
    private var notificationTokens: [NSObjectProtocol] = []
    private var previousIdleTimerDisabled = false
    private var stopReasonInterrupted = false

    var isRecordingActive: Bool { recordingState != .idle }

    // MARK: Lifecycle

    /// Requests permissions once, then configures and starts the session.
    func start() {
        guard !started else { return }
        started = true
        observeNotifications()

        Task { @MainActor in
            let camera = await Self.requestAccess(for: .video)
            let mic = await Self.requestAccess(for: .audio)
            switch (camera, mic) {
            case (true, true):
                self.sessionQueue.async { self.configureAndStart() }
            case (false, false):
                self.permissionMessage = "Camera/Mic permission denied — enable in Settings"
            case (false, true):
                self.permissionMessage = "Camera permission denied — enable in Settings"
            case (true, false):
                self.permissionMessage = "Mic permission denied — enable in Settings"
            }
        }
    }

    private static func requestAccess(for type: AVMediaType) async -> Bool {
        switch AVCaptureDevice.authorizationStatus(for: type) {
        case .authorized:
            return true
        case .notDetermined:
            return await AVCaptureDevice.requestAccess(for: type)
        default:
            return false
        }
    }

    // MARK: Session configuration (session queue)

    private func configureAndStart() {
        guard !isConfigured else { return }

        // Triple first so Pro phones get the real telephoto lens; dual-wide covers base models.
        guard let device = AVCaptureDevice.default(.builtInTripleCamera, for: .video, position: .back)
            ?? AVCaptureDevice.default(.builtInDualWideCamera, for: .video, position: .back)
        else {
            report("No triple or dual-wide camera found")
            return
        }

        session.beginConfiguration()

        do {
            let videoInput = try AVCaptureDeviceInput(device: device)
            guard session.canAddInput(videoInput) else {
                session.commitConfiguration()
                report("Cannot add camera input")
                return
            }
            session.addInput(videoInput)
        } catch {
            session.commitConfiguration()
            report("Camera input failed: \(error.localizedDescription)")
            return
        }

        if let mic = AVCaptureDevice.default(for: .audio),
           let audioInput = try? AVCaptureDeviceInput(device: mic),
           session.canAddInput(audioInput) {
            session.addInput(audioInput)
        } else {
            report("Microphone unavailable — recording without audio")
        }

        guard session.canAddOutput(movieOutput) else {
            session.commitConfiguration()
            report("Cannot add movie output")
            return
        }
        session.addOutput(movieOutput)

        // Format: 4K/30 if possible, else the highest resolution that does 30 fps.
        if let (format, _) = Self.selectFormat(for: device) {
            do {
                try device.lockForConfiguration()
                device.activeFormat = format
                let thirty = CMTime(value: 1, timescale: 30)
                device.activeVideoMinFrameDuration = thirty
                device.activeVideoMaxFrameDuration = thirty
                if device.primaryConstituentDeviceSwitchingBehavior != .unsupported {
                    device.setPrimaryConstituentDeviceSwitchingBehavior(.auto, restrictedSwitchingBehaviorConditions: [])
                }
                device.unlockForConfiguration()
            } catch {
                report("Could not configure camera format: \(error.localizedDescription)")
            }
        } else {
            report("No camera format supports 30 fps")
        }

        // Lens changes during recording: let the movie output follow the
        // virtual device's primary constituent (ultra-wide ↔ wide).
        if device.primaryConstituentDeviceSwitchingBehavior != .unsupported {
            movieOutput.isPrimaryConstituentDeviceSwitchingBehaviorForRecordingEnabled = true
            movieOutput.setPrimaryConstituentDeviceSwitchingBehaviorForRecording(.auto, restrictedSwitchingBehaviorConditions: [])
        } else {
            report("Camera does not support lens switching while recording")
        }

        session.commitConfiguration()

        // Codec selection depends on the committed format.
        var codecName = "H.264"
        if let connection = movieOutput.connection(with: .video) {
            if movieOutput.availableVideoCodecTypes.contains(.hevc) {
                movieOutput.setOutputSettings([AVVideoCodecKey: AVVideoCodecType.hevc], for: connection)
                codecName = "HEVC"
            } else {
                report("HEVC not available for this format — using H.264")
            }
        }

        videoDevice = device
        isConfigured = true
        session.startRunning()

        let switchOver = device.virtualDeviceSwitchOverVideoZoomFactors.first.map { CGFloat($0.doubleValue) } ?? 2
        // Label what the device is really using, not what we asked for.
        let dims = CMVideoFormatDescriptionGetDimensions(device.activeFormat.formatDescription)
        let isTargetFormat = dims.width == 3840 && dims.height == 2160
        let fpsLabel = Self.frameRateLabel(device.activeVideoMinFrameDuration)
        var label = "\(dims.width)×\(dims.height) · \(fpsLabel) fps · \(codecName)"
        if !isTargetFormat { label += " (4K/30 unavailable)" }
        let initialZoom = device.videoZoomFactor
        let stops = Self.zoomStops(for: device)

        DispatchQueue.main.async {
            self.switchOverFactor = switchOver
            self.zoomStops = stops
            self.formatLabel = label
            self.zoomFactor = initialZoom
            self.uiDevice = device
            self.observeZoom(of: device)
            self.makeRotationCoordinatorIfReady()
            self.isSessionReady = true
        }
    }

    /// Prefers 3840×2160 with 30 fps; otherwise the largest format with 30 fps.
    /// Among equal sizes, prefers 8-bit 4:2:0 (full range, then video range).
    private static func selectFormat(for device: AVCaptureDevice) -> (AVCaptureDevice.Format, isTarget: Bool)? {
        let candidates = device.formats.filter { format in
            format.videoSupportedFrameRateRanges.contains { $0.minFrameRate <= 30 && $0.maxFrameRate >= 30 }
        }
        func dims(_ f: AVCaptureDevice.Format) -> CMVideoDimensions {
            CMVideoFormatDescriptionGetDimensions(f.formatDescription)
        }
        func pixelRank(_ f: AVCaptureDevice.Format) -> Int {
            switch CMFormatDescriptionGetMediaSubType(f.formatDescription) {
            case kCVPixelFormatType_420YpCbCr8BiPlanarFullRange: return 2
            case kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange: return 1
            default: return 0
            }
        }

        let fourK = candidates.filter { dims($0).width == 3840 && dims($0).height == 2160 }
        // `max(by:)` returns the last of equal elements; use `first` of a stable sort instead.
        if let best = fourK.enumerated().sorted(by: { a, b in
            let ra = pixelRank(a.element), rb = pixelRank(b.element)
            return ra != rb ? ra > rb : a.offset < b.offset
        }).first?.element {
            return (best, true)
        }

        let best = candidates.enumerated().sorted { a, b in
            let da = dims(a.element), db = dims(b.element)
            let pa = Int(da.width) * Int(da.height), pb = Int(db.width) * Int(db.height)
            if pa != pb { return pa > pb }
            let ra = pixelRank(a.element), rb = pixelRank(b.element)
            return ra != rb ? ra > rb : a.offset < b.offset
        }.first?.element
        return best.map { ($0, false) }
    }

    /// Min zoom, every lens switch-over factor and (iOS 18+) every native-resolution
    /// sensor-crop factor; clamped to the zoom limits, de-duplicated and sorted.
    private static func zoomStops(for device: AVCaptureDevice) -> [CGFloat] {
        var raw = [device.minAvailableVideoZoomFactor]
        raw += device.virtualDeviceSwitchOverVideoZoomFactors.map { CGFloat($0.doubleValue) }
        if #available(iOS 18, *) {
            raw += device.activeFormat.secondaryNativeResolutionZoomFactors
        }
        var stops: [CGFloat] = []
        for factor in raw.map({ clampZoom($0, for: device) }).sorted() {
            if let last = stops.last, abs(factor - last) < 0.01 { continue }
            stops.append(factor)
        }
        return stops
    }

    private static func frameRateLabel(_ minFrameDuration: CMTime) -> String {
        guard minFrameDuration.isValid, minFrameDuration.value > 0 else { return "?" }
        let fps = Double(minFrameDuration.timescale) / Double(minFrameDuration.value)
        return fps.rounded() == fps ? String(Int(fps)) : String(format: "%.2f", fps)
    }

    // MARK: Hub snapshots (read-only)

    /// The `capabilities.report` body for the configured device, delivered on
    /// main; nil if the session isn't configured yet.
    func capabilitiesReport(_ completion: @escaping ([String: Any]?) -> Void) {
        sessionQueue.async {
            guard self.isConfigured, let device = self.videoDevice else {
                DispatchQueue.main.async { completion(nil) }
                return
            }
            let body = Capabilities.reportBody(device: device,
                                               movieOutput: self.movieOutput,
                                               zoomStops: Self.zoomStops(for: device),
                                               maxZoom: Self.clampZoom(.greatestFiniteMagnitude, for: device))
            DispatchQueue.main.async { completion(body) }
        }
    }

    /// Whether the movie output is recording right now, delivered on main.
    func movieOutputIsRecording(_ completion: @escaping (Bool) -> Void) {
        sessionQueue.async {
            let recording = self.movieOutput.isRecording
            DispatchQueue.main.async { completion(recording) }
        }
    }

    // MARK: Preview & rotation (main queue)

    /// Called by `PreviewView` once its layer exists.
    func attachPreviewLayer(_ layer: AVCaptureVideoPreviewLayer) {
        previewLayer = layer
        makeRotationCoordinatorIfReady()
    }

    private func makeRotationCoordinatorIfReady() {
        guard rotationCoordinator == nil, let device = uiDevice, let layer = previewLayer else { return }
        let coordinator = AVCaptureDevice.RotationCoordinator(device: device, previewLayer: layer)
        rotationCoordinator = coordinator
        let observation = coordinator.observe(\.videoRotationAngleForHorizonLevelPreview, options: [.initial, .new]) { [weak self] coordinator, _ in
            let angle = coordinator.videoRotationAngleForHorizonLevelPreview
            DispatchQueue.main.async {
                guard let connection = self?.previewLayer?.connection,
                      connection.isVideoRotationAngleSupported(angle) else { return }
                connection.videoRotationAngle = angle
            }
        }
        observations.append(observation)
    }

    private func observeZoom(of device: AVCaptureDevice) {
        let observation = device.observe(\.videoZoomFactor, options: [.new]) { [weak self] device, change in
            guard let factor = change.newValue else { return }
            DispatchQueue.main.async { self?.zoomFactor = factor }
        }
        observations.append(observation)
    }

    // MARK: Lens & zoom

    /// Ramps to one of `zoomStops`; works mid-recording (no input swap).
    func rampToZoomStop(_ target: CGFloat) {
        sessionQueue.async {
            guard let device = self.videoDevice else { return }
            do {
                try device.lockForConfiguration()
                device.ramp(toVideoZoomFactor: Self.clampZoom(target, for: device), withRate: 8)
                device.unlockForConfiguration()
            } catch {
                self.report("Lens switch failed: \(error.localizedDescription)")
            }
        }
    }

    /// Sets zoom directly (pinch), clamped to the device's limits.
    func setZoom(_ factor: CGFloat) {
        sessionQueue.async {
            guard let device = self.videoDevice else { return }
            do {
                try device.lockForConfiguration()
                device.videoZoomFactor = Self.clampZoom(factor, for: device)
                device.unlockForConfiguration()
            } catch {
                self.report("Zoom failed: \(error.localizedDescription)")
            }
        }
    }

    private static func clampZoom(_ factor: CGFloat, for device: AVCaptureDevice) -> CGFloat {
        let lower = device.minAvailableVideoZoomFactor
        let upper = min(device.maxAvailableVideoZoomFactor, device.activeFormat.videoMaxZoomFactor)
        return min(max(factor, lower), upper)
    }

    // MARK: Recording

    func toggleRecording() {
        switch recordingState {
        case .idle: startRecording()
        case .recording: stopRecording(interrupted: false)
        case .starting, .stopping: break
        }
    }

    private func startRecording() {
        guard permissionMessage == nil else { return }
        // Orientation is captured at the tap and kept for the whole clip.
        let angle = rotationCoordinator?.videoRotationAngleForHorizonLevelCapture
        previousIdleTimerDisabled = UIApplication.shared.isIdleTimerDisabled
        UIApplication.shared.isIdleTimerDisabled = true
        stopReasonInterrupted = false
        statusMessage = nil
        recordingState = .starting

        sessionQueue.async {
            guard self.isConfigured, !self.movieOutput.isRecording else {
                DispatchQueue.main.async { self.finishUI(message: "Camera not ready") }
                return
            }
            if let angle, let connection = self.movieOutput.connection(with: .video),
               connection.isVideoRotationAngleSupported(angle) {
                connection.videoRotationAngle = angle
            }
            let url = Self.newClipURL()
            self.movieOutput.startRecording(to: url, recordingDelegate: self)
        }
    }

    private func stopRecording(interrupted: Bool) {
        if interrupted { stopReasonInterrupted = true }
        if case .recording = recordingState { recordingState = .stopping }
        sessionQueue.async {
            if self.movieOutput.isRecording { self.movieOutput.stopRecording() }
        }
    }

    /// Returns to idle and restores the idle timer.
    private func finishUI(message: String?) {
        recordingState = .idle
        UIApplication.shared.isIdleTimerDisabled = previousIdleTimerDisabled
        stopReasonInterrupted = false
        statusMessage = message
    }

    private static func newClipURL() -> URL {
        let documents = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyyMMdd-HHmmss"
        let stamp = formatter.string(from: Date())
        var url = documents.appendingPathComponent("clip_\(stamp).mov")
        var n = 2
        while FileManager.default.fileExists(atPath: url.path) {
            url = documents.appendingPathComponent("clip_\(stamp)-\(n).mov")
            n += 1
        }
        return url
    }

    // MARK: Interruptions (main queue)

    private func observeNotifications() {
        let center = NotificationCenter.default
        let stopIfRecording: (Notification) -> Void = { [weak self] _ in
            guard let self, self.isRecordingActive else { return }
            self.stopRecording(interrupted: true)
        }
        notificationTokens.append(center.addObserver(forName: AVCaptureSession.wasInterruptedNotification,
                                                     object: session, queue: .main, using: stopIfRecording))
        notificationTokens.append(center.addObserver(forName: UIApplication.didEnterBackgroundNotification,
                                                     object: nil, queue: .main, using: stopIfRecording))
        notificationTokens.append(center.addObserver(forName: AVCaptureSession.runtimeErrorNotification,
                                                     object: session, queue: .main) { [weak self] note in
            guard let self else { return }
            let error = note.userInfo?[AVCaptureSessionErrorKey] as? NSError
            self.statusMessage = "Camera error: \(error?.localizedDescription ?? "unknown")"
            if self.isRecordingActive { self.stopRecording(interrupted: true) }
            self.restartSessionIfNeeded()
        })
        notificationTokens.append(center.addObserver(forName: UIApplication.willEnterForegroundNotification,
                                                     object: nil, queue: .main) { [weak self] _ in
            self?.restartSessionIfNeeded()
        })
    }

    private func restartSessionIfNeeded() {
        sessionQueue.async {
            if self.isConfigured, !self.session.isRunning { self.session.startRunning() }
        }
    }

    /// Shows a status line from any queue.
    private func report(_ message: String) {
        DispatchQueue.main.async { self.statusMessage = message }
    }
}

// MARK: - AVCaptureFileOutputRecordingDelegate

extension CameraController: AVCaptureFileOutputRecordingDelegate {
    func fileOutput(_ output: AVCaptureFileOutput, didStartRecordingTo fileURL: URL, from connections: [AVCaptureConnection]) {
        DispatchQueue.main.async {
            if self.recordingState == .starting {
                self.recordingState = .recording(since: Date())
            }
        }
    }

    func fileOutput(_ output: AVCaptureFileOutput, didFinishRecordingTo outputFileURL: URL, from connections: [AVCaptureConnection], error: Error?) {
        let name = outputFileURL.lastPathComponent
        let fileExists = FileManager.default.fileExists(atPath: outputFileURL.path)
        var message = "Saved \(name)"
        var succeeded = true
        var sessionInterrupted = false
        if let error {
            let nsError = error as NSError
            sessionInterrupted = nsError.domain == AVFoundationErrorDomain
                && nsError.code == AVError.Code.sessionWasInterrupted.rawValue
            let finished = nsError.userInfo[AVErrorRecordingSuccessfullyFinishedKey] as? Bool ?? false
            if !finished {
                succeeded = false
                message = "Recording error: \(error.localizedDescription)"
                if fileExists { message += " — partial file kept: \(name)" }
            }
        }
        let errorMessage = message
        let wasInterrupted = sessionInterrupted
        let didSucceed = succeeded

        DispatchQueue.main.async {
            var finalMessage = errorMessage
            if self.stopReasonInterrupted || wasInterrupted {
                finalMessage = "recording stopped: interrupted — "
                    + (didSucceed ? "\(name) saved" : errorMessage)
            }
            self.finishUI(message: finalMessage)
        }
    }
}
