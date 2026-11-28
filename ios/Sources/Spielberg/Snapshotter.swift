import AVFoundation
import CoreImage
import ImageIO

/// Single low-res JPEGs of what the recording sees (Story 1.6, `snapshot.request`).
///
/// Preferred source: an `AVCaptureVideoDataOutput` running next to the movie output. Its
/// delegate only keeps a reference to the latest pixel buffer (no copy, no conversion); the
/// rotate + scale + JPEG encode happens only when a snapshot is asked for. The same latest-frame
/// buffer feeds the monitor preview (Story 1.8, `capturePreview`): video data output only.
///
/// Fallback when the session can't add a video data output next to the movie output: an
/// `AVCapturePhotoOutput` capture at the smallest size and `.speed` prioritization, re-encoded.
///
/// Cost: frames are kept at most every `keepInterval` (4 fps); the rest are dropped in the
/// delegate without being retained. A kept frame older than `maxFrameAge` is "stale" (the
/// session stopped or stalled) and is never served. `releaseFrame()` drops it when the session
/// stops or is interrupted.
///
/// Threading: `attach` runs on the camera's session queue inside its configuration block;
/// frames arrive on `frameQueue`; `_source`, `latest`, `latestAt`, `photoDelegates` are guarded
/// by `lock`; encoding runs on `encodeQueue`. Completions are delivered on main.
final class Snapshotter: NSObject, @unchecked Sendable {
    enum Source: String {
        case videoDataOutput = "video_data_output"
        case photoOutput = "photo_output"
    }

    private var _source: Source?
    var source: Source? {
        lock.lock()
        defer { lock.unlock() }
        return _source
    }

    private static let keepInterval: CFTimeInterval = 0.25
    private static let maxFrameAge: CFTimeInterval = 1.0

    private let videoOutput = AVCaptureVideoDataOutput()
    private let photoOutput = AVCapturePhotoOutput()
    private let frameQueue = DispatchQueue(label: "com.backyardbotics.spielberg.frames")
    private let encodeQueue = DispatchQueue(label: "com.backyardbotics.spielberg.snapshot", qos: .userInitiated)
    private let lock = NSLock()
    private var latest: CVPixelBuffer?
    /// Host time (CACurrentMediaTime) when `latest` was kept.
    private var latestAt: CFTimeInterval = 0
    private let context = CIContext(options: [.cacheIntermediates: false])
    /// In-flight photo captures, kept alive until their delegate callback.
    private var photoDelegates: [Int64: PhotoDelegate] = [:]

