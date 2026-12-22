package app.relationos.phone

import android.Manifest
import android.app.Activity
import android.view.WindowManager
import app.relationos.speech.Ears
import app.relationos.speech.Heard
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

/**
 * The microphone for Dart's `SystemDictation`: asks for the permission the
 * first time, then passes on the words as they are heard and how it ended.
 */
class SpeechLink(private val activity: Activity, engine: FlutterEngine) {
    private val channel = MethodChannel(engine.dartExecutor.binaryMessenger, CHANNEL)
    private val ears = Ears(activity)
    private var waiting: MethodChannel.Result? = null

    init {
        channel.setMethodCallHandler { call, result ->
            when (call.method) {
                "listen" -> listen(result)
                "stop" -> result.success(stop())
                "cancel" -> result.success(cancel())
                else -> result.notImplemented()
            }
        }
    }

    /** The engine outlives the screen: leave it no handler and nobody waiting. */
    fun detach() {
        channel.setMethodCallHandler(null)
        cancel()
    }

    /** Also when the screen goes away: the microphone never stays open behind it. */
    fun stop() = ears.stop()

    /** True when [requestCode] was this class's own. */
    fun onPermission(requestCode: Int): Boolean {
        if (requestCode != MICROPHONE) return false
        if (waiting != null) start()
        return true
    }

    private fun cancel() {
        ears.cancel()
        answer { it.success(null) }
    }

    private fun listen(result: MethodChannel.Result) {
        cancel()
        if (!Ears.available(activity)) return result.error("unavailable", null, null)
        waiting = result
        if (Ears.allowed(activity)) {
            start()
        } else {
            activity.requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), MICROPHONE)
        }
    }

    private fun start() {
        if (!Ears.allowed(activity)) return end(Heard.Refused)
        activity.window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        ears.listen(onWords = { channel.invokeMethod("words", it) }, onEnd = ::end)
    }

    private fun end(how: Heard) = answer {
        when (how) {
            is Heard.Words -> it.success(how.text)
            Heard.Silence -> it.success(null)
            Heard.Refused -> it.error("refused", null, null)
            Heard.Failed -> it.error("failed", null, null)
        }
    }

    private fun answer(say: (MethodChannel.Result) -> Unit) {
        activity.window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        val result = waiting ?: return
        waiting = null
        say(result)
    }

    private companion object {
        const val CHANNEL = "app.relationos/dictation"
        const val MICROPHONE = 0x5a1
    }
}
