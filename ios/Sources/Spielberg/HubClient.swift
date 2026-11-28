import Combine
import Foundation
import Network
import UIKit

/// The link to the Spielberg hub: finds it over mDNS (`_spielberg._tcp`), opens
/// `ws://<host>:<port>/node`, sends `hello`, waits for `hello.ack`, then sends
/// the `capabilities.report`. On close or failure it reconnects with backoff
/// (1, 2, 4… capped at 10 s). It never touches the camera or a recording (AD-13).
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

    @Published private(set) var status: Status = .waitingForCamera
    /// Last hub `error` frame ("CODE: message") or link failure; cleared when a new socket opens.
    @Published private(set) var lastError: String?
    /// Keychain problem with the node id (e.g. "identity not saved: -25300"); stays until fixed.
    @Published private(set) var identityError: String?
    @Published private(set) var label: String = Identity.label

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
    private var helloID: String?
    private var handshakeDone = false

    private var attempt = 0
    private var retryWork: DispatchWorkItem?
    private var pingTimer: Timer?
    private var awaitingPong = false
    private var notificationToken: NSObjectProtocol?

    // MARK: Lifecycle

    /// Starts discovery. Call once the camera session is configured.
    func start(camera: CameraController) {
        guard !started else { return }
        started = true
        self.camera = camera
        status = .searching
        loadNodeID()
        notificationToken = NotificationCenter.default.addObserver(
            forName: UIApplication.didBecomeActiveNotification, object: nil, queue: .main
        ) { [weak self] _ in
            guard let self else { return }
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
        camera.movieOutputIsRecording { [weak self] recording in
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
                "recording_state": ["recording": recording],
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
        case "error":
            let error = frame["error"] as? [String: Any]
            let code = error?["code"] as? String ?? "ERROR"
            let text = error?["message"] as? String ?? "hub rejected the connection"
            lastError = "\(code): \(text)"
            linkLost()
        default:
            break // no hub-to-phone commands yet; unknown frames are ignored
        }
    }

    private func send(_ frame: [String: Any], on task: URLSessionWebSocketTask) {
        guard let data = try? JSONSerialization.data(withJSONObject: frame),
              let text = String(data: data, encoding: .utf8) else { return }
        task.send(.string(text)) { [weak self] error in
            guard let error else { return }
            DispatchQueue.main.async {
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
        pingTimer?.invalidate()
        pingTimer = nil
        awaitingPong = false
        handshakeDone = false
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
