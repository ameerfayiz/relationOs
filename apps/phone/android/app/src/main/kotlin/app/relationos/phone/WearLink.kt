package app.relationos.phone

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.util.Log
import com.google.android.gms.wearable.PutDataMapRequest
import com.google.android.gms.wearable.Wearable
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/**
 * The phone end of the watch protocol (`apps/protocol`), in the one place
 * Android's Wearable Data Layer can be reached from: the platform side of
 * Dart's `WearBridge` (channel `app.relationos/wear`).
 *
 * Dart decides everything — what a request means, what today holds; this
 * class only carries bytes: a watch request into Dart ([handle]) and today out
 * to the watch (`publishToday` → a DataItem, which reaches the watch whenever
 * the two next connect; an unchanged today is no new item, so no wake-up).
 */
object WearLink {
    const val CHANNEL = "app.relationos/wear"
    const val REQUEST = "/relationos/v1/request"
    const val REPLY = "/relationos/v1/reply"
    const val TODAY = "/relationos/v1/today"
    private const val TAG = "WearLink"

    private val main = Handler(Looper.getMainLooper())
    private val channel = AtomicReference<MethodChannel?>()
    private val ready = CountDownLatch(1)

    fun attach(context: Context, engine: FlutterEngine) {
        val app = context.applicationContext
        val ch = MethodChannel(engine.dartExecutor.binaryMessenger, CHANNEL)
        ch.setMethodCallHandler { call: MethodCall, result: MethodChannel.Result ->
            when (call.method) {
                "ready" -> {
                    ready.countDown()
                    result.success(null)
                }
                "publishToday" -> {
                    publish(app, call.arguments as String)
                    result.success(null)
                }
                else -> result.notImplemented()
            }
        }
        channel.set(ch)
    }

    private fun publish(context: Context, json: String) {
        val item = PutDataMapRequest.create(TODAY).apply { dataMap.putString("json", json) }
            .asPutDataRequest()
            .setUrgent()
        Wearable.getDataClient(context).putDataItem(item)
            .addOnFailureListener { Log.w(TAG, "today not published", it) }
    }

    /**
     * Hand one watch request to Dart and wait for its reply (a background
     * thread only — this blocks). Null when Dart is not up or did not answer
     * in time; the caller answers the watch itself then.
     */
    fun handle(request: String, timeoutSeconds: Long): String? {
        if (!ready.await(timeoutSeconds, TimeUnit.SECONDS)) return null
        val ch = channel.get() ?: return null
        val answer = AtomicReference<String?>()
        val done = CountDownLatch(1)
        main.post {
            ch.invokeMethod("handle", request, object : MethodChannel.Result {
                override fun success(result: Any?) {
                    answer.set(result as? String)
                    done.countDown()
                }

                override fun error(code: String, message: String?, details: Any?) {
                    Log.w(TAG, "relay failed: $code $message")
                    done.countDown()
                }

                override fun notImplemented() = done.countDown()
            })
        }
        done.await(timeoutSeconds, TimeUnit.SECONDS)
        return answer.get()
    }
}
