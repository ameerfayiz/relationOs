package app.relationos.wear.ui

import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.size
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.rotate
import androidx.compose.ui.graphics.drawscope.scale
import androidx.compose.ui.graphics.drawscope.translate
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp

/** Pip's moods, as the design names them. */
enum class Mood(val label: String) {
    IDLE("Pip"),
    LISTEN("Pip is listening"),
    HAPPY("Pip is happy"),
    THINK("Pip is thinking"),
    ALERT("Pip needs you"),
}

/**
 * Pip, the same drawing as the phone's (`pip.dart`, the design's 100×100
 * paths), bobbing gently. Ambient mode is the system's: this screen is never
 * shown always-on.
 */
@Composable
fun Pip(mood: Mood, modifier: Modifier = Modifier, size: Dp = 56.dp, color: Color = Palette.accent) {
    val bob by rememberInfiniteTransition(label = "pip").animateFloat(
        initialValue = -1.5f,
        targetValue = 1.5f,
        animationSpec = infiniteRepeatable(tween(1600, easing = LinearEasing), RepeatMode.Reverse),
        label = "bob",
    )
    Canvas(modifier.size(size).semantics { contentDescription = mood.label }) {
        scale(this.size.width / 100f, this.size.height / 100f, pivot = Offset.Zero) {
            translate(top = bob) { drawPip(mood, color) }
        }
    }
}

private fun DrawScope.drawPip(mood: Mood, color: Color) {
    val face = Palette.face
    val line = Stroke(width = 3.5f, cap = StrokeCap.Round)
    fun oval(x: Float, y: Float, rx: Float, ry: Float, c: Color) =
        drawOval(c, topLeft = Offset(x - rx, y - ry), size = Size(rx * 2, ry * 2))
    fun arc(x0: Float, y0: Float, cx: Float, cy: Float, x1: Float, y1: Float) =
        Path().apply { moveTo(x0, y0); quadraticTo(cx, cy, x1, y1) }

    // stem and leaf
    drawPath(Path().apply { moveTo(50f, 18f); cubicTo(52f, 10f, 58f, 7f, 64f, 8f) }, color,
        style = Stroke(width = 4f, cap = StrokeCap.Round))
    rotate(-20f, pivot = Offset(66f, 9f)) { oval(66f, 9f, 7f, 4.5f, color) }
    // body
    drawPath(Path().apply {
        moveTo(50f, 18f)
        cubicTo(74f, 18f, 90f, 34f, 90f, 56f)
        cubicTo(90f, 78f, 72f, 92f, 50f, 92f)
        cubicTo(28f, 92f, 10f, 78f, 10f, 56f)
        cubicTo(10f, 34f, 26f, 18f, 50f, 18f)
        close()
    }, color)
    // cheeks
    oval(28f, 64f, 7f, 4.5f, Palette.cheek.copy(alpha = .45f))
    oval(72f, 64f, 7f, 4.5f, Palette.cheek.copy(alpha = .45f))

    when (mood) {
        Mood.IDLE -> {
            oval(38f, 52f, 4.5f, 6.5f, face)
            oval(62f, 52f, 4.5f, 6.5f, face)
            drawPath(arc(44f, 66f, 50f, 72f, 56f, 66f), face, style = line)
        }
        Mood.LISTEN -> {
            oval(38f, 47f, 5f, 7f, face)
            oval(62f, 47f, 5f, 7f, face)
            drawCircle(Color.White, 1.8f, Offset(39.5f, 44f))
            drawCircle(Color.White, 1.8f, Offset(63.5f, 44f))
            oval(50f, 68f, 4.5f, 5f, face)
        }
        Mood.HAPPY -> {
            val thick = Stroke(width = 4f, cap = StrokeCap.Round)
            drawPath(arc(31f, 53f, 38f, 44f, 45f, 53f), face, style = thick)
            drawPath(arc(55f, 53f, 62f, 44f, 69f, 53f), face, style = thick)
            drawPath(arc(40f, 63f, 50f, 75f, 60f, 63f).apply { close() }, face)
        }
        Mood.THINK -> {
            oval(43f, 50f, 4.5f, 6f, face)
            oval(66f, 50f, 4.5f, 6f, face)
            drawLine(face, Offset(45f, 68f), Offset(57f, 68f), strokeWidth = 3.5f, cap = StrokeCap.Round)
        }
        Mood.ALERT -> {
            drawCircle(face, 6.5f, Offset(38f, 50f))
            drawCircle(face, 6.5f, Offset(62f, 50f))
            drawCircle(Color.White, 2f, Offset(40f, 47.5f))
            drawCircle(Color.White, 2f, Offset(64f, 47.5f))
            drawPath(arc(44f, 66f, 50f, 62f, 56f, 66f), face, style = line)
        }
    }
}
