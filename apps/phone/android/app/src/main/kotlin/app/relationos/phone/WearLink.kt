package app.relationos.phone

import android.content.Context
import android.util.Log
import com.google.android.gms.wearable.PutDataMapRequest
import com.google.android.gms.wearable.Wearable
import io.flutter.embedding.engine.FlutterEngine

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

    private val dart = DartPort(CHANNEL)

    fun attach(context: Context, engine: FlutterEngine) {
        val app = context.applicationContext
        dart.attach(engine) { call, result ->
            if (call.method != "publishToday") return@attach false
            publish(app, call.arguments as String)
            result.success(null)
            true
        }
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
    fun handle(request: String, timeoutSeconds: Long): String? =
        dart.ask("handle", request, timeoutSeconds) as? String
}
