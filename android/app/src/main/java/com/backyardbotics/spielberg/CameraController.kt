@file:Suppress("DEPRECATION") // android.hardware.Camera: see the class comment

package com.backyardbotics.spielberg

import android.app.Activity
import android.graphics.SurfaceTexture
import android.hardware.Camera
import android.media.CamcorderProfile
import android.media.MediaRecorder
import android.os.Build
import android.os.SystemClock
import android.view.Surface
import android.view.TextureView
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Job
import kotlinx.coroutines.MainScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import kotlin.math.abs
import kotlin.math.pow

/** A protocol error a command handler can throw: becomes `error {code, message}` on the wire. */
class NodeError(val code: String, message: String) : Exception(message)

/**
 * The back camera through the old android.hardware.Camera API + MediaRecorder, on purpose:
 * the Realme 2 and Galaxy J6 are camera2 LEGACY (a HAL1 shim), where CameraX caps video at the
 * screen size (720 px tall) while a preview runs. HAL1 itself records 1920x1080 next to a
 * 1280x720 preview, exactly as the stock camera app does.
 *
 * Snapshots and monitor previews are the TextureView's bitmap, so they never touch the recording.
 * Every method must be called on the main thread.
 */
class CameraController(private val activity: Activity, private val view: TextureView) {
    private companion object { const val CAMERA_ID = 0; const val PREVIEW_W = 1280; const val PREVIEW_H = 720 }

    private var camera: Camera? = null
    private var recorder: MediaRecorder? = null
    private var profile: Int = CamcorderProfile.QUALITY_1080P
    private var zoomJob: Job? = null
    private var previewSurface: Surface? = null
    private val scope = MainScope()

    val isRecording get() = recorder != null

    /** quality -> (width, height) this phone records, best first. */
    private val formats: List<Triple<Int, Int, Int>> by lazy {
        listOf(CamcorderProfile.QUALITY_1080P, CamcorderProfile.QUALITY_720P, CamcorderProfile.QUALITY_480P)
            .filter { CamcorderProfile.hasProfile(CAMERA_ID, it) }
            .map { val p = CamcorderProfile.get(CAMERA_ID, it); Triple(it, p.videoFrameWidth, p.videoFrameHeight) }
    }

    suspend fun start() {
        val texture = CompletableDeferred<SurfaceTexture>()
        if (view.isAvailable) texture.complete(view.surfaceTexture!!) else view.surfaceTextureListener =
            object : TextureView.SurfaceTextureListener {
                override fun onSurfaceTextureAvailable(st: SurfaceTexture, w: Int, h: Int) { texture.complete(st) }
                override fun onSurfaceTextureSizeChanged(st: SurfaceTexture, w: Int, h: Int) {}
                override fun onSurfaceTextureDestroyed(st: SurfaceTexture) = true
                override fun onSurfaceTextureUpdated(st: SurfaceTexture) {}
            }
        val st = texture.await()
        val cam = Camera.open(CAMERA_ID)
        camera = cam
        cam.setDisplayOrientation(rotation())
        cam.parameters = cam.parameters.apply {
            setPreviewSize(PREVIEW_W, PREVIEW_H)
            setRecordingHint(true)
            if ("continuous-video" in supportedFocusModes) focusMode = "continuous-video"
        }
        previewSurface = Surface(st)
        cam.setPreviewTexture(st)
        cam.startPreview()
        cam.parameters.flatten().split(";").filter { Regex("video|preview|format|hint|hfr|hdr").containsMatchIn(it) }
            .forEach { android.util.Log.i("SpielbergCam", it) }
        profile = formats.firstOrNull()?.first ?: CamcorderProfile.QUALITY_HIGH
    }

    /** Degrees to rotate the back camera's output for the current display rotation. */
    private fun rotation(): Int {
        val info = Camera.CameraInfo().also { Camera.getCameraInfo(CAMERA_ID, it) }
        val degrees = when (activity.windowManager.defaultDisplay.rotation) {
            Surface.ROTATION_90 -> 90; Surface.ROTATION_180 -> 180; Surface.ROTATION_270 -> 270; else -> 0
        }
        return (info.orientation - degrees + 360) % 360
    }

    // --- capabilities ------------------------------------------------------------------------

    private val params get() = camera!!.parameters

    fun supportedLocks(): List<String> = buildList {
        if (params.isAutoExposureLockSupported) add("exposure")
        if (params.isAutoWhiteBalanceLockSupported) add("white_balance")
    }

    private fun zoomRatios(): List<Double> =
        if (params.isZoomSupported) params.zoomRatios.map { it / 100.0 } else listOf(1.0)

    fun capabilities(): JSONObject = JSONObject()
        .put("model", "${Build.MANUFACTURER} ${Build.MODEL}".trim())
        .put("lenses", JSONArray().put(JSONObject().put("id", "back").put("kind", "wide").put("zoom_factor", 1)))
        .put("zoom", JSONObject().put("min", zoomRatios().first()).put("max", zoomRatios().last()).put("stops", JSONArray().put(1)))
        .put("formats", JSONArray().apply {
            formats.forEach { (_, w, h) ->
                put(JSONObject().put("width", w).put("height", h).put("fps", JSONArray().put(30)).put("codecs", JSONArray().put("h264")))
            }
        })
        .put("locks", JSONArray(supportedLocks()))
        .put("audio_inputs", JSONArray().put(JSONObject().put("id", "builtin_mic").put("name", "Built-in microphone")))
        .put("device_clock", "elapsed_realtime_nanos")
        .put("timestamp_source", "UNKNOWN")

