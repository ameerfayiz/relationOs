package app.relationos.speech

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer

/** How one listen ended. */
sealed interface Heard {
    data class Words(val text: String) : Heard
    data object Silence : Heard

    /** The user has not let the app use the microphone. */
    data object Refused : Heard
    data object Failed : Heard
}

/**
 * What one listen makes of the recognizer's callbacks. It ends exactly once,
 * and words already heard are never lost to a late error, an empty last
 * answer or a recognizer that never gives one.
 */
class Hearing(private val onWords: (String) -> Unit, private val onEnd: (Heard) -> Unit) {
    private var words = ""
    private var stopping = false
    private var over = false

    /** The microphone is open: the first (empty) words say so. */
    fun ready() {
        if (!over) onWords(words)
    }

    fun soFar(text: String?) {
        if (over || text.isNullOrBlank()) return
        words = text.trim()
        onWords(words)
    }

    /** The user asked for the end: from here on silence is not a failure. */
    fun stop() {
        stopping = true
    }

    fun end(text: String? = null) =
        finish(if (text.isNullOrBlank()) Heard.Silence else Heard.Words(text.trim()))

    fun failed(code: Int) = finish(
        when {
            stopping || code == SpeechRecognizer.ERROR_NO_MATCH ||
                code == SpeechRecognizer.ERROR_SPEECH_TIMEOUT -> Heard.Silence
            code == SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS -> Heard.Refused
            else -> Heard.Failed
        },
    )

    /** Nothing more is said to anyone. */
    fun drop() {
        over = true
    }

    private fun finish(how: Heard) {
        if (over) return
        over = true
        onEnd(if (how !is Heard.Words && words.isNotEmpty()) Heard.Words(words) else how)
    }
}

/**
 * Android's own speech recognizer, heard from inside our own screen instead
 * of Google's popup. The phone and the watch both compile this one file. The
 * audio goes from the microphone to the recognizer; the app gets only words.
 * Main thread only, as the recognizer demands; one listen at a time.
 */
class Ears(private val context: Context) {
    private val main = Handler(Looper.getMainLooper())
    private var recognizer: SpeechRecognizer? = null
    private var hearing: Hearing? = null

    /** [onWords] gets everything heard so far, first empty once the microphone is open. */
    fun listen(onWords: (String) -> Unit, onEnd: (Heard) -> Unit) {
        cancel()
        val mine = Hearing(onWords) { how ->
            close()
            onEnd(how)
        }
        hearing = mine
        recognizer = SpeechRecognizer.createSpeechRecognizer(context).apply {
            setRecognitionListener(Listener(mine))
            startListening(
                Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
                    .putExtra(
                        RecognizerIntent.EXTRA_LANGUAGE_MODEL,
                        RecognizerIntent.LANGUAGE_MODEL_FREE_FORM,
                    )
                    .putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true),
            )
        }
    }

    /** That was all: the last words follow, or what was heard so far does. */
    fun stop() {
        val mine = hearing ?: return
        mine.stop()
        recognizer?.stopListening()
        main.postDelayed({ mine.end() }, LAST_WORDS_MS)
    }

    /** Never mind: the microphone closes and nobody hears of it. */
    fun cancel() {
        hearing?.drop()
        close()
    }

    private fun close() {
        main.removeCallbacksAndMessages(null)
        recognizer?.destroy()
        recognizer = null
        hearing = null
    }

    private class Listener(private val hearing: Hearing) : RecognitionListener {
        override fun onReadyForSpeech(params: Bundle?) = hearing.ready()
        override fun onPartialResults(partial: Bundle?) = hearing.soFar(first(partial))
        override fun onResults(results: Bundle?) = hearing.end(first(results))
        override fun onError(error: Int) = hearing.failed(error)
        override fun onBeginningOfSpeech() = Unit
        override fun onRmsChanged(rmsdB: Float) = Unit
        override fun onBufferReceived(buffer: ByteArray?) = Unit
        override fun onEndOfSpeech() = Unit
        override fun onEvent(eventType: Int, params: Bundle?) = Unit

        private fun first(b: Bundle?) =
            b?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull()
    }

    companion object {
        private const val LAST_WORDS_MS = 2_500L

        fun available(context: Context) = SpeechRecognizer.isRecognitionAvailable(context)

        fun allowed(context: Context) =
            context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) ==
                PackageManager.PERMISSION_GRANTED
    }
}
