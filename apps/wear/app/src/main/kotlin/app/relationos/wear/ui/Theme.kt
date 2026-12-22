package app.relationos.wear.ui

import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color
import androidx.wear.compose.material3.ColorScheme
import androidx.wear.compose.material3.MaterialTheme

/** The phone app's palette (apps/phone/lib/ui/theme.dart), on a watch's black. */
object Palette {
    val accent = Color(0xFFFFB59E)
    val face = Color(0xFF2A1A14)
    val cheek = Color(0xFFFF7F86)
    val mint = Color(0xFF9FE5C3)
    val lilac = Color(0xFFC9B6F2)
    val butter = Color(0xFFFFE08A)
}

private val scheme = ColorScheme(
    primary = Palette.accent,
    onPrimary = Palette.face,
    primaryContainer = Color(0xFF5A2E22),
    onPrimaryContainer = Color(0xFFFFE3D9),
    secondary = Palette.mint,
    onSecondary = Color(0xFF0E3324),
    secondaryContainer = Color(0xFF1F4A38),
    onSecondaryContainer = Color(0xFFDDF5EA),
    tertiary = Palette.lilac,
    onTertiary = Color(0xFF2A1F4A),
    tertiaryContainer = Color(0xFF3B2E66),
    onTertiaryContainer = Color(0xFFECE4FA),
)

@Composable
fun RelationTheme(content: @Composable () -> Unit) {
    MaterialTheme(colorScheme = scheme, content = content)
}
