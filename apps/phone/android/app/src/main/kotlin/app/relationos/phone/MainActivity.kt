package app.relationos.phone

import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.speech.RecognizerIntent
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

/**
 * The screen: draws the shared engine and leaves it running when closed. It
 * also opens Android's speech recognizer for `SystemDictation`, which needs an
 * activity to return its words to.
 */
class MainActivity : FlutterActivity() {
    private var dictation: MethodChannel? = null
    private var listening: MethodChannel.Result? = null

    override fun provideFlutterEngine(context: Context): FlutterEngine =
        RelayEngine.obtain(context)

    // The watch relay may still be using it.
    override fun shouldDestroyEngineWithHost(): Boolean = false

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        dictation = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, DICTATION).apply {
            setMethodCallHandler { call, result ->
                if (call.method == "listen") listen(result) else result.notImplemented()
            }
        }
    }

    // The engine outlives this activity: leave it no handler and no caller waiting.
    override fun cleanUpFlutterEngine(flutterEngine: FlutterEngine) {
        dictation?.setMethodCallHandler(null)
        dictation = null
        heard(null)
        super.cleanUpFlutterEngine(flutterEngine)
    }

    private fun listen(result: MethodChannel.Result) {
        heard(null)
        listening = result
        try {
            @Suppress("DEPRECATION") // FlutterActivity is not a ComponentActivity
            startActivityForResult(
                Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).putExtra(
                    RecognizerIntent.EXTRA_LANGUAGE_MODEL,
                    RecognizerIntent.LANGUAGE_MODEL_FREE_FORM,
                ),
                LISTEN,
            )
        } catch (_: ActivityNotFoundException) {
            listening = null
            result.error("unavailable", "no speech recognizer on this phone", null)
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode != LISTEN) {
            @Suppress("DEPRECATION")
            super.onActivityResult(requestCode, resultCode, data)
            return
        }
        heard(data?.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS)?.firstOrNull())
    }

    private fun heard(words: String?) {
        listening?.success(words)
        listening = null
    }

    private companion object {
        const val DICTATION = "app.relationos/dictation"
        const val LISTEN = 0x5a1
    }
}