    // --- camera.configure --------------------------------------------------------------------

    /** Applies a camera.configure; returns the `applied` object. Throws NodeError. */
    fun configure(msg: JSONObject): JSONObject {
        val applied = JSONObject()
        if (msg.has("width")) {
            if (isRecording) throw NodeError("INVALID_STATE", "cannot change the format while recording")
            val w = msg.getInt("width"); val h = msg.getInt("height")
            val match = formats.firstOrNull { it.second == w && it.third == h }
            if (match == null || msg.getString("codec") != "h264" || msg.getDouble("fps") != 30.0)
                throw NodeError("UNSUPPORTED", "format ${w}x$h ${msg.get("fps")} fps ${msg.getString("codec")} is not in the capability report")
            profile = match.first
            applied.put("width", w).put("height", h).put("fps", 30).put("codec", "h264")
        }
        if (msg.has("zoom")) {
            val ratios = zoomRatios()
            val target = msg.getDouble("zoom").coerceIn(ratios.first(), ratios.last())
            val index = ratios.indices.minBy { abs(ratios[it] - target) }
            rampZoom(index, msg.optDouble("zoom_duration_s", 1.0))
            applied.put("zoom", ratios[index])
        }
        if (msg.has("locks")) {
            val req = msg.getJSONObject("locks"); val ok = supportedLocks(); val out = JSONObject()
            val p = params
            for (k in req.keys()) {
                if (k !in ok) throw NodeError("UNSUPPORTED", "$k lock is not supported on this phone")
                val on = req.getBoolean(k)
                if (k == "exposure") p.autoExposureLock = on else p.autoWhiteBalanceLock = on
                out.put(k, on)
            }
            camera!!.parameters = p
            applied.put("locks", out)
        }
        return applied
    }

    private fun rampZoom(target: Int, durationS: Double) {
        zoomJob?.cancel()
        if (!params.isZoomSupported) return
        val from = params.zoom
        fun set(i: Int) { camera?.let { c -> c.parameters = c.parameters.apply { zoom = i } } }
        if (durationS <= 0.0 || from == target) { set(target); return }
        // zoomRatios are roughly geometric, so stepping the index evenly looks even on screen.
        zoomJob = scope.launch {
            val steps = abs(target - from)
            val stepMs = (durationS * 1000 / steps).toLong().coerceAtLeast(15)
            for (s in 1..steps) { set(from + (target - from).sign() * s); delay(stepMs) }
        }
    }

    private fun Int.sign() = if (this < 0) -1 else 1

    // --- recording ---------------------------------------------------------------------------

    /** Starts recording into [file]; returns the device ns of the start. Throws NodeError. */
    suspend fun startRecording(file: File): Long {
        if (isRecording) throw NodeError("INVALID_STATE", "already recording")
        val cam = camera ?: throw NodeError("INVALID_STATE", "camera not ready")
        file.parentFile?.mkdirs()
        zoomJob?.cancel()
        val r = MediaRecorder()
        try {
            cam.unlock()
            r.setCamera(cam)
            r.setAudioSource(MediaRecorder.AudioSource.CAMCORDER)
            r.setVideoSource(MediaRecorder.VideoSource.CAMERA)
            r.setProfile(CamcorderProfile.get(CAMERA_ID, profile))
            r.setOrientationHint(rotation())
            r.setOutputFile(file.absolutePath)
            previewSurface?.let { r.setPreviewDisplay(it) } // HAL1 Qualcomm needs the preview surface here
            r.prepare()
            r.start()
        } catch (e: Exception) {
            r.release(); runCatching { cam.lock() }
            throw NodeError("INVALID_STATE", "recording did not start: ${e.message}")
        }
        recorder = r
        return SystemClock.elapsedRealtimeNanos()
    }

    /** Stops the recording (the file is closed on return). Returns (end device ns, error: 0 = ok). */
    suspend fun stopRecording(): Pair<Long, Int> {
        val r = recorder ?: return SystemClock.elapsedRealtimeNanos() to 0
        val end = SystemClock.elapsedRealtimeNanos()
        val err = try { r.stop(); 0 } catch (e: RuntimeException) { 1 } // stop() throws if no frame was written
        r.release()
        recorder = null
        camera?.let { runCatching { it.lock() } }
        return end to err
    }

    // --- frames ------------------------------------------------------------------------------

    /** The current frame as a 16:9 JPEG [maxWidth] wide, or null if there is no frame yet. */
    fun jpeg(maxWidth: Int, quality: Double, maxBytes: Int): ByteArray? {
        if (camera == null || !view.isAvailable) return null
        val w = maxWidth.coerceAtMost(PREVIEW_W)
        val bmp = view.getBitmap(w, w * PREVIEW_H / PREVIEW_W) ?: return null
        var q = (quality * 100).toInt().coerceIn(10, 95)
        while (true) {
            val out = ByteArrayOutputStream()
            bmp.compress(android.graphics.Bitmap.CompressFormat.JPEG, q, out)
            if (out.size() <= maxBytes || q <= 20) return out.toByteArray()
            q -= 15
        }
    }

    fun release() {
        recorder?.let { runCatching { it.stop() }; it.release() }; recorder = null
        camera?.let { it.stopPreview(); it.release() }; camera = null
    }
}
