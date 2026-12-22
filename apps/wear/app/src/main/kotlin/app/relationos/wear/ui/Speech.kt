package app.relationos.wear.ui

import android.app.RemoteInput
import android.content.Intent
import android.speech.RecognizerIntent
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.Composable
import androidx.compose.ui.platform.LocalContext
import androidx.wear.input.RemoteInputIntentHelper

private const val TYPED = "said"

/**
 * One tap to talk: the watch's own speech recognizer (the words go to the
 * phone as text; the watch keeps no audio). A watch without one gets the
 * system input sheet — voice, keyboard or a reply — and the same callback.
 */
@Composable
fun rememberTalk(prompt: String, onHeard: (String) -> Unit): () -> Unit {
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
