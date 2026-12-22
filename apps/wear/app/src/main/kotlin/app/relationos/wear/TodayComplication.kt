package app.relationos.wear

import android.app.PendingIntent
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.graphics.drawable.Icon
import androidx.wear.watchface.complications.data.ComplicationData
import androidx.wear.watchface.complications.data.ComplicationType
import androidx.wear.watchface.complications.data.LongTextComplicationData
import androidx.wear.watchface.complications.data.MonochromaticImage
import androidx.wear.watchface.complications.data.PlainComplicationText
import androidx.wear.watchface.complications.data.ShortTextComplicationData
import androidx.wear.watchface.complications.datasource.ComplicationDataSourceUpdateRequester
import androidx.wear.watchface.complications.datasource.ComplicationRequest
import androidx.wear.watchface.complications.datasource.SuspendingComplicationDataSourceService
import app.relationos.protocol.Today

/**
 * Today on the watch face: how many things it holds (a small slot) or the
 * first of them (a wide one), from the last today the phone published
 * ([TodayStore]). A tap opens the app. Like the tile, updated when a new today
 * arrives — never polled.
 */
class TodayComplication : SuspendingComplicationDataSourceService() {
    override suspend fun onComplicationRequest(request: ComplicationRequest): ComplicationData? {
        val today = RelationWatch.of(this).today.today.value
        return data(request.complicationType, face(today), headline(today))
    }

    /** The face editor's sample: nobody's real day. */
    override fun getPreviewData(type: ComplicationType): ComplicationData? =
        data(type, Face("3", getString(R.string.preview_lead)), resources.getQuantityString(R.plurals.things_today, 3, 3))

    private fun data(type: ComplicationType, face: Face, headline: String): ComplicationData? {
        val says = text(face.lead ?: headline)
        val icon = MonochromaticImage.Builder(Icon.createWithResource(this, R.drawable.ic_pip)).build()
        return when (type) {
            ComplicationType.SHORT_TEXT ->
                ShortTextComplicationData.Builder(text(face.count), text(headline))
                    .setMonochromaticImage(icon).setTapAction(open()).build()
            ComplicationType.LONG_TEXT ->
                LongTextComplicationData.Builder(says, says)
                    .setMonochromaticImage(icon).setTapAction(open()).build()
            else -> null
        }
    }

    private fun text(value: String) = PlainComplicationText.Builder(value).build()

    private fun open(): PendingIntent = PendingIntent.getActivity(
        this, 0,
        Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
    )

    companion object {
        /** A new today: every face showing it asks again. */
        fun refresh(context: Context) = ComplicationDataSourceUpdateRequester
            .create(context, ComponentName(context, TodayComplication::class.java))
            .requestUpdateAll()
    }
}

/** What a watch face has room for: a count, and the first thing if there is one. */
data class Face(val count: String, val lead: String?)

fun face(today: Today?): Face = when {
    today == null || !today.signedIn -> Face("–", null) // not known, never "0"
    else -> Face("${today.items.size}", today.items.firstOrNull()?.lead)
}
