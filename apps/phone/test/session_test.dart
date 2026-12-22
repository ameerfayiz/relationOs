import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/core/api/credential.dart';
import 'package:relationos/core/api/errors.dart';
import 'package:relationos/core/auth/secret_store.dart';
import 'package:relationos/core/auth/session.dart';

/// The server's /auth/refresh: rotates, and ends a session whose spent
/// refresh token comes back (OAuth refresh rotation).
class _Server {
  int issued = 0;
  final Set<String> spent = {};
  String live = 'r0';
  int refreshes = 0;
  bool offline = false;
  Completer<void>? gate;

  late final client = MockClient((r) async {
    if (offline) throw http.ClientException('down');
    await gate?.future;
    final body = jsonDecode(r.body) as Map<String, Object?>;
    final token = body['refresh_token'] as String;
    refreshes++;
    if (spent.contains(token) || token != live) {
      return http.Response('{"detail":"sign in again"}', 401);
    }
    spent.add(token);
    issued++;
    live = 'r$issued';
    return http.Response(jsonEncode({
      'session_id': 1, 'access_token': 'a$issued', 'refresh_token': live,
      'expires_in': 900, 'token_type': 'Bearer', 'refresh_expires_in': 1,
    }), 200);
  });
}

void main() {
  late _Server server;
  late MemorySecretStore store;
  late DateTime now;
  late SessionCredential session;

  setUp(() async {
    server = _Server();
    store = MemorySecretStore();
    now = DateTime.utc(2026, 1, 1, 12);
    session = SessionCredential(
      store: store,
      anonymous: ApiClient(server: Uri.parse('https://x.test'),
          credential: const NoCredential(), client: server.client),
      clock: () => now,
    );
    await session.adopt({'session_id': 1, 'access_token': 'a0', 'refresh_token': 'r0',
      'expires_in': 900});
  });

  test('a fresh token is used as is', () async {
    expect(await session.headers(), {'Authorization': 'Bearer a0'});
    expect(server.refreshes, 0);
  });

  test('a token about to lapse is renewed before the request, not after a 401', () async {
    now = now.add(const Duration(seconds: 880));
    expect(await session.headers(), {'Authorization': 'Bearer a1'});
    expect(server.refreshes, 1);
  });

  test('the rotated pair is stored before it is used, and survives a restart', () async {
    await session.renew();
    final again = SessionCredential(store: store,
        anonymous: ApiClient(server: Uri.parse('https://x.test'),
            credential: const NoCredential(), client: server.client),
        clock: () => now);
    expect(await again.restore(), isTrue);
    expect(await again.headers(), {'Authorization': 'Bearer a1'});
  });

  test('ten requests racing a lapse refresh ONCE — a second would end the session', () async {
    server.gate = Completer();
    now = now.add(const Duration(hours: 1));
    final all = Future.wait([for (var i = 0; i < 10; i++) session.headers()]);
    server.gate!.complete();
    final headers = await all;
    expect(server.refreshes, 1);
    expect(headers.map((h) => h['Authorization']).toSet(), {'Bearer a1'});
  });

  test('a refused refresh signs out: tokens dropped, the app told', () async {
    var told = 0;
    session.onSignedOut = () => told++;
    server.live = 'someone-else';              // the session was ended elsewhere
    expect(await session.renew(), isFalse);
    expect(told, 1);
    expect(session.signedIn, isFalse);
    expect(await store.read(SessionCredential.storeKey), isNull);
    await expectLater(session.headers(), throwsA(isA<SignedOut>()));
  });

  test('offline during a refresh keeps the session for later', () async {
    server.offline = true;
    await expectLater(session.renew(), throwsA(isA<Offline>()));
    expect(session.signedIn, isTrue);
    server.offline = false;
    expect(await session.renew(), isTrue);
  });

  test('an unreadable stored session means sign in again, not a crash', () async {
    await store.write(SessionCredential.storeKey, '{not json');
    final again = SessionCredential(store: store,
        anonymous: ApiClient(server: Uri.parse('https://x.test'),
            credential: const NoCredential(), client: server.client));
    expect(await again.restore(), isFalse);
    expect(await store.read(SessionCredential.storeKey), isNull);
  });
}
