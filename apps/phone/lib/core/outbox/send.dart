import '../api/api_client.dart';
import '../api/relation_api.dart';
import 'outbox.dart';

/// One capture to the server, typed or spoken: `POST /message` with the key
/// it was captured with (the server decides what it is).
Future<Json> sendCapture(RelationApi api, Capture capture) async =>
    (await api.message(capture.text, key: capture.key, revises: capture.revises)).raw;
