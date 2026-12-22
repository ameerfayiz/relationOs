package app.relationos.phone

import android.os.Handler
import android.os.Looper
import com.google.android.gms.wearable.MessageEvent
import com.google.android.gms.wearable.Wearable
import com.google.android.gms.wearable.WearableListenerService
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.CountDownLatch

/**
 * Wakes the app when the watch asks something (`/relationos/v1/request`),
 * even with the app closed: starts the shared engine if it is not running,
 * relays the request through Dart and sends the reply to the watch that asked.
 *
 * Play services delivers messages here on a worker thread, one at a time, so
 * blocking on the reply is the intended use. When Dart cannot answer in time
 * the watch hears `offline` — and resends a capture later under the same id,
 * which the server saves once.
 */
class WearRelayService : WearableListenerService() {
    override fun onMessageReceived(event: MessageEvent) {
        if (event.path != WearLink.REQUEST) return
        startEngine()
        val request = String(event.data, Charsets.UTF_8)
        val reply = WearLink.handle(request, TIMEOUT_S) ?: offline(request)
        Wearable.getMessageClient(this)
            .sendMessage(event.sourceNodeId, WearLink.REPLY, reply.toByteArray(Charsets.UTF_8))
    }

    private fun startEngine() {
        val started = CountDownLatch(1)
        Handler(Looper.getMainLooper()).post {
            RelayEngine.obtain(this)
            started.countDown()
        }
        started.await()
    }

    /** The protocol's `offline` reply, in the shape `reply_offline.json` pins. */
    private fun offline(request: String): String {
        val id = runCatching { JSONObject(request).optString("id") }.getOrDefault("")
        return JSONObject()
            .put("id", id)
            .put("status", "offline")
            .put("message", "Your phone could not answer just now — try again in a moment.")
            .put("lines", JSONArray())
            .put("offers", JSONArray())
            .put("question", JSONObject.NULL)
            .put("answer", JSONObject.NULL)
            .put("entries", JSONArray())
            .toString()
    }

    private companion object {
        // A note's extraction is a model call; the server answers well inside this.
        const val TIMEOUT_S = 60L
    }
}
