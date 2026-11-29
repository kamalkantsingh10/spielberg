import Combine
import Foundation
import Network
import UIKit

/// The link to the Spielberg hub: finds it over mDNS (`_spielberg._tcp`), opens
/// `ws://<host>:<port>/node`, sends `hello`, waits for `hello.ack`, then sends
/// the `capabilities.report`. After that it runs hub commands (`camera.configure`,
/// `record.start`, `record.stop`, `snapshot.request`, `collect.request`), answering each with `reply` or `error`
/// under the command's id (a snapshot's JPEG then goes up with `PUT /snapshots/{request_id}`
/// to the same host and port), and forwards the camera's `part.started` / `part.ended` and local
/// `settings.changed` (zoom taps and pinches on the phone). On close or
/// failure it reconnects with backoff (1, 2, 4… capped at 10 s). A dropped link never
/// stops a recording (AD-13); part events from while it was down are sent on reconnect.
/// A `collect.request` hands the files to the `Uploader` (resumable PUTs to the same host and
/// port, paused while recording or in the background), which reports `file.complete` /
/// `file.failed`. Those are sent only while linked (the hub re-requests after a reconnect).
/// A `preview.start` runs the `PreviewPusher` (monitor previews, `PUT /preview/{node_id}`) until
/// its ttl lapses, a `preview.stop` arrives, or the link drops.
/// A `session.status` (informational) is published as `sessionStatus` for the status line
/// (paused / armed / collecting); cleared when the link drops (the hub resends it after the handshake).
/// A `health.report` (raw battery, free storage, heat, mic route, signing expiry; `HealthMonitor`)
/// goes out after the handshake, every 30 s, and when one of them changes; only while linked.
///
/// Threading: everything runs on the main queue (browser, resolver and
/// URLSession delegate callbacks are all delivered there).
final class HubClient: NSObject, ObservableObject {
    enum Status: Equatable {
        case waitingForCamera
        case searching
        case connected(host: String)
        case reconnecting
        case permissionDenied
    }

    @Published private(set) var status: Status = .waitingForCamera {
        didSet {
            if case .connected = status { camera?.setHubConnected(true) } else { camera?.setHubConnected(false) }
        }
    }
    /// Last hub `error` frame ("CODE: message") or link failure; cleared when a new socket opens.
    @Published private(set) var lastError: String?
    /// Keychain problem with the node id (e.g. "identity not saved: -25300"); stays until fixed.
    @Published private(set) var identityError: String?
    @Published private(set) var label: String = Identity.label
    /// Clip upload status line ("⬆ 2/3 files 45%"), nil when nothing is uploading.
    @Published private(set) var uploadStatus: String?

    /// The hub's latest session as `session.status` reports it; nil until one arrives on this link.
    struct SessionStatus: Equatable {
        var sessionID: String?
        var state: String // idle, armed, recording, paused, ended, collecting, done
        var userHold: Bool
    }
    @Published private(set) var sessionStatus: SessionStatus?

    var statusText: String {
        switch status {
        case .waitingForCamera: return "waiting for camera"
        case .searching: return "searching"
        case let .connected(host): return "connected · \(host)"
        case .reconnecting: return "reconnecting"
        case .permissionDenied: return "network permission denied"
        }
    }

    private static let serviceType = "_spielberg._tcp"
    /// kDNSServiceErr_PolicyDenied: local-network permission is off.
    private static let dnsPolicyDenied: Int32 = -65570
    private static let pingInterval: TimeInterval = 5
    private static let handshakeTimeout: TimeInterval = 10
    /// The link counts as connected once it survives this long after the report.
    private static let reportGrace: TimeInterval = 2

    private var nodeID: String?
    private weak var camera: CameraController?
    private var started = false
    private var hasConnectedOnce = false

    private var browser: NWBrowser?
    private var browserFailed = false
    private var services: [NWBrowser.Result] = []
    /// Which service to try next; advances after each failed attempt.
    private var serviceIndex = 0
    private var resolver: NWConnection?

