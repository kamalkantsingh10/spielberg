package com.backyardbotics.spielberg

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.SystemClock
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.RandomAccessFile
import java.security.MessageDigest
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * The node side of protocol/ (v1.2): one WebSocket to the hub, commands answered with
 * `reply`/`error`, binaries over HTTP (protocol/http.md).
 *
 * Hub address: 127.0.0.1:8765 first (a USB-tethered phone, via `adb reverse tcp:8765 tcp:8765`,
 * which the hub sets up), then whatever mDNS `_spielberg._tcp` finds on Wi-Fi.
 */
class HubClient(private val ctx: Context, private val camera: CameraController, private val onStatus: (String) -> Unit) {
    companion object {
        const val V = "1.2"
        const val APP_VERSION = "0.1.0"
        private const val TAG = "SpielbergHub"
        private const val PORT = 8765
        private const val CHUNK = 8 * 1024 * 1024
    }

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private val http = OkHttpClient.Builder().pingInterval(5, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS).build()
    private val ids = AtomicInteger(0)
    private var ws: WebSocket? = null
    private var hubHost: String? = null
    private var handshaken = false
    val online get() = handshaken
    /** elapsedRealtime of the last moment the hub link was up (0 = never). */
    var lastOnlineMs = 0L; private set
    private var nsdHost: String? = null
    private val nodeId = Identity.nodeId(ctx)
    var label = Identity.label(ctx); private set

    /** Node events sent while offline, with the elapsedRealtime when they happened (AD-13). */
    private val outbox = ArrayDeque<Pair<JSONObject, Long>>()

    // What is recording now, for hello.recording_state and part.ended.
    private var current: JSONObject? = null // {session_id, segment_index, part, filename}
    var sessionText = "no session"; private set

    private var previewUntil = 0L
    private var previewJob: Job? = null
    private var uploadJob: Job? = null
    private val uploadQueue = ArrayDeque<Pair<String, String>>() // (session_id, filename)

    fun start() {
        discover()
        scope.launch {
            while (isActive) {
                if (ws == null) connect()
                delay(3000)
            }
        }
    }

    fun relabel(value: String): String? {
        Identity.setLabel(ctx, value)?.let { return it }
        label = Identity.label(ctx)
        ws?.close(1000, "relabel")
        return null
    }

    private fun status(text: String) = scope.launch { onStatus(text) }

    // --- connection --------------------------------------------------------------------------

    private fun connect() {
        val host = if (hubHost == null || hubHost == "127.0.0.1") {
            // Alternate: loopback (USB) on even attempts, mDNS host on odd ones once known.
            if (nsdHost != null && ids.get() % 2 == 1) nsdHost!! else "127.0.0.1"
        } else hubHost!!
        ids.incrementAndGet()
        handshaken = false
        val req = Request.Builder().url("ws://$host:$PORT/node").build()
        ws = http.newWebSocket(req, Listener(host))
    }

    private inner class Listener(val host: String) : WebSocketListener() {
        override fun onOpen(webSocket: WebSocket, response: Response) {
            scope.launch {
                hubHost = host
                val rs = JSONObject().put("recording", camera.isRecording)
                current?.let { rs.put("session_id", it["session_id"]).put("segment_index", it["segment_index"]).put("part", it["part"]) }
                send(msg("hello").put("node_id", nodeId).put("label", label)
                    .put("app_version", APP_VERSION).put("recording_state", rs))
                status("handshake with $host")
            }
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            scope.launch { if (webSocket === ws) onFrame(JSONObject(text)) }
        }

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
            scope.launch { if (webSocket === ws) dropped("offline (${t.javaClass.simpleName})") }
        }

