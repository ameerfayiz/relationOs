package app.relationos.wear.ui

import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.LinearOutSlowInEasing
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LifecycleEventEffect
import androidx.wear.compose.material3.IconButton
import androidx.wear.compose.material3.IconButtonDefaults
import androidx.wear.compose.material3.MaterialTheme
import androidx.wear.compose.material3.Text
import app.relationos.speech.Ears
import app.relationos.speech.Heard
import app.relationos.wear.R

/**
 * Pip, all ears: the words show up as they are heard, and go off once the
 * user stops or falls silent. Swiping it away forgets them; the microphone
 * closes with the screen.
 */
@Composable
fun ListenScreen(onHeard: (String) -> Unit, onSilence: () -> Unit, onTrouble: () -> Unit) {
    val context = LocalContext.current
    val view = LocalView.current
    val ears = remember { Ears(context) }
    var words by remember { mutableStateOf<String?>(null) } // null until the microphone is open
    var stopping by remember { mutableStateOf(false) }
    val end by rememberUpdatedState { how: Heard ->
        when (how) {
            is Heard.Words -> onHeard(how.text)
            Heard.Silence -> onSilence()
            Heard.Refused, Heard.Failed -> onTrouble()
        }
    }
    DisposableEffect(ears) {
        view.keepScreenOn = true
        ears.listen(onWords = { words = it }, onEnd = { end(it) })
        onDispose {
            ears.cancel()
            view.keepScreenOn = false
        }
    }
    LifecycleEventEffect(Lifecycle.Event.ON_STOP) { ears.stop() }

    val open = words != null && !stopping
    Column(
        modifier = Modifier.fillMaxSize().padding(horizontal = 26.dp, vertical = 16.dp),
        horizontalAlignment = Alignment.CenterHorizontally,
        verticalArrangement = Arrangement.spacedBy(4.dp, Alignment.CenterVertically),
    ) {
        Box(contentAlignment = Alignment.Center) {
            if (open) Rings()
            Pip(if (open) Mood.LISTEN else Mood.THINK, size = 46.dp)
        }
        Text(
            stringResource(if (open) R.string.listening else R.string.one_moment),
            style = MaterialTheme.typography.labelSmall,
            color = Palette.accent,
        )
        val said = rememberScrollState()
        LaunchedEffect(words) { said.scrollTo(Int.MAX_VALUE) } // the latest words in view
        Text(
            words?.takeIf { it.isNotEmpty() }?.let { "“$it”" } ?: stringResource(R.string.listening_prompt),
            modifier = Modifier.weight(1f, fill = false).fillMaxWidth().verticalScroll(said),
            style = MaterialTheme.typography.bodyMedium,
            textAlign = TextAlign.Center,
        )
        val stop = stringResource(R.string.stop)
        IconButton(
            onClick = { stopping = true; ears.stop() },
            enabled = open,
            colors = IconButtonDefaults.filledIconButtonColors(),
            modifier = Modifier.size(48.dp).semantics { contentDescription = stop },
        ) {
            Box(Modifier.size(16.dp).background(MaterialTheme.colorScheme.onPrimary, RoundedCornerShape(4.dp)))
        }
    }
}

/** Two rings going out from Pip, half a beat apart (the design's ripple). */
@Composable
private fun Rings() {
    val clock by rememberInfiniteTransition(label = "rings").animateFloat(
        initialValue = 0f,
        targetValue = 1f,
        animationSpec = infiniteRepeatable(tween(1800, easing = LinearEasing)),
        label = "out",
    )
    Canvas(Modifier.size(60.dp)) {
        for (offset in listOf(0f, .5f)) {
            val out = LinearOutSlowInEasing.transform((clock + offset) % 1f)
            val scale = .7f + .8f * out
            drawCircle(
                Palette.accent.copy(alpha = .7f * (1 - out)),
                radius = size.minDimension / 2 * scale,
                style = Stroke(1.5.dp.toPx() * scale),
            )
        }
    }
}
