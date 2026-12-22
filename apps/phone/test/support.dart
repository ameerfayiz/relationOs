import 'dart:convert';
import 'dart:io';

import 'package:http/http.dart' as http;
import 'package:flutter_test/flutter_test.dart';
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:relationos/app/services.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/core/api/credential.dart';
import 'package:relationos/core/api/relation_api.dart';
import 'package:relationos/core/auth/account.dart';
import 'package:relationos/core/changes.dart';
import 'package:relationos/core/outbox/outbox.dart';
import 'package:relationos/core/outbox/send.dart';
import 'package:relationos/features/talk/composer.dart';
import 'package:relationos/features/talk/dictation.dart';
import 'package:relationos/features/you/files.dart';

/// A real server answer, written by `python -m tests.test_app_contract`.
Json fixture(String name) =>
    jsonDecode(File('test/fixtures/$name.json').readAsStringSync()) as Json;

List<String> fixtureNames() => [
      for (final f in Directory('test/fixtures').listSync())
        if (f.path.endsWith('.json')) f.uri.pathSegments.last.replaceAll('.json', ''),
    ]..sort();

/// A request the fake server saw.
final class Seen {
  Seen(this.method, this.path, this.query, this.headers, this.body);
  final String method;
  final String path;
  final Map<String, String> query;
  final Map<String, String> headers;
  final Object? body;

  String? get key => headers[ApiClient.idempotencyHeader];
}

/// The server, as far as the app can tell: each route answers its fixture
/// (or what a test put in [answers]); every request is recorded.
class FakeServer {
  FakeServer();

  final List<Seen> seen = [];

  /// `"METHOD /path"` → a JSON answer, a status code to fail with, or a
  /// function of the request.
  final Map<String, Object> answers = {
    'GET /v1/due-briefings': fixture('due_briefings'),
    'GET /v1/references': fixture('references'),
    'GET /v1/entities': fixture('entities'),
    'GET /v1/facts': fixture('card'),
    'GET /v1/graph': fixture('graph'),
    'GET /v1/agenda': fixture('agenda'),
    'GET /v1/routines': fixture('routines'),
    'GET /v1/notes': fixture('notes_search'),
    'GET /v1/auth/sessions': fixture('auth_sessions'),
    'POST /v1/message': fixture('message_note'),
    'POST /v1/tenant/tz': {'tz': 'Asia/Kolkata'},
  };

  /// Prefix routes (ids in the path): `"POST /v1/loops/"` etc.
  final Map<String, Object> prefixAnswers = {
    'POST /v1/loops/': fixture('resolve'),
    'POST /v1/facts/': fixture('snooze'),
    'POST /v1/entities/': fixture('touch'),
    'PUT /v1/entities/': fixture('cadence'),
    'POST /v1/references/': fixture('select_reference'),
  };

  /// Makes an answer wait: the future to await before sending it.
  Future<void>? Function(Seen)? hold;

  late final http.Client client = MockClient((request) async {
    Object? body;
    final type = request.headers['content-type'] ?? '';
    if (type.startsWith('application/json') && request.body.isNotEmpty) {
      body = jsonDecode(request.body);
    } else if (type.startsWith('multipart/')) {
      body = utf8.decode(request.bodyBytes, allowMalformed: true);
    }
    final mine = Seen(request.method, request.url.path, request.url.queryParameters,
        request.headers, body);
    seen.add(mine);
    await hold?.call(mine);
    final route = '${request.method} ${request.url.path}';
    var answer = answers[route] ??
        prefixAnswers.entries
            .where((e) => route.startsWith(e.key))
            .map((e) => e.value)
            .firstOrNull;
    if (answer is Object? Function(Seen)) answer = answer(mine);
    if (answer == null) return http.Response('{"detail":"no route $route"}', 404);
    if (answer is int) return http.Response('{"detail":"status $answer"}', answer);
    if (answer is http.Response) return answer;
    return http.Response(jsonEncode(answer), 200,
        headers: {'content-type': 'application/json'});
  });

  ApiClient api({Credential credential = const DevCredential('telegram:42')}) =>
      ApiClient(server: Uri.parse('https://relation.test'), credential: credential,
          client: client);
}

/// A recognizer that hears [takes] in turn (null = the user backed out),
/// then nothing; [installed] false is a phone without one.
class FakeDictation implements Dictation {
  FakeDictation([this.takes = const [], this.installed = true]);
  final List<String?> takes;
  final bool installed;
  int heard = 0;

  @override
  Future<String?> listen() async {
    if (!installed) throw const DictationUnavailable();
    return heard < takes.length ? takes[heard++] : null;
  }
}

/// The server's refusal, with its reason.
http.Response refused(int status, String detail) =>
    http.Response(jsonEncode({'detail': detail}), status);

/// Files the user [chooses] in turn (none left = backed out) and what was
/// handed over to be [saved].
class FakeFiles implements Files {
  FakeFiles([this.chooses = const []]);
  final List<PickedFile> chooses;
  final Map<String, String> saved = {};
  int _at = 0;

  @override
  Future<PickedFile?> pick() async => _at < chooses.length ? chooses[_at++] : null;

  @override
  Future<void> save(String name, String json) async => saved[name] = json;
}

/// The app's services over a [FakeServer], as `main.dart` wires them.
Services services(FakeServer server, {required Widget child, Outbox? outbox,
    Dictation? dictation, Composer? composer, Files? files}) {
  final client = server.api();
  final api = RelationApi(client);
  final changes = Changes();
  final box = outbox ??
      Outbox(store: MemoryOutboxStore(), send: (c) => sendCapture(api, c),
          onDelivered: (_, _) => changes.bump());
  addTearDown(box.dispose);     // its retry timer must not outlive the test
  return Services(
    api: api,
    account: Account(api: api, anonymous: server.api(credential: const NoCredential())),
    outbox: box,
    changes: changes,
    dictation: dictation ?? FakeDictation(),
    composer: composer ?? Composer(),
    files: files ?? FakeFiles(),
    telegramBot: 'relationos_bot',
    child: child,
  );
}
