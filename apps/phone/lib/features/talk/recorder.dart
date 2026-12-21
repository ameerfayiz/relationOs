import 'dart:io';

import 'package:record/record.dart';

/// Voice capture. The server transcribes (`POST /notes/audio`); the phone
/// only records a file, which waits in the outbox until it is delivered.
abstract interface class VoiceRecorder {
  /// Start recording into a new file named for [key]. False when the user
  /// has not allowed the microphone.
  Future<bool> start(String key);

  /// Stop; the recorded file, or null when nothing was recorded.
  Future<String?> stop();

  /// Stop and throw the recording away.
  Future<void> cancel();
}

/// The device microphone: AAC in an .m4a, mono, speech-sized.
final class DeviceRecorder implements VoiceRecorder {
  DeviceRecorder(this.directory);

  /// Where recordings wait for delivery (inside the app's own files).
  final Directory directory;
  final AudioRecorder _recorder = AudioRecorder();

  @override
  Future<bool> start(String key) async {
    if (!await _recorder.hasPermission()) return false;
    await directory.create(recursive: true);
    final safe = key.replaceAll(RegExp('[^A-Za-z0-9]'), '_');
    await _recorder.start(
        const RecordConfig(encoder: AudioEncoder.aacLc, numChannels: 1, bitRate: 64000),
        path: '${directory.path}/$safe.m4a');
    return true;
  }

  @override
  Future<String?> stop() => _recorder.stop();

  @override
  Future<void> cancel() => _recorder.cancel();
}
