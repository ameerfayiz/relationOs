package app.relationos.phone

import android.os.Handler
import android.os.Looper
import android.util.Log
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/**
 * One channel into Dart that a background thread can ask and wait on.
 *
 * Android wakes the app for one thing (a watch request, an alarm, a tapped
 * notification) with nothing running; Dart then needs a moment to start. It
 * says `ready` when it can answer, and [ask] waits for that.
 */
class DartPort(private val name: String) {
    private val main = Handler(Looper.getMainLooper())
    private val channel = AtomicReference<MethodChannel?>()
    private val ready = CountDownLatch(1)

    /** [onCall] answers what Dart asks of the platform; false = not a method of ours. */
    fun attach(engine: FlutterEngine, onCall: (MethodCall, MethodChannel.Result) -> Boolean) {
        val ch = MethodChannel(engine.dartExecutor.binaryMessenger, name)
        ch.setMethodCallHandler { call, result ->
            when {
                call.method == "ready" -> {
                    ready.countDown()
                    result.success(null)
                }
                !onCall(call, result) -> result.notImplemented()
            }
        }
        channel.set(ch)
    }

    /**
     * Ask Dart and wait (a background thread only — this blocks). Null when it
     * is not up, failed, or did not answer in time.
     */
    fun ask(method: String, arguments: Any?, timeoutSeconds: Long): Any? {
        if (!ready.await(timeoutSeconds, TimeUnit.SECONDS)) return null
        val ch = channel.get() ?: return null
        val answer = AtomicReference<Any?>()
        val done = CountDownLatch(1)
        main.post {
            ch.invokeMethod(method, arguments, object : MethodChannel.Result {
                override fun success(result: Any?) {
                    answer.set(result)
                    done.countDown()
                }

                override fun error(code: String, message: String?, details: Any?) {
                    Log.w(name, "$method failed: $code $message")
                    done.countDown()
                }

                override fun notImplemented() = done.countDown()
            })
        }
        done.await(timeoutSeconds, TimeUnit.SECONDS)
        return answer.get()
    }
}
