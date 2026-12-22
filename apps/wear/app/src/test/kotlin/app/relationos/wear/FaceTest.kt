package app.relationos.wear

import app.relationos.protocol.Item
import app.relationos.protocol.Today
import kotlin.test.Test
import kotlin.test.assertEquals

class FaceTest {
    private fun today(vararg leads: String, signedIn: Boolean = true) =
        Today(version = 1, signedIn = signedIn, items = leads.map { Item(kindName = "reminder", lead = it) })

    @Test fun `a day shows its count and its first thing`() =
        assertEquals(Face("2", "Pay rent"), face(today("Pay rent", "Call Mom")))

    @Test fun `an empty day is zero`() = assertEquals(Face("0", null), face(today()))

    @Test fun `a day nobody told the watch about is never zero`() {
        assertEquals(Face("–", null), face(null))
        assertEquals(Face("–", null), face(today("left over", signedIn = false)))
    }
}
