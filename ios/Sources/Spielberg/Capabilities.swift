import AVFoundation
import Foundation

/// Builds the `capabilities.report` body (AD-9) from the configured camera.
/// Lenses, zoom, sizes, fps, locks and audio inputs are probed from the
/// hardware. Codecs are fixed to hevc and h264; only ProRes is probed (and only
/// for the active format).
///
/// Zoom values are user-facing: device zoom factor ÷ the first switch-over
/// factor, the same units as the zoom-stop buttons (0.5 = ultra-wide, 1 = wide).
enum Capabilities {
    static let standardFrameRates: [Double] = [24, 25, 30, 60, 120, 240]

    /// Call on the camera's session queue.
    /// - Parameters:
    ///   - zoomStops: the Story 1.1 zoom stops, in device zoom-factor units.
    ///   - maxZoom: the usable upper zoom limit, in device zoom-factor units.
    static func reportBody(device: AVCaptureDevice,
                           movieOutput: AVCaptureMovieFileOutput,
                           zoomStops: [CGFloat],
                           maxZoom: CGFloat,
                           snapshotSource: String? = nil) -> [String: Any] {
        let switchOvers = device.virtualDeviceSwitchOverVideoZoomFactors.map { CGFloat($0.doubleValue) }
        let reference = max(switchOvers.first ?? 1, 0.01)
        func user(_ factor: CGFloat) -> Double { round2(Double(factor / reference)) }

        var body: [String: Any] = [
            "model": machineModel(),
            "lenses": lenses(device: device, switchOvers: switchOvers, user: user),
            "zoom": [
                "min": user(device.minAvailableVideoZoomFactor),
                "max": user(maxZoom),
                "stops": zoomStops.map(user),
            ] as [String: Any],
            "formats": formats(device: device, movieOutput: movieOutput),
            "locks": locks(device: device),
            "audio_inputs": audioInputs(),
            "device_clock": "host_time",
            "timestamp_source": "capture_session_clock",
        ]
        if let snapshotSource { body["snapshot_source"] = snapshotSource }
        return body
    }

    /// `utsname.machine`, e.g. `iPhone18,1`.
    static func machineModel() -> String {
        var info = utsname()
        uname(&info)
        let model = withUnsafeBytes(of: &info.machine) { raw in
            String(decoding: raw.prefix { $0 != 0 }, as: UTF8.self)
        }
        return model.isEmpty ? "unknown" : model
    }

    /// One entry per constituent device. Constituent i (i ≥ 1) is native at
    /// switch-over factor i-1; the first (ultra-wide) at the minimum zoom.
    private static func lenses(device: AVCaptureDevice,
                               switchOvers: [CGFloat],
                               user: (CGFloat) -> Double) -> [[String: Any]] {
        let constituents = device.isVirtualDevice ? device.constituentDevices : [device]
        var seen: [String: Int] = [:]
        var result: [[String: Any]] = []
        for (index, lens) in constituents.enumerated() {
            let kind = kind(of: lens.deviceType)
            let factor: CGFloat
            if !device.isVirtualDevice {
                factor = switchOvers.first ?? 1
            } else if index == 0 {
                factor = device.minAvailableVideoZoomFactor
            } else if index - 1 < switchOvers.count {
                factor = switchOvers[index - 1]
            } else {
                continue // no switch-over known for this lens: don't guess
            }
            seen[kind, default: 0] += 1
            let id = seen[kind]! > 1 ? "\(kind)_\(seen[kind]!)" : kind
            result.append(["id": id, "kind": kind, "zoom_factor": user(factor)])
        }
        return result
    }

    private static func kind(of type: AVCaptureDevice.DeviceType) -> String {
        switch type {
        case .builtInUltraWideCamera: return "ultra_wide"
        case .builtInWideAngleCamera: return "wide"
        case .builtInTelephotoCamera: return "telephoto"
        default: return "other"
        }
    }

    /// Distinct sizes, largest first. `fps` = standard rates inside any range of
    /// that size. `prores` only for the active format, and only if the movie
    /// output offers a ProRes codec right now (other formats are never activated
    /// just to probe, because that would disturb the camera).
    private static func formats(device: AVCaptureDevice,
                                movieOutput: AVCaptureMovieFileOutput) -> [[String: Any]] {
        struct Size: Hashable { let width: Int32; let height: Int32 }
        var order: [Size] = []
        var rates: [Size: Set<Double>] = [:]
        for format in device.formats {
            let dims = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
            let size = Size(width: dims.width, height: dims.height)
            if rates[size] == nil { order.append(size); rates[size] = [] }
            for range in format.videoSupportedFrameRateRanges {
                for rate in standardFrameRates
                where range.minFrameRate <= rate + 0.01 && rate <= range.maxFrameRate + 0.01 {
                    rates[size]!.insert(rate)
                }
            }
        }

        let activeDims = CMVideoFormatDescriptionGetDimensions(device.activeFormat.formatDescription)
        let active = Size(width: activeDims.width, height: activeDims.height)
        let proResTypes: Set<AVVideoCodecType> = [.proRes422, .proRes422HQ, .proRes422LT, .proRes422Proxy, .proRes4444]
        let activeHasProRes = movieOutput.availableVideoCodecTypes.contains { proResTypes.contains($0) }

        let sorted = order.sorted { a, b in
            let pa = Int(a.width) * Int(a.height), pb = Int(b.width) * Int(b.height)
            return pa != pb ? pa > pb : a.width > b.width
        }
        return sorted.compactMap { size in
            let fps = rates[size, default: []].sorted()
            guard !fps.isEmpty else { return nil }
            var codecs = ["hevc", "h264"]
            if size == active && activeHasProRes { codecs.append("prores") }
            return [
                "width": Int(size.width),
                "height": Int(size.height),
                "fps": fps.map { Int($0) },
                "codecs": codecs,
            ] as [String: Any]
        }
    }

    private static func locks(device: AVCaptureDevice) -> [String] {
        var result: [String] = []
        if device.isFocusModeSupported(.locked) { result.append("focus") }
        if device.isExposureModeSupported(.locked) { result.append("exposure") }
        if device.isWhiteBalanceModeSupported(.locked) { result.append("white_balance") }
        return result
    }

    private static func audioInputs() -> [[String: Any]] {
        (AVAudioSession.sharedInstance().availableInputs ?? [])
            .filter { !$0.uid.isEmpty }
            .map { ["id": $0.uid, "name": $0.portName] }
    }

    private static func round2(_ value: Double) -> Double {
        (value * 100).rounded() / 100
    }
}
