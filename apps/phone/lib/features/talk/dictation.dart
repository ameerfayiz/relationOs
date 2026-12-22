import 'package:flutter/services.dart';

/// Speech to words, on the device. What comes back is text the user can
/// read and fix; it is then sent exactly like typed text, so the server
/// tells a spoken question from a spoken note (invariant 9).
abstract interface class Dictation {
  /// Listen once. The words heard, or null when nothing was said or the
  /// user backed out. Throws [DictationUnavailable] on a phone without a
  /// speech recognizer.
  Future<String?> listen();
}

final class DictationUnavailable implements Exception {
  const DictationUnavailable();
}

/// Android's own recognizer (`MainActivity` opens it), the one the watch
/// uses too. The app never touches the microphone or any audio.
final class SystemDictation implements Dictation {
  const SystemDictation();

  static const channel = MethodChannel('app.relationos/dictation');

  @override
  Future<String?> listen() async {
    try {
      final heard = (await channel.invokeMethod<String>('listen'))?.trim();
      return heard == null || heard.isEmpty ? null : heard;
    } on PlatformException {
      throw const DictationUnavailable();
    }
  }
}
