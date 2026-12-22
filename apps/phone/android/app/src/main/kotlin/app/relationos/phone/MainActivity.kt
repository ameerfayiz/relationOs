package app.relationos.phone

import android.Manifest
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.speech.RecognizerIntent
import androidx.core.app.NotificationManagerCompat
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel
import kotlin.concurrent.thread

/**
 * The screen: draws the shared engine and leaves it running when closed. It
 * also opens Android's speech recognizer for `SystemDictation`, which needs an
 * activity to return its words to, asks for the owner ([DeviceLock]) and for
 * permission to notify, and hands Dart the notification it was opened with.
 */
class MainActivity : FlutterActivity() {
    private var lock: DeviceLock? = null
    private var asked: (() -> Unit)? = null
    private var dictation: MethodChannel? = null
    private var listening: MethodChannel.Result? = null

    override fun provideFlutterEngine(context: Context): FlutterEngine =
        RelayEngine.obtain(context)

    // The watch relay may still be using it.
    override fun shouldDestroyEngineWithHost(): Boolean = false

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        lock = DeviceLock(this, flutterEngine)
        PushLink.asker = ::askToNotify
        dictation = MethodChannel(flutterEngine.dartExecutor.binaryMessenger, DICTATION).apply {
            setMethodCallHandler { call, result ->
                if (call.method == "listen") listen(result) else result.notImplemented()
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (savedInstanceState == null) opened(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        opened(intent)
    }

    /** Dart may still be starting: ask waits for it, off this thread. */
    private fun opened(intent: Intent?) {
        val note = intent?.getStringExtra(PushLink.NOTE) ?: return
        intent.removeExtra(PushLink.NOTE)
        thread(name = "opened") { PushLink.ask("open", note) }
    }

    /** Android asks once or twice, then never again: its settings page then. */
    private fun askToNotify(done: () -> Unit) {
        if (NotificationManagerCompat.from(this).areNotificationsEnabled()) return done()
        asked?.invoke()
        asked = done
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), NOTIFY)
        } else {
            settled()
        }
    }

    override fun onRequestPermissionsResult(
        requestCode: Int, permissions: Array<out String>, grantResults: IntArray,
    ) {
        if (requestCode == NOTIFY) settled()
        else super.onRequestPermissionsResult(requestCode, permissions, grantResults)
    }

    private fun settled() {
        if (!NotificationManagerCompat.from(this).areNotificationsEnabled() &&
            (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU ||
                !shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS))
        ) {
            startActivity(
                Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                    Uri.fromParts("package", packageName, null)),
            )
        }
        asked?.invoke()
        asked = null
    }

    // The engine outlives this activity: leave it no handler and no caller waiting.
    override fun cleanUpFlutterEngine(flutterEngine: FlutterEngine) {
        lock?.detach()
        lock = null
        PushLink.asker = null
        asked?.invoke()
        asked = null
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
        if (lock?.onActivityResult(requestCode, resultCode) == true) return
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
        const val NOTIFY = 0x5a3
    }
}
