package app.relationos.protocol

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

/**
 * The watch ↔ phone protocol, v1 (`apps/protocol/README.md`): the messages
 * the watch sends and reads. The examples in `apps/protocol/v1` are the
 * contract — the phone's relay tests answer in their shapes, this module's
 * tests read and write them.
 *
 * Everything shown on the wrist is text the server or the phone wrote; the
 * watch computes nothing from it.
 */
object Paths {
    const val REQUEST = "/relationos/v1/request"
    const val REPLY = "/relationos/v1/reply"
    const val TODAY = "/relationos/v1/today"

    /** The DataItem key today's JSON is stored under. */
    const val TODAY_KEY = "json"

    /** The capability the phone app declares; the watch finds it by this. */
    const val PHONE_CAPABILITY = "relationos_phone"

    const val VERSION = 1
}

/** One thing the user did on the watch. `id` is its Idempotency-Key at the server. */
@Serializable
sealed interface Request {
    val id: String
}

/** Anything spoken: the server decides if it is a note, a question, a correction. */
@Serializable
@SerialName("say")
data class Say(override val id: String, val text: String) : Request

/** A to-do done — this time, or for good (`series`, a repeating one). */
@Serializable
@SerialName("done")
data class Done(
    override val id: String,
    @SerialName("fact_id") val factId: Long,
    val series: Boolean = false,
) : Request

@Serializable
@SerialName("snooze")
data class Snooze(
    override val id: String,
    @SerialName("fact_id") val factId: Long,
    val by: SnoozeBy,
) : Request

@Serializable
enum class SnoozeBy {
    @SerialName("1h") HOUR,
    @SerialName("tomorrow") TOMORROW,
}

/** "I called / messaged / met them", one tap. */
@Serializable
@SerialName("touch")
data class Touch(
    override val id: String,
    @SerialName("entity_id") val entityId: Long,
    val channel: Channel,
) : Request

/** The server's touch channels the watch offers. */
@Serializable
enum class Channel {
    @SerialName("call") CALL,
    @SerialName("message") MESSAGE,
    @SerialName("met") MET,
}

/** "Not this week": no nudge about them for `days`. */
@Serializable
@SerialName("quiet")
data class Quiet(
    override val id: String,
    @SerialName("entity_id") val entityId: Long,
    val days: Int,
) : Request

/** The answer to "which X?" — a candidate, or null for someone new. */
@Serializable
@SerialName("select")
data class Select(
    override val id: String,
    @SerialName("reference_id") val referenceId: Long,
    @SerialName("candidate_id") val candidateId: Long?,
) : Request

/** Publish today again. */
@Serializable
@SerialName("refresh")
data class Refresh(override val id: String) : Request

/** Read a list aloud, so to speak: the reply's lines, and what a tap can finish. */
@Serializable
@SerialName("show")
data class Show(override val id: String, val what: Shelf) : Request

/** The lists the phone has a screen for and the wrist a button. */
@Serializable
enum class Shelf {
    @SerialName("todos") TODOS,
    @SerialName("week") WEEK,
    @SerialName("routines") ROUTINES,
    @SerialName("people") PEOPLE,
    @SerialName("things") THINGS,
}

/** One person's or thing's page: "brief me". */
@Serializable
@SerialName("card")
data class Card(
    override val id: String,
    @SerialName("entity_id") val entityId: Long,
) : Request

/** The phone's answer to one request (same `id`). */
@Serializable
data class Reply(
    val id: String,
    val status: Status,
    val message: String? = null,
    val lines: List<String> = emptyList(),
    val offers: List<Offer> = emptyList(),
    val question: Question? = null,
    val answer: String? = null,
    val entries: List<Entry> = emptyList(),
)

@Serializable
enum class Status {
    /** Written, or answered. */
    @SerialName("done") DONE,
    /** The note waits on [Reply.question]: nothing is saved until the user picks. */
    @SerialName("ask") ASK,
    /** In an outbox (the phone's, or the watch's own): it goes out by itself. */
    @SerialName("kept") KEPT,
    /** A one-tap action nobody could reach the server for. Not kept. */
    @SerialName("offline") OFFLINE,
    /** The server said no; [Reply.message] says why. */
    @SerialName("refused") REFUSED,
    /** The phone app is signed out. */
    @SerialName("signed_out") SIGNED_OUT,
}

/** A to-do the saved note may have finished: offered, never closed by itself. */
@Serializable
data class Offer(@SerialName("fact_id") val factId: Long, val text: String)

/** Someone or something with a page to open ([Card]). */
@Serializable
data class Entry(@SerialName("entity_id") val entityId: Long, val text: String)

/** "Which Arjun did you mean?" */
@Serializable
data class Question(
    @SerialName("reference_id") val referenceId: Long,
    val reference: String,
    val transcript: String? = null,
    @SerialName("allow_new") val allowNew: Boolean,
    val candidates: List<Candidate>,
)

@Serializable
data class Candidate(val id: Long, val name: String, val hint: String? = null)

/** What the phone's Today shows, cut to the wrist. */
@Serializable
data class Today(
    val version: Int,
    @SerialName("signed_in") val signedIn: Boolean,
    val waiting: Int = 0,
    val questions: List<Question> = emptyList(),
    val items: List<Item> = emptyList(),
)

@Serializable
data class Item(
    @SerialName("kind") val kindName: String,
    @SerialName("entity_id") val entityId: Long? = null,
    val entity: String? = null,
    val lead: String,
    val lines: List<String> = emptyList(),
    @SerialName("fact_id") val factId: Long? = null,
    val repeats: Boolean = false,
) {
    /** A kind this watch does not know (a newer phone) is shown, with no buttons. */
    val kind: Kind get() = Kind.entries.firstOrNull { it.wire == kindName } ?: Kind.OTHER
}

enum class Kind(val wire: String?) {
    REMINDER("reminder"),
    MEETING("meeting"),
    REACH("reach"),
    DATE("date"),
    SUGGEST("suggest"),
    OTHER(null),
}
