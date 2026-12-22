import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:relationos/core/api/api_client.dart';
import 'package:relationos/core/api/credential.dart';
import 'package:relationos/core/api/errors.dart';
import 'package:relationos/core/api/relation_api.dart';

ApiClient _client(Future<http.Response> Function(http.Request) handler,
        {Credential credential = const DevCredential('telegram:42'), String server = 'https://x.test'}) =>
    ApiClient(server: Uri.parse(server), credential: credential, client: MockClient(handler));

class _Renewing implements Credential {
  int renewals = 0;
  String token = 'old';

  @override
  Future<Map<String, String>> headers() async => {'Authorization': 'Bearer $token'};

  @override
  Future<bool> renew() async {
    renewals++;
    token = 'new';
    return true;
  }
}

void main() {
  test('every route is under /v1 of the configured server, even behind a path', () async {
    Uri? seen;
    final c = _client((r) async {
      seen = r.url;
      return http.Response('{"due": []}', 200);
    }, server: 'https://host.test/crm/');
    await RelationApi(c).due();
    expect(seen.toString(), 'https://host.test/crm/v1/due-briefings');
  });

  test('a write carries its key and the credential; a read carries no key', () async {
    final seen = <http.Request>[];
    final c = _client((r) async {
      seen.add(r);
      return http.Response('{"intent": "note"}', 200);
    });
    final api = RelationApi(c);
    await api.message('met Arjun', key: 'app:k1');
    await api.due();
    expect(seen[0].headers['Idempotency-Key'], 'app:k1');
    expect(seen[0].headers['X-User-Id'], 'telegram:42');
    expect(seen[1].headers.containsKey('Idempotency-Key'), isFalse);
  });

  test('a null query value is left out, never sent as "null"', () async {
    Uri? seen;
    final c = _client((r) async {
      seen = r.url;
      return http.Response('{"start":"a"}', 200);
    });
    await RelationApi(c).agenda();
    expect(seen!.queryParameters, {'days': '7'});
  });

  group('failures map to what the app can do about them', () {
    Future<Object> failure(http.Response r) async {
      try {
        await _client((_) async => r).get('/x');
      } on Object catch (e) {
        return e;
      }
      throw TestFailure('no error');
    }

    test('503 with Retry-After is a busy server with its wait', () async {
      final e = await failure(http.Response('{"detail":"model busy"}', 503,
          headers: {'retry-after': '20'}));
      expect(e, isA<ServerBusy>()
          .having((b) => b.retryAfter, 'wait', const Duration(seconds: 20))
          .having((b) => b.message, 'message', 'model busy')
          .having((b) => b.transient, 'transient', isTrue));
    });

    test('429 and 504 are busy too', () async {
      expect(await failure(http.Response('', 429)), isA<ServerBusy>());
      expect(await failure(http.Response('', 504)), isA<ServerBusy>());
    });

    test("a 500 is a bug: refused, not retried (the bot's policy)", () async {
      final e = await failure(http.Response('boom', 500));
      expect(e, isA<Refused>().having((r) => r.transient, 'transient', isFalse));
    });

    test("422's detail reaches the user, FastAPI's list form too", () async {
      expect(await failure(http.Response('{"detail":"unknown timezone"}', 422)),
          isA<Refused>().having((r) => r.message, 'message', 'unknown timezone'));
      expect(await failure(http.Response('{"detail":[{"msg":"field required"}]}', 422)),
          isA<Refused>().having((r) => r.message, 'message', 'field required'));
    });

    test('409 is a conflict, 404 a refusal that says not found', () async {
      expect(await failure(http.Response('{"detail":"erased"}', 409)), isA<Conflict>());
      expect(await failure(http.Response('{}', 404)),
          isA<Refused>().having((r) => r.notFound, 'notFound', isTrue));
    });

    test('a garbled 200 is refused, never a crash', () async {
      expect(await failure(http.Response('<html>proxy</html>', 200)), isA<Refused>());
    });
  });

  test('no network is Offline', () async {
    final c = _client((_) async => throw const SocketException('down'));
    await expectLater(c.get('/x'), throwsA(isA<Offline>()));
  });

  test('a hung server is Offline after the timeout', () async {
    final c = ApiClient(
      server: Uri.parse('https://x.test'),
      credential: const NoCredential(),
      timeout: const Duration(milliseconds: 20),
      client: MockClient((_) => Future.delayed(
          const Duration(seconds: 1), () => http.Response('{}', 200))),
    );
    await expectLater(c.get('/x'), throwsA(isA<Offline>()));
  });

  test('a 401 renews the credential and resends once', () async {
    final cred = _Renewing();
    final auth = <String?>[];
    final c = _client((r) async {
      auth.add(r.headers['Authorization']);
      return r.headers['Authorization'] == 'Bearer new'
          ? http.Response('{"ok": true}', 200)
          : http.Response('{"detail":"expired"}', 401);
    }, credential: cred);
    expect(await c.get('/x'), {'ok': true});
    expect(auth, ['Bearer old', 'Bearer new']);
    expect(cred.renewals, 1);
  });

  test('a 401 the credential cannot renew is SignedOut, sent once', () async {
    var calls = 0;
    final c = _client((_) async {
      calls++;
      return http.Response('{"detail":"sign in again"}', 401);
    });
    await expectLater(c.get('/x'), throwsA(isA<SignedOut>()));
    expect(calls, 1);
  });

  test('a voice note is multipart with its key', () async {
    late http.BaseRequest seen;
    final c = ApiClient(
        server: Uri.parse('https://x.test'),
        credential: const NoCredential(),
        client: MockClient.streaming((request, body) async {
          seen = request;
          final bytes = await body.toBytes();
          expect(String.fromCharCodes(bytes), contains('filename="note.m4a"'));
          return http.StreamedResponse(Stream.value('{"facts": []}'.codeUnits), 200);
        }));
    await RelationApi(c).audioNote([1, 2, 3], 'note.m4a', key: 'app:v');
    expect(seen.url.path, '/v1/notes/audio');
    expect(seen.headers['Idempotency-Key'], 'app:v');
  });
}
