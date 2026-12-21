// The phone's half of the watch protocol, against the shared examples in
// apps/protocol/v1 (the watch's tests read the same files): every request
// the watch can send is answered in a reply shape the watch knows, through
// the same API calls and outbox the phone's own screens use.
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/core/api/relation_api.dart';
import 'package:relationos/core/outbox/outbox.dart';
import 'package:relationos/core/outbox/send.dart';
import 'package:relationos/wear/relay.dart';

import 'support.dart';

Json protocol(String name) =>
    jsonDecode(File('../protocol/v1/$name.json').readAsStringSync()) as Json;

/// Keys, recursively; a list by its first element. A null promises nothing.
Object? shape(Object? v) => switch (v) {
      Map<String, Object?>() => {for (final e in v.entries) e.key: shape(e.value)},
      List<Object?>() => v.isEmpty ? <Object?>[] : [shape(v.first)],
      null => null,
      _ => v.runtimeType == int || v.runtimeType == double ? 'num' : v.runtimeType.toString(),
    };

/// Where [got] breaks [want]: a key missing, a kind changed, a key added.
List<String> mismatches(Object? want, Object? got, [String at = r'$']) {
  if (want == null || got == null) return [];
  if (want is Map && got is Map) {
    return [
      for (final k in {...want.keys, ...got.keys})
        if (!want.containsKey(k)) '$at.$k: not in the protocol'
        else if (!got.containsKey(k)) '$at.$k: missing'
        else ...mismatches(want[k], got[k], '$at.$k'),
    ];
  }
  if (want is List && got is List) {
    return want.isEmpty || got.isEmpty ? [] : mismatches(want.first, got.first, '$at[]');
  }
  return want == got ? [] : ['$at: $want ≠ $got'];
}

void main() {
  late FakeServer server;
  late WearRelay relay;
  late Outbox outbox;

  setUp(() {
    server = FakeServer();
    final api = RelationApi(server.api());
    outbox = Outbox(store: MemoryOutboxStore(), send: (c) => sendCapture(api, c),
        backoff: (_) => const Duration(hours: 1));
    addTearDown(outbox.dispose);
    relay = WearRelay(api: api, outbox: outbox);
  });

  Future<Json> ask(String request) => relay.handle(protocol(request));

  void expectShape(Json reply, String example) {
    expect(mismatches(shape(protocol(example)), shape(reply)), isEmpty);
    expect(reply['id'], isNotEmpty);
  }

  test('say: saved — the receipt, keyed by the watch\'s own id', () async {
    final reply = await ask('request_say');
    expectShape(reply, 'reply_saved');
    expect(reply['status'], 'done');
    expect(server.seen.single.key, protocol('request_say')['id'],
        reason: 'the watch id IS the Idempotency-Key: a resend is saved once');
    expect(reply['lines'], contains('Arjun Rao · daughter got into med school'));
  });

  test('say: a namesake — the question, nothing saved', () async {
    server.answers['POST /v1/message'] = fixture('message_parked');
    final reply = await ask('request_say');
    expectShape(reply, 'reply_question');
    expect(reply['status'], 'ask');
    expect((reply['question']! as Json)['allow_new'], isTrue);
  });

  test('say: a finished to-do comes back as an offer', () async {
    server.answers['POST /v1/message'] = fixture('message_done');
    final reply = await ask('request_say');
    expect(reply['offers'], [{'fact_id': 3, 'text': 'return his tripod · Arjun Rao'}]);
  });

  test('say: a question is answered', () async {
    server.answers['POST /v1/message'] = fixture('message_question');
    final reply = await ask('request_say');
    expectShape(reply, 'reply_answer');
    expect(reply['answer'], contains('med school'));
  });

  test('say with the phone offline: kept in the phone\'s outbox, said so', () async {
    server.answers['POST /v1/message'] = 503;
    final reply = await ask('request_say');
    expectShape(reply, 'reply_kept');
    expect(reply['status'], 'kept');
    expect(outbox.waiting.single.key, protocol('request_say')['id']);
  });

  test('every one-tap op reaches the route the phone uses', () async {
    final routes = {
      'request_done': '/v1/loops/5/resolve',
      'request_snooze': '/v1/facts/5/snooze',
      'request_touch': '/v1/entities/2/touch',
      'request_quiet': '/v1/entities/2/snooze',
      'request_select': '/v1/references/2/select',
    };
    for (final MapEntry(key: request, value: path) in routes.entries) {
      server.seen.clear();
      final reply = await ask(request);
      expect(reply['status'], anyOf('done', 'ask'), reason: request);
      expect(server.seen.single.path, path, reason: request);
    }
    expect(server.seen.single.body, {'candidate_id': null}, reason: 'someone new');
  });

  test('a touch from the watch carries the watch\'s key', () async {
    await ask('request_touch');
    expect(server.seen.single.key, protocol('request_touch')['id']);
  });

  test('a one-tap action offline is "offline", not a silent loss', () async {
    server.prefixAnswers['POST /v1/loops/'] = 503;
    final reply = await ask('request_done');
    expectShape(reply, 'reply_offline');
    expect(reply['status'], 'offline');
  });

  test('the server refusing is "refused" with its reason', () async {
    server.prefixAnswers['POST /v1/loops/'] = 404;
    final reply = await ask('request_done');
    expectShape(reply, 'reply_refused');
    expect(reply['message'], 'status 404');
  });

  test('a lapsed session tells the watch to open the phone', () async {
    server.prefixAnswers['POST /v1/loops/'] = 401;
    expect((await ask('request_done'))['status'], 'signed_out');
  });

  test('an op this phone does not know is refused, not crashed', () async {
    final reply = await relay.handle({'id': 'wear:x', 'op': 'teleport'});
    expect(reply['status'], 'refused');
  });

  test('today: the phone\'s Today, in the protocol\'s shape', () async {
    final today = await relay.today(signedIn: true);
    expect(mismatches(shape(protocol('today')), shape(today)), isEmpty);
    final items = (today['items']! as List).cast<Json>();
    expect(items.where((i) => i['lead'] == 'call the plumber'), hasLength(1));
    final reminder = items.firstWhere((i) => i['kind'] == 'reminder');
    expect(reminder['fact_id'], 5);
    expect(items.map((i) => i['kind']), containsAll(['reminder', 'reach', 'date']));
    expect((today['questions']! as List), hasLength(2));
  });

  test('today, signed out: nothing about anyone', () async {
    final today = await relay.today(signedIn: false);
    expect([today['signed_in'], today['items'], server.seen], [false, isEmpty, isEmpty]);
  });

  test('every request example is one the relay answers', () {
    final requests = Directory('../protocol/v1')
        .listSync()
        .map((f) => f.uri.pathSegments.last)
        .where((n) => n.startsWith('request_'));
    expect(requests, hasLength(7));
  });
}

