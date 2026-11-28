import CryptoKit
import Foundation

/// Uploads finished clips to the hub after a session (Story 1.7, `collect.request`).
///
/// For each requested file in `Documents/<session_id>/<filename>`: SHA-256 in one streaming pass
/// (CryptoKit, 4 MiB blocks), then `HEAD /sessions/{session_id}/files/{filename}` for the hub's
/// committed bytes and `PUT` 8 MiB chunks with `Content-Range` from there (protocol/http.md). A
/// 409 re-HEADs and continues from the hub's count. After the last chunk it reports
/// `file.complete {bytes, sha256}`; a file missing on the phone or an upload that keeps failing
/// gives `file.failed`. Files are never deleted.
///
/// Uploads run one file at a time on a background queue, only while the app is in the foreground
/// and the camera is not recording: `setPaused` stops after the current chunk (or hash block) and
/// resumes from there. A repeated request for a file already queued is ignored.
///
/// Threading: the work runs on `queue` (blocking calls, semaphores); `lock` guards the job list,
/// pause reasons, base URL and progress. Callbacks are delivered on main.
final class Uploader: @unchecked Sendable {
    enum PauseReason: Hashable {
        case recording
        case background
    }

    /// `file.complete` / `file.failed` event bodies (without v / id), on main.
    var onEvent: (([String: Any]) -> Void)?
    /// Status line, e.g. "⬆ 2/3 files 45%", or nil when idle; on main.
    var onStatus: ((String?) -> Void)?
    /// True while there is work queued or running (keeps the screen awake); on main.
    var onActive: ((Bool) -> Void)?

    private struct Job: Equatable {
        let sessionID: String
        let filename: String
    }

    private static let chunkSize = 8 * 1024 * 1024
    private static let hashBlock = 4 * 1024 * 1024
    private static let maxFailures = 8

    private let queue = DispatchQueue(label: "com.backyardbotics.spielberg.uploads", qos: .utility)
    private let lock = NSLock()
    private var jobs: [Job] = []
    private var current: Job?
    private var running = false
    private var pauseReasons: Set<PauseReason> = []
    private var baseURL: String?
    /// Files finished (complete or failed) and total in the current batch, for the status line.
    private var batchDone = 0
    private var batchTotal = 0
    private var fraction: Double = 0
    private var phase = ""
    /// SHA-256 per "<session>/<file>|<size>|<mtime>", so a finished file isn't re-hashed.
    private var digests: [String: String] = [:]

