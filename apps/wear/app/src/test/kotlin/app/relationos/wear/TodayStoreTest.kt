package app.relationos.wear

import java.io.File
import java.nio.file.Files
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull

class TodayStoreTest {
    private val examples = File(requireNotNull(System.getProperty("protocol.examples")))
    private val today = File(examples, "today.json").readText()

    @Test
    fun `today survives the watch restarting, and the tile hears of each change once`() {
        val file = Files.createTempDirectory("today").resolve("today.json").toFile()
        var changes = 0
        val store = TodayStore(file) { changes++ }
        assertNull(store.today.value)
        store.accept(today)
        store.accept(today) // the same today again: nothing changed
        assertEquals(1, changes)
        assertEquals(2, TodayStore(file).today.value!!.items.size)
    }

    @Test
    fun `a today that does not parse leaves the last good one`() {
        val file = Files.createTempDirectory("today").resolve("today.json").toFile()
        val store = TodayStore(file)
        store.accept(today)
        store.accept("{\"version\":") // garbled
        assertEquals(2, store.today.value!!.items.size)
        assertEquals(2, TodayStore(file).today.value!!.items.size)
    }
}