        override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
            scope.launch { if (webSocket === ws) dropped("closed: $reason") }
        }
    }

    private fun dropped(why: String) {
        if (handshaken) lastOnlineMs = SystemClock.elapsedRealtime()
        ws = null
        handshaken = false
        if (hubHost == "127.0.0.1") hubHost = null // try mDNS too next time
        previewUntil = 0
        status(why)
    }

    private fun msg(type: String) = JSONObject().put("v", V).put("type", type).put("id", "a${ids.incrementAndGet()}")

    private fun send(o: JSONObject) {
        Log.d(TAG, "→ $o")
        ws?.send(o.toString())
    }

    /** A node event: sent now, or queued with its time while offline and sent with age_ms later. */
    private fun event(o: JSONObject) {
        if (handshaken) send(o) else outbox.addLast(o to SystemClock.elapsedRealtime())
    }

    private fun flushOutbox() {
        while (outbox.isNotEmpty()) {
            val (o, at) = outbox.removeFirst()
            send(o.put("age_ms", SystemClock.elapsedRealtime() - at))
        }
    }

    // --- frames ------------------------------------------------------------------------------

    private suspend fun onFrame(m: JSONObject) {
        lastOnlineMs = SystemClock.elapsedRealtime()
        Log.d(TAG, "← $m")
        val id = m.optString("id")
        when (m.getString("type")) {
            "hello.ack" -> {
                send(msg("capabilities.report").also { r -> camera.capabilities().let { c -> c.keys().forEach { r.put(it, c[it]) } } })
                handshaken = true
                flushOutbox()
                if (uploadQueue.isNotEmpty()) runUploads()
                status("connected as $label")
            }
            "error" -> status("hub error: ${m.optJSONObject("error")?.optString("message")}")
            else -> try {
                handle(m)?.let { send(it) }
            } catch (e: NodeError) {
                send(JSONObject().put("v", V).put("type", "error").put("id", id)
                    .put("error", JSONObject().put("code", e.code).put("message", e.message ?: e.code)))
            } catch (e: Exception) {
                Log.e(TAG, "command failed", e)
                send(JSONObject().put("v", V).put("type", "error").put("id", id)
                    .put("error", JSONObject().put("code", "INVALID_STATE").put("message", "${e.javaClass.simpleName}: ${e.message}")))
            }
        }
    }

    private fun ok(id: String, applied: JSONObject? = null) =
        JSONObject().put("v", V).put("type", "reply").put("id", id).put("ok", true).also { if (applied != null) it.put("applied", applied) }

    /** Handles one command; returns the reply to send (events go out before it). */
    private suspend fun handle(m: JSONObject): JSONObject? {
        val id = m.getString("id")
        return when (m.getString("type")) {
            "camera.configure" -> ok(id, camera.configure(m))
            "record.start" -> recordStart(m, id)
            "record.stop" -> recordStop(id)
            "snapshot.request" -> snapshot(m, id)
            "preview.start" -> previewStart(m, id)
            "preview.stop" -> { previewUntil = 0; previewJob?.cancel(); ok(id) }
            "session.status" -> {
                sessionText = "${m.optString("state")}${if (m.optBoolean("user_hold")) " (hold)" else ""}"
                status("connected as $label"); ok(id)
            }
            "collect.request" -> collect(m, id)
            else -> throw NodeError("UNSUPPORTED", "unknown command ${m.getString("type")}")
        }
    }

    // --- recording ---------------------------------------------------------------------------

    private fun clipFile(sessionId: String, filename: String) =
        File(ctx.getExternalFilesDir(null), "$sessionId/$filename")

    private suspend fun recordStart(m: JSONObject, id: String): JSONObject {
        val sid = m.getString("session_id"); val seg = m.getInt("segment_index"); val name = m.getString("filename")
        val startNs = camera.startRecording(clipFile(sid, name))
        current = JSONObject().put("session_id", sid).put("segment_index", seg).put("part", 1).put("filename", name)
        event(msg("part.started").put("session_id", sid).put("segment_index", seg).put("part", 1)
            .put("filename", name).put("start_device_ns", startNs))
        status("REC $name")
        return ok(id)
    }

    private suspend fun recordStop(id: String): JSONObject {
        val cur = current ?: return ok(id)
        val (endNs, err) = camera.stopRecording()
        val file = clipFile(cur.getString("session_id"), cur.getString("filename"))
        current = null
        if (err != 0) Log.w(TAG, "recording finalized with error $err")
        event(msg("part.ended").put("session_id", cur["session_id"]).put("segment_index", cur["segment_index"])
            .put("part", cur["part"]).put("filename", cur["filename"]).put("bytes", file.length()).put("end_device_ns", endNs))
        status("connected as $label")
        if (uploadQueue.isNotEmpty()) runUploads()
        return ok(id)
    }

    // --- snapshots and previews --------------------------------------------------------------

    private fun hubUrl(path: String) = "http://${hubHost ?: "127.0.0.1"}:$PORT$path"

    private suspend fun put(path: String, body: ByteArray, type: String, headers: Map<String, String> = emptyMap()): Response =
        withContext(Dispatchers.IO) {
            val b = Request.Builder().url(hubUrl(path)).put(body.toRequestBody(type.toMediaType()))
            headers.forEach { (k, v) -> b.header(k, v) }
            http.newCall(b.build()).execute()
        }

    private fun snapshot(m: JSONObject, id: String): JSONObject {
        val jpeg = camera.jpeg(m.optInt("max_width", 640), m.optDouble("quality", 0.7), 2_000_000)
            ?: throw NodeError("INVALID_STATE", "camera not ready")
        scope.launch {
            runCatching { put("/snapshots/${m.getString("request_id")}", jpeg, "image/jpeg").close() }
                .onFailure { Log.w(TAG, "snapshot upload failed", it) }
        }
        return ok(id)
    }

    private fun previewStart(m: JSONObject, id: String): JSONObject {
        val maxWidth = m.getInt("max_width"); val fps = m.getDouble("fps")
        previewUntil = SystemClock.elapsedRealtime() + (m.getDouble("ttl_s") * 1000).toLong()
        if (previewJob?.isActive != true) previewJob = scope.launch {
            val period = (1000 / fps).toLong().coerceAtLeast(100)
            while (isActive && SystemClock.elapsedRealtime() < previewUntil && handshaken) {
                val jpeg = camera.jpeg(maxWidth, 0.6, 300_000)
                if (jpeg != null) runCatching { put("/preview/$nodeId", jpeg, "image/jpeg").close() }
                delay(period)
            }
        }
        return ok(id)
    }

    // --- collection --------------------------------------------------------------------------

    private fun collect(m: JSONObject, id: String): JSONObject {
        val sid = m.getString("session_id")
        val files: JSONArray = m.getJSONArray("files")
        for (i in 0 until files.length()) {
            val f = files.getJSONObject(i).getString("filename")
            if (uploadQueue.none { it == sid to f }) uploadQueue.addLast(sid to f)
        }
        runUploads()
        return ok(id)
    }

    private fun runUploads() {
        if (uploadJob?.isActive == true) return
        uploadJob = scope.launch {
            while (uploadQueue.isNotEmpty() && handshaken) {
                if (camera.isRecording) return@launch // resumes after record.stop
                val (sid, name) = uploadQueue.first()
                val file = clipFile(sid, name)
                if (!file.exists()) {
                    event(msg("file.failed").put("session_id", sid).put("filename", name).put("reason", "missing on the phone"))
                    uploadQueue.removeFirst(); continue
                }
                val done = runCatching { upload(sid, name, file) }.getOrElse { Log.w(TAG, "upload $name", it); false }
                if (!done) { delay(3000); continue } // retried while connected
                event(msg("file.complete").put("session_id", sid).put("filename", name)
                    .put("bytes", file.length()).put("sha256", withContext(Dispatchers.IO) { sha256(file) }))
                uploadQueue.removeFirst()
                status("uploaded $name")
            }
        }
    }

    /** Uploads [file] in chunks from the hub's committed offset. True when all bytes are committed. */
    private suspend fun upload(sid: String, name: String, file: File): Boolean {
        val path = "/sessions/$sid/files/$name"
        val total = file.length()
        var committed = withContext(Dispatchers.IO) {
            http.newCall(Request.Builder().url(hubUrl(path)).head().build()).execute().use {
                if (it.code == 404) throw IllegalStateException("hub does not know $name")
                it.header("X-Committed-Bytes")?.toLong() ?: 0L
            }
        }
        RandomAccessFile(file, "r").use { raf ->
            while (committed < total) {
                if (camera.isRecording) return false
                val len = minOf(CHUNK.toLong(), total - committed).toInt()
                val buf = ByteArray(len)
                withContext(Dispatchers.IO) { raf.seek(committed); raf.readFully(buf) }
                status("uploading $name ${committed * 100 / total}%")
                put(path, buf, "application/octet-stream",
                    mapOf("Content-Range" to "bytes $committed-${committed + len - 1}/$total")).use { r ->
                    committed = r.header("X-Committed-Bytes")?.toLong() ?: if (r.code == 204) committed + len else committed
                    if (r.code != 204 && r.code != 409) return false
                }
            }
        }
        return true
    }

    private fun sha256(file: File): String {
        val md = MessageDigest.getInstance("SHA-256")
        file.inputStream().use { s ->
            val buf = ByteArray(1 shl 20)
            while (true) { val n = s.read(buf); if (n < 0) break; md.update(buf, 0, n) }
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    // --- mDNS (Wi-Fi phones) -----------------------------------------------------------------

    private fun discover() {
        val nsd = ctx.getSystemService(Context.NSD_SERVICE) as NsdManager
        nsd.discoverServices("_spielberg._tcp", NsdManager.PROTOCOL_DNS_SD, object : NsdManager.DiscoveryListener {
            override fun onServiceFound(info: NsdServiceInfo) {
                @Suppress("DEPRECATION")
                nsd.resolveService(info, object : NsdManager.ResolveListener {
                    override fun onServiceResolved(s: NsdServiceInfo) {
                        @Suppress("DEPRECATION")
                        s.host?.hostAddress?.let { nsdHost = it; Log.i(TAG, "hub via mDNS at $it") }
                    }
                    override fun onResolveFailed(s: NsdServiceInfo, code: Int) {}
                })
            }
            override fun onServiceLost(info: NsdServiceInfo) {}
            override fun onDiscoveryStarted(type: String) {}
            override fun onDiscoveryStopped(type: String) {}
            override fun onStartDiscoveryFailed(type: String, code: Int) { Log.w(TAG, "mDNS failed $code") }
            override fun onStopDiscoveryFailed(type: String, code: Int) {}
        })
    }
}
