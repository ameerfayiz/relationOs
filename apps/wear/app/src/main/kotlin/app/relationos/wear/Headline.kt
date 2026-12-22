package app.relationos.wear

import android.content.Context
import app.relationos.protocol.Today

/** The day in one line, as the tile and the watch face say it. */
fun Context.headline(today: Today?): String = when {
    today == null -> getString(R.string.no_today)
    !today.signedIn -> getString(R.string.signed_out)
    today.items.isEmpty() -> getString(R.string.nothing_today)
    else -> resources.getQuantityString(R.plurals.things_today, today.items.size, today.items.size)
}
