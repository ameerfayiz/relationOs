package app.relationos.wear

import android.content.Context
import android.net.Uri
import app.relationos.protocol.Paths
import app.relationos.protocol.Phone
import app.relationos.protocol.Reply
import app.relationos.protocol.Request
import app.relationos.protocol.Wire
import com.google.android.gms.wearable.CapabilityClient
import com.google.android.gms.wearable.DataMapItem
import com.google.android.gms.wearable.Wearable
import java.util.concurrent.ConcurrentHashMap
import kotlin.coroutines.cancellation.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.tasks.await
import kotlinx.coroutines.withTimeoutOrNull

/**
 * The phone over the Wearable Data Layer: a request goes out as a message to
 * the node that declares [Paths.PHONE_CAPABILITY], and its reply comes back
 * as a message ([PhoneListenerService] → [onReply]) matched by id.
 */
class PhoneLink(context: Context, private val replyTimeoutMs: Long = 75_000) : Phone {
    private val app = context.applicationContext
    private val waiting = ConcurrentHashMap<String, CompletableDeferred<Reply>>()

    override suspend fun send(request: Request): Reply? {
        val node = phone() ?: return null
        val answer = CompletableDeferred<Reply>()
        waiting[request.id] = answer
        return try {
            Wearable.getMessageClient(app)
                .sendMessage(node, Paths.REQUEST, Wire.encode(request).toByteArray(Charsets.UTF_8))
                .await()
            withTimeoutOrNull(replyTimeoutMs) { answer.await() }
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            null // not delivered: no phone, as far as the user can tell
        } finally {
            waiting.remove(request.id)
        }
    }

    fun onReply(bytes: ByteArray) {
        val reply = Wire.reply(String(bytes, Charsets.UTF_8)) ?: return
        waiting[reply.id]?.complete(reply)
    }

    /** Today as the phone last published it (a DataItem the watch already holds). */
    suspend fun lastToday(): String? = try {
        val uri = Uri.Builder().scheme("wear").path(Paths.TODAY).build()
        val items = Wearable.getDataClient(app).getDataItems(uri).await()
        try {
            items.firstNotNullOfOrNull {
                DataMapItem.fromDataItem(it).dataMap.getString(Paths.TODAY_KEY)
            }
        } finally {
            items.release()
        }
    } catch (e: CancellationException) {
        throw e
    } catch (_: Exception) {
        null
    }

    private suspend fun phone(): String? = try {
        val nodes = Wearable.getCapabilityClient(app)
            .getCapability(Paths.PHONE_CAPABILITY, CapabilityClient.FILTER_REACHABLE)
            .await()
            .nodes
        (nodes.firstOrNull { it.isNearby } ?: nodes.firstOrNull())?.id
    } catch (e: CancellationException) {
        throw e
    } catch (_: Exception) {
        null
    }
}
