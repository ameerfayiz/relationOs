package app.relationos.wear.ui

import android.Manifest
import android.app.RemoteInput
import android.content.Intent
import android.speech.RecognizerIntent
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.Composable
import androidx.compose.ui.platform.LocalContext
import androidx.wear.input.RemoteInputIntentHelper
import app.relationos.speech.Ears

private const val TYPED = "said"

/**
 * One tap to talk: our own listening screen ([listen]) once the user allows
 * the microphone; the system's [sheet] on a watch whose recognizer only comes
 * with its own screen, or when the microphone was refused (it needs none).
 */
@Composable
fun rememberTalk(listen: () -> Unit, sheet: () -> Unit): () -> Unit {
    val context = LocalContext.current
    val ask = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { allowed ->
        if (allowed) listen() else sheet()
    }
    return {
        when {
            !Ears.available(context) -> sheet()
            Ears.allowed(context) -> listen()
            else -> ask.launch(Manifest.permission.RECORD_AUDIO)
        }
    }
}

/**
 * The system's own way to say something: its speech recognizer, or on a watch
 * without one the input sheet — voice, keyboard or a reply. Either way the
 * words come back as text; the watch keeps no audio.
 */
@Composable
fun rememberSpeechSheet(prompt: String, onHeard: (String) -> Unit): () -> Unit {
    val context = LocalContext.current
    val launcher = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        val data = result.data ?: return@rememberLauncherForActivityResult
        val words = data.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS)?.firstOrNull()
            ?: RemoteInput.getResultsFromIntent(data)?.getCharSequence(TYPED)?.toString()
        if (!words.isNullOrBlank()) onHeard(words)
    }
    return {
        val speech = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
            .putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            .putExtra(RecognizerIntent.EXTRA_PROMPT, prompt)
        launcher.launch(
            if (speech.resolveActivity(context.packageManager) != null) {
                speech
            } else {
                RemoteInputIntentHelper.createActionRemoteInputIntent().also {
                    RemoteInputIntentHelper.putRemoteInputsExtra(
                        it, listOf(RemoteInput.Builder(TYPED).setLabel(prompt).build()),
                    )
                }
            },
        )
    }
}
