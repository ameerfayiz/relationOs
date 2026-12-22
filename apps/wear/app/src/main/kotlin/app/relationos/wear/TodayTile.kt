package app.relationos.wear

import androidx.concurrent.futures.CallbackToFutureAdapter
import androidx.wear.protolayout.ActionBuilders
import androidx.wear.protolayout.ColorBuilders.argb
import androidx.wear.protolayout.DimensionBuilders.expand
import androidx.wear.protolayout.DimensionBuilders.sp
import androidx.wear.protolayout.LayoutElementBuilders
import androidx.wear.protolayout.ModifiersBuilders
import androidx.wear.protolayout.ResourceBuilders
import androidx.wear.protolayout.TimelineBuilders
import androidx.wear.tiles.RequestBuilders
import androidx.wear.tiles.TileBuilders
import androidx.wear.tiles.TileService
import app.relationos.protocol.Today
import com.google.common.util.concurrent.ListenableFuture

/**
 * The glance: how much today holds and the first thing on it, from the last
 * today the phone published ([TodayStore]). A tap opens the app. Updated
 * whenever a new today arrives — never polled.
 */
class TodayTile : TileService() {
    override fun onTileRequest(requestParams: RequestBuilders.TileRequest): ListenableFuture<TileBuilders.Tile> =
        now(
            TileBuilders.Tile.Builder()
                .setResourcesVersion(RESOURCES)
                .setTileTimeline(TimelineBuilders.Timeline.fromLayoutElement(layout(RelationWatch.of(this).today.today.value)))
                .build(),
        )

    override fun onTileResourcesRequest(
        requestParams: RequestBuilders.ResourcesRequest,
    ): ListenableFuture<ResourceBuilders.Resources> =
        now(ResourceBuilders.Resources.Builder().setVersion(RESOURCES).build())

    private fun layout(today: Today?): LayoutElementBuilders.LayoutElement {
        val items = today?.items.orEmpty()
        val headline = when {
            today == null -> getString(R.string.no_today)
            !today.signedIn -> getString(R.string.signed_out)
            items.isEmpty() -> getString(R.string.nothing_today)
            else -> resources.getQuantityString(R.plurals.things_today, items.size, items.size)
        }
        val column = LayoutElementBuilders.Column.Builder()
            .setHorizontalAlignment(LayoutElementBuilders.HORIZONTAL_ALIGN_CENTER)
            .addContent(text(getString(R.string.app_name), 13f, ACCENT, lines = 1))
            .addContent(text(headline, 16f, WHITE, lines = 3))
        items.firstOrNull()?.let { column.addContent(text(it.lead, 13f, MUTED, lines = 2)) }
        today?.questions?.firstOrNull()?.let {
            column.addContent(text(getString(R.string.which, it.reference), 13f, ACCENT, lines = 1))
        }
        val open = ModifiersBuilders.Clickable.Builder()
            .setId("open")
            .setOnClick(
                ActionBuilders.LaunchAction.Builder()
                    .setAndroidActivity(
                        ActionBuilders.AndroidActivity.Builder()
                            .setPackageName(packageName)
                            .setClassName(MainActivity::class.java.name)
                            .build(),
                    )
                    .build(),
            )
            .build()
        return LayoutElementBuilders.Box.Builder()
            .setWidth(expand())
            .setHeight(expand())
            .setModifiers(ModifiersBuilders.Modifiers.Builder().setClickable(open).build())
            .addContent(column.build())
            .build()
    }

    private fun text(value: String, size: Float, color: Int, lines: Int) =
        LayoutElementBuilders.Text.Builder()
            .setText(value)
            .setMaxLines(lines)
            .setMultilineAlignment(LayoutElementBuilders.TEXT_ALIGN_CENTER)
            .setFontStyle(LayoutElementBuilders.FontStyle.Builder().setSize(sp(size)).setColor(argb(color)).build())
            .build()

    private fun <T : Any> now(value: T): ListenableFuture<T> =
        CallbackToFutureAdapter.getFuture { it.set(value); "tile" }

    private companion object {
        const val RESOURCES = "1"
        const val ACCENT = 0xFFFFB59E.toInt()
        const val WHITE = 0xFFFFFFFF.toInt()
        const val MUTED = 0xFFC9C2D1.toInt()
    }
}
