import 'dart:async';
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
import 'package:relationos/core/auth/secret_store.dart';
import 'package:relationos/core/changes.dart';
import 'package:relationos/core/lock/app_lock.dart';
import 'package:relationos/core/lock/device_auth.dart';
import 'package:relationos/core/outbox/outbox.dart';
import 'package:relationos/core/outbox/send.dart';
import 'package:relationos/features/people/camera.dart';
import 'package:relationos/features/talk/composer.dart';
import 'package:relationos/features/talk/dictation.dart';
import 'package:relationos/features/you/files.dart';
import 'package:relationos/push/pushes.dart';
import 'package:relationos/push/tray.dart';
import 'package:relationos/wear/relay.dart';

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
    'GET /v1/facts': (Seen r) => fixture(r.query['open'] == 'true' ? 'todos' : 'card'),
    'GET /v1/graph': fixture('graph'),
    'GET /v1/agenda': fixture('agenda'),
    'GET /v1/routines': fixture('routines'),
    'GET /v1/notes': fixture('notes_search'),
    'GET /v1/same-person': {'questions': <Json>[], 'total': 0},
    'GET /v1/recap': fixture('recap'),
    'POST /v1/due-briefings/claim': fixture('claim'),
    'POST /v1/notifications/ack': fixture('ack'),
    'PUT /v1/notifications/app': fixture('push_app'),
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
    'POST /v1/same-person/': fixture('same_person_answer'),
    'GET /v1/media/file/': http.Response.bytes(onePixel, 200),
    'GET /v1/media/': fixture('photos'),
    'POST /v1/media': fixture('photo_added'),
    'POST /v1/forget-media/': fixture('photo_forgotten'),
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

/// A recognizer that hears [takes] in turn (null = nothing was said), then
/// nothing; or has [trouble] every time.
class FakeDictation implements Dictation {
  FakeDictation([this.takes = const [], this.trouble]);
  final List<String?> takes;
  final DictationTrouble? trouble;
  int heard = 0;

  @override
  Future<String?> listen(void Function(String words) onWords) async {
    if (trouble case final trouble?) throw trouble;
    return heard < takes.length ? takes[heard++] : null;
  }

  @override
  Future<void> stop() async {}

  @override
  Future<void> cancel() async {}
}

/// A recognizer in the middle of listening: the test says what it hears.
class LiveDictation implements Dictation {
  void Function(String words)? hear;
  Completer<String?>? _end;
  int stops = 0;
  int cancels = 0;

  bool get open => _end != null;

  void end(String? words) {
    _end?.complete(words);
    _end = null;
  }

  @override
  Future<String?> listen(void Function(String words) onWords) {
    hear = onWords;
    return (_end = Completer()).future;
  }

  @override
  Future<void> stop() async => stops++;

  @override
  Future<void> cancel() async {
    cancels++;
    end(null);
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

/// A real picture, one pixel of it.
final onePixel = base64Decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==');

/// A camera that takes [photo], or whose user backs out; [trouble] = the
/// phone would not open it.
class FakeCamera implements Camera {
  FakeCamera({this.photo, this.trouble});
  PickedFile? photo;
  Exception? trouble;
  final List<String> opened = [];

  Future<PickedFile?> _open(String what) async {
    opened.add(what);
    if (trouble case final trouble?) throw trouble;
    return photo;
  }

  @override
  Future<PickedFile?> take() => _open('camera');

  @override
  Future<PickedFile?> choose() => _open('gallery');
}

/// The tray and alarm clock of a phone that [allows] (or not) being
/// notified; what it shows and when it would wake are for the test to read.
class FakeTray implements PushTray {
  FakeTray({this.allows = true, this.exact = true, this.granted = false});
  bool allows;
  bool exact;
  bool granted;
  final Map<String, PushNote> showing = {};
  final List<PushNote> shown = [];
  final List<int> wakes = [];
  int stops = 0;
  late Future<void> Function() onWake;
  late Future<void> Function(PushNote, int) onAction;
  late void Function(PushNote) onOpen;

  @override
  Future<void> attach({required Future<void> Function() onWake,
      required Future<void> Function(PushNote, int) onAction,
      required void Function(PushNote) onOpen}) async {
    this.onWake = onWake;
    this.onAction = onAction;
    this.onOpen = onOpen;
  }

  @override
  Future<PushRights> rights() async => (show: granted, exact: exact);

  @override
  Future<PushRights> ask() {
    granted = granted || allows;
    return rights();
  }

  @override
  Future<void> askExact() async => exact = true;

  @override
  Future<void> show(PushNote note) async {
    // what Android keeps is the JSON
    final kept = PushNote.fromJson(jsonDecode(jsonEncode(note.toJson())) as Json);
    showing[note.tag] = kept;
    shown.add(kept);
  }

  @override
  Future<void> clear(String tag) async => showing.remove(tag);

  @override
  Future<void> wake(int seconds) async => wakes.add(seconds);

  @override
  Future<void> stop() async {
    stops++;
    showing.clear();
  }
}

/// A phone whose owner [is] (or is not) holding it.
class FakeDeviceAuth implements DeviceAuth {
  FakeDeviceAuth({this.owner = true, this.secured = true});
  bool owner;
  bool secured;
  bool hidden = false;
  int asked = 0;

  @override
  Future<bool> available() async => secured;

  @override
  Future<bool> confirm() async {
    asked++;
    return secured && owner;
  }

  @override
  Future<void> hide(bool on) async => hidden = on;
}

/// The app's services over a [FakeServer], as `main.dart` wires them.
Services services(FakeServer server, {required Widget child, Outbox? outbox,
    Dictation? dictation, Composer? composer, Files? files, Camera? camera, Pushes? pushes, AppLock? lock,
    String? telegramBot = 'relationos_bot'}) {
  final client = server.api();
  final api = RelationApi(client);
  final changes = Changes();
  final box = outbox ??
      Outbox(store: MemoryOutboxStore(), send: (c) => sendCapture(api, c),
          onDelivered: (_, _) => changes.bump());
  addTearDown(box.dispose);     // its retry timer must not outlive the test
  final account = Account(api: api, anonymous: server.api(credential: const NoCredential()));
  return Services(
    api: api,
    account: account,
    outbox: box,
    changes: changes,
    dictation: dictation ?? FakeDictation(),
    composer: composer ?? Composer(),
    files: files ?? FakeFiles(),
    camera: camera ?? FakeCamera(),
    pushes: pushes ?? Pushes(api: api, account: account, changes: changes,
        store: MemorySecretStore(), tray: FakeTray(),
        perform: WearRelay(api: api, outbox: box).handle),
    lock: lock ?? AppLock(store: MemorySecretStore(), auth: FakeDeviceAuth()),
    telegramBot: telegramBot,
    child: child,
  );
}
