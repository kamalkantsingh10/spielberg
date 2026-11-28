import Foundation

/// Monitor previews (Story 1.8, `preview.start` / `preview.stop`, protocol/http.md).
///
/// While a lease runs, pushes one low-res JPEG about every `1/fps` s with
/// `PUT /preview/{node_id}`. The lease ends `ttl` s after the latest `start` (the hub renews it
/// every few seconds while Kamal's monitor page is open), on `stop()`, or when the link drops,
/// so a closed page or a dead hub stops the previews by itself.
///
/// Frames come from the snapshot latest-frame buffer through `capture` (encoded off the capture
/// queue). A tick while the previous frame is still being encoded or uploaded is dropped, never
/// queued, so previews can't pile up or disturb the recording.
///
/// Threading: main queue only.
final class PreviewPusher {
    /// Encodes one JPEG at most `maxWidth` px wide; calls back on main with the data or nil.
    var capture: ((_ maxWidth: Int, _ done: @escaping (Data?) -> Void) -> Void)?

    private var url: URL?
    private var maxWidth = 480
    private var interval: TimeInterval = 0.5
    private var until: TimeInterval = 0 // ProcessInfo.systemUptime when the lease lapses
    private var timer: Timer?
    private var inFlight = false
    private lazy var session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 3
        config.httpMaximumConnectionsPerHost = 1
        return URLSession(configuration: config)
    }()

    var isRunning: Bool { timer != nil }

    /// Start or renew the lease.
    func start(url: URL, maxWidth: Int, fps: Double, ttl: TimeInterval) {
        self.url = url
        self.maxWidth = maxWidth
        until = ProcessInfo.processInfo.systemUptime + ttl
        let newInterval = 1 / fps
        if timer == nil || abs(newInterval - interval) > 0.001 {
            interval = newInterval
            timer?.invalidate()
            let t = Timer(timeInterval: interval, repeats: true) { [weak self] _ in self?.tick() }
            t.tolerance = interval * 0.1
            RunLoop.main.add(t, forMode: .common)
            timer = t
            tick()
        }
    }

    func stop() {
        timer?.invalidate()
        timer = nil
        until = 0
    }

    private func tick() {
        guard ProcessInfo.processInfo.systemUptime < until else { return stop() }
        guard !inFlight, let url, let capture else { return } // busy: drop this frame
        inFlight = true
        capture(maxWidth) { [weak self] data in
            guard let self else { return }
            guard let data, self.timer != nil else {
                self.inFlight = false
                return
            }
            var request = URLRequest(url: url)
            request.httpMethod = "PUT"
            request.setValue("image/jpeg", forHTTPHeaderField: "Content-Type")
            self.session.uploadTask(with: request, from: data) { [weak self] _, response, error in
                let status = (response as? HTTPURLResponse)?.statusCode
                DispatchQueue.main.async {
                    self?.inFlight = false
                    if let error {
                        NSLog("Spielberg preview upload failed: %@", error.localizedDescription)
                    } else if status != 204 {
                        NSLog("Spielberg preview upload: HTTP %d", status ?? 0)
                    }
                }
            }.resume()
        }
    }
}
