// The debug build's first screen: the server typed in, checked before it is
// used, remembered, and changeable while the app runs — and none of it in a
// release build.
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:relationos/app/app.dart';
import 'package:relationos/app/config.dart';
import 'package:relationos/app/services.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/core/api/credential.dart';
import 'package:relationos/core/api/errors.dart';
import 'package:relationos/core/api/relation_api.dart';
import 'package:relationos/core/auth/account.dart';
import 'package:relationos/core/auth/dev_server.dart';
import 'package:relationos/core/auth/secret_store.dart';
import 'package:relationos/core/changes.dart';
import 'package:relationos/core/outbox/outbox.dart';
import 'package:relationos/core/outbox/send.dart';
import 'package:material_ui/material_ui.dart';

import 'package:relationos/core/lock/app_lock.dart';
import 'package:relationos/features/talk/composer.dart';
import 'package:relationos/push/pushes.dart';
import 'package:relationos/wear/relay.dart';

import 'support.dart';

const _token = 'a-token-of-24-characters!';

/// The laptop at [host]: every other address is unreachable, a wrong token
/// is refused.
http.Client _lan(FakeServer server, String host, List<Uri> asked) =>
    MockClient((request) async {
      asked.add(request.url);
      if (request.url.host != host) throw http.ClientException('no route to host');
      if (request.headers['X-Internal-Token'] != _token) {
        return http.Response('{"detail":"bad token"}', 401);
      }
      return http.Response.fromStream(await server.client.send(http.Request(
          request.method, request.url)
        ..headers.addAll(request.headers)
        ..bodyBytes = request.bodyBytes));
    });

DevServer _dev(SecretStore store, http.Client client) => DevServer(
    store: store,
    client: (c) => ApiClient(server: c.server, credential: c.credential, client: client));

