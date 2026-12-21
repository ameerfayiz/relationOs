package app.relationos.wear

import app.relationos.protocol.Paths
import com.google.android.gms.wearable.CapabilityInfo
import com.google.android.gms.wearable.DataEvent
import com.google.android.gms.wearable.DataEventBuffer
import com.google.android.gms.wearable.DataMapItem
import com.google.android.gms.wearable.MessageEvent
import com.google.android.gms.wearable.WearableListenerService

/**
 * What the phone sends, delivered even with the app closed: replies, today
 * (so the tile is fresh), and the phone coming back in reach (so what the
 * watch kept goes out).
 */
class PhoneListenerService : WearableListenerService() {
    private val app get() = RelationWatch.of(this)

    override fun onMessageReceived(event: MessageEvent) {
        if (event.path == Paths.REPLY) app.link.onReply(event.data)
    }

    override fun onDataChanged(events: DataEventBuffer) {
        for (event in events) {
            if (event.type != DataEvent.TYPE_CHANGED || event.dataItem.uri.path != Paths.TODAY) continue
            DataMapItem.fromDataItem(event.dataItem).dataMap.getString(Paths.TODAY_KEY)
                ?.let(app.today::accept)
        }
    }

    override fun onCapabilityChanged(info: CapabilityInfo) {
        if (info.name == Paths.PHONE_CAPABILITY && info.nodes.isNotEmpty()) app.flushSoon()
    }
}
