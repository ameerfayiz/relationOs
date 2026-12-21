package app.relationos.protocol

import java.io.File
import kotlinx.serialization.builtins.ListSerializer
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

/** The phone, as the watch reaches it. */
fun interface Phone {
    /**
     * Send one request and wait for its reply. Null when no phone answered —
     * none reachable, or no reply in time (it may still be working: a capture
     * is sent again later under the same id, which the server saves once).
     */
    suspend fun send(request: Request): Reply?
}

/** Where the watch keeps what it could not hand over yet. */
interface PendingStore {
    fun load(): List<Say>
    fun save(pending: List<Say>)
}

class MemoryPendingStore(initial: List<Say> = emptyList()) : PendingStore {
    private var items = initial
    override fun load() = items
    override fun save(pending: List<Say>) {
        items = pending
    }
}

/** One JSON file, replaced whole (write then rename); an unreadable one is empty. */
class FilePendingStore(private val file: File) : PendingStore {
    private val serializer = ListSerializer(Say.serializer())

    override fun load(): List<Say> = try {
        if (file.exists()) Wire.json.decodeFromString(serializer, file.readText()) else emptyList()
    } catch (_: Exception) {
        emptyList()
    }

    override fun save(pending: List<Say>) {
        val tmp = File(file.parentFile, file.name + ".tmp")
        tmp.writeText(Wire.json.encodeToString(serializer, pending))
        if (!tmp.renameTo(file)) {
            file.delete()
            tmp.renameTo(file)
        }
    }
}

/**
 * Carries the user's actions to the phone — the watch's outbox, the phone
 * outbox's twin one hop earlier.
 *
 * Everything SAID is kept on the watch first and handed over in the order it
 * was said (a pronoun in the second note needs the person the first one
 * named); only the phone's reply releases it. The phone answers `kept` when
 * it is offline itself, so a capture is never lost between the two outboxes.
 * A one-tap action is not kept: it acts on what the wrist showed a moment
 * ago, so with no phone it answers `offline` and the user taps again later.
 */
class Courier(
    private val phone: Phone,
    private val store: PendingStore,
    private val ids: () -> String = Ids::next,
) {
    private val lock = Mutex()
    private val _pending = MutableStateFlow(store.load())

    /** Captures still on the watch. */
    val pending: StateFlow<List<Say>> = _pending.asStateFlow()

    /** Say something. `kept` when the phone could not take it yet. */
    suspend fun say(text: String): Reply {
        val words = text.trim()
        val request = Say(ids(), words)
        if (words.isEmpty()) return Reply(request.id, Status.REFUSED)
        lock.withLock {
            keep(_pending.value + request)
        }
        return flush()[request.id] ?: Reply(request.id, Status.KEPT)
    }

    /** A one-tap action; `offline` when no phone answered. */
    suspend fun act(make: (id: String) -> Request): Reply {
        val request = make(ids())
        return phone.send(request) ?: Reply(request.id, Status.OFFLINE)
    }

    /**
     * Hand every kept capture to the phone, oldest first; stops at the first
     * one the phone could not take (the rest wait behind it). The replies, by id.
     */
    suspend fun flush(): Map<String, Reply> = lock.withLock {
        val replies = mutableMapOf<String, Reply>()
        for (request in _pending.value) {
            val reply = phone.send(request)
            // `offline` from the phone = it never took it: keep it, in order.
            if (reply == null || reply.status == Status.OFFLINE) break
            replies[request.id] = reply
            keep(_pending.value - request)
        }
        replies
    }

    private fun keep(pending: List<Say>) {
        store.save(pending)
        _pending.value = pending
    }
}
