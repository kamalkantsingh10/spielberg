package com.backyardbotics.spielberg

import android.content.Context
import android.os.Build
import java.util.UUID

/**
 * The node's persistent identity (AD-12): a lower-case UUIDv4 `node_id` and a `label`
 * (used in clip file names), kept in SharedPreferences. Cleared only by uninstalling.
 */
object Identity {
    private const val PREFS = "identity"
    private val LABEL = Regex("^[a-z0-9][a-z0-9_-]{0,31}$")

    fun nodeId(ctx: Context): String {
        val prefs = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        prefs.getString("node_id", null)?.let { return it }
        val id = UUID.randomUUID().toString()
        prefs.edit().putString("node_id", id).apply()
        return id
    }

    fun label(ctx: Context): String {
        val prefs = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        prefs.getString("label", null)?.takeIf { LABEL.matches(it) }?.let { return it }
        val label = defaultLabel()
        prefs.edit().putString("label", label).apply()
        return label
    }

    /** Stores a label; returns an error message if it is not valid. */
    fun setLabel(ctx: Context, value: String): String? {
        val v = value.trim().lowercase()
        if (!LABEL.matches(v)) return "label must match ${LABEL.pattern}"
        ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putString("label", v).apply()
        return null
    }

    /** First-launch label from the model, so two phones never share one by default. */
    fun defaultLabel(model: String = Build.MODEL, maker: String = Build.MANUFACTURER): String = when {
        model.startsWith("RMX1805") -> "realme"
        model.startsWith("SM-J600") -> "samsung"
        else -> maker.lowercase().replace(Regex("[^a-z0-9]"), "").ifEmpty { "android" }.take(32)
    }
}
