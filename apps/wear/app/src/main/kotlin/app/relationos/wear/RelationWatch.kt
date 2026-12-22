package app.relationos.wear

import android.app.Application
import android.content.Context
import androidx.wear.tiles.TileService
import app.relationos.protocol.Courier
import app.relationos.protocol.FilePendingStore
import java.io.File
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch

/**
 * The composition root: one phone link, one courier (the watch's outbox), one
 * today — shared by the screen, the tile, the watch face and the listener service.
 */
class RelationWatch : Application() {
    lateinit var link: PhoneLink
        private set
    lateinit var courier: Courier
        private set
    lateinit var today: TodayStore
        private set

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)

    override fun onCreate() {
        super.onCreate()
        link = PhoneLink(this)
        courier = Courier(link, FilePendingStore(File(filesDir, "pending.json")))
        today = TodayStore(File(filesDir, "today.json")) {
            TileService.getUpdater(this).requestUpdate(TodayTile::class.java)
            TodayComplication.refresh(this)
        }
    }

    /** Hand over what the watch kept (the phone came back in reach). */
    fun flushSoon() {
        scope.launch { courier.flush() }
    }

    companion object {
        fun of(context: Context) = context.applicationContext as RelationWatch
    }
}
