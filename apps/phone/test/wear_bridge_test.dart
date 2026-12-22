import 'dart:convert';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:relationos/core/api/credential.dart';
import 'package:relationos/core/api/relation_api.dart';
import 'package:relationos/core/auth/account.dart';
import 'package:relationos/core/changes.dart';
import 'package:relationos/core/outbox/outbox.dart';
import 'package:relationos/core/outbox/send.dart';
import 'package:relationos/wear/bridge.dart';
import 'package:relationos/wear/relay.dart';

import 'support.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  const channel = MethodChannel(WearBridge.name);
  final messenger =
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;

  late FakeServer server;
  late WearBridge bridge;
  late Changes changes;
  late List<MethodCall> native;

  setUp(() async {
    server = FakeServer();
    native = [];
    messenger.setMockMethodCallHandler(channel, (call) async {
      native.add(call);
      return null;
    });
    final api = RelationApi(server.api());
    final outbox = Outbox(store: MemoryOutboxStore(), send: (c) => sendCapture(api, c),
        backoff: (_) => const Duration(hours: 1));
    addTearDown(outbox.dispose);
    final account = Account(api: api, anonymous: server.api(credential: const NoCredential()));
    await account.start();                         // the dev user: signed in
    changes = Changes();
    bridge = WearBridge(relay: WearRelay(api: api, outbox: outbox), account: account,
        changes: changes, debounce: Duration.zero);
    addTearDown(bridge.detach);
  });

  Future<Object?> fromNative(String method, [Object? args]) async {
    final reply = await messenger.handlePlatformMessage(
        channel.name, channel.codec.encodeMethodCall(MethodCall(method, args)), (_) {});
    return channel.codec.decodeEnvelope(reply!);
  }

  test('ready is announced, and today is published at once', () async {
    await bridge.attach();
    await Future<void>.delayed(const Duration(milliseconds: 10));
    expect(native.first.method, 'ready');
    final published = native.where((c) => c.method == 'publishToday').single;
    final today = jsonDecode(published.arguments as String) as Map<String, Object?>;
    expect(today['signed_in'], isTrue);
  });

  test('a watch request goes through the relay and today is republished', () async {
    await bridge.attach();
    await Future<void>.delayed(const Duration(milliseconds: 10));
    native.clear();
    final reply = await fromNative('handle',
        jsonEncode({'id': 'wear:1', 'op': 'say', 'text': 'met Arjun'}));
    expect((jsonDecode(reply! as String) as Map)['status'], 'done');
    await Future<void>.delayed(const Duration(milliseconds: 10));
    expect(native.map((c) => c.method), contains('publishToday'));
  });

  test('a change in the app (any screen\'s write) republishes, debounced to one', () async {
    await bridge.attach();
    await Future<void>.delayed(const Duration(milliseconds: 10));
    native.clear();
    changes
      ..bump()
      ..bump()
      ..bump();
    await Future<void>.delayed(const Duration(milliseconds: 10));
    expect(native.where((c) => c.method == 'publishToday'), hasLength(1));
  });

  test('an unreachable server publishes nothing: the watch keeps its last today', () async {
    server.answers['GET /v1/due-briefings'] = 503;
    await bridge.attach();
    await Future<void>.delayed(const Duration(milliseconds: 10));
    expect(native.where((c) => c.method == 'publishToday'), isEmpty);
  });
}
