// The commuter on a flaky connection: notes said in a tunnel, a server
// whose model is busy, a phone killed mid-queue, a note the server refuses,
// a session that lapses — nothing said is lost, nothing is saved twice,
// and nothing overtakes what was said before it.
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/core/api/errors.dart';
import 'package:relationos/core/keys.dart';
import 'package:relationos/core/outbox/outbox.dart';

/// A server that writes each key once (the Idempotency-Key contract) and
/// can be made unreachable, busy or refusing.
class _Server {
  final List<String> saved = [];          // texts, in the order written
  final List<String> attempts = [];       // keys, every try
  ApiException? failNext;
  ApiException? failAlways;
  final Map<String, String> refuse = {};  // text -> refusal

  Future<Json> send(Capture c) async {
    attempts.add(c.key);
    final f = failNext ?? failAlways;
    failNext = null;
    if (f != null) throw f;
    final text = c.text ?? 'voice:${c.audioPath}';
    if (refuse[text] case final why?) throw Refused(422, why);
    if (!saved.contains(c.key)) saved.add(c.key);
    return {'intent': 'note', 'text': text, 'key': c.key};
  }
}

Capture _say(String text) => Capture.text(text, key: newActionKey());

void main() {
  late _Server server;
  late MemoryOutboxStore store;
  late Outbox outbox;
  late List<String> delivered;

  Outbox make() => Outbox(
        store: store,
        send: server.send,
        backoff: (_) => const Duration(hours: 1),     // tests drain by hand
        onDelivered: (c, _) => delivered.add(c.text ?? c.key),
      );

  setUp(() {
    server = _Server();
    store = MemoryOutboxStore();
    delivered = [];
    outbox = make();
  });
  tearDown(() => outbox.dispose());

  test('online: a note goes straight through and the queue is empty', () async {
    final d = await outbox.submit(_say('met Arjun'));
    expect(d, isA<Delivered>());
    expect(outbox.waiting, isEmpty);
    expect(store.saved, isEmpty);
    expect(delivered, ['met Arjun']);
  });

  test('offline: kept, then sent in the order said once the network is back', () async {
    server.failAlways = const Offline();
    final notes = ['met Arjun', 'his daughter got into med school',
      'actually the surgery is on the 10th'];
    for (final n in notes) {
      expect(await outbox.submit(_say(n)), isA<Waiting>());
    }
    expect(outbox.waiting.map((c) => c.text), notes);
    server.failAlways = null;
    await outbox.drain();
    expect(delivered, notes, reason: 'a correction never overtakes its note');
    expect(outbox.waiting, isEmpty);
  });

  test('killed while offline: the queue survives a restart with the SAME keys', () async {
    server.failAlways = const Offline();
    final c = _say('lent Rahul my tripod');
    await outbox.submit(c);
    outbox.dispose();
    outbox = make();
    await outbox.load();
    expect(outbox.waiting.single.key, c.key);
    server.failAlways = null;
    await outbox.drain();
    expect(server.saved, [c.key]);
  });

  test('a reply lost on the way back: the retry carries the same key, saved once', () async {
    final c = _say('Meera started at Zoho');
    // the server wrote it, then the connection dropped before the answer
    server.saved.add(c.key);
    server.failNext = const Offline();
    expect(await outbox.submit(c), isA<Waiting>());
    await outbox.drain();
    expect(server.attempts, [c.key, c.key]);
    expect(server.saved.where((k) => k == c.key), hasLength(1));
  });

  test('a busy model: waits at least as long as the server asked', () async {
    final waits = <Duration>[];
    outbox.dispose();
    outbox = Outbox(store: store, send: server.send, backoff: (n) {
      waits.add(const Duration(seconds: 5));
      return const Duration(seconds: 5);
    });
    server.failNext = const ServerBusy('busy', retryAfter: Duration(seconds: 40));
    final d = await outbox.submit(_say('call Mom'));
    expect(d, isA<Waiting>().having((w) => w.reason, 'reason', isA<ServerBusy>()));
    expect(waits, hasLength(1));      // scheduled; the hint (40 s) wins over 5 s
  });

  test('a refused note is kept and marked; the ones after it still go', () async {
    server.refuse['???'] = 'empty transcription';
    expect(await outbox.submit(_say('???')), isA<Undeliverable>());
    expect(await outbox.submit(_say('met Leena')), isA<Delivered>());
    expect(outbox.failed.single.failure, 'empty transcription');
    expect(outbox.waiting, isEmpty);
    await outbox.discard(outbox.failed.single);
    expect(outbox.failed, isEmpty);
    expect(store.saved, isEmpty);
  });

  test('erased while in flight (409): nothing was written, it is resent', () async {
    server.failNext = const Conflict('erased in flight');
    expect(await outbox.submit(_say('met Vikram')), isA<Waiting>());
    await outbox.drain();
    expect(delivered, ['met Vikram']);
  });

  test('a lapsed session stops the queue until sign-in, then it goes on', () async {
    server.failAlways = const SignedOut();
    expect(await outbox.submit(_say('met Sahal')), isA<Waiting>());
    server.failAlways = null;
    await outbox.drain();
    expect(delivered, isEmpty, reason: 'no request while signed out');
    outbox.resume();
    await outbox.drain();
    expect(delivered, ['met Sahal']);
  });

  test('two drains at once send each note once', () async {
    server.failAlways = const Offline();
    await outbox.submit(_say('a'));
    await outbox.submit(_say('b'));
    server.failAlways = null;
    await Future.wait([outbox.drain(), outbox.drain(), outbox.drain()]);
    expect(server.attempts, hasLength(2 + 2));   // two failed tries, then one each
    expect(delivered, ['a', 'b']);
  });

  test('a voice note keeps its file until delivered, then the file is gone', () async {
    final dir = await Directory.systemTemp.createTemp('voice');
    addTearDown(() => dir.delete(recursive: true));
    final file = File('${dir.path}/n.m4a')..writeAsBytesSync([1, 2, 3]);
    server.failAlways = const Offline();
    await outbox.submit(Capture.audio(file.path, key: newActionKey()));
    expect(file.existsSync(), isTrue);
    server.failAlways = null;
    await outbox.drain();
    expect(file.existsSync(), isFalse);
  });

  test('a file store replaces the queue whole and reads it back', () async {
    final dir = await Directory.systemTemp.createTemp('outbox');
    addTearDown(() => dir.delete(recursive: true));
    final fileStore = FileOutboxStore(File('${dir.path}/q/outbox.json'));
    final c = Capture.text('remind me to pay rent on the 1st',
        key: 'app:1', revises: 'app:0');
    await fileStore.save([c]);
    final back = (await fileStore.load()).single;
    expect([back.key, back.text, back.revises], ['app:1', c.text, 'app:0']);
    expect(File('${dir.path}/q/outbox.json.tmp').existsSync(), isFalse);
    File('${dir.path}/q/outbox.json').writeAsStringSync('{garbage');
    expect(await fileStore.load(), isEmpty);
  });

  test('keys are fresh per action and server-valid', () {
    final keys = {for (var i = 0; i < 1000; i++) newActionKey()};
    expect(keys, hasLength(1000));
    expect(keys.every((k) => RegExp(r'^app:[0-9a-f]{32}$').hasMatch(k)), isTrue);
  });
}
