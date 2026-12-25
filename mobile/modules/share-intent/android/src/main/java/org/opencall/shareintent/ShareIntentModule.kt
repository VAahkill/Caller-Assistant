package org.opencall.shareintent

import android.content.Intent
import android.net.Uri
import androidx.core.content.IntentCompat
import expo.modules.kotlin.modules.Module
import expo.modules.kotlin.modules.ModuleDefinition

/**
 * What another app shared with OpenCall from its Share menu: text (a phone number,
 * a place from Maps, a web page) or a contact card. The app's manifest takes
 * ACTION_SEND for text/plain and vCards (see app.json "intentFilters").
 *
 * The share that opened the app is read once with getInitialShare(); a share that
 * arrives while the app is open comes as an "onShare" event.
 */
class ShareIntentModule : Module() {
  // The launch intent's share is handed over once, so coming back to the app
  // later doesn't fill the form again.
  private var initialRead = false

  override fun definition() = ModuleDefinition {
    Name("OpenCallShareIntent")

    Events("onShare")

    Function("getInitialShare") {
      if (initialRead) return@Function null
      initialRead = true
      read(appContext.currentActivity?.intent)
    }

    OnNewIntent { intent ->
      read(intent)?.let { sendEvent("onShare", it) }
    }
  }

  private fun read(intent: Intent?): Map<String, String>? {
    if (intent == null || intent.action != Intent.ACTION_SEND) return null
    val type = intent.type.orEmpty()
    var text = intent.getStringExtra(Intent.EXTRA_TEXT).orEmpty()
    val subject = intent.getStringExtra(Intent.EXTRA_SUBJECT).orEmpty()
    if (type.contains("vcard", ignoreCase = true)) {
      IntentCompat.getParcelableExtra(intent, Intent.EXTRA_STREAM, Uri::class.java)?.let { uri ->
        readText(uri)?.let { text = it }
      }
    }
    if (text.isBlank() && subject.isBlank()) return null
    return mapOf("text" to text, "subject" to subject, "type" to type)
  }

  /** A shared contact card, at most 64 KB of it (one card is far smaller). */
  private fun readText(uri: Uri): String? = try {
    appContext.reactContext?.contentResolver?.openInputStream(uri)?.use { stream ->
      val bytes = stream.readNBytesCompat(MAX_BYTES)
      String(bytes, Charsets.UTF_8)
    }
  } catch (e: Exception) {
    android.util.Log.w("OpenCallShare", "Couldn't read the shared contact", e)
    null
  }

  private fun java.io.InputStream.readNBytesCompat(limit: Int): ByteArray {
    val out = java.io.ByteArrayOutputStream()
    val buf = ByteArray(8192)
    while (out.size() < limit) {
      val n = read(buf, 0, minOf(buf.size, limit - out.size()))
      if (n < 0) break
      out.write(buf, 0, n)
    }
    return out.toByteArray()
  }

  private companion object {
    const val MAX_BYTES = 64 * 1024
  }
}
