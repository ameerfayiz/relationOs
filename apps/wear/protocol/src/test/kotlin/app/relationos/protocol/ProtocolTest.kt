package app.relationos.protocol

import java.io.File
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull
import kotlin.test.assertTrue
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement

/** The watch reads and writes exactly the shared examples (apps/protocol/v1). */
class ProtocolTest {
    private val examples = File(requireNotNull(System.getProperty("protocol.examples")))

    private fun example(name: String) = File(examples, "$name.json").readText()
    private fun tree(text: String): JsonElement = Json.parseToJsonElement(text)
    private fun names(prefix: String) = examples.listFiles()!!
        .map { it.nameWithoutExtension }
        .filter { it.startsWith(prefix) }
        .sorted()

    @Test
    fun `every request example decodes, and encodes back to the same JSON`() {
        val ops = mutableSetOf<String>()
        for (name in names("request_")) {
            val request = Wire.request(example(name))
            ops += name.removePrefix("request_")
            assertEquals(tree(example(name)), tree(Wire.encode(request)), name)
        }
        // one example per op the watch can send
        assertEquals(setOf("say", "done", "snooze", "touch", "quiet", "select", "refresh", "show", "card"), ops)
    }

    @Test
    fun `every reply example decodes to its status, and back`() {
        val statuses = mutableSetOf<Status>()
        for (name in names("reply_")) {
            val reply = Wire.reply(example(name))!!
            statuses += reply.status
            assertTrue(reply.id.startsWith("wear:"), name)
            assertEquals(tree(example(name)), tree(Wire.encode(reply)), name)
        }
        assertEquals(
            setOf(Status.DONE, Status.ASK, Status.KEPT, Status.OFFLINE, Status.REFUSED),
            statuses,
        )
    }

    @Test
    fun `a question reply carries what the Which screen needs`() {
        val q = Wire.reply(example("reply_question"))!!.question!!
        assertEquals("Arjun", q.reference)
        assertTrue(q.allowNew)
        assertEquals(listOf("Arjun Rao"), q.candidates.map { it.name })
        assertEquals("works at Zoho", q.candidates.single().hint)
    }

    @Test
    fun `a saved reply carries the receipt and the finished to-do offer`() {
        val r = Wire.reply(example("reply_saved"))!!
        assertEquals(Status.DONE, r.status)
        assertEquals(1, r.lines.size)
        assertEquals(3L, r.offers.single().factId)
    }

    @Test
    fun `a list of people carries a page to open for each, and an older phone has none`() {
        val people = Wire.reply(example("reply_people"))!!
        assertEquals(listOf(2L to "Meera", 1L to "Arjun Rao"), people.entries.map { it.entityId to it.text })
        assertTrue(Wire.reply("""{"id":"wear:1","status":"done"}""")!!.entries.isEmpty())
    }

    @Test
    fun `today decodes, with the buttons each item needs`() {
        val today = Wire.today(example("today"))!!
        assertTrue(today.signedIn)
        assertEquals(Paths.VERSION, today.version)
        val reminder = today.items.first { it.kind == Kind.REMINDER }
        assertEquals(5L, reminder.factId)
        val reach = today.items.first { it.kind == Kind.REACH }
        assertEquals(2L, reach.entityId)
        assertNull(reach.factId)
        assertEquals(tree(example("today")), tree(Wire.encode(today)))
    }

    @Test
    fun `a newer phone's additions are ignored, an unknown kind shown without buttons`() {
        val today = Wire.today(
            """{"version":1,"signed_in":true,"waiting":2,"questions":[],"mood":"x",
               "items":[{"kind":"birthday_party","lead":"Meera's party","lines":[],"glow":1}]}""",
        )!!
        assertEquals(Kind.OTHER, today.items.single().kind)
        assertEquals(2, today.waiting)
    }

    @Test
    fun `garbage from the phone is no reply, never a crash`() {
        assertNull(Wire.reply("not json"))
        assertNull(Wire.reply("""{"id":"wear:1","status":"exploded"}"""))
        assertNull(Wire.today("[]"))
    }

    @Test
    fun `ids are wear keys of 128 random bits`() {
        val ids = List(200) { Ids.next() }
        assertTrue(ids.all { Regex("wear:[0-9a-f]{32}").matches(it) })
        assertEquals(ids.size, ids.toSet().size)
    }

    @Test
    fun `select someone new sends an explicit null`() {
        val text = Wire.encode(Select("wear:1", referenceId = 2, candidateId = null))
        assertTrue(""""candidate_id":null""" in text, text)
    }
}
