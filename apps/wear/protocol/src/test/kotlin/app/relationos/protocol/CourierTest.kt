package app.relationos.protocol

import java.nio.file.Files
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue
import kotlinx.coroutines.async
import kotlinx.coroutines.test.runTest

/** A phone that is reachable or not, and remembers every request it saw. */
private class FakePhone(var reachable: Boolean = true) : Phone {
    val seen = mutableListOf<Request>()
    var answer: (Request) -> Reply = { Reply(it.id, Status.DONE, lines = listOf("saved")) }

    override suspend fun send(request: Request): Reply? {
        seen += request
        return if (reachable) answer(request) else null
    }
}

class CourierTest {
    private var n = 0
    private val ids = { "wear:${n++}" }

    @Test
    fun `with the phone near, a capture goes out at once and is not kept`() = runTest {
        val phone = FakePhone()
        val courier = Courier(phone, MemoryPendingStore(), ids)
        val reply = courier.say("  met Arjun  ")
        assertEquals(Status.DONE, reply.status)
        assertEquals("met Arjun", (phone.seen.single() as Say).text)
        assertTrue(courier.pending.value.isEmpty())
    }

    @Test
    fun `away from the phone, captures are kept on the watch and go out in order, once each`() = runTest {
        val phone = FakePhone(reachable = false)
        val store = MemoryPendingStore()
        val courier = Courier(phone, store, ids)
        assertEquals(Status.KEPT, courier.say("met Arjun").status)
        assertEquals(Status.KEPT, courier.say("his daughter got into med school").status)
        assertEquals(2, store.load().size)

        phone.reachable = true
        phone.seen.clear()
        val replies = courier.flush()
        assertEquals(listOf("met Arjun", "his daughter got into med school"),
            phone.seen.map { (it as Say).text })
        assertEquals(2, replies.size)
        assertTrue(store.load().isEmpty())
        assertTrue(courier.flush().isEmpty())
    }

    @Test
    fun `a new capture waits behind older kept ones, never overtakes them`() = runTest {
        val phone = FakePhone(reachable = false)
        val courier = Courier(phone, MemoryPendingStore(), ids)
        courier.say("met Arjun")
        phone.reachable = true
        phone.seen.clear()
        val reply = courier.say("he works at Zoho now")
        assertEquals(Status.DONE, reply.status)
        assertEquals(listOf("met Arjun", "he works at Zoho now"), phone.seen.map { (it as Say).text })
    }

    @Test
    fun `a reply that never came resends under the SAME id (the server saves it once)`() = runTest {
        val phone = FakePhone(reachable = false)
        val courier = Courier(phone, MemoryPendingStore(), ids)
        courier.say("met Arjun")
        phone.reachable = true
        courier.flush()
        assertEquals(1, phone.seen.map { it.id }.toSet().size)
        assertEquals(2, phone.seen.size)
    }

    @Test
    fun `the phone's offline answer means it never took the capture, so it stays kept`() = runTest {
        val phone = FakePhone().apply { answer = { Reply(it.id, Status.OFFLINE) } }
        val courier = Courier(phone, MemoryPendingStore(), ids)
        assertEquals(Status.KEPT, courier.say("met Arjun").status)
        assertEquals(1, courier.pending.value.size)
    }

    @Test
    fun `whatever the phone answered releases the capture, kept there, refused, a question`() = runTest {
        for (status in listOf(Status.KEPT, Status.REFUSED, Status.ASK, Status.SIGNED_OUT)) {
            val phone = FakePhone().apply { answer = { Reply(it.id, status) } }
            val courier = Courier(phone, MemoryPendingStore(), ids)
            assertEquals(status, courier.say("met Arjun").status)
            assertTrue(courier.pending.value.isEmpty(), "$status")
        }
    }

    @Test
    fun `nothing said is nothing sent`() = runTest {
        val phone = FakePhone()
        val courier = Courier(phone, MemoryPendingStore(), ids)
        assertEquals(Status.REFUSED, courier.say("   ").status)
        assertTrue(phone.seen.isEmpty())
    }

    @Test
    fun `a one-tap action with no phone is offline and is not kept`() = runTest {
        val phone = FakePhone(reachable = false)
        val courier = Courier(phone, MemoryPendingStore(), ids)
        val reply = courier.act { Done(it, factId = 5) }
        assertEquals(Status.OFFLINE, reply.status)
        assertTrue(courier.pending.value.isEmpty())
        phone.reachable = true
        courier.flush()
        assertEquals(1, phone.seen.size) // the tap was not replayed
    }

    @Test
    fun `two flushes at once send each capture once`() = runTest {
        val phone = FakePhone(reachable = false)
        val courier = Courier(phone, MemoryPendingStore(), ids)
        courier.say("a")
        courier.say("b")
        phone.reachable = true
        phone.seen.clear()
        val one = async { courier.flush() }
        val two = async { courier.flush() }
        one.await(); two.await()
        assertEquals(listOf("a", "b"), phone.seen.map { (it as Say).text })
    }

    @Test
    fun `kept captures survive the watch restarting, under their ids`() = runTest {
        val file = Files.createTempDirectory("wear").resolve("pending.json").toFile()
        val phone = FakePhone(reachable = false)
        Courier(phone, FilePendingStore(file), ids).say("met Arjun")
        val again = Courier(phone, FilePendingStore(file), ids)
        assertEquals(listOf("wear:0"), again.pending.value.map { it.id })
        phone.reachable = true
        again.flush()
        assertTrue(FilePendingStore(file).load().isEmpty())
    }

    @Test
    fun `a damaged pending file reads as empty, never a crash`() {
        val file = Files.createTempFile("pending", ".json").toFile()
        file.writeText("{{{")
        assertTrue(FilePendingStore(file).load().isEmpty())
    }
}
