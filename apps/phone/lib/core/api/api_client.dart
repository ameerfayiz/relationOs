import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:http/http.dart' as http;

import 'credential.dart';
import 'errors.dart';

typedef Json = Map<String, Object?>;

/// The one HTTP transport to the server's `/v1` API.
///
/// It owns what every call shares — the base URL, the credential, the
/// Idempotency-Key header, a timeout, and turning every failure into an
/// [ApiException] — and nothing about any route (that is `RelationApi`).
/// It never retries a write by itself: a retry is the outbox's decision,
/// made with the key the write was captured with.
class ApiClient {
  ApiClient({
    required Uri server,
    required Credential credential,
    http.Client? client,
    Duration timeout = patience,
  }) : this.following(() => server,
            credential: credential, client: client, timeout: timeout);

  /// A client whose server is asked for at each request: a test build's,
  /// which the user can change while the app runs.
  ApiClient.following(
    this._server, {
    required this._credential,
    http.Client? client,
    this.timeout = patience,
  }) : _http = client ?? http.Client();

  /// How long an answer is waited for. Longer than the server spends on a busy
  /// model (20 s of retries, plus the answer): giving up first would send the
  /// same message again while the first is still being worked on.
  static const patience = Duration(seconds: 60);

  /// The server's versioned prefix (`server.API_PREFIX`).
  static const apiPrefix = '/v1';
  static const idempotencyHeader = 'Idempotency-Key';

  final Uri Function() _server;
  final Credential _credential;
  final http.Client _http;
  final Duration timeout;

  /// The same server with another credential (sign-in needs none).
  ApiClient withCredential(Credential credential) => ApiClient.following(
        _server,
        credential: credential,
        client: _http,
        timeout: timeout,
      );

  Future<Json> get(String path, {Map<String, Object?> query = const {}}) =>
      _send('GET', path, query: query);

  Future<Json> post(String path,
          {Object? body, String? key, Map<String, Object?> query = const {}}) =>
      _send('POST', path, body: body ?? const <String, Object?>{}, key: key,
          query: query);

  Future<Json> put(String path, {Object? body, String? key}) =>
      _send('PUT', path, body: body ?? const <String, Object?>{}, key: key);

  Future<Json> delete(String path) => _send('DELETE', path);

  Future<Json> _send(String method, String path,
      {Map<String, Object?> query = const {}, Object? body, String? key}) {
    return _json(() async {
      final request = http.Request(method, _uri(path, query))
        ..headers.addAll(await _headers(key));
      if (body != null) {
        request.headers['Content-Type'] = 'application/json';
        request.body = jsonEncode(body);
      }
      return http.Response.fromStream(await _http.send(request));
    });
  }

  /// A file, as a multipart form (the server's imports).
  Future<Json> upload(String path, String filename, List<int> bytes,
          {Map<String, String> fields = const {}}) =>
      _json(() async {
        final request = http.MultipartRequest('POST', _uri(path, const {}))
          ..headers.addAll(await _headers(null))
          ..fields.addAll(fields)
          ..files.add(http.MultipartFile.fromBytes('file', bytes, filename: filename));
        return http.Response.fromStream(await _http.send(request));
      });

  /// A picture: the bytes of what the server keeps, behind the same credential.
  Future<Uint8List> bytes(String path) async {
    final response = await _withRenewal(() async => http.Response.fromStream(
        await _http.send(http.Request('GET', _uri(path, const {}))
          ..headers.addAll(await _headers(null)))));
    if (response.statusCode != 200) _decode(response);      // throws what it was
    return response.bodyBytes;
  }

  Future<Json> _json(Future<http.Response> Function() call) async =>
      _decode(await _withRenewal(call));

  Future<http.Response> _withRenewal(Future<http.Response> Function() call) async {
    final response = await _guard(call);
    return response.statusCode == 401 && await _credential.renew()
        ? _guard(call) : response;
  }

  Future<Map<String, String>> _headers(String? key) async => {
        'Accept': 'application/json',
        ...await _credential.headers(),
        idempotencyHeader: ?key,
      };

  Future<http.Response> _guard(Future<http.Response> Function() call) async {
    try {
      return await call().timeout(timeout);
    } on TimeoutException {
      throw const Offline('The server took too long to answer.');
    } on SocketException {
      throw const Offline();
    } on http.ClientException {
      throw const Offline();
    } on HandshakeException {
      throw const Offline('Could not make a secure connection.');
    }
  }

  Uri _uri(String path, Map<String, Object?> query) {
    final q = <String, String>{
      for (final e in query.entries)
        if (e.value != null) e.key: '${e.value}',
    };
    final server = _server();
    return server.replace(
        path: _join(_join(server.path, apiPrefix), path), queryParameters: q.isEmpty ? null : q);
  }

  static String _join(String a, String b) =>
      '${a.endsWith('/') ? a.substring(0, a.length - 1) : a}'
      '${b.startsWith('/') ? b : '/$b'}';

  static Json _decode(http.Response r) {
    final status = r.statusCode;
    Object? decoded;
    try {
      decoded = r.body.isEmpty ? null : jsonDecode(utf8.decode(r.bodyBytes));
    } on FormatException {
      decoded = null;
    }
    if (status >= 200 && status < 300) {
      if (decoded is Map<String, Object?>) return decoded;
      throw Refused(status, 'The server sent an answer I cannot read.');
    }
    final detail = _detail(decoded) ??
        (status >= 500
            ? 'Something went wrong on the server ($status).'
            : 'The server said no ($status).');
    throw switch (status) {
      401 => SignedOut(detail),
      409 => Conflict(detail),
      // Transient: the bot's retry policy for this hop (invariant 14). A 500
      // is a bug, not a busy server — resending it would only repeat it.
      429 => LimitReached(detail, retryAfter: _retryAfter(r.headers['retry-after'])),
      503 || 504 => ServerBusy(detail,
          retryAfter: _retryAfter(r.headers['retry-after'])),
      413 => const Refused(413, 'That file is too big for your server.'),
      _ => Refused(status, detail),
    };
  }

  /// The web framework's own words for a path or method it has no route for;
  /// the server's routes always name what was not found.
  static const noRoute = {'Not Found', 'Method Not Allowed'};

  /// FastAPI's `{"detail": "..."}`, or its validation list's first message.
  static String? _detail(Object? body) {
    if (body is! Map<String, Object?>) return null;
    final d = body['detail'];
    if (noRoute.contains(d)) return 'Your server is older than this app. Update it, then try again.';
    if (d is String) return d;
    if (d is List<Object?> && d.isNotEmpty) {
      final first = d.first;
      if (first is Map<String, Object?> && first['msg'] is String) {
        return first['msg'] as String;
      }
    }
    return null;
  }

  static Duration? _retryAfter(String? header) {
    final seconds = int.tryParse(header?.trim() ?? '');
    return seconds == null ? null : Duration(seconds: seconds);
  }
}