    /// Adds the frame source to `session` (session queue, between begin/commitConfiguration,
    /// after the movie output and the device format). Returns the source in use, or nil if
    /// neither could be added. The photo fallback's size is set here once, never per capture.
    func attach(to session: AVCaptureSession, device: AVCaptureDevice) -> Source? {
        let source: Source?
        if session.canAddOutput(videoOutput) {
            session.addOutput(videoOutput)
            let preferred = kCVPixelFormatType_420YpCbCr8BiPlanarFullRange
            let format = videoOutput.availableVideoPixelFormatTypes.contains(preferred)
                ? preferred : kCVPixelFormatType_32BGRA
            videoOutput.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: format]
            videoOutput.alwaysDiscardsLateVideoFrames = true
            videoOutput.setSampleBufferDelegate(self, queue: frameQueue)
            source = .videoDataOutput
        } else if session.canAddOutput(photoOutput) {
            session.addOutput(photoOutput)
            photoOutput.maxPhotoQualityPrioritization = .speed
            if let smallest = device.activeFormat.supportedMaxPhotoDimensions
                .min(by: { Int($0.width) * Int($0.height) < Int($1.width) * Int($1.height) }) {
                photoOutput.maxPhotoDimensions = smallest
            }
            source = .photoOutput
        } else {
            source = nil
        }
        lock.lock()
        _source = source
        lock.unlock()
        NSLog("Spielberg snapshot source: %@", source?.rawValue ?? "none")
        return source
    }

    /// Why a snapshot can't be taken right now ("no frame yet", "frame stale"), or nil. Any queue.
    func unavailableReason() -> String? {
        lock.lock()
        defer { lock.unlock() }
        switch _source {
        case nil: return "no snapshot source"
        case .photoOutput: return nil
        case .videoDataOutput:
            if latest == nil { return "no frame yet" }
            return CACurrentMediaTime() - latestAt > Self.maxFrameAge ? "frame stale" : nil
        }
    }

    /// Drops the kept frame (session stopped or interrupted), returning its buffer to the pool.
    func releaseFrame() {
        lock.lock()
        latest = nil
        latestAt = 0
        lock.unlock()
    }

    /// One JPEG, rotated by `rotationAngle` (degrees clockwise, as `videoRotationAngle`), scaled
    /// to at most `maxWidth` px wide with the aspect ratio kept. nil if no frame is available.
    /// Call on the session queue (the photo path touches the output); completion on main.
    func capture(maxWidth: Int, quality: Double, rotationAngle: CGFloat,
                 completion: @escaping (Data?, String?) -> Void) {
        let done: (Data?, String?) -> Void = { data, error in DispatchQueue.main.async { completion(data, error) } }
        switch source {
        case .videoDataOutput:
            if let reason = unavailableReason() { return done(nil, reason) }
            lock.lock()
            let buffer = latest
            lock.unlock()
            guard let buffer else { return done(nil, "no frame yet") }
            encodeQueue.async {
                let image = CIImage(cvPixelBuffer: buffer)
                done(self.encode(image, maxWidth: maxWidth, quality: quality, rotationAngle: rotationAngle),
                     nil)
            }
        case .photoOutput:
            capturePhoto(maxWidth: maxWidth, quality: quality, rotationAngle: rotationAngle, done: done)
        case nil:
            done(nil, "no snapshot source")
        }
    }

    /// A monitor preview frame (Story 1.8): like `capture`, but only from the video data output's
    /// latest frame, never a photo capture (that would be too heavy at preview rates). Session
    /// queue; completion on main.
    func capturePreview(maxWidth: Int, quality: Double, rotationAngle: CGFloat,
                        completion: @escaping (Data?, String?) -> Void) {
        guard source == .videoDataOutput else {
            return DispatchQueue.main.async { completion(nil, "no video frames for previews") }
        }
        capture(maxWidth: maxWidth, quality: quality, rotationAngle: rotationAngle, completion: completion)
    }

    private func capturePhoto(maxWidth: Int, quality: Double, rotationAngle: CGFloat,
                              done: @escaping (Data?, String?) -> Void) {
        guard let connection = photoOutput.connection(with: .video), connection.isActive else {
            return done(nil, "photo output not active")
        }
        // Rotation is applied when re-encoding, so the photo connection is left as is.
        let settings = AVCapturePhotoSettings(format: [AVVideoCodecKey: AVVideoCodecType.jpeg])
        settings.photoQualityPrioritization = .speed
        settings.maxPhotoDimensions = photoOutput.maxPhotoDimensions  // set once in attach()
        let delegate = PhotoDelegate { [weak self] data in
            guard let self else { return }
            self.lock.lock()
            self.photoDelegates[settings.uniqueID] = nil
            self.lock.unlock()
            guard let data, let image = CIImage(data: data, options: [.applyOrientationProperty: false]) else {
                return done(nil, "photo capture failed")
            }
            self.encodeQueue.async {
                done(self.encode(image, maxWidth: maxWidth, quality: quality, rotationAngle: rotationAngle), nil)
            }
        }
        lock.lock()
        photoDelegates[settings.uniqueID] = delegate
        lock.unlock()
        photoOutput.capturePhoto(with: settings, delegate: delegate)
    }

    /// Rotate to the recording's orientation, Lanczos-scale down to maxWidth, encode JPEG.
    private func encode(_ input: CIImage, maxWidth: Int, quality: Double, rotationAngle: CGFloat) -> Data? {
        var image = input.oriented(Self.orientation(for: rotationAngle))
        image = image.transformed(by: CGAffineTransform(translationX: -image.extent.minX, y: -image.extent.minY))
        let width = image.extent.width
        if width > CGFloat(maxWidth), width > 0 {
            let scale = CGFloat(maxWidth) / width
            image = image.applyingFilter("CILanczosScaleTransform",
                                         parameters: [kCIInputScaleKey: scale, kCIInputAspectRatioKey: 1.0])
            image = image.cropped(to: CGRect(x: image.extent.minX, y: image.extent.minY,
                                             width: image.extent.width.rounded(.down),
                                             height: image.extent.height.rounded(.down)))
        }
        let colorSpace = CGColorSpace(name: CGColorSpace.sRGB) ?? CGColorSpaceCreateDeviceRGB()
        let key = CIImageRepresentationOption(rawValue: kCGImageDestinationLossyCompressionQuality as String)
        return context.jpegRepresentation(of: image, colorSpace: colorSpace, options: [key: quality])
    }

    /// `videoRotationAngle` (clockwise degrees applied to the sensor image) as an EXIF orientation.
    private static func orientation(for angle: CGFloat) -> CGImagePropertyOrientation {
        switch Int((angle.truncatingRemainder(dividingBy: 360) + 360).rounded()) % 360 {
        case 90: return .right
        case 180: return .down
        case 270: return .left
        default: return .up
        }
    }
}

extension Snapshotter: AVCaptureVideoDataOutputSampleBufferDelegate {
    /// Keeps a reference to the newest frame at most every `keepInterval`; other frames are
    /// dropped here without being retained. Nothing else happens per frame.
    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        let now = CACurrentMediaTime()
        lock.lock()
        defer { lock.unlock() }
        guard now - latestAt >= Self.keepInterval,
              let buffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        latest = buffer
        latestAt = now
    }
}

/// Calls `completion` exactly once, from `didFinishCaptureFor` (always the last callback, also
/// when the capture fails before any photo is processed).
private final class PhotoDelegate: NSObject, AVCapturePhotoCaptureDelegate {
    private let completion: (Data?) -> Void
    private var data: Data?
    private var finished = false

    init(completion: @escaping (Data?) -> Void) {
        self.completion = completion
    }

    func photoOutput(_ output: AVCapturePhotoOutput, didFinishProcessingPhoto photo: AVCapturePhoto, error: Error?) {
        if error == nil { data = photo.fileDataRepresentation() }
    }

    func photoOutput(_ output: AVCapturePhotoOutput, didFinishCaptureFor resolvedSettings: AVCaptureResolvedPhotoSettings,
                     error: Error?) {
        guard !finished else { return }
        finished = true
        completion(error == nil ? data : nil)
    }
}
