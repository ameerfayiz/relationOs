// What one listen makes of a recognizer's callbacks, however it misbehaves.
// The phone compiles the same source (apps/speech), so this speaks for both.
package app.relationos.speech

import android.speech.SpeechRecognizer
import kotlin.random.Random
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

class HearingTest {
    private val words = mutableListOf<String>()
    private val ends = mutableListOf<Heard>()
    private val hearing = Hearing(words::add, ends::add)

    @Test fun `words grow as they are heard and the last answer wins`() {
        hearing.ready()
        hearing.soFar("met")
        hearing.soFar(" met arjun ")
        hearing.end("Met Arjun.")
        assertEquals(listOf("", "met", "met arjun"), words)
        assertEquals(listOf<Heard>(Heard.Words("Met Arjun.")), ends)
    }

    @Test fun `an empty last answer keeps what was heard`() {
        hearing.soFar("his knee surgery is next month")
        hearing.end("")
        assertEquals(listOf<Heard>(Heard.Words("his knee surgery is next month")), ends)
    }

    @Test fun `the network drops mid-sentence and the words stay`() {
        hearing.soFar("met Arjun")
        hearing.soFar(null)
        hearing.soFar("  ")
        hearing.failed(SpeechRecognizer.ERROR_NETWORK)
        assertEquals(listOf<Heard>(Heard.Words("met Arjun")), ends)
    }

    @Test fun `nothing said is silence, not trouble`() {
        for (code in listOf(SpeechRecognizer.ERROR_NO_MATCH, SpeechRecognizer.ERROR_SPEECH_TIMEOUT)) {
            Hearing({}, ends::add).failed(code)
        }
        assertEquals(listOf<Heard>(Heard.Silence, Heard.Silence), ends)
    }

    @Test fun `stopping before a word is silence whatever the recognizer calls it`() {
        hearing.ready()
        hearing.stop()
        hearing.failed(SpeechRecognizer.ERROR_CLIENT)
        assertEquals(listOf<Heard>(Heard.Silence), ends)
    }

    @Test fun `a closed microphone and a broken recognizer are told apart`() {
        Hearing({}, ends::add).failed(SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS)
        Hearing({}, ends::add).failed(SpeechRecognizer.ERROR_RECOGNIZER_BUSY)
        assertEquals(listOf(Heard.Refused, Heard.Failed), ends)
    }

    @Test fun `dropped, nobody hears of it again`() {
        hearing.soFar("never mind")
        hearing.drop()
        hearing.ready()
        hearing.soFar("never mind this")
        hearing.end("never mind this")
        hearing.failed(SpeechRecognizer.ERROR_CLIENT)
        assertEquals(listOf("never mind"), words)
        assertEquals(emptyList(), ends)
    }

    @Test fun `callbacks in any order end once and never lose a word`() = repeat(500) { seed ->
        val random = Random(seed)
        val live = mutableListOf<String>()
        val how = mutableListOf<Heard>()
        val h = Hearing(live::add, how::add)
        repeat(12) { n ->
            when (random.nextInt(6)) {
                0 -> h.ready()
                1, 2 -> h.soFar("word $n")
                3 -> h.stop()
                4 -> if (random.nextInt(3) == 0) h.end(listOf(null, "", " ").random(random))
                else -> if (random.nextInt(3) == 0) h.failed(random.nextInt(1, 14))
            }
        }
        h.end()
        assertEquals(1, how.size, "seed $seed")
        val last = live.lastOrNull { it.isNotEmpty() }
        if (last == null) assertTrue(how.single() !is Heard.Words, "seed $seed")
        else assertEquals(Heard.Words(last), how.single(), "seed $seed")
    }
}
