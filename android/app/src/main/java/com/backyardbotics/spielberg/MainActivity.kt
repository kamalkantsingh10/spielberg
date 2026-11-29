package com.backyardbotics.spielberg

import android.Manifest
import android.content.pm.PackageManager
import android.graphics.Color
import android.os.Bundle
import android.view.Gravity
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.result.contract.ActivityResultContracts
import android.view.TextureView
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.launch

/**
 * One full-screen camera preview with a status line. Everything else is driven by the hub.
 * Set the label from the PC: adb shell am start -n com.backyardbotics.spielberg/.MainActivity --es label realme
 */
class MainActivity : ComponentActivity() {
    private lateinit var statusView: TextView
    private var hub: HubClient? = null

    private val permissions = arrayOf(Manifest.permission.CAMERA, Manifest.permission.RECORD_AUDIO)
    private val request = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { start() }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // A phone left plugged in at its spot: the hub wakes it and starts this activity; show it
        // over the lock screen. The screen stays on while a hub is around (see idleWatch).
        setShowWhenLocked(true)
        setTurnScreenOn(true)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        intent.getStringExtra("label")?.let { Identity.setLabel(this, it) }

        val preview = TextureView(this)
        statusView = TextView(this).apply {
            setTextColor(Color.WHITE); setBackgroundColor(0x88000000.toInt()); textSize = 16f
            setPadding(24, 12, 24, 12)
        }
        setContentView(FrameLayout(this).apply {
            // 16:9, centred: the preview and every recording are 16:9.
            addView(preview, FrameLayout.LayoutParams(-1, -1, Gravity.CENTER))
            addView(statusView, FrameLayout.LayoutParams(-2, -2, Gravity.TOP or Gravity.START))
        })
        this.preview = preview

        if (permissions.all { ContextCompat.checkSelfPermission(this, it) == PackageManager.PERMISSION_GRANTED }) start()
        else request.launch(permissions)
    }

    private lateinit var preview: TextureView
    private var camera: CameraController? = null

    private fun start() {
        if (hub != null) return
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            statusView.text = "Camera permission denied"; return
        }
        val camera = CameraController(this, preview).also { this.camera = it }
        lifecycleScope.launch {
            camera.start()
            hub = HubClient(this@MainActivity, camera) { text -> show(text) }.also { it.start() }
            show("looking for the hub…")
            idleWatch(camera)
        }
    }

    /** Keep the screen on while the hub is around or a clip records; after IDLE_MS without a hub
     *  let it time out normally (the hub wakes the phone again when it comes back). */
    private suspend fun idleWatch(camera: CameraController) {
        while (true) {
            val h = hub
            val since = android.os.SystemClock.elapsedRealtime() - (h?.lastOnlineMs ?: 0L)
            val keepOn = camera.isRecording || h?.online == true || (h != null && h.lastOnlineMs > 0 && since < IDLE_MS) ||
                (h != null && h.lastOnlineMs == 0L && android.os.SystemClock.elapsedRealtime() - startedAt < IDLE_MS)
            if (keepOn) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            kotlinx.coroutines.delay(10_000)
        }
    }

    private val startedAt = android.os.SystemClock.elapsedRealtime()
    private companion object { const val IDLE_MS = 2 * 60 * 1000L }

    override fun onDestroy() {
        camera?.release()
        super.onDestroy()
    }

    private fun show(text: String) {
        val h = hub
        statusView.text = if (h == null) text else "${h.label} · $text · session: ${h.sessionText}"
    }
}
