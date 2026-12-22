import 'package:flutter/services.dart';

/// Speech to words, on the device. What comes back is text the user can
/// read and fix; it is then sent exactly like typed text, so the server
/// tells a spoken question from a spoken note (invariant 9).
abstract interface class Dictation {
  /// Listen once, until the user falls silent or [stop]. [onWords] gets
  /// everything heard so far as it is heard: first empty, once the
  /// microphone is open. The words, or null when nothing was said; throws
  /// [DictationTrouble] when it could not listen.
  Future<String?> listen(void Function(String words) onWords);

  /// That was all: [listen] completes with what was heard.
  Future<void> stop();

  /// Never mind: the microphone closes and [listen] completes with null.
  Future<void> cancel();
}

/// Why there was no listening, in words for the user.
enum DictationTrouble implements Exception {
  unavailable('This phone has no speech recognizer. Type it instead.'),
  refused('I need the microphone to hear you. You can allow it for relationOs '
      "in your phone's settings, or type it here."),
  failed('I could not listen just now. Try again, or type it here.');

  const DictationTrouble(this.message);
  final String message;
}

/// Android's own recognizer, heard from inside the app (`SpeechLink`), the
/// one the watch uses too. The app gets words, never any audio.
final class SystemDictation implements Dictation {
  const SystemDictation();

  static const channel = MethodChannel('app.relationos/dictation');

  @override
  Future<String?> listen(void Function(String words) onWords) async {
    channel.setMethodCallHandler((call) async {
      if (call.method == 'words') onWords(call.arguments as String);
    });
    try {
      final heard = (await channel.invokeMethod<String>('listen'))?.trim();
      return heard == null || heard.isEmpty ? null : heard;
    } on PlatformException catch (e) {
      throw DictationTrouble.values.asNameMap()[e.code] ?? DictationTrouble.failed;
    }
  }

  @override
  Future<void> stop() => channel.invokeMethod<void>('stop');

  @override
  Future<void> cancel() => channel.invokeMethod<void>('cancel');
}