    private let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 60
        config.httpMaximumConnectionsPerHost = 1
        return URLSession(configuration: config)
    }()

    // MARK: Control (any queue)

    /// `http://<host>:<port>` of the hub link (the same host and port as the WebSocket); nil
    /// while the link is down (uploads wait for it, without counting failures).
    func setBase(_ base: String?) {
        lock.lock()
        baseURL = base
        lock.unlock()
    }

    func setPaused(_ paused: Bool, reason: PauseReason) {
        lock.lock()
        if paused { pauseReasons.insert(reason) } else { pauseReasons.remove(reason) }
        lock.unlock()
        publishStatus()
    }

    /// Queue these files of a session; already queued or running ones are skipped.
    func enqueue(sessionID: String, filenames: [String]) {
        lock.lock()
        var added = 0
        for name in filenames {
            let job = Job(sessionID: sessionID, filename: name)
            if job != current, !jobs.contains(job) {
                jobs.append(job)
                added += 1
            }
        }
        batchTotal += added
        let start = !running && !jobs.isEmpty
        if start { running = true }
        lock.unlock()
        publishStatus()
        guard start else { return }
        DispatchQueue.main.async { self.onActive?(true) }
        queue.async { self.drain() }
    }

    // MARK: Work (upload queue)

    private func drain() {
        while let job = nextJob() {
            process(job)
            lock.lock()
            current = nil
            batchDone += 1
            fraction = 0
            lock.unlock()
            publishStatus()
        }
        publishStatus()
        DispatchQueue.main.async { self.onActive?(false) }
    }

    /// The next job, or nil, clearing `running` and the batch under the same lock as the
    /// empty check (so an `enqueue` racing with the end of the loop starts a new drain).
    private func nextJob() -> Job? {
        lock.lock()
        defer { lock.unlock() }
        guard !jobs.isEmpty else {
            running = false
            batchDone = 0
            batchTotal = 0
            return nil
        }
        current = jobs.removeFirst()
        return current
    }

    private func process(_ job: Job) {
        guard !job.filename.contains("/") else { return failed(job, "bad file name") }
        let documents = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
        let file = documents.appendingPathComponent(job.sessionID, isDirectory: true)
            .appendingPathComponent(job.filename)
        var failures = 0
        var restarts = 0
        while true {
            // A clip still being recorded: wait for the stop before looking at its size.
            waitWhilePaused()
            guard let (size, mtime) = Self.stat(file) else { return failed(job, "missing on the phone") }
            let url = waitForURL(job)
            var committed: Int64
            switch head(url) {
            case let .success(value):
                committed = value
            case .notFound:
                return failed(job, "the hub does not expect this file (404)")
            case let answer:
                if !backoff(&failures) { return failed(job, "upload gave up: \(answer.message)") }
                continue
            }
            let key = "\(job.sessionID)/\(job.filename)|\(size)|\(mtime)"
            if committed == size, let digest = cachedDigest(key) {
                setFraction(1)
                return complete(job, size: size, digest: digest) // all on the hub already: no re-hash
            }
            guard let handle = try? FileHandle(forReadingFrom: file) else { return failed(job, "missing on the phone") }
            defer { try? handle.close() }
            setPhase("hashing")
            let hashed = hash(handle, size: size)
            setPhase("")
            guard let digest = hashed else { return failed(job, "could not read the file") }
            guard let again = Self.stat(file), again == (size, mtime) else {
                // The file changed while hashing (still being written): start over.
                restarts += 1
                if restarts > 5 { return failed(job, "the file keeps changing") }
                continue
            }
            cacheDigest(key, digest)

            while committed < size {
                waitWhilePaused()
                setFraction(size > 0 ? Double(committed) / Double(size) : 1)
                let length = Int(min(Int64(Self.chunkSize), size - committed))
                guard let chunk = read(handle, at: committed, count: length) else {
                    return failed(job, "could not read the file")
                }
                var answer = put(waitForURL(job), chunk, start: committed, total: size)
                if case .conflict = answer {
                    // Re-HEAD and continue from the hub's count (with backoff: a 409 loop is a failure).
                    answer = head(waitForURL(job))
                    if !backoff(&failures) { return failed(job, "upload gave up: repeated 409") }
                }
                switch answer {
                case let .success(value):
                    if value > committed { failures = 0 }
                    committed = value
                case .notFound:
                    return failed(job, "the hub does not expect this file (404)")
                case .conflict, .error:
                    if !backoff(&failures) { return failed(job, "upload gave up: \(answer.message)") }
                }
            }
            setFraction(1)
            return complete(job, size: size, digest: digest)
        }
    }

    private func complete(_ job: Job, size: Int64, digest: String) {
        emit(["type": "file.complete", "session_id": job.sessionID, "filename": job.filename,
              "bytes": NSNumber(value: size), "sha256": digest])
    }

    /// (size, modification time) of a file, or nil if it is missing.
    private static func stat(_ file: URL) -> (Int64, TimeInterval)? {
        guard let attributes = try? FileManager.default.attributesOfItem(atPath: file.path),
              let size = (attributes[.size] as? NSNumber)?.int64Value else { return nil }
        let mtime = (attributes[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
        return (size, mtime)
    }

    private func cachedDigest(_ key: String) -> String? {
        lock.lock()
        defer { lock.unlock() }
        return digests[key]
    }

    private func cacheDigest(_ key: String, _ digest: String) {
        lock.lock()
        digests[key] = digest
        lock.unlock()
    }

    private func hash(_ handle: FileHandle, size: Int64) -> String? {
        var hasher = SHA256()
        var offset: Int64 = 0
        do {
            try handle.seek(toOffset: 0)
            while offset < size {
                waitWhilePaused() // reading GBs while recording could disturb the clip
                guard let block = try handle.read(upToCount: Self.hashBlock), !block.isEmpty else { break }
                hasher.update(data: block)
                offset += Int64(block.count)
            }
        } catch {
            return nil
        }
        guard offset == size else { return nil }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }

    private func read(_ handle: FileHandle, at offset: Int64, count: Int) -> Data? {
        do {
            try handle.seek(toOffset: UInt64(offset))
            let data = try handle.read(upToCount: count)
            return data?.count == count ? data : nil
        } catch {
            return nil
        }
    }

    // MARK: HTTP (blocking, upload queue only)

    private enum Answer {
        case success(Int64)
        case conflict
        case notFound
        case error(String)

        var message: String {
            if case let .error(text) = self { return text }
            return "\(self)"
        }
    }

    /// The upload URL; waits while there is no hub address (link down), like a pause.
    private func waitForURL(_ job: Job) -> URL {
        var announced = false
        while true {
            if let url = fileURL(job) {
                if announced { setPhase("") }
                return url
            }
            if !announced { setPhase("waiting for hub"); announced = true }
            Thread.sleep(forTimeInterval: 0.5)
        }
    }

    private func fileURL(_ job: Job) -> URL? {
        lock.lock()
        let base = baseURL
        lock.unlock()
        guard let base else { return nil }
        return URL(string: "\(base)/sessions/\(job.sessionID)/files/\(job.filename)")
    }

    private func head(_ url: URL) -> Answer {
        var request = URLRequest(url: url)
        request.httpMethod = "HEAD"
        let (response, error) = send(request, body: nil)
        if let error { return .error(error) }
        switch response?.statusCode {
        case 200:
            guard let value = Self.committed(response) else { return .error("HEAD without X-Committed-Bytes") }
            return .success(value)
        case 404: return .notFound
        case let code: return .error("HEAD: HTTP \(code ?? 0)")
        }
    }

    private func put(_ url: URL, _ chunk: Data, start: Int64, total: Int64) -> Answer {
        var request = URLRequest(url: url)
        request.httpMethod = "PUT"
        let end = start + Int64(chunk.count) - 1
        request.setValue("bytes \(start)-\(end)/\(total)", forHTTPHeaderField: "Content-Range")
        request.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
        let (response, error) = send(request, body: chunk)
        if let error { return .error(error) }
        switch response?.statusCode {
        case 204: return .success(Self.committed(response) ?? end + 1)
        case 409: return .conflict
        case 404: return .notFound
        case let code: return .error("PUT: HTTP \(code ?? 0)")
        }
    }

    private func send(_ request: URLRequest, body: Data?) -> (HTTPURLResponse?, String?) {
        final class Box: @unchecked Sendable {
            var response: HTTPURLResponse?
            var error: String?
        }
        let done = DispatchSemaphore(value: 0)
        let box = Box()
        let handler: @Sendable (Data?, URLResponse?, Error?) -> Void = { _, response, error in
            box.response = response as? HTTPURLResponse
            box.error = error?.localizedDescription
            done.signal()
        }
        let task = body.map { session.uploadTask(with: request, from: $0, completionHandler: handler) }
            ?? session.dataTask(with: request, completionHandler: handler)
        task.resume()
        done.wait()
        return (box.response, box.error)
    }

    private static func committed(_ response: HTTPURLResponse?) -> Int64? {
        (response?.value(forHTTPHeaderField: "X-Committed-Bytes")).flatMap { Int64($0) }
    }

    // MARK: Helpers

    /// Sleeps 1, 2, 4 … (max 10) s after a failure; false once it has failed too often.
    private func backoff(_ failures: inout Int) -> Bool {
        failures += 1
        guard failures < Self.maxFailures else { return false }
        Thread.sleep(forTimeInterval: min(pow(2, Double(failures - 1)), 10))
        return true
    }

    private func waitWhilePaused() {
        var announced = false
        while true {
            lock.lock()
            let paused = !pauseReasons.isEmpty
            lock.unlock()
            if !paused { return }
            if !announced { publishStatus(); announced = true }
            Thread.sleep(forTimeInterval: 0.2)
        }
    }

    private func failed(_ job: Job, _ reason: String) {
        NSLog("Spielberg upload %@ failed: %@", job.filename, reason)
        emit(["type": "file.failed", "session_id": job.sessionID, "filename": job.filename,
              "reason": String(reason.prefix(500))])
    }

    private func emit(_ body: [String: Any]) {
        DispatchQueue.main.async { self.onEvent?(body) }
    }

    private func setPhase(_ value: String) {
        lock.lock()
        phase = value
        lock.unlock()
        publishStatus()
    }

    private func setFraction(_ value: Double) {
        lock.lock()
        let changed = Int(value * 100) != Int(fraction * 100)
        fraction = value
        lock.unlock()
        if changed { publishStatus() }
    }

    private func publishStatus() {
        lock.lock()
        let text: String?
        if batchTotal == 0 {
            text = nil
        } else {
            var line = "⬆ \(min(batchDone + 1, batchTotal))/\(batchTotal) files \(Int(fraction * 100))%"
            if !phase.isEmpty { line += " · \(phase)" }
            if !pauseReasons.isEmpty { line += " · paused" }
            text = line
        }
        lock.unlock()
        DispatchQueue.main.async { self.onStatus?(text) }
    }
}