    private lazy var urlSession = URLSession(configuration: .default, delegate: self, delegateQueue: .main)
    private var socket: URLSessionWebSocketTask?
    private var hubHost = ""
    /// `http://<host>:<port>` of the current socket, for snapshot uploads.
    private var hubHTTPBase: String?
    private lazy var uploadSession: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 5
        return URLSession(configuration: config)
    }()
    private let uploader = Uploader()
    private let preview = PreviewPusher()
    /// JPEG quality of monitor preview frames (small and fast; the agent's snapshots use their own).
    private static let previewQuality = 0.6
    private var recordingObserver: AnyCancellable?
    private var helloID: String?
    private var handshakeDone = false
    /// True once the capabilities report went out on the current socket; commands and
    /// node events are only exchanged after that.
    private var reportSent = false
    /// Part events that couldn't be sent (link down); flushed after the next report.
    private struct PendingEvent {
        let frame: [String: Any]
        let at: TimeInterval // ProcessInfo.systemUptime when the event happened
    }
    private var pendingEvents: [PendingEvent] = []
    private static let maxPendingEvents = 100

    private var attempt = 0
    private var retryWork: DispatchWorkItem?
    private var pingTimer: Timer?
    private var awaitingPong = false
    private var notificationToken: NSObjectProtocol?
    private var backgroundToken: NSObjectProtocol?
    private let health = HealthMonitor()
    private var healthTimer: Timer?
    private static let healthInterval: TimeInterval = 30

    // MARK: Lifecycle

    /// Starts discovery. Call once the camera session is configured.
    func start(camera: CameraController) {
        guard !started else { return }
        started = true
        self.camera = camera
        camera.onNodeEvent = { [weak self] body in self?.sendNodeEvent(body) }
        uploader.onEvent = { [weak self] body in self?.sendFileEvent(body) }
        uploader.onStatus = { [weak self] text in self?.uploadStatus = text }
        uploader.onActive = { [weak camera] active in camera?.setUploading(active) }
        preview.capture = { [weak camera] maxWidth, done in
            guard let camera else { return done(nil) }
            camera.captureSnapshot(maxWidth: maxWidth, quality: Self.previewQuality, preview: true) { data, _ in
                done(data)
            }
        }
        // Never upload while recording: a record.start pauses after the current chunk.
        recordingObserver = camera.$recordingState.sink { [weak self] state in
            self?.uploader.setPaused(state != .idle, reason: .recording)
        }
        // Foreground only (AD-13): pause when the app goes to the background; didBecomeActive resumes.
        backgroundToken = NotificationCenter.default.addObserver(
            forName: UIApplication.didEnterBackgroundNotification, object: nil, queue: .main
        ) { [weak self] _ in self?.uploader.setPaused(true, reason: .background) }
        health.onChange = { [weak self] in self?.sendHealth() }
        healthTimer = Timer.scheduledTimer(withTimeInterval: Self.healthInterval, repeats: true) { [weak self] _ in
            self?.sendHealth()
        }
        status = .searching
        loadNodeID()
        notificationToken = NotificationCenter.default.addObserver(
            forName: UIApplication.didBecomeActiveNotification, object: nil, queue: .main
        ) { [weak self] _ in
            guard let self else { return }
            self.uploader.setPaused(false, reason: .background)
            // Retry a denied or failed browser when the app comes back (e.g. from Settings).
            if self.status == .permissionDenied || self.browserFailed { self.startBrowser() }
            // Notice a link that died while we were away without waiting for the timer.
            if let socket = self.socket, self.pingTimer != nil { self.ping(socket) }
            if self.nodeID == nil { self.tryConnect() }
        }
        startBrowser()
    }

    private func loadNodeID() {
        let loaded = Identity.loadNodeID()
        nodeID = loaded.id
        identityError = loaded.error
    }

    /// Validates and stores a new label, then re-handshakes so the hub sees it.
    /// Returns an error message when the value is rejected.
    func setLabel(_ value: String) -> String? {
        let normalized = Identity.normalizeLabel(value)
        if let error = Identity.setLabel(normalized) { return error }
        guard normalized != label else { return nil }
        label = normalized
        if started { reconnectNow() }
        return nil
    }

    // MARK: Discovery

    private func startBrowser() {
        browser?.cancel()
        browserFailed = false
        let parameters = NWParameters()
        parameters.includePeerToPeer = false
        let browser = NWBrowser(for: .bonjour(type: Self.serviceType, domain: nil), using: parameters)
        browser.stateUpdateHandler = { [weak self, weak browser] state in
            guard let self, let browser, self.browser === browser else { return }
            self.browserStateChanged(state)
        }
        browser.browseResultsChangedHandler = { [weak self, weak browser] results, _ in
            guard let self, let browser, self.browser === browser else { return }
            self.services = Array(results)
            self.tryConnect()
        }
        self.browser = browser
        browser.start(queue: .main)
    }

    private func browserStateChanged(_ state: NWBrowser.State) {
        switch state {
        case .ready:
            if status == .permissionDenied { status = idleStatus }
            tryConnect()
        case let .waiting(error):
            // A waiting browser retries by itself when the policy changes; no retry storm here.
            if Self.isPolicyDenied(error) { status = .permissionDenied }
        case let .failed(error):
            browserFailed = true
            if Self.isPolicyDenied(error) {
                status = .permissionDenied // retried on the next didBecomeActive
            } else {
                lastError = "mDNS browse failed: \(error)"
                DispatchQueue.main.asyncAfter(deadline: .now() + 5) { [weak self] in
                    if self?.browserFailed == true { self?.startBrowser() }
                }
            }
        default:
            break
        }
    }

    private static func isPolicyDenied(_ error: NWError) -> Bool {
        if case let .dns(code) = error { return code == dnsPolicyDenied }
        return false
    }

    private var idleStatus: Status { hasConnectedOnce ? .reconnecting : .searching }

    // MARK: Connect

    /// Resolves the first hub service and opens the socket, unless a link,
    /// a resolve or a backoff timer is already in progress.
    private func tryConnect() {
        guard started, socket == nil, resolver == nil, retryWork == nil else { return }
        if nodeID == nil { loadNodeID() }
        guard nodeID != nil else { return } // identityError shown; retried on didBecomeActive
        guard !services.isEmpty else {
            if status != .permissionDenied { status = idleStatus }
            return
        }
        resolve(services[serviceIndex % services.count].endpoint)
    }

    /// Resolves a Bonjour endpoint to an IPv4 host and port (the hub advertises IPv4 only).
    private func resolve(_ endpoint: NWEndpoint) {
        let parameters = NWParameters.tcp
        if let ip = parameters.defaultProtocolStack.internetProtocol as? NWProtocolIP.Options {
            ip.version = .v4
        }
        let connection = NWConnection(to: endpoint, using: parameters)
        resolver = connection
        connection.stateUpdateHandler = { [weak self] state in
            guard let self, self.resolver === connection else { return }
            switch state {
            case .ready:
                self.resolver = nil
                let remote = connection.currentPath?.remoteEndpoint
                connection.cancel()
                if case let .hostPort(host, port)? = remote {
                    self.openSocket(host: Self.describe(host), port: port.rawValue)
                } else {
                    self.lastError = "could not resolve the hub address"
                    self.scheduleRetry()
                }
            case let .waiting(error), let .failed(error):
                self.resolver = nil
                connection.cancel()
                if Self.isPolicyDenied(error) {
                    // No retry loop: the browser restart on didBecomeActive retries.
                    self.status = .permissionDenied
                    return
                }
                self.lastError = "hub unreachable: \(error)"
                self.status = self.idleStatus
                self.scheduleRetry()
            default:
                break
            }
        }
        connection.start(queue: .main)
        // A stale service record can leave the resolve preparing forever.
        DispatchQueue.main.asyncAfter(deadline: .now() + 10) { [weak self] in
            guard let self, self.resolver === connection else { return }
            self.resolver = nil
            connection.cancel()
            self.lastError = "hub did not answer"
            self.scheduleRetry()
        }
    }

    private static func describe(_ host: NWEndpoint.Host) -> String {
        switch host {
        case let .ipv4(address):
            return "\(address)".split(separator: "%").first.map(String.init) ?? "\(address)"
        case let .ipv6(address):
            return "\(address)"
        case let .name(name, _):
            return name
        @unknown default:
            return "\(host)"
        }
    }

    private func openSocket(host: String, port: UInt16) {
        let urlHost = host.contains(":") ? "[\(host.replacingOccurrences(of: "%", with: "%25"))]" : host
        guard let url = URL(string: "ws://\(urlHost):\(port)/node") else {
            lastError = "bad hub address \(host):\(port)"
            scheduleRetry()
            return
        }
        hubHost = host
        hubHTTPBase = "http://\(urlHost):\(port)"
        uploader.setBase(hubHTTPBase)
        handshakeDone = false
        helloID = nil
        lastError = nil
        let task = urlSession.webSocketTask(with: url)
        socket = task
        task.resume()
        receive(on: task)
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.handshakeTimeout) { [weak self] in
            guard let self, self.socket === task, !self.handshakeDone else { return }
            self.lastError = "no hello.ack"
            self.linkLost()
        }
    }

    // MARK: Handshake

    private func sendHello(on task: URLSessionWebSocketTask) {
        guard let camera else { return }
        DispatchQueue.main.async { [weak self] in
            guard let self, self.socket === task, let nodeID = self.nodeID else { return }
            let id = Self.newID()
            self.helloID = id
            let appVersion = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "0.1.0"
            self.send([
                "v": "1.0",
                "type": "hello",
                "id": id,
                "node_id": nodeID,
                "label": self.label,
                "app_version": appVersion.isEmpty ? "0.1.0" : appVersion,
                "recording_state": camera.helloRecordingState,
            ], on: task)
        }
    }

    private func sendCapabilities(on task: URLSessionWebSocketTask) {
        guard let camera else { return }
        camera.capabilitiesReport { [weak self] body in
            guard let self, self.socket === task else { return }
            guard var frame = body else {
                self.lastError = "camera not ready"
                self.linkLost()
                return
            }
            frame["v"] = "1.0"
            frame["type"] = "capabilities.report"
            frame["id"] = Self.newID()
            self.send(frame, on: task)
            self.reportSent = true
            self.flushPendingEvents(on: task)
            self.sendHealth()
            self.startPing(on: task)
            // Connected (and backoff reset) only if the hub keeps the link after the
            // report; a rejected report closes it first and keeps the backoff growing.
            DispatchQueue.main.asyncAfter(deadline: .now() + Self.reportGrace) { [weak self] in
                guard let self, self.socket === task else { return }
                self.status = .connected(host: self.hubHost)
                self.hasConnectedOnce = true
                self.attempt = 0
            }
        }
    }

    private func receive(on task: URLSessionWebSocketTask) {
        task.receive { [weak self] result in
            DispatchQueue.main.async {
                guard let self, self.socket === task else { return }
                switch result {
                case let .failure(error):
                    if self.lastError == nil { self.lastError = error.localizedDescription }
                    self.linkLost()
                case let .success(message):
                    self.handle(message, on: task)
                    if self.socket === task { self.receive(on: task) }
                }
            }
        }
    }

    private func handle(_ message: URLSessionWebSocketTask.Message, on task: URLSessionWebSocketTask) {
        let data: Data
        switch message {
        case let .string(text): data = Data(text.utf8)
        case let .data(bytes): data = bytes
        @unknown default: return
        }
        guard let frame = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let type = frame["type"] as? String else { return }

        switch type {
        case "hello.ack" where !handshakeDone && frame["id"] as? String == helloID:
            handshakeDone = true
            sendCapabilities(on: task)
        case "camera.configure", "record.start", "record.stop", "snapshot.request", "collect.request",
             "preview.start", "preview.stop":
            guard reportSent, let id = frame["id"] as? String else { break }
            runCommand(type, id: id, frame: frame, on: task)
        case "session.status":
            // Informational: needs no camera, always ok.
            guard reportSent, let id = frame["id"] as? String else { break }
            if let state = frame["state"] as? String {
                sessionStatus = SessionStatus(sessionID: frame["session_id"] as? String, state: state,
                                              userHold: frame["user_hold"] as? Bool ?? false)
            }
            answer(id, nil, on: task)
        case "error":
            let error = frame["error"] as? [String: Any]
            let code = error?["code"] as? String ?? "ERROR"
            let text = error?["message"] as? String ?? "hub rejected the connection"
            lastError = "\(code): \(text)"
            linkLost()
        default:
            break // unknown frames are ignored
        }
    }

    // MARK: Commands & node events

    private func runCommand(_ type: String, id: String, frame: [String: Any], on task: URLSessionWebSocketTask) {
        guard let camera else { return answer(id, .invalidState("camera not ready"), on: task) }
        let done: (CameraController.NodeError?) -> Void = { [weak self] error in self?.answer(id, error, on: task) }
        switch type {
        case "camera.configure":
            // Format fields come all together or not at all; zoom and locks are optional.
            let formatKeys = ["width", "height", "fps", "codec"]
            let given = formatKeys.filter { frame[$0] != nil }
            var format: CameraController.FormatRequest?
            if !given.isEmpty {
                guard let width = frame["width"] as? Int, let height = frame["height"] as? Int,
                      let fps = (frame["fps"] as? NSNumber)?.doubleValue, let codec = frame["codec"] as? String else {
                    return done(.unsupported("give width, height, fps and codec together"))
                }
                format = .init(width: width, height: height, fps: fps, codec: codec)
            }
            let zoom = (frame["zoom"] as? NSNumber)?.doubleValue
            if let zoom, !zoom.isFinite || zoom <= 0 {
                return done(.unsupported("zoom must be a positive number"))
            }
            let duration = (frame["zoom_duration_s"] as? NSNumber)?.doubleValue ?? 1
            guard duration.isFinite, duration >= 0, duration <= 30 else {
                return done(.unsupported("zoom_duration_s must be between 0 and 30"))
            }
            var locks: [String: Bool] = [:]
            for (key, value) in frame["locks"] as? [String: Any] ?? [:] {
                guard ["focus", "exposure", "white_balance"].contains(key), let flag = value as? Bool else {
                    return done(.unsupported("unknown lock \(key)"))
                }
                locks[key] = flag
            }
            guard format != nil || zoom != nil || !locks.isEmpty else {
                return done(.unsupported("camera.configure has nothing to change"))
            }
            camera.configureCamera(format: format, zoom: zoom, zoomDuration: duration, locks: locks) {
                [weak self] error, applied in
                self?.answer(id, error, applied: applied, on: task)
            }
        case "record.start":
            guard let sessionID = frame["session_id"] as? String, let segment = frame["segment_index"] as? Int,
                  let filename = frame["filename"] as? String else {
                return done(.unsupported("record.start needs session_id, segment_index and filename"))
            }
            camera.startRecording(sessionID: sessionID, segment: segment, filename: filename, completion: done)
        case "record.stop":
            guard let sessionID = frame["session_id"] as? String else {
                return done(.unsupported("record.stop needs session_id"))
            }
            camera.stopRecording(sessionID: sessionID, completion: done)
        case "snapshot.request":
            guard let requestID = frame["request_id"] as? String, UUID(uuidString: requestID) != nil else {
                return done(.unsupported("snapshot.request needs a request_id"))
            }
            let maxWidth = min(max((frame["max_width"] as? NSNumber)?.intValue ?? 640, 160), 1920)
            let quality = min(max((frame["quality"] as? NSNumber)?.doubleValue ?? 0.7, 0.3), 0.95)
            if let reason = camera.snapshotUnavailableReason { return done(.invalidState(reason)) }
            guard let base = hubHTTPBase, let url = URL(string: "\(base)/snapshots/\(requestID)") else {
                return done(.invalidState("no hub address"))
            }
            // Reply first (the hub is waiting for the upload, not for this), then capture and PUT.
            done(nil)
            camera.captureSnapshot(maxWidth: maxWidth, quality: quality) { [weak self] data, reason in
                guard let self else { return }
                guard let data else {
                    self.lastError = "snapshot failed: \(reason ?? "unknown")"
                    return
                }
                self.uploadSnapshot(data, to: url)
            }
        case "collect.request":
            guard let sessionID = frame["session_id"] as? String,
                  let files = frame["files"] as? [[String: Any]], !files.isEmpty else {
                return done(.unsupported("collect.request needs session_id and files"))
            }
            let names = files.compactMap { $0["filename"] as? String }
            // session_id is a folder name under Documents: only the hub's YYYYMMDD-HHMMSS(-N) form.
            guard names.count == files.count, names.allSatisfy({ !$0.contains("/") && !$0.hasPrefix(".") }),
                  sessionID.range(of: #"^[0-9]{8}-[0-9]{6}(-[0-9]+)?$"#, options: .regularExpression) != nil else {
                return done(.unsupported("bad file name in collect.request"))
            }
            // Reply first; the upload runs in the background (paused while recording).
            done(nil)
            uploader.enqueue(sessionID: sessionID, filenames: names)
        case "preview.start":
            guard let maxWidth = frame["max_width"] as? Int, (160...1920).contains(maxWidth),
                  let fps = (frame["fps"] as? NSNumber)?.doubleValue, fps > 0, fps <= 10,
                  let ttl = (frame["ttl_s"] as? NSNumber)?.doubleValue, ttl >= 1, ttl <= 60 else {
                return done(.invalidState("preview.start needs max_width 160-1920, fps > 0 and ≤ 10, ttl_s 1-60"))
            }
            if let reason = camera.previewUnavailableReason { return done(.invalidState(reason)) }
            guard let base = hubHTTPBase, let nodeID, let url = URL(string: "\(base)/preview/\(nodeID)") else {
                return done(.invalidState("no hub address"))
            }
            done(nil)
            preview.start(url: url, maxWidth: maxWidth, fps: fps, ttl: ttl)
        case "preview.stop":
            preview.stop()
            done(nil)
        default:
            break
        }
    }

    /// Raw health values (protocol 1.3); never queued: the next report after a reconnect is fresh.
    private func sendHealth() {
        guard let task = socket, reportSent else { return }
        var frame = health.report()
        frame["v"] = "1.3"
        frame["id"] = Self.newID()
        send(frame, on: task)
    }

    /// `file.complete` / `file.failed` from the uploader. Only sent while linked: queued ones
    /// would need `age_ms`, and the hub asks again after a reconnect anyway (the re-upload is
    /// then just a HEAD showing every byte committed).
    private func sendFileEvent(_ body: [String: Any]) {
        guard let task = socket, reportSent else { return }
        var frame = body
        frame["v"] = "1.0"
        frame["id"] = Self.newID()
        send(frame, on: task)
    }

    /// `PUT /snapshots/{request_id}` with `Content-Type: image/jpeg` (protocol/http.md).
    private func uploadSnapshot(_ jpeg: Data, to url: URL) {
        var request = URLRequest(url: url)
        request.httpMethod = "PUT"
        request.setValue("image/jpeg", forHTTPHeaderField: "Content-Type")
        uploadSession.uploadTask(with: request, from: jpeg) { [weak self] _, response, error in
            let status = (response as? HTTPURLResponse)?.statusCode
            DispatchQueue.main.async {
                if let error {
                    self?.lastError = "snapshot upload failed: \(error.localizedDescription)"
                } else if status != 204 {
                    self?.lastError = "snapshot upload: HTTP \(status ?? 0)"
                } else if self?.lastError?.hasPrefix("snapshot") == true {
                    self?.lastError = nil  // a good upload clears an earlier snapshot failure
                }
            }
        }.resume()
    }

    /// `reply {ok:true, applied?}` or `error {code, message}`, carrying the command's id.
    private func answer(_ id: String, _ error: CameraController.NodeError?, applied: [String: Any]? = nil,
                        on task: URLSessionWebSocketTask) {
        guard socket === task else { return } // the link dropped; the hub has timed this out
        if let error {
            lastError = "\(error.code): \(error.message)"
            send(["v": "1.0", "type": "error", "id": id,
                  "error": ["code": error.code, "message": error.message]], on: task)
        } else {
            var reply: [String: Any] = ["v": "1.0", "type": "reply", "id": id, "ok": true]
            if let applied { reply["applied"] = applied }
            send(reply, on: task)
        }
    }

    private func sendNodeEvent(_ body: [String: Any]) {
        var frame = body
        frame["v"] = "1.0"
        frame["id"] = Self.newID()
        let event = PendingEvent(frame: frame, at: ProcessInfo.processInfo.systemUptime)
        if let task = socket, reportSent {
            sendEvent(event, on: task)
        } else {
            queue(event)
        }
    }

    /// Sends one node event. A queued one carries `age_ms` (time since it happened, on
    /// the monotonic uptime clock) so the hub can date it; a send that fails re-queues it.
    private func sendEvent(_ event: PendingEvent, on task: URLSessionWebSocketTask, stampAge: Bool = false) {
        var frame = event.frame
        if stampAge {
            frame["age_ms"] = max(0, Int(((ProcessInfo.processInfo.systemUptime - event.at) * 1000).rounded()))
        }
        send(frame, on: task) { [weak self] in self?.queue(event) }
    }

    private func queue(_ event: PendingEvent) {
        pendingEvents.append(event)
        pendingEvents.sort { $0.at < $1.at }
        if pendingEvents.count > Self.maxPendingEvents { pendingEvents.removeFirst() }
    }

    private func flushPendingEvents(on task: URLSessionWebSocketTask) {
        let events = pendingEvents
        pendingEvents = []
        events.forEach { sendEvent($0, on: task, stampAge: true) }
    }

    private func send(_ frame: [String: Any], on task: URLSessionWebSocketTask, onError: (() -> Void)? = nil) {
        guard let data = try? JSONSerialization.data(withJSONObject: frame),
              let text = String(data: data, encoding: .utf8) else { return }
        task.send(.string(text)) { [weak self] error in
            guard let error else { return }
            DispatchQueue.main.async {
                onError?()
                guard let self, self.socket === task else { return }
                self.lastError = "send failed: \(error.localizedDescription)"
                self.linkLost()
            }
        }
    }

    private static func newID() -> String { UUID().uuidString.lowercased() }

    // MARK: Liveness & reconnect

    /// Pings every few seconds; a missing pong by the next tick counts as a drop
    /// (catches a hub that vanished without closing the socket).
    private func startPing(on task: URLSessionWebSocketTask) {
        pingTimer?.invalidate()
        awaitingPong = false
        pingTimer = Timer.scheduledTimer(withTimeInterval: Self.pingInterval, repeats: true) { [weak self] _ in
            guard let self, self.socket === task else { return }
            if self.awaitingPong {
                self.lastError = "hub not responding"
                self.linkLost()
                return
            }
            self.ping(task)
        }
    }

    private func ping(_ task: URLSessionWebSocketTask) {
        guard !awaitingPong else { return }
        awaitingPong = true
        task.sendPing { [weak self] error in
            DispatchQueue.main.async {
                guard let self, self.socket === task else { return }
                if let error {
                    self.lastError = error.localizedDescription
                    self.linkLost()
                } else {
                    self.awaitingPong = false
                }
            }
        }
    }

    /// Tears the socket down (camera untouched) and reconnects with backoff.
    private func linkLost() {
        closeSocket()
        if status != .permissionDenied { status = idleStatus }
        scheduleRetry()
    }

    private func closeSocket() {
        uploader.setBase(nil) // uploads wait for the link
        preview.stop() // the next hub (or this one after a reconnect) starts a new lease
        sessionStatus = nil // stale once the link is gone; resent after the next handshake
        pingTimer?.invalidate()
        pingTimer = nil
        awaitingPong = false
        handshakeDone = false
        reportSent = false
        helloID = nil
        let task = socket
        socket = nil
        task?.cancel(with: .goingAway, reason: nil)
    }

    private func reconnectNow() {
        retryWork?.cancel()
        retryWork = nil
        resolver?.cancel()
        resolver = nil
        closeSocket()
        attempt = 0
        if status != .permissionDenied { status = idleStatus }
        tryConnect()
    }

    private func scheduleRetry() {
        guard retryWork == nil else { return }
        serviceIndex += 1 // a stale record must not hide a live hub
        let delay = min(pow(2, Double(attempt)), 10)
        attempt += 1
        let work = DispatchWorkItem { [weak self] in
            self?.retryWork = nil
            self?.tryConnect()
        }
        retryWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }
}

// MARK: - URLSessionWebSocketDelegate

extension HubClient: URLSessionWebSocketDelegate {
    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                    didOpenWithProtocol protocol: String?) {
        guard webSocketTask === socket else { return }
        sendHello(on: webSocketTask)
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask,
                    didCloseWith closeCode: URLSessionWebSocketTask.CloseCode, reason: Data?) {
        guard webSocketTask === socket else { return }
        linkLost()
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard task === socket else { return }
        if let error, lastError == nil { lastError = error.localizedDescription }
        linkLost()
    }
}
