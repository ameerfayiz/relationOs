import 'package:material_ui/material_ui.dart';

/// A tone pairs a text colour with the soft wash it sits on (the design's
/// coral, mint, purple, yellow and blue cards and chips).
@immutable
final class Tone {
  const Tone(this.ink, this.wash);
  final Color ink;
  final Color wash;
}

/// The design's tokens: one place, every screen reads them from here.
abstract final class Palette {
  static const background = Color(0xFFFBF7FD);
  static const surface = Color(0xFFFFFFFF);
  static const ink = Color(0xFF221D2B);
  static const muted = Color(0xFF6A6275);
  static const chip = Color(0xFFF3EEF7);
  static const line = Color(0xFFF0E9F5);
  static const ring = Color(0xFFEEE5F4);
  static const focus = Color(0xFF8E6FD1);
  static const pipFace = Color(0xFF2A1A14);
  static const cheek = Color(0xFFFF7F86);

  /// Pip's body and the talk button: the user's accent.
  static const accent = Color(0xFFFFB59E);
  static const accents = [accent, mintPip, Color(0xFFC9B6F2), sun];

  /// Pip on a mint card; a routine's day that is done.
  static const mintPip = Color(0xFF9FE5C3);

  /// Pip on a yellow card.
  static const sun = Color(0xFFFFE08A);

  static const purple = Tone(Color(0xFF4F3A86), Color(0xFFECE4FA));
  static const coral = Tone(Color(0xFF8A3B22), Color(0xFFFFE3D9));
  static const mint = Tone(Color(0xFF1F6146), Color(0xFFDDF5EA));
  static const yellow = Tone(Color(0xFF7A5A00), Color(0xFFFFF3CC));
  static const blue = Tone(Color(0xFF1F4E7A), Color(0xFFDDEEFF));

  /// The one tile in the accent: "Met".
  static const met = Tone(pipFace, accent);

  /// An empty tick ring.
  static const tick = Color(0xFFB9A2EC);

  /// A quiet chip, or (filled) the one dark button on a coloured card.
  static const plain = Tone(ink, chip);
}

abstract final class Radii {
  static const card = 24.0;
  static const pill = 999.0;
}

/// Text styles by role. Nunito is bundled (assets/fonts, OFL).
abstract final class Txt {
  static const family = 'Nunito';

  static const title = TextStyle(
      fontFamily: family, fontSize: 28, fontWeight: FontWeight.w900,
      color: Palette.ink, height: 1.15);
  static const heading = TextStyle(
      fontFamily: family, fontSize: 20, fontWeight: FontWeight.w900,
      color: Palette.ink, height: 1.2);
  static const body = TextStyle(
      fontFamily: family, fontSize: 16, fontWeight: FontWeight.w700,
      color: Palette.ink, height: 1.35);
  static const strong = TextStyle(
      fontFamily: family, fontSize: 16, fontWeight: FontWeight.w800,
      color: Palette.ink, height: 1.35);
  static const small = TextStyle(
      fontFamily: family, fontSize: 14, fontWeight: FontWeight.w700,
      color: Palette.muted, height: 1.35);

  /// A row in a card: what it is, and the line under it.
  static const row = TextStyle(
      fontFamily: family, fontSize: 16, fontWeight: FontWeight.w900,
      color: Palette.ink, height: 1.3);
  static const sub = TextStyle(
      fontFamily: family, fontSize: 13, fontWeight: FontWeight.w700,
      color: Palette.muted, height: 1.35);

  /// The uppercase section label ("REMINDERS").
  static const label = TextStyle(
      fontFamily: family, fontSize: 13, fontWeight: FontWeight.w900,
      color: Palette.muted, letterSpacing: 1.3);
}

ThemeData buildTheme() {
  final scheme = ColorScheme.fromSeed(
    seedColor: Palette.purple.ink,
    surface: Palette.background,
    primary: Palette.purple.ink,
  );
  return ThemeData(
    colorScheme: scheme,
    scaffoldBackgroundColor: Palette.background,
    fontFamily: Txt.family,
    textTheme: const TextTheme(
      headlineMedium: Txt.title,
      titleLarge: Txt.heading,
      bodyLarge: Txt.body,
      bodyMedium: Txt.body,
      bodySmall: Txt.small,
      labelLarge: Txt.strong,
    ),
    appBarTheme: const AppBarTheme(
      backgroundColor: Palette.background,
      foregroundColor: Palette.ink,
      elevation: 0,
      scrolledUnderElevation: 0,
      centerTitle: false,
      titleTextStyle: Txt.heading,
    ),
    inputDecorationTheme: InputDecorationTheme(
      filled: true,
      fillColor: Palette.surface,
      hintStyle: Txt.small,
      contentPadding: const EdgeInsets.symmetric(horizontal: 18, vertical: 16),
      border: OutlineInputBorder(
          borderRadius: BorderRadius.circular(Radii.card),
          borderSide: const BorderSide(color: Palette.ring)),
      enabledBorder: OutlineInputBorder(
          borderRadius: BorderRadius.circular(Radii.card),
          borderSide: const BorderSide(color: Palette.ring)),
      focusedBorder: OutlineInputBorder(
          borderRadius: BorderRadius.circular(Radii.card),
          borderSide: const BorderSide(color: Palette.focus, width: 2)),
    ),
    snackBarTheme: SnackBarThemeData(
      behavior: SnackBarBehavior.floating,
      backgroundColor: Palette.ink,
      contentTextStyle: Txt.body.copyWith(color: Colors.white),
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
    ),
    splashFactory: InkSparkle.splashFactory,
  );
}
