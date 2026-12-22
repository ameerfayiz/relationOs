package app.relationos.wear

import app.relationos.protocol.Card
import app.relationos.protocol.Courier
import app.relationos.protocol.Done
import app.relationos.protocol.MemoryPendingStore
import app.relationos.protocol.Phone
import app.relationos.protocol.Refresh
import app.relationos.protocol.Reply
import app.relationos.protocol.Request
import app.relationos.protocol.Say
import app.relationos.protocol.Shelf
import app.relationos.protocol.Show
import app.relationos.protocol.Status
import java.io.File
import java.nio.file.Files
import kotlin.test.AfterTest
import kotlin.test.BeforeTest
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertIs
import kotlin.test.assertTrue
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain

@OptIn(ExperimentalCoroutinesApi::class)
class WatchModelTest {
    private val dispatcher = StandardTestDispatcher()
    private val examples = File(requireNotNull(System.getProperty("protocol.examples")))

    @BeforeTest fun main() = Dispatchers.setMain(dispatcher)
    @AfterTest fun reset() = Dispatchers.resetMain()

    private class Recorder(var reachable: Boolean = true) : Phone {
        val seen = mutableListOf<Request>()
        var gate: CompletableDeferred<Unit>? = null
        override suspend fun send(request: Request): Reply? {
            seen += request
            gate?.await()
            return if (reachable) Reply(request.id, Status.DONE) else null
        }
    }

    private fun store() = TodayStore(Files.createTempDirectory("t").resolve("today.json").toFile())

    @Test
    fun `opening the app takes the phone's last today, sends what was kept, then asks for a fresh today`() =
        runTest(dispatcher) {
            val phone = Recorder(reachable = false)
            val courier = Courier(phone, MemoryPendingStore())
            courier.say("met Arjun")
            phone.reachable = true
            phone.seen.clear()
            val today = store()
            val model = WatchModel(courier, today) { File(examples, "today.json").readText() }
            model.open()
            advanceUntilIdle()
            assertEquals(2, model.today.value!!.items.size)
            assertIs<Say>(phone.seen[0])
            assertIs<Refresh>(phone.seen[1])
            assertTrue(model.pending.value.isEmpty())
        }

    @Test
    fun `a list is asked for by name, and a tick from it is an ordinary action`() = runTest(dispatcher) {
        val phone = Recorder()
        val model = WatchModel(Courier(phone, MemoryPendingStore()), store()) { null }
        model.show(Shelf.WEEK)
        advanceUntilIdle()
        assertEquals(Shelf.WEEK, (phone.seen.single() as Show).what)
        assertTrue(model.reading.value)
        model.act { Done(it, factId = 5) }
        advanceUntilIdle()
        assertFalse(model.reading.value)
        // never kept: a list asked for with no phone is just not there
        phone.reachable = false
        model.show(Shelf.TODOS)
        advanceUntilIdle()
        assertEquals(Status.OFFLINE, (model.outcome.value as Outcome.Answered).reply.status)
        assertTrue(model.pending.value.isEmpty())
    }

    @Test
    fun `brief me asks for the page, from a list or from today, and is never kept`() = runTest(dispatcher) {
        val phone = Recorder()
        val model = WatchModel(Courier(phone, MemoryPendingStore()), store()) { null }
        model.show(Shelf.PEOPLE)
        advanceUntilIdle()
        model.brief(2)
        advanceUntilIdle()
        assertEquals(2L, (phone.seen.last() as Card).entityId)
        assertTrue(model.reading.value)
        phone.reachable = false
        model.brief(2)
        advanceUntilIdle()
        assertEquals(Status.OFFLINE, (model.outcome.value as Outcome.Answered).reply.status)
        assertTrue(model.pending.value.isEmpty())
    }

    @Test
    fun `an action shows working until the phone answers, then its reply`() = runTest(dispatcher) {
        val phone = Recorder().apply { gate = CompletableDeferred() }
        val model = WatchModel(Courier(phone, MemoryPendingStore()), store()) { null }
        model.act { Done(it, factId = 5) }
        assertEquals(Outcome.Working, model.outcome.value)
        advanceUntilIdle()
        assertEquals(Outcome.Working, model.outcome.value)
        phone.gate!!.complete(Unit)
        advanceUntilIdle()
        assertEquals(Status.DONE, (model.outcome.value as Outcome.Answered).reply.status)
    }

    @Test
    fun `a note said far from the phone answers kept, and waits on the watch`() = runTest(dispatcher) {
        val model = WatchModel(Courier(Recorder(reachable = false), MemoryPendingStore()), store()) { null }
        model.say("Meera's surgery is on Friday")
        advanceUntilIdle()
        assertEquals(Status.KEPT, (model.outcome.value as Outcome.Answered).reply.status)
        assertEquals(1, model.pending.value.size)
    }
}
