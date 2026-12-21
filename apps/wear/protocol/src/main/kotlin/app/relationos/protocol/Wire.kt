package app.relationos.protocol

import java.security.SecureRandom
import kotlinx.serialization.SerializationException
import kotlinx.serialization.json.Json

/** The one JSON spelling of the protocol, both directions. */
object Wire {
    val json = Json {
        classDiscriminator = "op"
        // v1 may grow fields (README: additive only); a watch ignores what it does not know.
        ignoreUnknownKeys = true
        encodeDefaults = true
        explicitNulls = true
    }

    fun encode(request: Request): String = json.encodeToString(Request.serializer(), request)
    fun encode(reply: Reply): String = json.encodeToString(Reply.serializer(), reply)
    fun encode(today: Today): String = json.encodeToString(Today.serializer(), today)

    fun request(text: String): Request = json.decodeFromString(Request.serializer(), text)

    /** Null for bytes that are not a reply — a watch never crashes on its phone. */
    fun reply(text: String): Reply? = parse { json.decodeFromString(Reply.serializer(), text) }

    fun today(text: String): Today? = parse { json.decodeFromString(Today.serializer(), text) }

    private inline fun <T> parse(block: () -> T): T? = try {
        block()
    } catch (_: SerializationException) {
        null
    } catch (_: IllegalArgumentException) {
        null
    }
}

/** `wear:` + 128 random bits: made when the user acts, the request's Idempotency-Key. */
object Ids {
    private val random = SecureRandom()

    fun next(): String {
        val bytes = ByteArray(16).also(random::nextBytes)
        return "wear:" + bytes.joinToString("") { "%02x".format(it) }
    }
}
