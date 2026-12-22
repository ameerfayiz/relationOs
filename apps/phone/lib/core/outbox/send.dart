import 'dart:io';

import '../api/api_client.dart';
import '../api/relation_api.dart';
import 'outbox.dart';

/// One capture to the server: typed text through `POST /message` (the
/// server decides what it is), a voice note through `/notes/audio` — each
/// with the key it was captured with.
Future<Json> sendCapture(RelationApi api, Capture capture) async {
  final path = capture.audioPath;
  if (path == null) {
    return (await api.message(capture.text!, key: capture.key, revises: capture.revises)).raw;
  }
  final note = await api.audioNote(await File(path).readAsBytes(), 'note.m4a', key: capture.key);
  return {...note.raw, 'intent': 'note'};
}
