import 'dart:math';

final _random = Random.secure();

/// A fresh Idempotency-Key for one user action: `app:` + 128 random bits.
///
/// Made ONCE, when the user acts (a note captured, a chip tapped), and kept
/// with that action through every retry — so the server writes it once
/// however many times the network makes the app send it.
String newActionKey() {
  final hex = StringBuffer('app:');
  for (var i = 0; i < 16; i++) {
    hex.write(_random.nextInt(256).toRadixString(16).padLeft(2, '0'));
  }
  return hex.toString();
}
