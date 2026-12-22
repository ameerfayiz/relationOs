import 'dart:convert';

import '../api/api_client.dart';
import '../api/credential.dart';
import '../api/errors.dart';
import 'secret_store.dart';

/// Where a debug build connects and whose memories it opens.
final class DevConnection {
  const DevConnection({required this.server, required this.userId, this.token = ''});

  final Uri server;

  /// `provider:subject`, sent as X-User-Id.
  final String userId;

  /// The server's own `server.internal_token`, typed by its owner; empty for
  /// a loopback server run with `allow_unauthenticated`.
  final String token;

  static const defaultPort = 8321;

  /// What a person types for a machine on their network — `192.168.1.5`,
  /// `192.168.1.5:9000`, `http://laptop.local:8321/` — as a server address.
  /// Null when it is not one. A plain-http address with no port is the
  /// server's default port.
  static Uri? parseAddress(String typed) {
    final text = typed.trim();
    if (text.isEmpty) return null;
    final uri = Uri.tryParse(text.contains('://') ? text : 'http://$text');
    if (uri == null || (uri.scheme != 'http' && uri.scheme != 'https')) return null;
    if (!RegExp(r'^[A-Za-z0-9.:-]+$').hasMatch(uri.host)) return null;
    return Uri(
      scheme: uri.scheme,
      host: uri.host,
      port: uri.hasPort ? uri.port : (uri.scheme == 'http' ? defaultPort : null),
      path: uri.path.replaceFirst(RegExp(r'/+$'), ''),
    );
  }

  Credential get credential => DevCredential(userId, token: token);
}

/// The debug build's stand-in for signing in: the server typed on the first
/// screen, remembered between launches. A release build never constructs it
/// (see `AppConfig`).
final class DevServer implements Credential {
  DevServer({required this._store, ApiClient Function(DevConnection)? client})
      : _client = client ??
            ((c) => ApiClient(server: c.server, credential: c.credential,
                timeout: const Duration(seconds: 10)));

  static const storeKey = 'relationos.dev_server';

  final SecretStore _store;
  final ApiClient Function(DevConnection) _client;

  /// The last connection made: what the page is filled with next time.
  DevConnection? get last => _last;
  DevConnection? _last;
  bool _connected = false;

  /// The server every request goes to; [SignedOut] until one is chosen.
  Uri get server => _current.server;

  DevConnection get _current {
    final c = _last;
    if (c == null || !_connected) throw const SignedOut('Connect to a server first.');
    return c;
  }

  /// Read the stored connection at launch. True when there is one in use.
  Future<bool> restore() async {
    final stored = await _store.read(storeKey);
    if (stored == null) return false;
    try {
      final j = jsonDecode(stored) as Json;
      _last = DevConnection(
          server: Uri.parse(j['server'] as String),
          userId: j['user_id'] as String,
          token: j['token'] as String);
      return _connected = j['connected'] as bool;
    } on Object {
      await _store.delete(storeKey);           // unreadable: ask again
      return false;
    }
  }

  /// Use [connection] once the server has answered it. Throws the
  /// `ApiException` otherwise, and nothing changes.
  Future<void> connect(DevConnection connection) async {
    await _client(connection).get('/auth/sessions');
    await _save(connection, connected: true);
  }

  /// Leave the server; its details stay as the page's starting point.
  Future<void> disconnect() async {
    final c = _last;
    if (c != null) await _save(c, connected: false);
  }

  Future<void> _save(DevConnection c, {required bool connected}) async {
    await _store.write(storeKey, jsonEncode({
      'server': '${c.server}',
      'user_id': c.userId,
      'token': c.token,
      'connected': connected,
    }));
    _last = c;
    _connected = connected;
  }

  @override
  Future<Map<String, String>> headers() => _current.credential.headers();

  @override
  Future<bool> renew() async => false;
}
