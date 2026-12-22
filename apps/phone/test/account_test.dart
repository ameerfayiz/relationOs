import 'package:flutter_test/flutter_test.dart';
import 'package:relationos/core/api/credential.dart';
import 'package:relationos/core/api/errors.dart';
import 'package:relationos/core/api/relation_api.dart';
import 'package:relationos/core/auth/account.dart';
import 'package:relationos/core/auth/id_token.dart';
import 'package:relationos/core/auth/secret_store.dart';
import 'package:relationos/core/auth/session.dart';

import 'support.dart';

class _Google implements IdTokenSource {
  bool cancel = false;
  int signOuts = 0;

  @override
  String get provider => 'google';

  @override
  Future<String> idToken() async {
    if (cancel) throw const SignInCancelled();
    return 'eyJ.id.token';
  }

  @override
  Future<void> signOut() async => signOuts++;
}

void main() {
  late FakeServer server;
  late SessionCredential session;
  late Account account;
  late _Google google;
  late MemorySecretStore store;

  setUp(() {
    server = FakeServer()
      ..answers['POST /v1/auth/sign-in'] = fixture('sign_in')
      ..answers['POST /v1/auth/sign-out'] = {'signed_out': true};
    store = MemorySecretStore();
    final anonymous = server.api(credential: const NoCredential());
    session = SessionCredential(store: store, anonymous: anonymous);
    google = _Google();
    account = Account(
      api: RelationApi(server.api(credential: session)),
      anonymous: anonymous,
      session: session,
      idTokens: google,
      device: 'Pixel 8',
      deviceTimezone: () async => 'Asia/Kolkata',
    );
  });

  test('no stored session: signed out, nothing sent', () async {
    await account.start();
    expect(account.state, AccountState.signedOut);
    expect(server.seen, isEmpty);
  });

  test('sign-in sends the ID token, keeps the session, and sets the phone\'s zone',
      () async {
    await account.start();
    await account.signIn();
    expect(account.state, AccountState.signedIn);
    final signIn = server.seen.firstWhere((r) => r.path == '/v1/auth/sign-in');
    expect(signIn.body, {'provider': 'google', 'id_token': 'eyJ.id.token', 'device': 'Pixel 8'});
    expect(signIn.headers.containsKey('Authorization'), isFalse,
        reason: 'sign-in carries its token in the body, never a stale credential');
    final tz = server.seen.firstWhere((r) => r.path == '/v1/tenant/tz');
    expect(tz.body, {'tz': 'Asia/Kolkata'});
    expect(tz.headers['authorization'] ?? tz.headers['Authorization'],
        'Bearer <access_token>');
    expect(await store.read(SessionCredential.storeKey), isNotNull);
  });

  test('a cancelled picker changes nothing', () async {
    await account.start();
    google.cancel = true;
    await expectLater(account.signIn(), throwsA(isA<SignInCancelled>()));
    expect(account.state, AccountState.signedOut);
  });

  test('a refused token (401) leaves the user signed out', () async {
    server.answers['POST /v1/auth/sign-in'] = 401;
    await account.start();
    await expectLater(account.signIn(), throwsA(isA<SignedOut>()));
    expect(account.state, AccountState.signedOut);
    expect(await store.read(SessionCredential.storeKey), isNull);
  });

  test('a stored session restores at launch: signed in, no sign-in round trip', () async {
    await account.start();
    await account.signIn();
    server.seen.clear();
    final again = Account(
        api: account.api, anonymous: server.api(credential: const NoCredential()),
        session: SessionCredential(store: store,
            anonymous: server.api(credential: const NoCredential())),
        idTokens: google);
    await again.start();
    expect(again.state, AccountState.signedIn);
    expect(server.seen.where((r) => r.path == '/v1/auth/sign-in'), isEmpty);
  });

  test('sign-out works offline too: this device forgets the session', () async {
    await account.start();
    await account.signIn();
    server.answers['POST /v1/auth/sign-out'] = 503;
    await account.signOut();
    expect(account.state, AccountState.signedOut);
    expect(await store.read(SessionCredential.storeKey), isNull);
    expect(google.signOuts, 1);
  });

  test('a session ended elsewhere (a refused refresh) shows sign-in', () async {
    await account.start();
    await account.signIn();
    server.answers['POST /v1/auth/refresh'] = 401;
    expect(await session.renew(), isFalse);
    expect(account.state, AccountState.signedOut);
  });

  test('the development user is always signed in and never signs in', () async {
    final dev = Account(
        api: RelationApi(server.api(credential: const DevCredential('dev:me'))),
        anonymous: server.api(credential: const NoCredential()));
    await dev.start();
    expect(dev.state, AccountState.signedIn);
    await dev.signIn();
    expect(server.seen.where((r) => r.path.startsWith('/v1/auth')), isEmpty);
  });
}