void main() {
  test('an address as a person types it', () {
    String? parse(String s) => DevConnection.parseAddress(s)?.toString();
    expect(parse('192.168.1.5'), 'http://192.168.1.5:8321');
    expect(parse('  192.168.1.5:9000 '), 'http://192.168.1.5:9000');
    expect(parse('http://laptop.local:8321/'), 'http://laptop.local:8321');
    expect(parse('https://relation.example.com'), 'https://relation.example.com');
    for (final junk in ['', '   ', 'my laptop', 'ftp://192.168.1.5', 'http://', '192.168.1.5:port']) {
      expect(parse(junk), isNull, reason: junk);
    }
  });

  test('only a test build may ask for a server or skip sign-in', () {
    expect(AppConfig.of(release: false).server, isNull);
    expect(AppConfig.of(devUser: 'dev:me', release: false).devUser, 'dev:me');
    expect(() => AppConfig.of(release: true), throwsStateError);
    expect(() => AppConfig.of(server: 'http://192.168.1.5:8321', release: true),
        throwsStateError);
    expect(AppConfig.of(server: 'https://x.test', devUser: 'dev:me', release: true).devUser,
        isNull);
  });

  test('a server is used only once it answered; a failed try keeps the last one', () async {
    final store = MemorySecretStore();
    final asked = <Uri>[];
    final dev = _dev(store, _lan(FakeServer(), '192.168.1.5', asked));
    expect(await dev.restore(), isFalse);
    expect(() => dev.server, throwsA(isA<SignedOut>()));

    final good = DevConnection(
        server: Uri.parse('http://192.168.1.5:8321'), userId: 'dev:me', token: _token);
    await dev.connect(good);
    expect(await dev.headers(), {'X-User-Id': 'dev:me', 'X-Internal-Token': _token});

    await expectLater(dev.connect(DevConnection(
        server: Uri.parse('http://192.168.1.9:8321'), userId: 'dev:me', token: _token)),
        throwsA(isA<Offline>()));
    await expectLater(dev.connect(DevConnection(
        server: good.server, userId: 'dev:me', token: 'wrong')), throwsA(isA<SignedOut>()));
    expect(dev.server, good.server);

    // The next launch goes straight in; after leaving, it asks again, filled in.
    final next = _dev(store, _lan(FakeServer(), '192.168.1.5', asked));
    expect(await next.restore(), isTrue);
    await next.disconnect();
    final later = _dev(store, _lan(FakeServer(), '192.168.1.5', asked));
    expect(await later.restore(), isFalse);
    expect(later.last!.server, good.server);

    await store.write(DevServer.storeKey, '{"server": 3}');
    expect(await _dev(store, http.Client()).restore(), isFalse);
  });

  testWidgets('type the laptop\'s address, connect, and change it later', (tester) async {
    await tester.binding.setSurfaceSize(const Size(430, 1600));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final server = FakeServer();
    final asked = <Uri>[];
    final lan = _lan(server, '192.168.1.5', asked);
    final dev = _dev(MemorySecretStore(), lan);
    final api = RelationApi(ApiClient.following(() => dev.server, credential: dev, client: lan));
    final account = Account(api: api, dev: dev,
        anonymous: ApiClient.following(() => dev.server,
            credential: const NoCredential(), client: lan));
    final changes = Changes();
    final outbox = Outbox(store: MemoryOutboxStore(), send: (c) => sendCapture(api, c));
    addTearDown(outbox.dispose);
    await tester.pumpWidget(MediaQuery(
      data: const MediaQueryData(disableAnimations: true),
      child: Services(api: api, account: account, outbox: outbox, changes: changes,
          dictation: FakeDictation(),
          composer: Composer(), files: FakeFiles(), camera: FakeCamera(),
          pushes: Pushes(api: api, account: account, changes: changes,
              store: MemorySecretStore(), tray: FakeTray(),
              perform: WearRelay(api: api, outbox: outbox).handle),
          lock: AppLock(store: MemorySecretStore(), auth: FakeDeviceAuth()),
          child: const RelationApp()),
    ));
    await account.start();
    Future<void> settle() async {           // Pip never stops moving
      for (var i = 0; i < 8; i++) {
        await tester.pump(const Duration(milliseconds: 200));
      }
    }

    await settle();
    expect(find.text('Sign in with Google'), findsNothing);
    expect(asked, isEmpty, reason: 'nothing is sent before a server is chosen');

    Future<void> connect(String address, String token) async {
      await tester.enterText(find.byKey(const Key('address')), address);
      await tester.enterText(find.byKey(const Key('token')), token);
      await tester.tap(find.text('Connect'));
      await settle();
    }

    await connect('my laptop', _token);
    expect(find.textContaining('like 192.168.1.5:8321'), findsOneWidget);
    await connect('192.168.1.9', _token);
    expect(find.textContaining('Nothing answered at http://192.168.1.9:8321'), findsOneWidget);
    await connect('192.168.1.5', 'wrong');
    expect(find.textContaining('refused the token'), findsOneWidget);

    await connect('192.168.1.5', _token);
    expect(find.text('Today'), findsWidgets);
    expect(server.seen.last.headers['X-User-Id'], 'dev:me');

    // No sign-in to link here: You says how to open the bot's memories.
    server.answers['GET /v1/facts'] =
        (Seen r) => fixture(r.query['open'] == 'true' ? 'todos' : 'card_me');
    changes.bump();
    await tester.tap(find.text('You'));
    await settle();
    expect(find.text('Link Telegram'), findsNothing);
    expect(find.textContaining('What you saved as dev:me stays there'), findsOneWidget);
    await tester.tap(find.text('Use my Telegram'));
    await settle();
    await tester.enterText(find.byKey(const Key('user')), 'telegram:42');
    server.answers['GET /v1/auth/sessions'] = {
      'sessions': <Object?>[], 'providers': ['telegram'],
    };
    await connect('192.168.1.5', _token);
    expect(server.seen.last.headers['X-User-Id'], 'telegram:42');
    await tester.tap(find.text('You'));
    await settle();
    expect(find.textContaining('Linked — the bot'), findsOneWidget);
    expect(find.text('Unlink Telegram'), findsNothing, reason: 'nothing was linked');

    // The laptop's address changed: You cannot load, the way out still shows.
    server.answers['GET /v1/facts'] = 503;
    changes.bump();
    await tester.tap(find.text('You').last);
    await settle();
    expect(find.text('http://192.168.1.5:8321'), findsOneWidget);
    await tester.tap(find.text('Change'));
    await settle();
    expect(find.text('Connect'), findsOneWidget);
    expect(find.text('http://192.168.1.5:8321'), findsOneWidget, reason: 'filled in');
  });
}
