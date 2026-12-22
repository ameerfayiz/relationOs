package app.relationos.wear

import app.relationos.protocol.Today
import app.relationos.protocol.Wire
import java.io.File
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * The last today the phone published, kept so the screen and the tile show
 * it at once — with the phone away, the wrist still knows the day.
 */
class TodayStore(private val file: File, private val changed: () -> Unit = {}) {
    private val _today = MutableStateFlow(read())
    val today: StateFlow<Today?> = _today.asStateFlow()

    /** A today from the phone; one that does not parse, or did not change, is ignored. */
    fun accept(json: String) {
        val next = Wire.today(json) ?: return
        if (next == _today.value) return
        val tmp = File(file.parentFile, file.name + ".tmp")
        tmp.writeText(json)
        if (!tmp.renameTo(file)) {
            file.delete()
            tmp.renameTo(file)
        }
        _today.value = next
        changed()
    }

    private fun read(): Today? = try {
        if (file.exists()) Wire.today(file.readText()) else null
    } catch (_: Exception) {
        null
    }
}
