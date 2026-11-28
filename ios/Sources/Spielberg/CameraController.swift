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
        /// `clip` is the file name without extension, e.g. `test-shot_iphone17_01`.
        case recording(since: Date, clip: String)
        case stopping
    }

    /// A hub command failure, sent back as `error {code, message}` (codes from protocol/errors.json).
    struct NodeError: Error {
        let code: String
        let message: String
        static func invalidState(_ message: String) -> NodeError { NodeError(code: "INVALID_STATE", message: message) }
        static func unsupported(_ message: String) -> NodeError { NodeError(code: "UNSUPPORTED", message: message) }
    }

    /// The recording the hub asked for (AD-13: the only session state a node holds).
    private final class ActiveRecording {
        let sessionID: String
        let segment: Int
        let part: Int
        let filename: String
        let url: URL
        var startCompletion: ((NodeError?) -> Void)?
        var stopCompletions: [(NodeError?) -> Void] = []
        var startDeviceNs: Int64?
        /// A record.stop that arrived before the first frame; applied in `markStarted`.
        var stopPending = false
        init(sessionID: String, segment: Int, part: Int, filename: String, url: URL,
             startCompletion: @escaping (NodeError?) -> Void) {
            self.sessionID = sessionID
            self.segment = segment
            self.part = part
            self.filename = filename
            self.url = url
            self.startCompletion = startCompletion
        }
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
    /// Lock state for the AF-L / AE-L / AWB-L badges (as last applied).
    @Published private(set) var focusLocked = false
    @Published private(set) var exposureLocked = false
    @Published private(set) var whiteBalanceLocked = false

    /// Node event bodies for the hub (main queue): `part.started`, `part.ended` and
    /// `settings.changed` (local zoom changes). Set by `HubClient`.
    var onNodeEvent: (([String: Any]) -> Void)?

    /// The format part of a `camera.configure` (all four fields or none).
    struct FormatRequest {
        let width: Int
        let height: Int
        let fps: Double
        let codec: String
    }

    let session = AVCaptureSession()

    // MARK: Session-queue state

    private let sessionQueue = DispatchQueue(label: "com.backyardbotics.spielberg.session")
    private let movieOutput = AVCaptureMovieFileOutput()
    /// Single-shot JPEGs for `snapshot.request` (frame source next to the movie output).
    private let snapshotter = Snapshotter()
    private var videoDevice: AVCaptureDevice?
    private var isConfigured = false

    // MARK: Main-queue state

    private var started = false
    private weak var previewLayer: AVCaptureVideoPreviewLayer?
    private var uiDevice: AVCaptureDevice?
    private var rotationCoordinator: AVCaptureDevice.RotationCoordinator?
    private var observations: [NSKeyValueObservation] = []
    private var notificationTokens: [NSObjectProtocol] = []
    private var stopReasonInterrupted = false
    private var active: ActiveRecording?
    private var hubConnected = false
    private var uploading = false
    /// Debounced report of a local zoom change (zoom-stop tap or pinch) to the hub.
    private var localZoomReport: DispatchWorkItem?
    private static let localZoomDebounce: TimeInterval = 0.5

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

        // Snapshot frames: a video data output if the session takes one next to the movie
        // output, else a photo output. Added inside the same configuration block, after the format.
        if snapshotter.attach(to: session, device: device) == nil {
            report("Snapshots unavailable: no frame output could be added")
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
        var label = Self.formatLabel(device: device, codecName: codecName)
        let dims = CMVideoFormatDescriptionGetDimensions(device.activeFormat.formatDescription)
        if !(dims.width == 3840 && dims.height == 2160) { label += " (4K/30 unavailable)" }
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

    /// What the device is really using, not what we asked for, e.g. "3840×2160 · 30 fps · HEVC".
    private static func formatLabel(device: AVCaptureDevice, codecName: String) -> String {
        let dims = CMVideoFormatDescriptionGetDimensions(device.activeFormat.formatDescription)
        let fpsLabel = frameRateLabel(device.activeVideoMinFrameDuration)
        return "\(dims.width)×\(dims.height) · \(fpsLabel) fps · \(codecName)"
    }

    private static func pixelRank(_ f: AVCaptureDevice.Format) -> Int {
        switch CMFormatDescriptionGetMediaSubType(f.formatDescription) {
        case kCVPixelFormatType_420YpCbCr8BiPlanarFullRange: return 2
        case kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange: return 1
        default: return 0
        }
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
                                               maxZoom: Self.clampZoom(.greatestFiniteMagnitude, for: device),
                                               snapshotSource: self.snapshotter.source?.rawValue)
            DispatchQueue.main.async { completion(body) }
        }
    }

    /// `hello.recording_state` (main queue): what this node is recording right now (AD-13).
    var helloRecordingState: [String: Any] {
        guard let active else { return ["recording": false] }
        return ["recording": true, "session_id": active.sessionID,
                "segment_index": active.segment, "part": active.part]
    }

    /// The screen stays awake while the hub is connected or a recording runs (main queue).
    func setHubConnected(_ connected: Bool) {
        hubConnected = connected
        updateIdleTimer()
    }

    /// Clip uploads are running: the screen stays awake too (AD-13: foreground only) (main queue).
    func setUploading(_ uploading: Bool) {
        self.uploading = uploading
        updateIdleTimer()
    }

    private func updateIdleTimer() {
        UIApplication.shared.isIdleTimerDisabled = hubConnected || uploading || recordingState != .idle
    }

    // MARK: Hub commands (called on main, completions on main)

    /// `camera.configure`: format (all four fields or none), zoom (user units, ramped over
    /// `zoomDuration` seconds, 0 = instant) and locks (true = locked, false = continuous auto).
    /// Zoom and locks work mid-recording (no input swap, so the file continues); a format
    /// change while recording is INVALID_STATE. An unsupported lock mode or format is
    /// UNSUPPORTED; if a zoom or lock step fails after the format was applied, the previous
    /// format is put back. The completion gets the values actually in effect (`applied`),
    /// e.g. the clamped zoom, and after a format change the real fps and zoom.
    func configureCamera(format: FormatRequest?, zoom: Double?, zoomDuration: Double, locks: [String: Bool],
                         completion: @escaping (NodeError?, [String: Any]) -> Void) {
        let finish: (NodeError?) -> Void = { error in DispatchQueue.main.async { completion(error, [:]) } }
        if zoom != nil {
            // A hub zoom supersedes a pending local report (it would carry a stale target).
            localZoomReport?.cancel()
            localZoomReport = nil
        }
        sessionQueue.async {
            guard self.isConfigured, let device = self.videoDevice else {
                return finish(.invalidState("camera not ready"))
            }
            if format != nil, self.movieOutput.isRecording {
                return finish(.invalidState("format, fps and codec cannot change while recording"))
            }
            func lockError() -> NodeError? {
                for (name, locked) in locks where !Self.isLockModeSupported(name, locked: locked, on: device) {
                    return .unsupported("\(name) \(locked ? "lock" : "auto mode") is not supported on this camera")
                }
                return nil
            }
            if let error = lockError() { return finish(error) }
            var applied: [String: Any] = [:]
            var newLabel: String?
            var newStops: [CGFloat]?
            // Taken before a format change, so a later zoom or lock failure can put it back.
            let snapshot = format != nil ? self.formatSnapshot(of: device) : nil
            let fail: (NodeError) -> Void = { error in
                if let snapshot { self.restore(snapshot, on: device) }
                finish(error)
            }
            if let format {
                if let error = self.applyFormat(format, on: device) { return finish(error) }
                // Lock support is checked again against the format now in effect.
                if let error = lockError() { return fail(error) }
                let dims = CMVideoFormatDescriptionGetDimensions(device.activeFormat.formatDescription)
                let minDuration = device.activeVideoMinFrameDuration
                applied["width"] = Int(dims.width)
                applied["height"] = Int(dims.height)
                applied["fps"] = minDuration.isValid && minDuration.value > 0
                    ? Self.round2(Double(minDuration.timescale) / Double(minDuration.value)) : format.fps
                applied["codec"] = format.codec
                // A new format can reset the zoom: report what is in effect.
                applied["zoom"] = Self.round2(Double(device.videoZoomFactor / Self.userZoomReference(device)))
                newLabel = Self.formatLabel(device: device,
                                            codecName: format.codec == "h264" ? "H.264" : format.codec.uppercased())
                newStops = Self.zoomStops(for: device)
            }
            if zoom != nil || !locks.isEmpty {
                do {
                    try device.lockForConfiguration()
                } catch {
                    return fail(.unsupported("could not configure the camera: \(error.localizedDescription)"))
                }
                if let zoom {
                    let reference = Self.userZoomReference(device)
                    let target = Self.clampZoom(CGFloat(zoom) * reference, for: device)
                    Self.moveZoom(device, to: target, duration: zoomDuration)
                    applied["zoom"] = Self.round2(Double(target / reference))
                }
                var appliedLocks: [String: Bool] = [:]
                for (name, locked) in locks {
                    Self.setLock(name, locked: locked, on: device)
                    appliedLocks[name] = Self.isLocked(name, on: device)
                }
                device.unlockForConfiguration()
                if !appliedLocks.isEmpty { applied["locks"] = appliedLocks }
            }
            let focus = device.focusMode == .locked
            let exposure = device.exposureMode == .locked
            let whiteBalance = device.whiteBalanceMode == .locked
            let result = applied
            DispatchQueue.main.async {
                if let newLabel { self.formatLabel = newLabel }
                if let newStops { self.zoomStops = newStops }
                self.focusLocked = focus
                self.exposureLocked = exposure
                self.whiteBalanceLocked = whiteBalance
                completion(nil, result)
            }
        }
    }

    /// The format, frame rate and codec in effect (session queue), for a rollback.
    private struct FormatSnapshot {
        let format: AVCaptureDevice.Format
        let minDuration: CMTime
        let maxDuration: CMTime
        let codec: Any?
    }

    private func formatSnapshot(of device: AVCaptureDevice) -> FormatSnapshot {
        let codec = movieOutput.connection(with: .video).flatMap { movieOutput.outputSettings(for: $0)[AVVideoCodecKey] }
        return FormatSnapshot(format: device.activeFormat, minDuration: device.activeVideoMinFrameDuration,
                              maxDuration: device.activeVideoMaxFrameDuration, codec: codec)
    }

    private func restore(_ snapshot: FormatSnapshot, on device: AVCaptureDevice) {
        if (try? device.lockForConfiguration()) != nil {
            device.activeFormat = snapshot.format
            device.activeVideoMinFrameDuration = snapshot.minDuration
            device.activeVideoMaxFrameDuration = snapshot.maxDuration
            device.unlockForConfiguration()
        }
        if let codec = snapshot.codec, let connection = movieOutput.connection(with: .video) {
            movieOutput.setOutputSettings([AVVideoCodecKey: codec], for: connection)
        }
    }

    /// Applies size and fps, then the codec (session queue). UNSUPPORTED when the
    /// combination isn't something this camera has; on a codec refusal the previous
    /// format and frame rate are put back.
    private func applyFormat(_ request: FormatRequest, on device: AVCaptureDevice) -> NodeError? {
        let (width, height, fps, codec) = (request.width, request.height, request.fps, request.codec)
        let codecType: AVVideoCodecType
        switch codec {
        case "hevc": codecType = .hevc
        case "h264": codecType = .h264
        case "prores": codecType = .proRes422
        default: return .unsupported("codec \(codec) is not supported")
        }
        let candidates = device.formats.filter { format in
            let dims = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
            return Int(dims.width) == width && Int(dims.height) == height
                && format.videoSupportedFrameRateRanges.contains {
                    $0.minFrameRate <= fps + 0.01 && fps <= $0.maxFrameRate + 0.01
                }
        }
        guard let format = candidates.enumerated().sorted(by: { a, b in
            let ra = Self.pixelRank(a.element), rb = Self.pixelRank(b.element)
            return ra != rb ? ra > rb : a.offset < b.offset
        }).first?.element else {
            return .unsupported("\(width)x\(height) at \(fps) fps is not in the capabilities report")
        }
        // Codec availability depends on the active format, so it can only be checked after
        // applying it; on a refusal the previous format and frame rate are put back.
        let previous = (device.activeFormat, device.activeVideoMinFrameDuration, device.activeVideoMaxFrameDuration)
        func apply(_ f: AVCaptureDevice.Format, _ minDuration: CMTime, _ maxDuration: CMTime) throws {
            try device.lockForConfiguration()
            device.activeFormat = f
            device.activeVideoMinFrameDuration = minDuration
            device.activeVideoMaxFrameDuration = maxDuration
            device.unlockForConfiguration()
        }
        let duration = CMTime(value: 1000, timescale: CMTimeScale((fps * 1000).rounded()))
        do {
            try apply(format, duration, duration)
        } catch {
            return .unsupported("could not apply the format: \(error.localizedDescription)")
        }
        guard let connection = movieOutput.connection(with: .video),
              movieOutput.availableVideoCodecTypes.contains(codecType) else {
            try? apply(previous.0, previous.1, previous.2)
            return .unsupported("codec \(codec) is not available for \(width)x\(height)")
        }
        movieOutput.setOutputSettings([AVVideoCodecKey: codecType], for: connection)
        return nil
    }

    /// Zoom move on a locked device (session queue). A new move cancels an ongoing ramp.
    /// AVFoundation's ramp rate is in powers of two per second, so
    /// rate = |log2(target / current)| / duration makes the move take about `duration`.
    /// Duration 0 (or a non-finite rate) is an instant cut.
    private static func moveZoom(_ device: AVCaptureDevice, to target: CGFloat, duration: Double) {
        if device.isRampingVideoZoom { device.cancelVideoZoomRamp() }
        let current = device.videoZoomFactor
        let rate = abs(log2(Double(target / current))) / duration
        if duration > 0, rate.isFinite, rate > 0 {
            device.ramp(toVideoZoomFactor: target, withRate: Float(rate))
        } else {
            device.videoZoomFactor = target
        }
    }

    private static func isLockModeSupported(_ name: String, locked: Bool, on device: AVCaptureDevice) -> Bool {
        switch name {
        case "focus": return device.isFocusModeSupported(locked ? .locked : .continuousAutoFocus)
        case "exposure": return device.isExposureModeSupported(locked ? .locked : .continuousAutoExposure)
        case "white_balance":
            return device.isWhiteBalanceModeSupported(locked ? .locked : .continuousAutoWhiteBalance)
        default: return false
        }
    }

    /// Sets one lock on a locked device; `true` locks at the current value.
    private static func setLock(_ name: String, locked: Bool, on device: AVCaptureDevice) {
        switch name {
        case "focus": device.focusMode = locked ? .locked : .continuousAutoFocus
        case "exposure": device.exposureMode = locked ? .locked : .continuousAutoExposure
        case "white_balance": device.whiteBalanceMode = locked ? .locked : .continuousAutoWhiteBalance
        default: break
        }
    }

    private static func isLocked(_ name: String, on device: AVCaptureDevice) -> Bool {
        switch name {
        case "focus": return device.focusMode == .locked
        case "exposure": return device.exposureMode == .locked
        case "white_balance": return device.whiteBalanceMode == .locked
        default: return false
        }
    }

    /// User zoom units = device zoom factor ÷ the first switch-over factor (0.5 = ultra-wide,
    /// 1 = wide), the same reference as the capabilities report.
    private static func userZoomReference(_ device: AVCaptureDevice) -> CGFloat {
        max(device.virtualDeviceSwitchOverVideoZoomFactors.first.map { CGFloat($0.doubleValue) } ?? 1, 0.01)
    }

    private static func round2(_ value: Double) -> Double {
        (value * 100).rounded() / 100
    }

    /// `record.start`: records the exact file name the hub chose, in
    /// `Documents/<session_id>/` (so a name reused in another session never collides).
    /// The completion runs after `part.started` has been emitted.
    func startRecording(sessionID: String, segment: Int, filename: String,
                        completion: @escaping (NodeError?) -> Void) {
        guard permissionMessage == nil, isSessionReady else { return completion(.invalidState("camera not ready")) }
        guard active == nil, recordingState == .idle else {
            return completion(.invalidState("already recording"))
        }
        guard !filename.contains("/"), !filename.hasPrefix(".") else {
            return completion(.unsupported("bad file name \(filename)"))
        }
        let url: URL
        do {
            url = try Self.clipURL(sessionID: sessionID, filename: filename)
        } catch {
            return completion(.unsupported("cannot create the session folder: \(error.localizedDescription)"))
        }
        guard !FileManager.default.fileExists(atPath: url.path) else {
            return completion(.invalidState("\(filename) already exists"))
        }
        let recording = ActiveRecording(sessionID: sessionID, segment: segment, part: 1,
                                        filename: filename, url: url, startCompletion: completion)
        active = recording
        // Orientation is taken when recording starts and kept for the whole part.
        let angle = rotationCoordinator?.videoRotationAngleForHorizonLevelCapture
        stopReasonInterrupted = false
        statusMessage = nil
        recordingState = .starting
        updateIdleTimer()

        sessionQueue.async {
            guard self.isConfigured, !self.movieOutput.isRecording else {
                DispatchQueue.main.async {
                    guard self.active === recording else { return }
                    self.active = nil
                    self.finishUI(message: "Camera not ready")
                    completion(.invalidState("camera not ready"))
                }
                return
            }
            if let angle, let connection = self.movieOutput.connection(with: .video),
               connection.isVideoRotationAngleSupported(angle) {
                connection.videoRotationAngle = angle
            }
            self.movieOutput.startRecording(to: url, recordingDelegate: self)
        }
    }

    /// `record.stop`: finalizes the file; the completion runs after `part.ended`.
    /// Not recording: nothing to stop (ok). A different session_id stops the current
    /// recording too: it is an orphan the hub lost track of (hub restart).
    /// A stop that arrives before the first frame is applied once recording has begun.
    func stopRecording(sessionID: String, completion: @escaping (NodeError?) -> Void) {
        guard let active else { return completion(nil) }
        active.stopCompletions.append(completion)
        guard active.startDeviceNs != nil else {
            active.stopPending = true
            return
        }
        if case .recording = recordingState { recordingState = .stopping }
        sessionQueue.async {
            if self.movieOutput.isRecording { self.movieOutput.stopRecording() }
        }
    }

    /// Why a `snapshot.request` can't be answered right now (e.g. "frame stale"), or nil (main queue).
    var snapshotUnavailableReason: String? {
        guard permissionMessage == nil, isSessionReady else { return "camera not ready" }
        return snapshotter.unavailableReason()
    }

    /// Why a `preview.start` can't be honoured at all (no video data output), or nil (main queue).
    /// A missing or stale frame is not a reason: those ticks are just skipped.
    var previewUnavailableReason: String? {
        guard permissionMessage == nil, isSessionReady else { return "camera not ready" }
        return snapshotter.source == .videoDataOutput ? nil : "no video frames for previews"
    }

    /// `snapshot.request`: one JPEG of what the clip sees (same orientation and zoom), at most
    /// `maxWidth` px wide. Never touches the movie output, so a recording continues untouched.
    /// While recording the orientation is the clip's; idle it is what the next clip would get.
    /// Completion on main with the JPEG, or nil and a reason.
    /// `preview: true` is a monitor preview frame (Story 1.8): video data output only, never a photo.
    func captureSnapshot(maxWidth: Int, quality: Double, preview: Bool = false,
                         completion: @escaping (Data?, String?) -> Void) {
        let idleAngle = rotationCoordinator?.videoRotationAngleForHorizonLevelCapture ?? 90
        sessionQueue.async {
            guard self.isConfigured else {
                return DispatchQueue.main.async { completion(nil, "camera not ready") }
            }
            var angle = idleAngle
            if self.movieOutput.isRecording, let connection = self.movieOutput.connection(with: .video) {
                angle = connection.videoRotationAngle
            }
            if preview {
                self.snapshotter.capturePreview(maxWidth: maxWidth, quality: quality, rotationAngle: angle,
                                                completion: completion)
            } else {
                self.snapshotter.capture(maxWidth: maxWidth, quality: quality, rotationAngle: angle,
                                         completion: completion)
            }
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

    /// Ramps to one of `zoomStops`; works mid-recording (no input swap). Reported to the
    /// hub as a local `settings.changed`.
    func rampToZoomStop(_ target: CGFloat) {
        sessionQueue.async {
            guard let device = self.videoDevice else { return }
            do {
                try device.lockForConfiguration()
                let clamped = Self.clampZoom(target, for: device)
                if device.isRampingVideoZoom { device.cancelVideoZoomRamp() }
                device.ramp(toVideoZoomFactor: clamped, withRate: 8)
                device.unlockForConfiguration()
                self.scheduleLocalZoomReport(Double(clamped / Self.userZoomReference(device)))
            } catch {
                self.report("Lens switch failed: \(error.localizedDescription)")
            }
        }
    }

    /// Sets zoom directly (pinch), clamped to the device's limits. Reported to the hub as a
    /// local `settings.changed` once the pinch settles.
    func setZoom(_ factor: CGFloat) {
        sessionQueue.async {
            guard let device = self.videoDevice else { return }
            do {
                try device.lockForConfiguration()
                if device.isRampingVideoZoom { device.cancelVideoZoomRamp() }
                let clamped = Self.clampZoom(factor, for: device)
                device.videoZoomFactor = clamped
                device.unlockForConfiguration()
                self.scheduleLocalZoomReport(Double(clamped / Self.userZoomReference(device)))
            } catch {
                self.report("Zoom failed: \(error.localizedDescription)")
            }
        }
    }

    /// Debounces local zoom changes to the final value (~0.5 s), then sends
    /// `settings.changed {changes:{zoom}, source:"local"}`. Any queue.
    private func scheduleLocalZoomReport(_ userZoom: Double) {
        let zoom = Self.round2(userZoom)
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.localZoomReport?.cancel()
            let work = DispatchWorkItem { [weak self] in
                guard let self else { return }
                self.localZoomReport = nil
                self.onNodeEvent?(["type": "settings.changed", "changes": ["zoom": zoom], "source": "local"])
            }
            self.localZoomReport = work
            DispatchQueue.main.asyncAfter(deadline: .now() + Self.localZoomDebounce, execute: work)
        }
    }

    private static func clampZoom(_ factor: CGFloat, for device: AVCaptureDevice) -> CGFloat {
        let lower = device.minAvailableVideoZoomFactor
        let upper = min(device.maxAvailableVideoZoomFactor, device.activeFormat.videoMaxZoomFactor)
        return min(max(factor, lower), upper)
    }

    // MARK: Recording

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
        stopReasonInterrupted = false
        statusMessage = message
        updateIdleTimer()
    }

    /// `Documents/<session_id>/<filename>`; creates the folder.
    private static func clipURL(sessionID: String, filename: String) throws -> URL {
        let documents = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
        let folder = documents.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        return folder.appendingPathComponent(filename)
    }

    /// Host time now, in ns (the `host_time` device clock, AD-7).
    private static func hostTimeNs() -> Int64 {
        nanoseconds(CMClockGetTime(CMClockGetHostTimeClock()))
    }

    private static func nanoseconds(_ time: CMTime) -> Int64 {
        CMTimeConvertScale(time, timescale: 1_000_000_000, method: .roundHalfAwayFromZero).value
    }

    /// First frame written: emit `part.started`, then answer `record.start`. Main queue.
    private func markStarted(url: URL, startDeviceNs: Int64) {
        guard let active, active.url == url, active.startDeviceNs == nil else { return }
        active.startDeviceNs = startDeviceNs
        if recordingState == .starting {
            recordingState = .recording(since: Date(), clip: (active.filename as NSString).deletingPathExtension)
        }
        onNodeEvent?([
            "type": "part.started",
            "session_id": active.sessionID,
            "segment_index": active.segment,
            "part": active.part,
            "filename": active.filename,
            "start_device_ns": startDeviceNs,
        ])
        active.startCompletion?(nil)
        active.startCompletion = nil
        if active.stopPending {
            recordingState = .stopping
            sessionQueue.async {
                if self.movieOutput.isRecording { self.movieOutput.stopRecording() }
            }
        }
    }

    // MARK: Interruptions (main queue)

    private func observeNotifications() {
        let center = NotificationCenter.default
        let stopIfRecording: (Notification) -> Void = { [weak self] _ in
            guard let self else { return }
            self.snapshotter.releaseFrame()
            guard self.isRecordingActive else { return }
            self.stopRecording(interrupted: true)
        }
        notificationTokens.append(center.addObserver(forName: AVCaptureSession.didStopRunningNotification,
                                                     object: session, queue: .main) { [weak self] _ in
            self?.snapshotter.releaseFrame()
        })
        notificationTokens.append(center.addObserver(forName: AVCaptureSession.wasInterruptedNotification,
                                                     object: session, queue: .main, using: stopIfRecording))
        notificationTokens.append(center.addObserver(forName: UIApplication.didEnterBackgroundNotification,
                                                     object: nil, queue: .main, using: stopIfRecording))
        notificationTokens.append(center.addObserver(forName: AVCaptureSession.runtimeErrorNotification,
                                                     object: session, queue: .main) { [weak self] note in
            guard let self else { return }
            self.snapshotter.releaseFrame()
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
        // Fallback when the first frame's PTS isn't available (before iOS 18): the host
        // time of this callback, a few ms after the first frame. On iOS 18+ the startPTS
        // callback below supplies the real first-frame time; this only fires if it doesn't come.
        let hostNs = Self.hostTimeNs()
        if #available(iOS 18.0, *) {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                self.markStarted(url: fileURL, startDeviceNs: hostNs)
            }
        } else {
            DispatchQueue.main.async { self.markStarted(url: fileURL, startDeviceNs: hostNs) }
        }
    }

    /// iOS 18+: `startPTS` is the first video frame's presentation time on the capture
    /// session's synchronization clock; convert it to host time (AD-7 `host_time`).
    @available(iOS 18.0, *)
    func fileOutput(_ output: AVCaptureFileOutput, didStartRecordingTo fileURL: URL, startPTS: CMTime,
                    from connections: [AVCaptureConnection]) {
        var ns = Self.hostTimeNs()
        if startPTS.isValid, let clock = session.synchronizationClock {
            let host = CMSyncConvertTime(startPTS, from: clock, to: CMClockGetHostTimeClock())
            if host.isValid { ns = Self.nanoseconds(host) }
        }
        let startNs = ns
        DispatchQueue.main.async { self.markStarted(url: fileURL, startDeviceNs: startNs) }
    }

    func fileOutput(_ output: AVCaptureFileOutput, didFinishRecordingTo outputFileURL: URL, from connections: [AVCaptureConnection], error: Error?) {
        let name = outputFileURL.lastPathComponent
        let fileExists = FileManager.default.fileExists(atPath: outputFileURL.path)
        let size = (try? FileManager.default.attributesOfItem(atPath: outputFileURL.path)[.size] as? NSNumber)?.int64Value ?? 0
        let duration = output.recordedDuration
        let durationNs: Int64? = duration.isValid && duration.seconds > 0 ? Self.nanoseconds(duration) : nil
        let finishHostNs = Self.hostTimeNs()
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
            if let active = self.active, active.url == outputFileURL {
                self.active = nil
                if let start = active.startDeviceNs {
                    // end = first-frame time + recorded duration (the last frame's end).
                    // Without a duration, fall back to the host time of this callback.
                    let end = durationNs.map { start + $0 } ?? finishHostNs
                    self.onNodeEvent?([
                        "type": "part.ended",
                        "session_id": active.sessionID,
                        "segment_index": active.segment,
                        "part": active.part,
                        "filename": active.filename,
                        "end_device_ns": end,
                        "bytes": size,
                    ])
                    active.stopCompletions.forEach { $0(nil) }
                } else {
                    let failure = NodeError.unsupported(didSucceed ? "recording did not start" : errorMessage)
                    active.startCompletion?(failure)
                    active.stopCompletions.forEach { $0(nil) }
                }
            }
            var finalMessage = errorMessage
            if self.stopReasonInterrupted || wasInterrupted {
                finalMessage = "recording stopped: interrupted — "
                    + (didSucceed ? "\(name) saved" : errorMessage)
            }
            self.finishUI(message: finalMessage)
        }
    }
}
